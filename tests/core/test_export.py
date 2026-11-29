"""The snapshot exporter (HH-10), against Home Assistant's recorded websocket answers.

``tests/fixtures/export_ws/recorded.json`` holds what a real (test) Home Assistant answered
(``tests/integration/test_export_contract.py`` records it and checks it still matches). Here
a fake server on localhost speaks the websocket protocol and replays those answers, so the
whole exporter runs, socket to snapshot folder, without Home Assistant.
"""

import base64
import hashlib
import json
import socket
import struct
import threading
from datetime import datetime
from pathlib import Path

import pytest

from custom_components.heat_habits.core.series import climate_series, setpoint_changes, value_at
from custom_components.heat_habits.core.snapshot import load_snapshot
from custom_components.heat_habits.core.types import ChangeSource
from tools import export

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "export_ws"
RECORDED = json.loads((FIXTURES / "recorded.json").read_text(encoding="utf-8"))
CONFIG = FIXTURES / "config.json"
TOKEN = "made-up-test-token"
USER = "0123456789abcdef0123456789abcdef"
_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class FakeHomeAssistant(threading.Thread):
    """One websocket connection's worth of Home Assistant, replaying recorded answers."""

    def __init__(self, answers=RECORDED, *, token=TOKEN, fragment=False, ping=False, pad=0):
        super().__init__(daemon=True)
        self.answers, self.token, self.fragment, self.ping, self.pad = answers, token, fragment, ping, pad
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.requests: list[dict] = []
        self.pongs = 0
        self.start()

    @property
    def env(self):
        return {export.ENV_SERVER: f"http://127.0.0.1:{self.port}", export.ENV_TOKEN: TOKEN}

    # frames (server side: unmasked out, masked in)
    def _send(self, conn, message):
        data = json.dumps(message).encode()
        if self.ping:
            conn.sendall(bytes([0x89, 4]) + b"ping")
        pieces = [data[:10], data[10:20], data[20:]] if self.fragment and len(data) > 20 else [data]
        for k, piece in enumerate(pieces):
            opcode = 0x1 if k == 0 else 0x0
            fin = 0x80 if k == len(pieces) - 1 else 0
            n = len(piece)
            head = bytes([fin | opcode]) + (bytes([n]) if n < 126 else
                                            bytes([126]) + struct.pack("!H", n) if n < 1 << 16 else
                                            bytes([127]) + struct.pack("!Q", n))
            conn.sendall(head + piece)

    def _read(self, conn, n):
        out = b""
        while len(out) < n:
            chunk = conn.recv(n - len(out))
            if not chunk:
                raise ConnectionError
            out += chunk
        return out

    def _recv(self, conn):
        while True:
            b0, b1 = self._read(conn, 2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._read(conn, 2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._read(conn, 8))[0]
            assert b1 & 0x80, "client frames must be masked"
            mask = self._read(conn, 4)
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(self._read(conn, n)))
            if b0 & 0x0F == 0x8:
                return None
            if b0 & 0x0F == 0xA:
                assert payload == b"ping"
                self.pongs += 1
                continue
            return json.loads(payload)

    def answer(self, msg):
        kind = msg["type"]
        if kind == "get_config":
            result = dict(self.answers["get_config"], padding="x" * self.pad)
        elif kind == "get_states":
            result = self.answers["get_states"]
        elif kind == "history/history_during_period":
            result = {e: self.answers["history"][e] for e in msg["entity_ids"] if self.answers["history"].get(e)}
        elif kind == "logbook/get_events":
            wanted = set(msg["entity_ids"])
            result = [e for e in self.answers["logbook"] if e.get("entity_id") in wanted]
        else:
            return {"id": msg["id"], "type": "result", "success": False,
                    "error": {"code": "unknown_command", "message": "Unknown command."}}
        return {"id": msg["id"], "type": "result", "success": True, "result": result}

    def run(self):
        conn, _ = self.listener.accept()
        with conn:
            head = b""
            while b"\r\n\r\n" not in head:
                head += conn.recv(1024)
            lines = head.decode().split("\r\n")
            assert lines[0] == "GET /api/websocket HTTP/1.1", lines[0]
            key = next(line.split(":", 1)[1].strip() for line in lines if line.lower().startswith("sec-websocket-key"))
            accept = base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()
            conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
            self._send(conn, {"type": "auth_required", "ha_version": "2026.11.0"})
            try:
                auth = self._recv(conn)
                if auth.get("access_token") != self.token:
                    self._send(conn, {"type": "auth_invalid", "message": "Invalid access token or password"})
                    return
                self._send(conn, {"type": "auth_ok", "ha_version": "2026.11.0"})
                while (msg := self._recv(conn)) is not None:
                    self.requests.append(msg)
                    self._send(conn, self.answer(msg))
            except ConnectionError:
                pass


