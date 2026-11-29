"""Entity ids stay clear of the room's own sensors (HH-20 regression), and v0.1.0's ids move."""

from __future__ import annotations

from datetime import datetime, timedelta

from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.heat_habits.const import DOMAIN, SUBENTRY_ROOM

T0 = datetime(2026, 11, 23, 15, 10, tzinfo=dt_util.UTC)


def _entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN, title="Heat Habits", data={"outdoor": "sensor.test_outdoor"},
        options={"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5, "open_meteo": False},
        subentries_data=[ConfigSubentryData(
            data={"room_id": "study", "name": "Study", "climate": "climate.study",
                  "temperature_sources": ["sensor.study_temperature"]},
            subentry_type=SUBENTRY_ROOM, title="Study", unique_id="study")])


async def _states(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to(T0 - timedelta(hours=2))
    hass.states.async_set("sensor.test_outdoor", "1.0")
    hass.states.async_set("climate.study", "heat", {"temperature": 20.0, "current_temperature": 20.3,
                                                   "hvac_action": "idle"})
    # The room's own thermometer already holds the id a device named "Study" would give us.
    er.async_get(hass).async_get_or_create("sensor", "test", "thermo", suggested_object_id="study_temperature")
    hass.states.async_set("sensor.study_temperature", "20.5")
    freezer.move_to(T0)


async def test_ids_clear_of_the_rooms_own_sensors(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await _states(hass, freezer)
    entry = _entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    ids = {e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
           if e.config_subentry_id}  # the room's own (the hub's Pause Auto switch isn't a room's)
    assert ids == {
        *(f"sensor.study_heat_habits_{k}" for k in ("temperature", "feels_like", "suggested_setpoint",
                                                     "time_to_temperature", "heat_up_rate", "heating_effect",
                                                     "agreement")),
        "select.study_heat_habits_mode",
        *(f"button.study_heat_habits_{k}" for k in ("too_cold", "just_right", "too_warm", "reset_learning")),
    }
    assert er.async_get(hass).async_get("sensor.study_temperature").platform == "test"  # untouched


async def test_v010_ids_move_unique_ids_stay(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await _states(hass, freezer)
    entry = _entry()
    entry.add_to_hass(hass)
    reg = er.async_get(hass)
    old = {
        "sensor.study_temperature_2": ("sensor", f"{entry.entry_id}_study_temperature"),
        "sensor.study_feels_like": ("sensor", f"{entry.entry_id}_study_feels_like"),
        "select.study_mode": ("select", f"{entry.entry_id}_study_mode"),
        "button.cold_in_the_study": ("button", f"{entry.entry_id}_study_too_cold"),  # the user renamed this one
    }
    for entity_id, (domain, unique_id) in old.items():
        made = reg.async_get_or_create(domain, DOMAIN, unique_id, suggested_object_id=entity_id.split(".")[1],
                                       config_entry=entry)
        assert made.entity_id == entity_id

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    def id_of(domain: str, unique_id: str) -> str | None:
        return reg.async_get_entity_id(domain, DOMAIN, unique_id)

    assert id_of("sensor", f"{entry.entry_id}_study_temperature") == "sensor.study_heat_habits_temperature"
    assert id_of("sensor", f"{entry.entry_id}_study_feels_like") == "sensor.study_heat_habits_feels_like"
    assert id_of("select", f"{entry.entry_id}_study_mode") == "select.study_heat_habits_mode"
    assert id_of("button", f"{entry.entry_id}_study_too_cold") == "button.cold_in_the_study"
    assert hass.states.get("sensor.study_heat_habits_temperature") is not None


async def test_ids_come_from_the_area_id(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """HH-25: "Mia's Room" (area id mias_room) gives mias_room_heat_habits_*, not mia_s_room_*;
    an entity that already has an id keeps it."""
    await _states(hass, freezer)
    entry = MockConfigEntry(
        domain=DOMAIN, title="Heat Habits", data={"outdoor": "sensor.test_outdoor"},
        options={"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5, "open_meteo": False},
        subentries_data=[ConfigSubentryData(
            data={"room_id": "mias_room", "name": "Mia's Room", "climate": "climate.study"},
            subentry_type=SUBENTRY_ROOM, title="Mia's Room", unique_id="mias_room")])
    entry.add_to_hass(hass)
    reg = er.async_get(hass)
    kept = reg.async_get_or_create("sensor", DOMAIN, f"{entry.entry_id}_mias_room_feels_like",
                                   suggested_object_id="mia_s_room_heat_habits_feels_like", config_entry=entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    def id_of(domain: str, key: str) -> str | None:
        return reg.async_get_entity_id(domain, DOMAIN, f"{entry.entry_id}_mias_room_{key}")

    assert id_of("sensor", "temperature") == "sensor.mias_room_heat_habits_temperature"
    assert id_of("select", "mode") == "select.mias_room_heat_habits_mode"
    assert id_of("button", "too_cold") == "button.mias_room_heat_habits_too_cold"
    assert id_of("sensor", "feels_like") == kept.entity_id == "sensor.mia_s_room_heat_habits_feels_like"
    from homeassistant.helpers import device_registry as dr

    device = dr.async_get(hass).async_get(reg.async_get(id_of("sensor", "temperature")).device_id)
    assert device.name == "Mia's Room Heat Habits"
