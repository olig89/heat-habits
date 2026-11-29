"""The live runtime: state changes become lessons with the right source, the hourly and nightly
schedules run, saves are debounced, unload cleans up."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import Context, HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.heat_habits.const import DOMAIN, SUBENTRY_ROOM
from custom_components.heat_habits.core.types import ChangeSource
from custom_components.heat_habits.runtime import HeatHabitsRuntime
from custom_components.heat_habits.storage import SAVE_DELAY, storage_key

CLIMATE = "climate.test_room"
AIR = "sensor.test_room_air"
OUTDOOR = "sensor.test_outdoor"


def _entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN, title="Heat Habits", data={"outdoor": OUTDOOR},
        options={"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5},
        subentries_data=[ConfigSubentryData(
            data={"room_id": "test_room", "name": "Test room", "climate": CLIMATE, "temperature_sources": [AIR]},
            subentry_type=SUBENTRY_ROOM, title="Test room", unique_id="test_room")],
    )


def _thermostat(hass: HomeAssistant, setpoint: float, context: Context | None = None) -> None:
    hass.states.async_set(CLIMATE, "heat", {"temperature": setpoint, "current_temperature": 20.4,
                                           "hvac_action": "idle"}, context=context)


@pytest.fixture
async def runtime(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> HeatHabitsRuntime:
    freezer.move_to(datetime(2026, 11, 23, 6, 10, tzinfo=dt_util.UTC))  # a Monday
    _thermostat(hass, 20.0)
    hass.states.async_set(AIR, "20.5")
    hass.states.async_set(OUTDOOR, "1.0")
    entry = _entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    rt: HeatHabitsRuntime = entry.runtime_data
    assert rt.bootstrapped and rt.bootstrap["reason"] == "recorder_not_loaded"
    return rt


async def _at(hass: HomeAssistant, freezer: FrozenDateTimeFactory, t: datetime) -> None:
    freezer.move_to(t)
    async_fire_time_changed(hass, t)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_changes_become_lessons_with_their_source(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, runtime: HeatHabitsRuntime
) -> None:
    t0 = datetime(2026, 11, 23, 6, 30, tzinfo=dt_util.UTC)
    freezer.move_to(t0)
    _thermostat(hass, 21.0, Context(user_id="person1"))                 # in the app
    freezer.move_to(t0 + timedelta(hours=1))
    _thermostat(hass, 19.0, Context(parent_id="01AUTOMATIONCONTEXT0000"))  # an automation
    freezer.move_to(t0 + timedelta(hours=2))
    _thermostat(hass, 20.5)                                             # at the wall: no user, no parent
    await hass.async_block_till_done()

    rows = runtime.raw[CLIMATE]
    assert [r["context"] for r in rows[-3:]] == ["app", "automation", "wall"]
    assert rows[-3]["user_id"] == "person1"

    await _at(hass, freezer, datetime(2026, 11, 23, 10, 0, tzinfo=dt_util.UTC))  # the hourly step
    lessons = runtime.engines["test_room"].lessons
    assert [(x.new_setpoint, x.source) for x in lessons] == [(21.0, ChangeSource.APP), (20.5, ChangeSource.WALL)]
    assert lessons[0].user_id == "person1"
    state = runtime.states["test_room"]
    assert state is not None and state.time == datetime(2026, 11, 23, 10, 0, tzinfo=dt_util.UTC)
    assert runtime.coordinator.data["test_room"] is state


async def test_hourly_and_nightly_schedules(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, runtime: HeatHabitsRuntime
) -> None:
    assert hass.config.time_zone == "US/Pacific"
    first = runtime.states["test_room"].time
    hour = datetime(2026, 11, 23, 7, 0, tzinfo=dt_util.UTC)
    await _at(hass, freezer, hour)
    assert runtime.states["test_room"].time == hour > first
    await _at(hass, freezer, hour + timedelta(minutes=30))  # not an hour: no step
    assert runtime.states["test_room"].time == hour

    # Nightly refit at 03:30 local time (US/Pacific in tests: 11:30 UTC in November).
    night = datetime(2026, 11, 23, 11, 30, tzinfo=dt_util.UTC)
    await _at(hass, freezer, night)
    assert runtime.engines["test_room"].fit.fitted_at == night


async def test_saves_are_debounced(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory, runtime: HeatHabitsRuntime
) -> None:
    before = hass_storage[storage_key(runtime.entry.entry_id)]["data"]["rooms"]["test_room"]["engine"]["last_state"]
    hour = datetime(2026, 11, 23, 7, 0, tzinfo=dt_util.UTC)
    await _at(hass, freezer, hour)
    saved = hass_storage[storage_key(runtime.entry.entry_id)]["data"]["rooms"]["test_room"]["engine"]
    assert saved["last_state"] == before  # not yet
    await _at(hass, freezer, hour + timedelta(seconds=SAVE_DELAY + 1))
    saved = hass_storage[storage_key(runtime.entry.entry_id)]["data"]["rooms"]["test_room"]["engine"]
    assert saved["last_state"]["time"] == hour.isoformat()


async def test_unload_cleans_up(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory, runtime: HeatHabitsRuntime
) -> None:
    hour = datetime(2026, 11, 23, 7, 0, tzinfo=dt_util.UTC)
    await _at(hass, freezer, hour)
    assert await hass.config_entries.async_unload(runtime.entry.entry_id)
    await hass.async_block_till_done()
    # Saved on unload, without waiting for the debounce.
    saved = hass_storage[storage_key(runtime.entry.entry_id)]["data"]["rooms"]["test_room"]["engine"]
    assert saved["last_state"]["time"] == hour.isoformat()

    rows = len(runtime.raw[CLIMATE])
    _thermostat(hass, 23.0, Context(user_id="person1"))
    await _at(hass, freezer, hour + timedelta(hours=1))
    assert len(runtime.raw[CLIMATE]) == rows  # no longer listening
    assert runtime.states["test_room"].time == hour  # no more steps
