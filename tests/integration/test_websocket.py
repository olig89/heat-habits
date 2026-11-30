"""The sidebar page's websocket API (HH-22): what everyone may do, what only admins may."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.heat_habits.const import DOMAIN, SUBENTRY_ROOM, VERSION
from custom_components.heat_habits.core.types import Feeling, RoomConfig

ROOT = Path(__file__).resolve().parents[2] / "custom_components" / "heat_habits"
T0 = datetime(2026, 11, 23, 15, 10, tzinfo=dt_util.UTC)


def _sensor(hass: HomeAssistant, object_id: str, area: str, state: str = "20.5") -> str:
    reg = er.async_get(hass)
    e = reg.async_get_or_create("sensor", "test", object_id, suggested_object_id=object_id,
                                original_device_class="temperature", capabilities={"state_class": "measurement"})
    reg.async_update_entity(e.entity_id, area_id=area)
    hass.states.async_set(e.entity_id, state, {"device_class": "temperature", "state_class": "measurement"})
    return e.entity_id


def _climate(hass: HomeAssistant, other: MockConfigEntry, object_id: str, area: str) -> str:
    devices = dr.async_get(hass)
    device = devices.async_get_or_create(config_entry_id=other.entry_id, identifiers={("test", object_id)},
                                         name=f"{object_id} thermostat")
    devices.async_update_device(device.id, area_id=area)
    climate = er.async_get(hass).async_get_or_create("climate", "test", object_id, suggested_object_id=object_id,
                                                     device_id=device.id).entity_id
    hass.states.async_set(climate, "heat", {"temperature": 20.0, "current_temperature": 20.3, "hvac_action": "idle"})
    return climate


@pytest.fixture
async def house(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> dict[str, Any]:
    """A running hub with one room (the study); the kitchen has a thermostat but isn't a room yet."""
    freezer.move_to(T0 - timedelta(hours=2))
    other = MockConfigEntry(domain="test")
    other.add_to_hass(hass)
    areas = ar.async_get(hass)
    study, kitchen, hall = (areas.async_create(n).id for n in ("Study", "Kitchen", "Hall"))
    h = {"study": study, "kitchen": kitchen, "hall": hall,
         "study_climate": _climate(hass, other, "study", study),
         "kitchen_climate": _climate(hass, other, "kitchen", kitchen),
         "kitchen_air": _sensor(hass, "kitchen_air", kitchen),
         "outdoor": _sensor(hass, "outdoor_temperature", hall, "2.0")}
    freezer.move_to(T0)
    entry = MockConfigEntry(
        domain=DOMAIN, title="Heat Habits", data={"outdoor": h["outdoor"]},
        options={"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5, "open_meteo": True},
        subentries_data=[ConfigSubentryData(
            data={"room_id": study, "name": "Study", "climate": h["study_climate"]},
            subentry_type=SUBENTRY_ROOM, title="Study", unique_id=study)])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    h["entry"] = entry
    return h


async def _call(client, **msg: Any) -> dict[str, Any]:
    await client.send_json_auto_id(msg)
    return await client.receive_json()


async def _settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_subscribe_shows_the_rooms(
    hass: HomeAssistant, house, hass_ws_client, freezer: FrozenDateTimeFactory
) -> None:
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "heat_habits/subscribe"})
    assert (await client.receive_json())["success"]
    event = (await client.receive_json())["event"]
    assert event["version"] == VERSION and event["set_up"] and event["loaded"]
    assert event["hub"]["outdoor"] == house["outdoor"]
    assert event["options"] == {"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5, "open_meteo": True,
                                "pause_while_entity": None, "pause_while_states": []}
    assert event["pause"] == {"on": False, "paused": False, "reason": None}
    assert event["rooms"][0]["auto"]["allowed"] is False
    assert event["sunshine"]["credit"] == "Weather data by Open-Meteo.com (CC BY 4.0)"
    (room,) = event["rooms"]
    assert (room["id"], room["name"], room["mode"]) == (house["study"], "Study", "suggest")
    assert room["state"]["temperature"] is not None
    assert room["state"]["suggestion"]["explanation"]
    assert room["entities"]["suggested_setpoint"] == "sensor.study_heat_habits_suggested_setpoint"

    # A change is pushed again (after the page's 0.5 s debounce).
    await _call(client, type="heat_habits/set_mode", room_id=house["study"], mode="off")
    freezer.tick(timedelta(seconds=1))
    async_fire_time_changed(hass)
    for _ in range(5):
        msg = await client.receive_json()
        if msg.get("type") == "event":
            break
    assert msg["event"]["rooms"][0]["mode"] == "off"
    assert msg["event"]["rooms"][0]["state"] is None


