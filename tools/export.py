"""Export a room's Home Assistant history as a Heat Habits snapshot (HH-10).

    python tools/export.py CONFIG OUT [--days N | --start ISO [--end ISO]] [--generic]

Reads history over Home Assistant's websocket API and writes the snapshot
folder format of ``core/api.md`` (``room.json`` plus one CSV per entity), the
input of ``tools/replay.py``. Standard library only: runs on any machine with
Python 3.13+, no Home Assistant needed.

Connection, from environment variables only (never arguments or files, so a
token never lands in shell history or the repo):

- ``HASS_SERVER``: the Home Assistant URL, e.g. ``http://homeassistant.local:8123``
  (``https://`` for TLS; ``ws(s)://.../api/websocket`` also accepted).
- ``HASS_TOKEN``: a long-lived access token (Profile → Security).

These are the names ``hass-cli`` uses, so an existing setup works as is.

``CONFIG`` is a JSON file with the snapshot's ``room.json`` keys: ``hub``
(``HubConfig``; ``latitude``, ``longitude`` and ``tz`` may be left out and are
read from Home Assistant), ``rooms`` (``RoomConfig`` dicts), optional
``areas`` (neighbour area id → its temperature sensors) and ``reports``.
Every entity these name is exported.

What is exported, per entity, every recorded state in the window (not only
significant ones) and the state at its start:

- ``climate.*``: ``state`` (the HVAC mode), ``setpoint`` (the ``temperature``
  attribute), ``current_temperature``, ``hvac_action``, and ``context`` /
  ``user_id``. Context comes from the logbook, which knows who changed the
  HVAC mode (a user: ``app``; an automation or script: ``automation``; the
  device itself: ``wall``). Recorder history keeps no context for
  attribute-only changes such as a setpoint change in the same mode, so those
  read ``unknown`` (the engine counts them at half weight, flagged).
- ``weather.*``: ``cloud_coverage``; ``cover.*``: ``current_position``;
  everything else: its state.

``--generic`` renames everything that could identify a household, so a
snapshot can be shared or committed as test data: entities by their role
(``sensor.room_1_temperature_1``, ``sensor.outdoor_temperature``, ...), room
and area ids and names, user ids (``user_1``, ...), and the location rounded
to whole degrees. The time zone stays (slots are local time).
"""

from __future__ import annotations

import sys

if sys.version_info < (3, 13):
    sys.exit(f"tools/export.py needs Python 3.13 or newer (this is {sys.version.split()[0]})")

import argparse
import base64
import hashlib
import json
import os
import socket
import ssl
import struct
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))  # the repo root, never core/ itself (core/types.py would shadow types)

from custom_components.heat_habits.core.snapshot import hub_entities, room_entities, write_snapshot  # noqa: E402
from custom_components.heat_habits.core.types import (  # noqa: E402
    ChangeSource,
    ComfortReport,
    HubConfig,
    RoomConfig,
)

ENV_SERVER = "HASS_SERVER"
ENV_TOKEN = "HASS_TOKEN"
DEFAULT_DAYS = 10  # the recorder's default keep

# Numeric attributes exported as extra columns, by domain.
ATTRIBUTES: dict[str, tuple[str, ...]] = {
    "weather": ("cloud_coverage",),
    "cover": ("current_position",),
}
AUTOMATION_EVENTS = ("automation_triggered", "script_started")
AUTOMATION_DOMAINS = ("automation", "script")


class ExportError(Exception):
    """A problem the user can fix (connection, token, config); printed without a traceback."""


# --- websocket client (RFC 6455, client side, text frames) -----------------------------------


_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def websocket_url(server: str) -> str:
    """``http(s)://host[:port][/path]`` → ``ws(s)://host[:port][/path]/api/websocket``."""
    parts = urlsplit(server.strip())
    scheme = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}.get(parts.scheme)
    if scheme is None or not parts.hostname:
        raise ExportError(f"{ENV_SERVER} must be an http(s):// or ws(s):// URL")
    path = parts.path.rstrip("/")
    if not path.endswith("/api/websocket"):
        path += "/api/websocket"
    return f"{scheme}://{parts.netloc}{path}"


