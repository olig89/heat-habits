"""Room entities, buttons, mode, the report_comfort service and logbook entries."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Context, Event, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.heat_habits.const import DOMAIN, SUBENTRY_ROOM
from custom_components.heat_habits.runtime import HeatHabitsRuntime

OUTDOOR = "sensor.test_outdoor"
T0 = datetime(2026, 11, 23, 15, 10, tzinfo=dt_util.UTC)  # a Monday, 07:10 in US/Pacific (the tests' tz)


def _room(room_id: str) -> ConfigSubentryData:
    return ConfigSubentryData(
        data={"room_id": room_id, "name": room_id.replace("_", " ").title(), "climate": f"climate.{room_id}",
              "temperature_sources": [f"sensor.{room_id}_air"]},
        subentry_type=SUBENTRY_ROOM, title=room_id, unique_id=room_id)


def _states(hass: HomeAssistant, room_id: str, setpoint: float = 20.0, context: Context | None = None) -> None:
    hass.states.async_set(f"climate.{room_id}", "heat", {"temperature": setpoint, "current_temperature": 20.3,
                                                        "hvac_action": "idle"}, context=context)
    hass.states.async_set(f"sensor.{room_id}_air", "20.5")


@pytest.fixture
async def setup(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> tuple[MockConfigEntry, HeatHabitsRuntime]:
    freezer.move_to(T0 - timedelta(hours=2))  # readings from before now (a report looks at what was felt)
    hass.states.async_set(OUTDOOR, "1.0")
    _states(hass, "bathroom")
    _states(hass, "study")
    freezer.move_to(T0)
    entry = MockConfigEntry(domain=DOMAIN, title="Heat Habits", data={"outdoor": OUTDOOR},
                            options={"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5},
                            subentries_data=[_room("bathroom"), _room("study")])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry, entry.runtime_data


def _preferred(hass: HomeAssistant, room: str = "bathroom") -> float:
    return hass.states.get(f"sensor.{room}_heat_habits_suggested_setpoint").attributes["preferred_feels_like"]


async def test_room_entities(hass: HomeAssistant, setup) -> None:
    entry, runtime = setup
    temp = hass.states.get("sensor.bathroom_heat_habits_temperature")
    assert float(temp.state) == pytest.approx(20.4, abs=0.2)
    assert temp.attributes["unit_of_measurement"] == "°C"
    assert {s["entity_id"] for s in temp.attributes["sources"]} == {"climate.bathroom", "sensor.bathroom_air"}
    feels = hass.states.get("sensor.bathroom_heat_habits_feels_like")
    assert feels.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE)
    assert feels.attributes["parts"]
    setpoint = hass.states.get("sensor.bathroom_heat_habits_suggested_setpoint")
    assert 16.0 <= float(setpoint.state) <= 26.0
    assert setpoint.attributes["explanation"]
    assert setpoint.attributes["slot"] == "weekday 07:00"
    assert len(setpoint.attributes["reasons"]) <= 3
    assert hass.states.get("sensor.bathroom_heat_habits_heating_effect").state == "unknown"
    assert hass.states.get("sensor.bathroom_heat_habits_time_to_temperature").state == STATE_UNKNOWN
    agreement = hass.states.get("sensor.bathroom_heat_habits_agreement")
    assert agreement.state == STATE_UNKNOWN and agreement.attributes["n"] == 0
    assert hass.states.get("select.bathroom_heat_habits_mode").state == "suggest"
    for b in ("too_cold", "just_right", "too_warm", "reset_learning"):
        assert hass.states.get(f"button.bathroom_heat_habits_{b}") is not None

    # One device per room, attached to the room's subentry.
    sub = next(s for s in entry.subentries.values() if s.unique_id == "bathroom")
    reg = er.async_get(hass).async_get("sensor.bathroom_heat_habits_temperature")
    assert reg.config_subentry_id == sub.subentry_id
    device = dr.async_get(hass).async_get(reg.device_id)
    assert device.name == "Bathroom Heat Habits"
    try:  # newer HA: a device belongs to one entry and subentry
        assert device.config_subentry_id == sub.subentry_id
    except AttributeError:  # HA 2026.9
        assert sub.subentry_id in device.config_entries_subentries[entry.entry_id]


async def test_buttons_report_and_reset_one_room(hass: HomeAssistant, setup) -> None:
    _, runtime = setup
    logged: list[Event] = []
    hass.bus.async_listen("logbook_entry", logged.append)
    before = _preferred(hass)

    await hass.services.async_call("button", "press", {"entity_id": "button.bathroom_heat_habits_too_cold"}, blocking=True)
    await hass.services.async_call("button", "press", {"entity_id": "button.study_heat_habits_too_cold"}, blocking=True)
    await hass.async_block_till_done()
    assert _preferred(hass) > before  # the next suggestion moved at once
    assert len(runtime.engines["bathroom"].reports) == len(runtime.engines["study"].reports) == 1
    assert logged[0].data["message"] == "reported too cold"
    assert logged[0].data["entity_id"] == "sensor.bathroom_heat_habits_suggested_setpoint"

    await hass.services.async_call("button", "press", {"entity_id": "button.bathroom_heat_habits_reset_learning"}, blocking=True)
    await hass.async_block_till_done()
    assert runtime.engines["bathroom"].reports == ()
    assert len(runtime.engines["study"].reports) == 1  # the other room keeps its learning
    assert _preferred(hass) == pytest.approx(before)
    assert logged[-1].data["message"].startswith("learning reset")


async def test_report_comfort_service(hass: HomeAssistant, freezer: FrozenDateTimeFactory, setup) -> None:
    _, runtime = setup
    before = _preferred(hass, "study")
    await hass.services.async_call(DOMAIN, "report_comfort", {
        "room": "study", "feeling": "too_warm", "start": dt_util.as_local(T0 - timedelta(days=3)).isoformat()},
        blocking=True, context=Context(user_id="person1"))
    await hass.async_block_till_done()
    (report,) = runtime.engines["study"].reports
    assert report.user_id == "person1"
    assert report.start == T0 - timedelta(days=3) and report.end == T0
    assert _preferred(hass, "study") < before

    bad = [
        ({"room": "attic", "feeling": "too_cold"}, "unknown_room"),
        ({"room": "study", "feeling": "too_cold", "end": T0.isoformat()}, "end_without_start"),
        ({"room": "study", "feeling": "too_cold", "start": T0.isoformat(),
          "end": (T0 + timedelta(hours=1)).isoformat()}, "in_the_future"),
        ({"room": "study", "feeling": "too_cold", "start": (T0 - timedelta(hours=1)).isoformat(),
          "end": (T0 - timedelta(hours=2)).isoformat()}, "start_after_end"),
    ]
    for data, key in bad:
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(DOMAIN, "report_comfort", data, blocking=True)
        assert err.value.translation_key == key


async def test_mode_off_stops_the_room(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, setup
) -> None:
    entry, runtime = setup
    await hass.services.async_call("select", "select_option",
                                   {"entity_id": "select.bathroom_heat_habits_mode", "option": "off"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.bathroom_heat_habits_temperature").state == STATE_UNAVAILABLE
    assert hass.states.get("button.bathroom_heat_habits_too_cold").state == STATE_UNAVAILABLE
    assert hass.states.get("sensor.study_heat_habits_temperature").state != STATE_UNAVAILABLE
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "report_comfort", {"room": "bathroom", "feeling": "too_cold"},
                                       blocking=True)

    # A change while off is never learnt.
    freezer.move_to(T0 + timedelta(minutes=20))
    _states(hass, "bathroom", 22.0, Context(user_id="person1"))
    hour = T0.replace(minute=0) + timedelta(hours=2)
    freezer.move_to(hour)
    async_fire_time_changed(hass, hour)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert runtime.states["bathroom"] is None
    assert runtime.states["study"].time == hour

    # Off survives a restart.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    runtime = entry.runtime_data
    assert hass.states.get("select.bathroom_heat_habits_mode").state == "off"
    assert hass.states.get("sensor.bathroom_heat_habits_temperature").state == STATE_UNAVAILABLE

    await hass.services.async_call("select", "select_option",
                                   {"entity_id": "select.bathroom_heat_habits_mode", "option": "suggest"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.bathroom_heat_habits_temperature").state != STATE_UNAVAILABLE
    later = hour + timedelta(hours=1)
    freezer.move_to(later)
    async_fire_time_changed(hass, later)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert runtime.engines["bathroom"].lessons == ()


async def test_lessons_go_to_the_logbook(hass: HomeAssistant, freezer: FrozenDateTimeFactory, setup) -> None:
    _, runtime = setup
    logged: list[Event] = []
    hass.bus.async_listen("logbook_entry", logged.append)
    freezer.move_to(T0 + timedelta(minutes=5))
    _states(hass, "study", 21.5, Context(user_id="person1"))
    hour = T0.replace(minute=0) + timedelta(hours=1)
    for t in (hour, hour + timedelta(hours=1)):  # the second step learns nothing new: no second entry
        freezer.move_to(t)
        async_fire_time_changed(hass, t)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert [e.data["message"] for e in logged] == [
        "learnt 21.5 °C for weekday 07:00 (changed in the app from 20)"]
    assert logged[0].data["name"] == "Study"
    assert logged[0].data["entity_id"] == "sensor.study_heat_habits_suggested_setpoint"


async def test_buttons_record_who_pressed(hass: HomeAssistant, setup, hass_admin_user) -> None:
    """HH-27: a device button press records the pressing user, like the service and the page."""
    _, runtime = setup
    await hass.services.async_call("button", "press", {"entity_id": "button.bathroom_heat_habits_too_warm"},
                                   blocking=True, context=Context(user_id=hass_admin_user.id))
    (report,) = runtime.engines["bathroom"].reports
    assert report.user_id == hass_admin_user.id