async def test_everyone_can_report_and_set_the_mode(
    hass: HomeAssistant, house, hass_ws_client, hass_read_only_access_token: str
) -> None:
    client = await hass_ws_client(hass, hass_read_only_access_token)
    reply = await _call(client, type="heat_habits/report", room_id=house["study"], feeling="too_cold")
    assert reply["success"], reply
    runtime = house["entry"].runtime_data
    (report,) = runtime.engines[house["study"]].reports
    assert report.user_id is not None  # the reader's own id

    detail = await _call(client, type="heat_habits/room_detail", room_id=house["study"])
    assert detail["success"]
    assert detail["result"]["reports"][0]["text"] == "reported too cold"
    assert detail["result"]["lessons"] == []

    # HH-42: changing a room's mode, pausing and Try again are for admins only.
    for msg in ({"type": "heat_habits/set_mode", "room_id": house["study"], "mode": "off"},
                {"type": "heat_habits/set_pause", "on": True},
                {"type": "heat_habits/retry_writes", "room_id": house["study"]}):
        reply = await _call(client, **msg)
        assert reply["error"]["code"] == "unauthorized", msg
    assert runtime.mode(house["study"]) == "suggest" and not runtime.writer.pause_auto
    await runtime.async_set_mode(house["study"], "off")
    reply = await _call(client, type="heat_habits/report", room_id=house["study"], feeling="too_warm")
    assert reply["error"]["code"] == "room_off"
    reply = await _call(client, type="heat_habits/report", room_id="attic", feeling="too_warm")
    assert reply["error"]["code"] == "unknown_room"


@pytest.mark.parametrize("msg", [
    {"type": "heat_habits/room_defaults", "area_id": "kitchen"},
    {"type": "heat_habits/save_hub", "hub": {"outdoor": "sensor.outdoor_temperature"},
     "options": {"clamp_min": 16, "clamp_max": 26, "step": 0.5, "open_meteo": True}},
    {"type": "heat_habits/save_room", "area_id": "kitchen", "new": True, "room": {"climate": "climate.kitchen"}},
    {"type": "heat_habits/remove_room", "room_id": "study"},
])
async def test_settings_refused_to_non_admins(
    hass: HomeAssistant, house, hass_ws_client, hass_read_only_access_token: str, msg: dict[str, Any]
) -> None:
    client = await hass_ws_client(hass, hass_read_only_access_token)
    reply = await _call(client, **msg)
    assert not reply["success"]
    assert reply["error"]["code"] == "unauthorized"
    entry = house["entry"]
    assert len(entry.subentries) == 1 and entry.data == {"outdoor": house["outdoor"]}


async def test_save_hub(hass: HomeAssistant, house, hass_ws_client) -> None:
    client = await hass_ws_client(hass)
    entry = house["entry"]
    bad = await _call(client, type="heat_habits/save_hub", hub={"outdoor": house["outdoor"], "flow_temperature": house["outdoor"]},
                      options={"clamp_min": 16, "clamp_max": 26, "step": 0.5, "open_meteo": True})
    assert bad["error"]["code"] == "same_as_outdoor"
    bad = await _call(client, type="heat_habits/save_hub", hub={"outdoor": house["outdoor"]},
                      options={"clamp_min": 22, "clamp_max": 20, "step": 0.5, "open_meteo": True})
    assert bad["error"]["code"] == "max_not_above_min"

    ok = await _call(client, type="heat_habits/save_hub", hub={"outdoor": house["outdoor"], "weather": "weather.home", "price_advice": None},
                     options={"clamp_min": 17, "clamp_max": 24, "step": 0.5, "open_meteo": False})
    assert ok["success"], ok
    await _settle(hass)
    assert dict(entry.data) == {"outdoor": house["outdoor"], "weather": "weather.home"}
    assert dict(entry.options) == {"clamp_min": 17.0, "clamp_max": 24.0, "step": 0.5, "open_meteo": False}
    assert entry.runtime_data.sunshine.enabled is False  # reloaded with the new options