class WebSocket:
    """A minimal blocking websocket client: enough for Home Assistant's JSON messages."""

    def __init__(self, url: str, *, timeout: float = 60.0) -> None:
        parts = urlsplit(url)
        secure = parts.scheme == "wss"
        host = parts.hostname or ""
        port = parts.port or (443 if secure else 80)
        try:
            sock = socket.create_connection((host, port), timeout=timeout)
        except OSError as err:
            raise ExportError(f"can't reach {host}:{port}: {err}") from err
        if secure:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        self._sock = sock
        self._buf = bytearray()
        key = base64.b64encode(os.urandom(16)).decode()
        request = (f"GET {parts.path or '/'} HTTP/1.1\r\nHost: {parts.netloc}\r\nUpgrade: websocket\r\n"
                   f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        sock.sendall(request.encode())
        head = self._read_until(b"\r\n\r\n").decode("latin-1")
        status = head.split("\r\n", 1)[0]
        if " 101 " not in f"{status} ":
            raise ExportError(f"websocket upgrade refused: {status}")
        accept = base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()
        headers = {k.strip().lower(): v.strip() for k, _, v in
                   (line.partition(":") for line in head.split("\r\n")[1:]) if k}
        if headers.get("sec-websocket-accept") != accept:
            raise ExportError("websocket handshake failed (bad Sec-WebSocket-Accept)")

    def _read_until(self, marker: bytes) -> bytes:
        while marker not in self._buf:
            self._fill()
        end = self._buf.index(marker) + len(marker)
        out = bytes(self._buf[:end])
        del self._buf[:end]
        return out

    def _fill(self) -> None:
        chunk = self._sock.recv(1 << 16)
        if not chunk:
            raise ExportError("connection closed by Home Assistant")
        self._buf += chunk

    def _read(self, n: int) -> bytes:
        while len(self._buf) < n:
            self._fill()
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        head = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            head.append(0x80 | n)
        elif n < 1 << 16:
            head += bytes([0x80 | 126]) + struct.pack("!H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack("!Q", n)
        mask = os.urandom(4)
        self._sock.sendall(bytes(head) + mask + _masked(payload, mask))

    def send(self, message: Mapping[str, Any]) -> None:
        self._send_frame(0x1, json.dumps(message).encode())

    def recv(self) -> dict[str, Any]:
        parts: list[bytes] = []
        while True:
            b0, b1 = self._read(2)
            opcode, fin = b0 & 0x0F, b0 & 0x80
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._read(8))[0]
            mask = self._read(4) if b1 & 0x80 else None
            payload = self._read(n)
            if mask:
                payload = _masked(payload, mask)
            if opcode == 0x8:
                raise ExportError("Home Assistant closed the connection")
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            parts.append(payload)
            if fin:
                return json.loads(b"".join(parts))

    def close(self) -> None:
        try:
            self._send_frame(0x8, struct.pack("!H", 1000))
        except OSError:
            pass
        self._sock.close()


def _masked(payload: bytes, mask: bytes) -> bytes:
    n = len(payload)
    key = int.from_bytes((mask * (n // 4 + 1))[:n], "big")
    return (int.from_bytes(payload, "big") ^ key).to_bytes(n, "big") if n else b""


class HomeAssistant:
    """Home Assistant's websocket API: authenticate, then numbered commands."""

    def __init__(self, ws: Any, token: str) -> None:
        self._ws = ws
        self._id = 0
        hello = ws.recv()
        if hello.get("type") != "auth_required":
            raise ExportError(f"unexpected first message from Home Assistant: {hello.get('type')}")
        ws.send({"type": "auth", "access_token": token})
        reply = ws.recv()
        if reply.get("type") != "auth_ok":
            raise ExportError(f"Home Assistant refused the token ({reply.get('message', reply.get('type'))})")

    def call(self, command: str, **data: Any) -> Any:
        self._id += 1
        self._ws.send({"id": self._id, "type": command, **data})
        while True:
            msg = self._ws.recv()
            if msg.get("id") != self._id or msg.get("type") != "result":
                continue  # events or stale replies
            if not msg.get("success"):
                err = msg.get("error") or {}
                raise ExportError(f"{command} failed: {err.get('message', err.get('code', 'unknown error'))}")
            return msg.get("result")

    def close(self) -> None:
        self._ws.close()


def connect(env: Mapping[str, str] = os.environ) -> HomeAssistant:
    server, token = env.get(ENV_SERVER, "").strip(), env.get(ENV_TOKEN, "").strip()
    if not server or not token:
        raise ExportError(f"set {ENV_SERVER} (e.g. http://homeassistant.local:8123) and {ENV_TOKEN} "
                          "(a long-lived access token) in the environment")
    return HomeAssistant(WebSocket(websocket_url(server)), token)


# --- fetching ---------------------------------------------------------------------------------


def fetch(ha: HomeAssistant, entity_ids: Sequence[str], start: datetime, end: datetime,
          progress: Callable[[str], None] = lambda _: None) -> tuple[dict[str, list], list[dict]]:
    """Every recorded state of each entity in [start, end] (plus the state at start), and the
    logbook entries of the climate entities: (history by entity id, logbook entries)."""
    history: dict[str, list] = {}
    for entity_id in entity_ids:
        progress(f"history of {entity_id}")
        result = ha.call("history/history_during_period", start_time=start.isoformat(),
                         end_time=end.isoformat(), entity_ids=[entity_id],
                         include_start_time_state=True, significant_changes_only=False,
                         minimal_response=False, no_attributes=False)
        history[entity_id] = list((result or {}).get(entity_id, []))
    climates = [e for e in entity_ids if e.startswith("climate.")]
    logbook: list[dict] = []
    if climates:
        # The logbook names an automation or script as a change's origin only when that
        # automation's own entry is in the same query, so ask for those too, then keep the
        # climates' entries.
        origins = sorted(s["entity_id"] for s in ha.call("get_states") or ()
                         if str(s.get("entity_id", "")).split(".", 1)[0] in AUTOMATION_DOMAINS)
        progress("logbook of " + ", ".join(climates))
        entries = ha.call("logbook/get_events", start_time=start.isoformat(), end_time=end.isoformat(),
                          entity_ids=climates + origins) or []
        logbook = [e for e in entries if e.get("entity_id") in climates]
    return history, logbook


# --- HA states -> snapshot rows ---------------------------------------------------------------


def _ts(value: Any) -> datetime:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, UTC)
    t = datetime.fromisoformat(str(value))
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _key(entity_id: str, when: Any) -> tuple[str, int]:
    return entity_id, round(_ts(when).timestamp() * 1000)


def source_of(entry: Mapping[str, Any]) -> tuple[ChangeSource, str | None]:
    """Who made a logbook entry's change, as ``series.classify_context`` reads a live context:
    a user → app; an automation or script → automation; neither → the device (wall)."""
    user = entry.get("context_user_id") or None
    if user:
        return ChangeSource.APP, user
    event = entry.get("context_event_type")
    domain = entry.get("context_domain")
    origin = str(entry.get("context_entity_id") or "")
    if event in AUTOMATION_EVENTS or domain in AUTOMATION_DOMAINS \
            or origin.split(".", 1)[0] in AUTOMATION_DOMAINS:
        return ChangeSource.AUTOMATION, None
    if event or domain or origin:
        return ChangeSource.UNKNOWN, None  # started by something else (an integration's call)
    return ChangeSource.WALL, None


def _number(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    try:
        return float(str(value))
    except ValueError:
        return None


def _state(item: Mapping[str, Any]) -> tuple[Any, Any, Mapping[str, Any]]:
    """(time, state, attributes) of one history item, compressed (``s``/``a``/``lu``) or full."""
    if "s" in item or "lu" in item:
        return item.get("lu"), item.get("s"), item.get("a") or {}
    return item.get("last_updated") or item.get("last_changed"), item.get("state"), item.get("attributes") or {}


def rows_from_history(history: Mapping[str, Sequence[Mapping[str, Any]]],
                      logbook: Iterable[Mapping[str, Any]] = ()) -> dict[str, list[dict[str, Any]]]:
    """HA history (``history/history_during_period`` results) as snapshot rows per entity."""
    contexts = {_key(e["entity_id"], e["when"]): source_of(e)
                for e in logbook if e.get("entity_id") and e.get("when") is not None}
    rows: dict[str, list[dict[str, Any]]] = {}
    for entity_id, items in history.items():
        domain = entity_id.split(".", 1)[0]
        out: list[dict[str, Any]] = []
        for item in items:
            when, state, attrs = _state(item)
            if when is None:
                continue
            row: dict[str, Any] = {"time": _ts(when).isoformat(), "state": "" if state is None else state}
            if domain == "climate":
                source, user = contexts.get(_key(entity_id, when), (ChangeSource.UNKNOWN, None))
                row |= {"context": source.value, "user_id": user or "",
                        "hvac_mode": "", "setpoint": _number(attrs.get("temperature")),
                        "current_temperature": _number(attrs.get("current_temperature")),
                        "hvac_action": attrs.get("hvac_action") or ""}
            for name in ATTRIBUTES.get(domain, ()):
                row[name] = _number(attrs.get(name))
            out.append(row)
        rows[entity_id] = out
    return rows


# --- generic names ----------------------------------------------------------------------------


def generic(hub: HubConfig, rooms: Sequence[RoomConfig], areas: Mapping[str, Sequence[str]],
            rows: Mapping[str, list[dict[str, Any]]], reports: Sequence[ComfortReport] = ()
            ) -> tuple[HubConfig, list[RoomConfig], dict[str, list[str]], dict[str, list[dict[str, Any]]],
                       list[ComfortReport]]:
    """Rename entities by role, rooms, areas and users; round the location to whole degrees."""
    names: dict[str, str] = {}

    def name(entity_id: str | None, new: str) -> str | None:
        if entity_id is None:
            return None
        if entity_id not in names:
            domain = entity_id.split(".", 1)[0]
            candidate, n = f"{domain}.{new}", 2
            while candidate in names.values():
                candidate, n = f"{domain}.{new}_{n}", n + 1
            names[entity_id] = candidate
        return names[entity_id]

    room_ids = {r.room_id: f"room_{k}" for k, r in enumerate(rooms, 1)}
    area_ids = {a: f"area_{k}" for k, a in enumerate((a for a in areas if a not in room_ids), 1)}

    def place(pid: str) -> str:
        return room_ids.get(pid) or area_ids.setdefault(pid, f"area_{len(area_ids) + 1}")

    new_hub = replace(hub, latitude=float(round(hub.latitude)), longitude=float(round(hub.longitude)),
                      outdoor=name(hub.outdoor, "outdoor_temperature"),
                      weather=name(hub.weather, "home"),
                      flow_temperature=name(hub.flow_temperature, "flow_temperature"),
                      price_advice=name(hub.price_advice, "price_advice"))
    new_rooms = []
    for room in rooms:
        rid = room_ids[room.room_id]
        new_rooms.append(replace(
            room, room_id=rid, name=f"Room {rid.rsplit('_', 1)[1]}",
            climate=name(room.climate, rid),
            temperature_sources=tuple(name(e, f"{rid}_temperature_{k}")
                                      for k, e in enumerate(room.temperature_sources, 1)),
            reference_sensor=name(room.reference_sensor, f"{rid}_reference"),
            humidity=name(room.humidity, f"{rid}_humidity"),
            lux=name(room.lux, f"{rid}_lux"),
            covers=tuple(name(e, f"{rid}_cover_{k}") for k, e in enumerate(room.covers, 1)),
            floor_probe=name(room.floor_probe, f"{rid}_floor"),
            heating_state=name(room.heating_state, f"{rid}_heating"),
            occupancy=name(room.occupancy, f"{rid}_occupancy"),
            neighbours=tuple(place(n) for n in room.neighbours)))
    new_areas = {place(a): [name(e, f"{place(a)}_temperature_{k}") for k, e in enumerate(sensors, 1)]
                 for a, sensors in areas.items()}
    users: dict[str, str] = {}

    def user(uid: str | None) -> str | None:
        if not uid:
            return uid
        return users.setdefault(uid, f"user_{len(users) + 1}")

    new_rows = {}
    for entity_id, rs in rows.items():
        out = []
        for r in rs:
            r = dict(r)
            if r.get("user_id"):
                r["user_id"] = user(r["user_id"])
            out.append(r)
        new_rows[names.get(entity_id) or name(entity_id, "entity")] = out
    new_reports = [replace(rep, room_id=room_ids.get(rep.room_id, rep.room_id), user_id=user(rep.user_id))
                   for rep in reports]
    return new_hub, new_rooms, new_areas, new_rows, new_reports


# --- the export -------------------------------------------------------------------------------


def load_config(path: str | Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise ExportError(f"can't read config {path}: {err}") from err
    if not isinstance(data, dict) or "hub" not in data or not data.get("rooms"):
        raise ExportError(f"config {path} needs a 'hub' and at least one room in 'rooms'")
    return data


def export(ha: HomeAssistant, config: Mapping[str, Any], out: str | Path, *, start: datetime, end: datetime,
           generic_names: bool = False, progress: Callable[[str], None] = lambda _: None) -> Path:
    """Fetch the config's entities from ``ha`` and write the snapshot folder ``out``."""
    hub_data = dict(config["hub"])
    if any(k not in hub_data for k in ("latitude", "longitude", "tz")):
        ha_config = ha.call("get_config") or {}
        hub_data.setdefault("latitude", ha_config.get("latitude"))
        hub_data.setdefault("longitude", ha_config.get("longitude"))
        hub_data.setdefault("tz", ha_config.get("time_zone"))
    try:
        hub = HubConfig.from_dict(hub_data)
        rooms = [RoomConfig.from_dict(r) for r in config["rooms"]]
        reports = [ComfortReport.from_dict(r) for r in config.get("reports", ())]
    except (KeyError, TypeError, ValueError) as err:
        raise ExportError(f"config: {err}") from err
    areas = {k: list(v) for k, v in (config.get("areas") or {}).items()}
    entity_ids = list(dict.fromkeys([*hub_entities(hub), *(e for r in rooms for e in room_entities(r)),
                                     *(e for sensors in areas.values() for e in sensors)]))
    history, logbook = fetch(ha, entity_ids, start, end, progress)
    rows = rows_from_history(history, logbook)
    for entity_id in entity_ids:
        if not rows.get(entity_id):
            progress(f"warning: no history for {entity_id} (excluded from the recorder, or renamed?)")
        rows.setdefault(entity_id, [])
    if generic_names:
        hub, rooms, areas, rows, reports = generic(hub, rooms, areas, rows, reports)
    return write_snapshot(out, hub=hub, rooms=rooms, rows=rows, areas=areas, reports=reports,
                          start=start, end=end)


def _time_arg(value: str) -> datetime:
    t = datetime.fromisoformat(value)
    return t if t.tzinfo else t.astimezone()  # a naive time is local to this machine


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] = os.environ) -> int:
    parser = argparse.ArgumentParser(
        prog="export.py", description="Export Home Assistant history as a Heat Habits snapshot.",
        epilog=f"Connection from the environment: {ENV_SERVER} (Home Assistant URL) and {ENV_TOKEN} "
               "(long-lived access token).")
    parser.add_argument("config", help="JSON with hub, rooms (and optional areas, reports), as in room.json")
    parser.add_argument("out", help="snapshot folder to write")
    when = parser.add_mutually_exclusive_group()
    when.add_argument("--days", type=float, help=f"the last N days (default {DEFAULT_DAYS})")
    when.add_argument("--start", type=_time_arg, help="start time, ISO 8601 (default: --days before --end)")
    parser.add_argument("--end", type=_time_arg, help="end time, ISO 8601 (default: now)")
    parser.add_argument("--generic", action="store_true",
                        help="rename entities, rooms, areas and users generically; round the location")
    args = parser.parse_args(argv)
    end = args.end or datetime.now(UTC).replace(second=0, microsecond=0)
    start = args.start or end - timedelta(days=args.days or DEFAULT_DAYS)
    if start >= end:
        parser.error("start must be before end")
    say = lambda text: print(text, file=sys.stderr)  # noqa: E731
    try:
        config = load_config(args.config)
        ha = connect(env)
        try:
            folder = export(ha, config, args.out, start=start, end=end, generic_names=args.generic, progress=say)
        finally:
            ha.close()
    except ExportError as err:
        say(f"export failed: {err}")
        return 1
    say(f"wrote {folder} ({start.isoformat()} to {end.isoformat()})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