def run_export(tmp_path, *extra, server=None):
    server = server or FakeHomeAssistant()
    out = tmp_path / "snapshot"
    code = export.main([str(CONFIG), str(out), "--start", RECORDED["start"], "--end", RECORDED["end"], *extra],
                       env=server.env)
    server.join(5)
    return code, out, server


def at(iso):
    return datetime.fromisoformat(iso)


# --- the whole export ------------------------------------------------------------------------


def test_export_writes_a_snapshot_with_context(tmp_path):
    code, out, server = run_export(tmp_path)
    assert code == 0
    snap = load_snapshot(out)
    assert snap.start == at(RECORDED["start"]) and snap.end == at(RECORDED["end"])
    # Location and time zone came from get_config (left out of the config).
    assert (snap.hub.latitude, snap.hub.longitude, snap.hub.tz) == (32.87336, -117.22743, "US/Pacific")
    assert snap.areas == {"hall": ("sensor.test_hall_temperature",)}
    assert snap.reports[0].user_id == USER

    climate = snap.climate["climate.test_room"]
    by_time = {r.time: r for r in climate}
    raise_ = by_time[at("2026-11-16T06:30:00+00:00")]
    assert (raise_.setpoint, raise_.source) == (21.5, ChangeSource.UNKNOWN)  # attribute-only: no context
    off = by_time[at("2026-11-16T07:30:00+00:00")]
    assert (off.hvac_mode, off.source, off.user_id) == ("off", ChangeSource.APP, USER)
    back = by_time[at("2026-11-16T08:30:00+00:00")]
    assert (back.hvac_mode, back.source) == ("heat", ChangeSource.AUTOMATION)
    wall = by_time[at("2026-11-16T10:00:00+00:00")]
    assert (wall.hvac_mode, wall.source, wall.hvac_action) == ("off", ChangeSource.WALL, "off")
    gone = by_time[at("2026-11-16T09:20:00+00:00")]
    assert gone.hvac_mode is None and gone.setpoint is None
    # The start-time state is there, and the restart filter sees the outage.
    assert climate[0].time <= snap.start and climate[0].setpoint == 20.0
    changes = setpoint_changes(climate)
    assert [(c.new, c.source) for c in changes] == [(21.5, ChangeSource.UNKNOWN)]
    assert value_at(climate_series(climate, "current_temperature"), at("2026-11-16T09:30:00+00:00")) == 20.3

    # Other entities: states, and the numeric attributes that matter.
    air = snap.series["sensor.test_room_air_temperature"]
    assert value_at(air, at("2026-11-16T11:30:00+00:00")) == 20.2
    outdoor = snap.series["sensor.test_outdoor_temperature"]
    assert value_at(outdoor, at("2026-11-16T10:30:00+00:00")) is None  # unavailable
    assert value_at(snap.series["binary_sensor.test_room_valve"], at("2026-11-16T08:00:00+00:00")) == 0.0
    assert value_at(snap.attributes["weather.test_home"]["cloud_coverage"], at("2026-11-16T07:00:00+00:00")) == 40
    assert value_at(snap.attributes["cover.test_room_blind"]["current_position"],
                    at("2026-11-16T06:15:00+00:00")) == 0  # the start-time state, stamped at start
    assert set(snap.attributes) == {"weather.test_home", "cover.test_room_blind"}

    # What it asked: every state, with attributes; the logbook with the automations alongside.
    history = [r for r in server.requests if r["type"] == "history/history_during_period"]
    assert len(history) == 7 and all(r["significant_changes_only"] is False and r["no_attributes"] is False
                                     and r["include_start_time_state"] is True for r in history)
    logbook = next(r for r in server.requests if r["type"] == "logbook/get_events")
    assert logbook["entity_ids"] == ["climate.test_room", "automation.morning_heat"]


def test_snapshot_history_matches_the_room(tmp_path):
    code, out, _ = run_export(tmp_path)
    assert code == 0
    snap = load_snapshot(out)
    history = snap.room_history("test_room")
    assert set(history.neighbours) == {"hall"}
    assert value_at(history.neighbours["hall"], at("2026-11-16T09:00:00+00:00")) == 20.8
    header = (out / "climate.test_room.csv").read_text(encoding="utf-8").splitlines()[0]
    assert header == "time,state,context,user_id,hvac_mode,setpoint,current_temperature,hvac_action"