async def test_add_change_and_remove_a_room(hass: HomeAssistant, house, hass_ws_client) -> None:
    client = await hass_ws_client(hass)
    entry = house["entry"]
    kitchen = house["kitchen"]

    defaults = await _call(client, type="heat_habits/room_defaults", area_id=kitchen)
    assert defaults["result"]["climates"] == [house["kitchen_climate"]]
    assert defaults["result"]["temperature_sources"] == [house["kitchen_air"]]
    assert defaults["result"]["taken"] is False

    room = {"climate": house["kitchen_climate"], "temperature_sources": [house["kitchen_air"]],
            "windows": [["sw", "high"], ["se", "low"]], "heating_type": "screed_underfloor", "room_type": "living", "neighbours": [house["hall"], kitchen],
            "reference_sensor": "sensor.not_ticked"}
    bad = await _call(client, type="heat_habits/save_room", area_id=kitchen, new=True, room=room)
    assert bad["error"]["code"] == "reference_not_source"
    room["reference_sensor"] = None
    bad = await _call(client, type="heat_habits/save_room", area_id=kitchen, new=True,
                      room={**room, "windows": [["sw", "high"], ["sw", "low"]]})
    assert bad["error"]["code"] == "invalid_windows"
    bad = await _call(client, type="heat_habits/save_room", area_id=house["hall"], new=True,
                      room={"climate": house["kitchen_climate"]})
    assert bad["error"]["code"] == "no_climate"

    ok = await _call(client, type="heat_habits/save_room", area_id=kitchen, new=True, room=room)
    assert ok["success"], ok
    await _settle(hass)
    sub = next(s for s in entry.subentries.values() if s.unique_id == kitchen)
    assert sub.title == "Kitchen"
    cfg = RoomConfig.from_dict(sub.data)
    assert [(d.value, g.value) for d, g in cfg.windows] == [("sw", "high"), ("se", "low")]
    assert cfg.neighbours == (house["hall"],)
    assert "clamp_min" not in sub.data  # the same data as the room screens write
    assert kitchen in entry.runtime_data.rooms
    again = await _call(client, type="heat_habits/save_room", area_id=kitchen, new=True, room=room)
    assert again["error"]["code"] == "already_configured"

    room["room_type"] = "bathroom"
    ok = await _call(client, type="heat_habits/save_room", area_id=kitchen, room=room)
    assert ok["success"]
    await _settle(hass)
    sub = next(s for s in entry.subentries.values() if s.unique_id == kitchen)
    assert sub.data["room_type"] == "bathroom"

    ok = await _call(client, type="heat_habits/remove_room", room_id=kitchen)
    assert ok["success"]
    await _settle(hass)
    assert all(s.unique_id != kitchen for s in entry.subentries.values())
    assert kitchen not in entry.runtime_data.rooms
    gone = await _call(client, type="heat_habits/remove_room", room_id=kitchen)
    assert gone["error"]["code"] == "unknown_room"


def test_versions_agree() -> None:
    manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))["version"]
    panel = re.search(r'const PANEL_VERSION = "([^"]+)"', (ROOT / "www" / "heat-habits-panel.js").read_text(encoding="utf-8"))
    assert panel is not None
    assert manifest == VERSION == panel.group(1)


async def test_floors_and_rooms_in_home_assistants_order(hass: HomeAssistant, hass_ws_client) -> None:
    """HH-26: the page gets floors and rooms in the order Home Assistant keeps them (Settings >
    Areas, drag to reorder), not alphabetically; a room without a floor has floor_id None."""
    from homeassistant.helpers import floor_registry as fr

    floors = fr.async_get(hass)
    ground = floors.async_create("Ground floor", level=0).floor_id
    upstairs = floors.async_create("Upstairs", level=1, icon="mdi:stairs-up").floor_id
    areas = ar.async_get(hass)
    ids = {}
    for name, floor in (("Zeta", ground), ("Alpha", ground), ("Mid", ground), ("Attic", upstairs), ("Shed", None)):
        ids[name] = areas.async_create(name, floor_id=floor, icon="mdi:sofa" if name == "Mid" else None).id
    areas.async_reorder([ids["Mid"], ids["Zeta"], ids["Alpha"], ids["Attic"], ids["Shed"]])
    floors.async_reorder([upstairs, ground])
    hass.states.async_set("sensor.outdoor_temperature", "2.0")
    entry = MockConfigEntry(
        domain=DOMAIN, title="Heat Habits", data={"outdoor": "sensor.outdoor_temperature"},
        options={"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5, "open_meteo": False},
        subentries_data=[ConfigSubentryData(data={"room_id": aid, "name": name, "climate": f"climate.{aid}"},
                                            subentry_type=SUBENTRY_ROOM, title=name, unique_id=aid)
                         for name, aid in ids.items()])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "heat_habits/subscribe"})
    assert (await client.receive_json())["success"]
    event = (await client.receive_json())["event"]
    assert [r["name"] for r in event["rooms"]] == ["Mid", "Zeta", "Alpha", "Attic", "Shed"]  # the user's order
    assert [f["floor_id"] for f in event["floors"]] == [upstairs, ground]
    assert event["floors"][0] == {"floor_id": upstairs, "name": "Upstairs", "icon": "mdi:stairs-up", "level": 1}
    by_name = {r["name"]: r for r in event["rooms"]}
    assert by_name["Mid"]["floor_id"] == ground and by_name["Mid"]["icon"] == "mdi:sofa"
    assert by_name["Shed"]["floor_id"] is None


