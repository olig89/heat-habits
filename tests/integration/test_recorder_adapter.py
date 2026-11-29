"""Contract test: the recorder adapter against a real (in-memory) recorder.

If Home Assistant changes what history returns, this fails in CI instead of at runtime.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from homeassistant.components.recorder import Recorder
from homeassistant.core import Context, HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.heat_habits.core.snapshot import build_snapshot
from custom_components.heat_habits.core.series import setpoint_changes, value_at
from custom_components.heat_habits.core.types import ChangeSource, HubConfig, RoomConfig
from custom_components.heat_habits.recorder_adapter import async_read_rows

CLIMATE = "climate.test_room"
AIR = "sensor.test_room_air"
BLIND = "cover.test_room_blind"
WEATHER = "weather.test_home"
OUTDOOR = "sensor.test_outdoor"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock: Recorder, enable_custom_integrations: None) -> None:
    """The recorder must start before hass (the shared fixture asks for hass first)."""


async def test_reads_every_state_with_attributes(
    recorder_mock: Recorder, hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    t0 = dt_util.utcnow().replace(microsecond=0)
    freezer.move_to(t0)
    hass.states.async_set(CLIMATE, "heat", {"temperature": 21.0, "current_temperature": 20.5,
                                           "hvac_action": "heating"})
    hass.states.async_set(AIR, "20.8", {"device_class": "temperature"})
    hass.states.async_set(BLIND, "open", {"current_position": 80})
    hass.states.async_set(WEATHER, "cloudy", {"cloud_coverage": 75, "temperature": 3})
    hass.states.async_set(OUTDOOR, "3.0")
    await async_wait_recording_done(hass)

    freezer.move_to(t0 + timedelta(minutes=30))
    # An attribute-only change (new setpoint, same hvac mode) made by a person in the app.
    hass.states.async_set(CLIMATE, "heat", {"temperature": 22.0, "current_temperature": 20.6,
                                           "hvac_action": "heating"},
                          context=Context(user_id="abc123"))
    hass.states.async_set(AIR, "21.1", {"device_class": "temperature"})
    await async_wait_recording_done(hass)

    freezer.move_to(t0 + timedelta(minutes=60))
    hass.states.async_set(CLIMATE, "unavailable", {})
    await async_wait_recording_done(hass)

    freezer.move_to(t0 + timedelta(minutes=90))
    boot = await async_read_rows(hass, [CLIMATE, AIR, BLIND, WEATHER, OUTDOOR, "sensor.never_recorded"],
                                 t0 - timedelta(minutes=5))

    assert boot.missing == ("sensor.never_recorded",)
    assert boot.reason is None
    climate = boot.rows[CLIMATE]
    assert [r["setpoint"] for r in climate] == [21.0, 22.0, None]  # the attribute-only change is there
    assert [r["time"] for r in climate] == [t0, t0 + timedelta(minutes=30), t0 + timedelta(minutes=60)]
    assert climate[0]["hvac_action"] == "heating"
    assert climate[2]["state"] == "unavailable"
    # History returns a placeholder context (fresh id, no user), never the real one: rows carry
    # none, so these are "unknown" changes (half weight, flagged by the engine), never "wall".
    assert all("context" not in r for r in climate)
    assert boot.rows[BLIND][0]["current_position"] == 80
    assert boot.rows[WEATHER][0]["cloud_coverage"] == 75
    assert [r["state"] for r in boot.rows[AIR]] == ["20.8", "21.1"]

    # The rows feed the one snapshot parser.
    hub = HubConfig(latitude=50.0, longitude=10.0, tz="UTC", outdoor=OUTDOOR, weather=WEATHER)
    room = RoomConfig(room_id="test_room", name="Test room", climate=CLIMATE, temperature_sources=(AIR,),
                      covers=(BLIND,))
    snap = build_snapshot(hub, [room], boot.rows, end=t0 + timedelta(minutes=90))
    history = snap.room_history("test_room")
    assert value_at(history.series[AIR], t0 + timedelta(minutes=45)) == 21.1
    assert value_at(history.attributes[BLIND]["current_position"], t0) == 80
    (change,) = setpoint_changes(history.climate)
    assert (change.old, change.new, change.source) == (21.0, 22.0, ChangeSource.UNKNOWN)


async def test_start_state_is_included(
    recorder_mock: Recorder, hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    t0 = dt_util.utcnow().replace(microsecond=0)
    freezer.move_to(t0)
    hass.states.async_set(AIR, "19.5")
    await async_wait_recording_done(hass)
    freezer.move_to(t0 + timedelta(hours=2))
    boot = await async_read_rows(hass, [AIR], t0 + timedelta(hours=1))
    assert [r["state"] for r in boot.rows[AIR]] == ["19.5"]  # the state at the start time


async def test_nothing_recorded(recorder_mock: Recorder, hass: HomeAssistant) -> None:
    boot = await async_read_rows(hass, [AIR], dt_util.utcnow() - timedelta(days=1))
    assert boot.found_nothing
    assert boot.reason == "nothing_recorded"