def test_generic_names_leave_nothing_identifying(tmp_path):
    code, out, _ = run_export(tmp_path, "--generic")
    assert code == 0
    snap = load_snapshot(out)
    room = snap.rooms[0]
    assert (room.room_id, room.name, room.climate) == ("room_1", "Room 1", "climate.room_1")
    assert room.temperature_sources == ("sensor.room_1_temperature_1",)
    assert room.covers == ("cover.room_1_cover_1",) and room.heating_state == "binary_sensor.room_1_heating"
    assert room.neighbours == ("area_1",)
    assert snap.areas == {"area_1": ("sensor.area_1_temperature_1",)}
    assert (snap.hub.outdoor, snap.hub.weather) == ("sensor.outdoor_temperature", "weather.home")
    assert (snap.hub.latitude, snap.hub.longitude) == (33.0, -117.0)
    assert snap.reports[0].room_id == "room_1" and snap.reports[0].user_id == "user_1"
    off = next(r for r in snap.climate["climate.room_1"] if r.source is ChangeSource.APP)
    assert off.user_id == "user_1"
    # Nothing of the original names, user or location in any file name or content.
    for path in out.iterdir():
        text = path.name + path.read_text(encoding="utf-8")
        for secret in ("test_", "Test room", "hall", USER, "32.87", "117.22", TOKEN, "morning"):
            assert secret not in text, (secret, path.name)


# --- connection and errors -------------------------------------------------------------------


def test_connection_only_from_environment(tmp_path, capsys):
    code = export.main([str(CONFIG), str(tmp_path / "out")], env={})
    assert code == 1
    assert "HASS_SERVER" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        export.main([str(CONFIG), str(tmp_path / "out"), "--token", TOKEN], env={})
    assert not (tmp_path / "out").exists()


def test_token_never_written(tmp_path):
    code, out, _ = run_export(tmp_path)
    assert code == 0
    for path in out.iterdir():
        assert TOKEN not in path.read_text(encoding="utf-8")
        assert "127.0.0.1" not in path.read_text(encoding="utf-8")


def test_refused_token(tmp_path, capsys):
    code, out, _ = run_export(tmp_path, server=FakeHomeAssistant(token="another"))
    assert code == 1
    assert "refused the token" in capsys.readouterr().err
    assert not out.exists()


def test_unreachable_server(tmp_path, capsys):
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    code = export.main([str(CONFIG), str(tmp_path / "out")],
                       env={export.ENV_SERVER: f"http://127.0.0.1:{port}", export.ENV_TOKEN: TOKEN})
    assert code == 1
    assert "can't reach" in capsys.readouterr().err


def test_bad_config(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text('{"rooms": []}', encoding="utf-8")
    assert export.main([str(bad), str(tmp_path / "out")], env={}) == 1
    assert "needs a 'hub'" in capsys.readouterr().err


def test_websocket_fragments_pings_and_big_messages():
    server = FakeHomeAssistant(fragment=True, ping=True, pad=70_000)
    ha = export.HomeAssistant(export.WebSocket(export.websocket_url(server.env[export.ENV_SERVER])), TOKEN)
    config = ha.call("get_config")
    assert config["time_zone"] == "US/Pacific" and len(config["padding"]) == 70_000
    with pytest.raises(export.ExportError, match="Unknown command"):
        ha.call("no/such_command")
    ha.close()
    server.join(5)
    assert server.pongs >= 3


def test_websocket_url():
    assert export.websocket_url("http://ha.local:8123") == "ws://ha.local:8123/api/websocket"
    assert export.websocket_url("https://ha.example/") == "wss://ha.example/api/websocket"
    assert export.websocket_url("https://ha.example/base") == "wss://ha.example/base/api/websocket"
    assert export.websocket_url("ws://ha:8123/api/websocket") == "ws://ha:8123/api/websocket"
    with pytest.raises(export.ExportError):
        export.websocket_url("ha.local:8123")


# --- conversions -----------------------------------------------------------------------------


def test_source_of_logbook_entries():
    assert export.source_of({"context_user_id": "u1"}) == (ChangeSource.APP, "u1")
    assert export.source_of({"context_event_type": "automation_triggered"})[0] is ChangeSource.AUTOMATION
    assert export.source_of({"context_event_type": "script_started"})[0] is ChangeSource.AUTOMATION
    assert export.source_of({"context_entity_id": "script.warm_up"})[0] is ChangeSource.AUTOMATION
    assert export.source_of({"context_domain": "zha", "context_service": "x"})[0] is ChangeSource.UNKNOWN
    assert export.source_of({})[0] is ChangeSource.WALL


def test_rows_from_full_state_dicts():
    # The uncompressed shape (REST history / older answers) reads the same.
    history = {"climate.x": [{"state": "heat", "last_updated": "2026-11-16T06:00:00+00:00",
                              "attributes": {"temperature": "21", "current_temperature": 20.5,
                                             "hvac_action": "idle"}}],
               "cover.y": [{"s": "open", "a": {"current_position": "n/a"}, "lu": 1794808800.0}]}
    rows = export.rows_from_history(history)
    assert rows["climate.x"] == [{"time": "2026-11-16T06:00:00+00:00", "state": "heat", "context": "unknown",
                                  "user_id": "", "hvac_mode": "", "setpoint": 21.0,
                                  "current_temperature": 20.5, "hvac_action": "idle"}]
    assert rows["cover.y"][0]["current_position"] is None