async def test_room_detail_says_who(
    hass: HomeAssistant, house, hass_ws_client, hass_admin_user, freezer: FrozenDateTimeFactory
) -> None:
    """HH-27: lessons and reports carry a name from Home Assistant's users, "At the thermostat" for a
    change at the wall, and "Someone" without a (known) user."""
    from homeassistant.core import Context

    client = await hass_ws_client(hass)
    runtime = house["entry"].runtime_data
    study, climate = house["study"], house["study_climate"]

    def thermostat(setpoint: float, context: Context | None = None) -> None:
        hass.states.async_set(climate, "heat", {"temperature": setpoint, "current_temperature": 20.3,
                                               "hvac_action": "idle"}, context=context)

    freezer.move_to(T0 + timedelta(minutes=5))
    thermostat(21.0, Context(user_id=hass_admin_user.id))  # in the app
    freezer.move_to(T0 + timedelta(hours=2))
    thermostat(21.5)  # at the wall: no user, no parent
    await hass.async_block_till_done()
    await _call(client, type="heat_habits/report", room_id=study, feeling="too_cold")  # the admin, by the page
    await runtime.async_report(study, Feeling.TOO_WARM, user_id="no-such-user", now=T0 + timedelta(hours=3))
    freezer.move_to(T0 + timedelta(hours=4))
    await runtime.async_step()

    detail = (await _call(client, type="heat_habits/room_detail", room_id=study))["result"]
    lessons = {x["new"]: x for x in detail["lessons"]}
    assert lessons[21.0]["who"] == hass_admin_user.name
    assert lessons[21.0]["what"] == "set 21 °C (was 20)"
    assert lessons[21.5]["who"] == "At the thermostat"
    who = {r["feeling"]: r["who"] for r in detail["reports"]}
    assert who == {"too_cold": hass_admin_user.name, "too_warm": "Someone"}
    assert {r["what"] for r in detail["reports"]} == {"too cold", "too warm"}


async def test_auto_confirmation_pause_and_try_again(hass: HomeAssistant, house, hass_ws_client) -> None:
    """HH-37: Auto needs a confirmation until unlocked; Pause Auto and Try again are open to everyone."""
    client = await hass_ws_client(hass)
    runtime = house["entry"].runtime_data
    study = house["study"]
    reply = await _call(client, type="heat_habits/set_mode", room_id=study, mode="auto")
    assert reply["error"]["code"] == "auto_needs_confirmation"
    reply = await _call(client, type="heat_habits/set_mode", room_id=study, mode="auto", confirm=True)
    assert reply["success"] and runtime.mode(study) == "auto"
    assert (await _call(client, type="heat_habits/set_pause", on=True))["success"]
    assert runtime.writer.pause_auto
    assert (await _call(client, type="heat_habits/set_pause", on=False))["success"]
    runtime.store.room(study)["writes_stopped"] = {"why": "x", "config": "?"}
    assert (await _call(client, type="heat_habits/retry_writes", room_id=study))["success"]
    assert "write_retry" not in runtime.store.room(study)  # one decision only (HH-42)


