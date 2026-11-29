"""Bootstrap from recorded history, restart from the store, diagnostics."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from homeassistant.components.recorder import Recorder
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import Context, HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.heat_habits.const import DOMAIN, SUBENTRY_ROOM
from custom_components.heat_habits.core.types import ChangeSource
from custom_components.heat_habits.diagnostics import async_get_config_entry_diagnostics
from custom_components.heat_habits.runtime import HeatHabitsRuntime
from custom_components.heat_habits.storage import storage_key

CLIMATE = "climate.test_room"
AIR = "sensor.test_room_air"
OUTDOOR = "sensor.test_outdoor"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock: Recorder, enable_custom_integrations: None) -> None:
    """The recorder must start before hass (the shared fixture asks for hass first)."""


def _entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN, title="Heat Habits", data={"outdoor": OUTDOOR},
        options={"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5},
        subentries_data=[ConfigSubentryData(
            data={"room_id": "test_room", "name": "Test room", "climate": CLIMATE, "temperature_sources": [AIR]},
            subentry_type=SUBENTRY_ROOM, title="Test room", unique_id="test_room")],
    )


async def _record_two_days(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Two made-up days: 20 °C, then the setpoint raised to 21.5 in the app after 30 h."""
    start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=48)
    for step in range(48 * 4):
        t = start + step * timedelta(minutes=15)
        freezer.move_to(t)
        setpoint = 20.0 if step < 30 * 4 else 21.5
        heating = step % 4 == 0
        hass.states.async_set(CLIMATE, "heat", {"temperature": setpoint, "current_temperature": 20.0 + (step % 4) / 10,
                                               "hvac_action": "heating" if heating else "idle"},
                              context=Context(user_id="person1") if step == 30 * 4 else None)
        hass.states.async_set(AIR, f"{20.1 + (step % 8) / 20:.2f}")
        hass.states.async_set(OUTDOOR, f"{2.0 - step / 100:.2f}")
        if step % 16 == 0:
            await async_wait_recording_done(hass)
    await async_wait_recording_done(hass)
    freezer.move_to(start + timedelta(hours=48))


async def _set_up(hass: HomeAssistant, entry: MockConfigEntry) -> HeatHabitsRuntime:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry.runtime_data


async def test_bootstrap_learns_from_recorded_history(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory
) -> None:
    await _record_two_days(hass, freezer)
    entry = _entry()
    entry.add_to_hass(hass)
    runtime = await _set_up(hass, entry)

    assert runtime.bootstrapped
    assert runtime.bootstrap["found_nothing"] is False
    engine = runtime.engines["test_room"]
    (lesson,) = engine.lessons
    # Recorder history has no real context: the change is "unknown", half weight, flagged.
    assert (lesson.old_setpoint, lesson.new_setpoint) == (20.0, 21.5)
    assert lesson.source is ChangeSource.UNKNOWN
    assert lesson.flagged and lesson.weight == 0.5
    state = runtime.states["test_room"]
    assert state is not None and state.blend is not None and state.blend.t_room is not None

    saved = hass_storage[storage_key(entry.entry_id)]["data"]
    assert saved["rooms"]["test_room"]["engine"]["lessons"]
    assert saved["rooms"]["test_room"]["bootstrapped"]
    assert len(saved["quarters"][AIR]["values"]) >= 47 * 4
    assert saved["climate"][CLIMATE]["anchors"]

    # Diagnostics: location and user ids redacted, entity ids kept.
    # (called directly: the frozen clock would expire an HTTP test client's token)
    diag = json.loads(json.dumps(await async_get_config_entry_diagnostics(hass, entry)))
    assert diag["hub"]["latitude"] == "**REDACTED**"
    assert diag["hub"]["outdoor"] == OUTDOOR
    room = diag["rooms"]["test_room"]
    assert room["config"]["climate"] == CLIMATE
    assert room["lesson_count"] == 1
    assert room["recent_lessons"][0]["new_setpoint"] == 21.5
    assert diag["history"]["quarters"][AIR]["count"] >= 47 * 4

    # A restart restores what was learnt from the store, without fitting the room again.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    again: HeatHabitsRuntime = entry.runtime_data
    assert again is not runtime
    assert [x.to_dict() for x in again.engines["test_room"].lessons] == [lesson.to_dict()]
    assert not again.is_new("test_room")


async def test_bootstrap_with_nothing_recorded(hass: HomeAssistant) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    runtime = await _set_up(hass, entry)
    assert runtime.bootstrapped
    assert runtime.bootstrap["found_nothing"] is True
    assert runtime.bootstrap["reason"] == "nothing_recorded"
    assert runtime.engines["test_room"].lessons == ()
