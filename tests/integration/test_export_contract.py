"""The exporter's contract with Home Assistant's websocket history and logbook (HH-10).

Records states in a real (test) Home Assistant with the recorder, asks its websocket API
what ``tools/export.py`` asks, and checks the exporter reads the answers the same way as the
committed recording ``tests/fixtures/export_ws/recorded.json``, which the no-HA tests
replay. A Home Assistant release that changes the format fails here first.

Re-record (after a deliberate change to the scenario):

    HH_RECORD_EXPORT=1 python -m pytest tests/integration/test_export_contract.py
"""

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from homeassistant.core import Context, HomeAssistant
from homeassistant.setup import async_setup_component

from tools import export

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "export_ws" / "recorded.json"
START = datetime(2026, 11, 16, 6, 0, tzinfo=UTC)
END = START + timedelta(hours=6)
USER = "0123456789abcdef0123456789abcdef"  # a made-up user id



@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock):
    """Overrides the conftest's: the recorder must be set up before ``hass``."""
    yield


CLIMATE = "climate.test_room"
ENTITIES = [CLIMATE, "sensor.test_room_air_temperature", "sensor.test_outdoor_temperature",
            "weather.test_home", "cover.test_room_blind", "binary_sensor.test_room_valve",
            "sensor.test_hall_temperature"]


def climate(mode: str, setpoint: float, current: float, action: str) -> tuple[str, dict]:
    return mode, {"temperature": setpoint, "current_temperature": current, "hvac_action": action,
                  "hvac_modes": ["off", "heat"], "min_temp": 7, "max_temp": 35,
                  "friendly_name": "Test room", "supported_features": 385}


async def record_scenario(hass: HomeAssistant, freezer) -> None:
    """Six hours of a test room: every kind of change the exporter must tell apart."""
    def at(minutes: int) -> None:
        freezer.move_to(START + timedelta(minutes=minutes))

    at(-30)  # before the window: the start-time state
    hass.states.async_set(CLIMATE, *climate("heat", 20.0, 19.6, "heating"))
    hass.states.async_set("sensor.test_room_air_temperature", "19.5",
                          {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set("sensor.test_outdoor_temperature", "3.1", {"unit_of_measurement": "°C"})
    hass.states.async_set("weather.test_home", "cloudy", {"cloud_coverage": 90, "temperature": 3.0})
    hass.states.async_set("cover.test_room_blind", "closed", {"current_position": 0})
    hass.states.async_set("binary_sensor.test_room_valve", "on")
    hass.states.async_set("sensor.test_hall_temperature", "20.8", {"unit_of_measurement": "°C"})
    hass.states.async_set("automation.morning_heat", "on", {"friendly_name": "Morning heat"})
    await hass.async_block_till_done()

    at(30)  # a user raises the setpoint in the app: an attribute-only change
    hass.states.async_set(CLIMATE, *climate("heat", 21.5, 19.8, "heating"), context=Context(user_id=USER))
    hass.states.async_set("sensor.test_room_air_temperature", "19.9")
    at(60)
    hass.states.async_set("cover.test_room_blind", "open", {"current_position": 100})
    hass.states.async_set("weather.test_home", "partlycloudy", {"cloud_coverage": 40, "temperature": 3.5})
    at(90)  # a user switches the room off in the app: a state change
    hass.states.async_set(CLIMATE, *climate("off", 21.5, 20.4, "off"), context=Context(user_id=USER))
    hass.states.async_set("binary_sensor.test_room_valve", "off")
    at(150)  # an automation switches it back on
    run = Context(parent_id="01JAAAAAAAAAAAAAAAAAAAAAAA")
    hass.bus.async_fire("automation_triggered", {"name": "Morning heat", "entity_id": "automation.morning_heat"},
                        context=run)
    hass.states.async_set(CLIMATE, *climate("heat", 21.5, 20.1, "heating"), context=run)
    hass.states.async_set("binary_sensor.test_room_valve", "on")
    at(200)  # the device goes away and comes back
    hass.states.async_set(CLIMATE, "unavailable", {"friendly_name": "Test room"})
    at(202)
    hass.states.async_set(CLIMATE, *climate("heat", 21.5, 20.3, "idle"))
    at(240)  # someone turns it off at the wall (no user, no parent)
    hass.states.async_set(CLIMATE, *climate("off", 21.5, 20.6, "off"))
    hass.states.async_set("sensor.test_outdoor_temperature", "unavailable")
    at(300)
    hass.states.async_set("sensor.test_outdoor_temperature", "4.0")
    hass.states.async_set("sensor.test_room_air_temperature", "20.2")
    await hass.async_block_till_done()
    at(400)
    await async_wait_recording_done(hass)


async def ask(hass: HomeAssistant, hass_ws_client) -> dict:
    """What tools/export.py asks, through the real websocket API."""
    client = await hass_ws_client(hass)
    msg_id = 0

    async def call(command: str, **data):
        nonlocal msg_id
        msg_id += 1
        await client.send_json({"id": msg_id, "type": command, **data})
        while True:
            reply = await client.receive_json()
            if reply.get("id") == msg_id and reply.get("type") == "result":
                assert reply["success"], reply
                return reply["result"]

    config = await call("get_config")
    history = {}
    for entity_id in ENTITIES:
        result = await call("history/history_during_period", start_time=START.isoformat(),
                            end_time=END.isoformat(), entity_ids=[entity_id], include_start_time_state=True,
                            significant_changes_only=False, minimal_response=False, no_attributes=False)
        history[entity_id] = result.get(entity_id, [])
    states = [{"entity_id": s["entity_id"], "state": s["state"]} for s in await call("get_states")]
    origins = sorted(s["entity_id"] for s in states if s["entity_id"].split(".")[0] in ("automation", "script"))
    logbook = await call("logbook/get_events", start_time=START.isoformat(), end_time=END.isoformat(),
                         entity_ids=[CLIMATE, *origins])
    return {"start": START.isoformat(), "end": END.isoformat(),
            "get_config": {k: config[k] for k in ("latitude", "longitude", "time_zone")},
            "get_states": sorted(states, key=lambda s: s["entity_id"]),
            "history": history, "logbook": logbook}


async def test_exporter_reads_home_assistant_as_recorded(hass: HomeAssistant, hass_ws_client, freezer) -> None:
    hass.config.components.add("frontend")  # history and logbook only register panels with it
    assert await async_setup_component(hass, "history", {})
    assert await async_setup_component(hass, "logbook", {})
    # As in any real install: the logbook names an automation as a change's origin only
    # through the automation integration's logbook platform.
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    token_time = datetime.now(UTC)  # the test's access token was issued now and lasts 30 min
    await record_scenario(hass, freezer)
    freezer.move_to(token_time)
    live = await ask(hass, hass_ws_client)

    if os.environ.get("HH_RECORD_EXPORT"):
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_text(json.dumps(live, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    recorded = json.loads(FIXTURE.read_text(encoding="utf-8"))

    assert export.rows_from_history(live["history"], live["logbook"]) == \
        export.rows_from_history(recorded["history"], recorded["logbook"])
    rows = export.rows_from_history(live["history"], live["logbook"])
    sources = [(r["state"], r["setpoint"], r["context"]) for r in rows[CLIMATE]]
    assert ("off", 21.5, "app") in sources       # user switched it off: the logbook knows
    assert ("heat", 21.5, "automation") in sources
    assert ("off", 21.5, "wall") in sources
    assert ("heat", 21.5, "unknown") in sources  # the app setpoint raise: attribute-only, no context