async def test_day_graph_and_next_change(
    hass: HomeAssistant, house, hass_ws_client, freezer: FrozenDateTimeFactory
) -> None:
    """HH-38: the last 24 h from Heat Habits' own trace and the thermostat's history, the next
    12 h from the stored plan, and the plan's next change for the room page."""
    client = await hass_ws_client(hass)
    runtime = house["entry"].runtime_data
    study, climate = house["study"], house["study_climate"]
    for minutes, setpoint in ((20, 20.5), (80, 21.0)):
        freezer.move_to(T0 + timedelta(minutes=minutes))
        hass.states.async_set(climate, "heat", {"temperature": setpoint, "current_temperature": 20.3,
                                               "hvac_action": "idle"})
    freezer.move_to(T0 + timedelta(hours=2))
    await runtime.async_step()
    graph = (await _call(client, type="heat_habits/day_graph", room_id=study))["result"]
    assert graph["band"] == 0.5
    assert graph["past"]["t_room"] and graph["past"]["feels_like"]  # one point per step's quarter hour
    assert [v for _, v in graph["past"]["setpoint"]][-3:] == [20.0, 20.5, 21.0]
    steps = graph["plan"]["steps"]
    assert len(steps) == 48 and {"time", "setpoint", "target", "t_room", "weak"} <= steps[0].keys()
    assert graph["plan"]["made_at"] <= graph["now"]
    # The room's next change (None when the plan is flat).
    room = None
    await client.send_json_auto_id({"type": "heat_habits/subscribe"})
    await client.receive_json()
    room = (await client.receive_json())["event"]["rooms"][0]
    assert "next" in room and "auto" in room


async def test_day_graph_past_from_stored_quarters(hass: HomeAssistant, hass_ws_client) -> None:
    """HH-44: the last 24 h come from Heat Habits' stored history, so a room with stored
    quarters gets both past lines in full, even when it only just started (no steps yet)."""
    import math

    from homeassistant.util import dt as dt_util

    from custom_components.heat_habits.core.snapshot import build_snapshot
    from custom_components.heat_habits.core.types import HubConfig, RoomConfig

    now = dt_util.utcnow()
    for e, v in (("sensor.room_air", "20.5"), ("sensor.outdoor_temperature", "2.0")):
        hass.states.async_set(e, v)
    hass.states.async_set("climate.room", "heat", {"temperature": 21.0, "current_temperature": 20.6,
                                                  "hvac_action": "idle"})
    entry = MockConfigEntry(
        domain=DOMAIN, title="Heat Habits", data={"outdoor": "sensor.outdoor_temperature"},
        options={"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5, "open_meteo": False},
        subentries_data=[ConfigSubentryData(
            data={"room_id": "room", "name": "Room", "climate": "climate.room",
                  "temperature_sources": ["sensor.room_air"]},
            subentry_type=SUBENTRY_ROOM, title="Room", unique_id="room")])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    runtime = entry.runtime_data

    # 30 h of made-up history, stored as 15-min quarters up to 10 min ago (as after a restart:
    # the recorder had nothing, the store has it all).
    start = now - timedelta(hours=30)
    rows: dict[str, list[dict]] = {"sensor.room_air": [], "sensor.outdoor_temperature": [], "climate.room": []}
    for k in range(30 * 4):
        t = start + k * timedelta(minutes=15)
        air = 20.5 + 0.6 * math.sin(k / 12)
        rows["sensor.room_air"].append({"time": t, "state": f"{air:.2f}"})
        rows["sensor.outdoor_temperature"].append({"time": t, "state": "2.0"})
        rows["climate.room"].append({"time": t, "state": "heat", "hvac_mode": "heat", "setpoint": 21.0,
                                     "current_temperature": round(air + 0.1, 2),
                                     "hvac_action": "heating" if k % 3 else "idle", "context": "unknown"})
    room = RoomConfig(room_id="room", name="Room", climate="climate.room", temperature_sources=("sensor.room_air",))
    hub = HubConfig(latitude=50.0, longitude=10.0, tz="UTC", outdoor="sensor.outdoor_temperature")
    snap = build_snapshot(hub, [room], rows, start=start, end=now - timedelta(minutes=10))
    runtime.store.data.saved_through = None
    runtime.store.add_history(snap, through=now - timedelta(minutes=10))
    runtime.raw = {}  # nothing fresh: the past must come from the store

    client = await hass_ws_client(hass)
    graph = (await _call(client, type="heat_habits/day_graph", room_id="room"))["result"]
    t_room = [v for _, v in graph["past"]["t_room"] if v is not None]
    feels = [v for _, v in graph["past"]["feels_like"] if v is not None]
    assert len(t_room) >= 90 and len(feels) >= 90  # every quarter hour of the last day (24 h = 96)
    assert min(t_room) > 19.5 and max(t_room) < 21.5
    assert [v for _, v in graph["past"]["setpoint"]] == [21.0]  # from the stored quarters too
    assert graph["past"]["t_room"][0][0] >= graph["start"] and graph["past"]["t_room"][-1][0] <= graph["now"]
