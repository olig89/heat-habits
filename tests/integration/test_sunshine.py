"""Open-Meteo sunshine (HH-18b), against a recorded reply: never the network."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import aiohttp
import pytest
from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.heat_habits.const import DOMAIN, SUBENTRY_ROOM
from custom_components.heat_habits.core.open_meteo import CREDIT
from custom_components.heat_habits.core.types import Feeling
from custom_components.heat_habits.runtime import HeatHabitsRuntime
from custom_components.heat_habits.storage import storage_key

from .conftest import OPEN_METEO_REPLY, OPEN_METEO_URL

T0 = datetime(2026, 11, 23, 12, 0, tzinfo=dt_util.UTC)  # inside the recorded reply (14-29 Nov 2026)
FEELS = "sensor.study_heat_habits_feels_like"


def _entry(open_meteo: bool | None = None) -> MockConfigEntry:
    options: dict[str, Any] = {"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5}
    if open_meteo is not None:
        options["open_meteo"] = open_meteo
    return MockConfigEntry(
        domain=DOMAIN, title="Heat Habits", data={"outdoor": "sensor.test_outdoor"}, options=options,
        subentries_data=[ConfigSubentryData(
            data={"room_id": "study", "name": "Study", "climate": "climate.study",
                  "temperature_sources": ["sensor.study_air"], "facade": 180.0, "glass": "high"},
            subentry_type=SUBENTRY_ROOM, title="Study", unique_id="study")])


async def _setup(hass: HomeAssistant, freezer: FrozenDateTimeFactory, entry: MockConfigEntry) -> HeatHabitsRuntime:
    freezer.move_to(T0 - timedelta(hours=2))
    hass.states.async_set("sensor.test_outdoor", "1.0")
    hass.states.async_set("climate.study", "heat", {"temperature": 20.0, "current_temperature": 20.3,
                                                   "hvac_action": "idle"})
    hass.states.async_set("sensor.study_air", "20.5")
    freezer.move_to(T0)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry.runtime_data


def _query(mock: AiohttpClientMocker, i: int = -1) -> dict[str, list[str]]:
    return parse_qs(str(mock.mock_calls[i][1]).split("?", 1)[1])


async def _step(hass: HomeAssistant, freezer: FrozenDateTimeFactory, t: datetime) -> None:
    freezer.move_to(t)
    async_fire_time_changed(hass, t)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_bootstrap_fetches_92_days_for_the_rooms(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory, open_meteo: AiohttpClientMocker
) -> None:
    runtime = await _setup(hass, freezer, _entry())  # no option yet: on by default
    assert open_meteo.call_count == 1
    q = _query(open_meteo)
    assert q["past_days"] == ["92"] and q["forecast_days"] == ["2"]
    # HA's location, rounded to about 1 km.
    assert q["latitude"] == [f"{round(hass.config.latitude, 2):.2f}"]
    assert q["longitude"] == [f"{round(hass.config.longitude, 2):.2f}"]

    sun = runtime.sunshine.history_inputs
    assert sun is not None and sun.dni.points
    assert runtime.states["study"].conditions.sun_source == "open_meteo"
    assert hass.states.get(FEELS).attributes["attribution"] == CREDIT
    assert "attribution" not in hass.states.get("select.study_heat_habits_mode").attributes

    saved = hass_storage[storage_key(runtime.entry.entry_id)]["data"]["sun"]
    assert saved["inputs"]["dni"]["points"] and saved["fetched_at"] == T0.isoformat()


async def test_hourly_refresh_asks_only_for_the_gap(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, open_meteo: AiohttpClientMocker
) -> None:
    runtime = await _setup(hass, freezer, _entry(True))
    await runtime.async_report("study", Feeling.TOO_COLD, now=T0 + timedelta(minutes=10))
    assert open_meteo.call_count == 1  # a step right after a fetch doesn't fetch again
    await _step(hass, freezer, T0 + timedelta(hours=1))
    assert open_meteo.call_count == 2
    assert _query(open_meteo)["past_days"] == ["2"]
    assert runtime.sunshine.fetched_at == T0 + timedelta(hours=1)


async def test_unreachable_keeps_the_last_good_data(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, open_meteo: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture
) -> None:
    runtime = await _setup(hass, freezer, _entry(True))
    before = runtime.sunshine.inputs
    open_meteo.clear_requests()
    open_meteo.get(OPEN_METEO_URL, exc=aiohttp.ClientConnectionError("no route"))

    await _step(hass, freezer, T0 + timedelta(hours=1))
    assert "Couldn't reach Open-Meteo" in caplog.text
    assert runtime.sunshine.inputs is before
    assert runtime.sunshine.error is not None
    assert runtime.states["study"].conditions.sun_source == "open_meteo"  # still has sun from before
    assert open_meteo.call_count == 1

    # A restart while it's still down: the stored data is used.
    assert await hass.config_entries.async_reload(runtime.entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    again: HeatHabitsRuntime = runtime.entry.runtime_data
    assert again.sunshine.inputs is not None and again.sunshine.inputs.dni.points

    # It answers again: fresh data, asking from the last good fetch on.
    open_meteo.clear_requests()
    open_meteo.get(OPEN_METEO_URL, json=OPEN_METEO_REPLY)
    await _step(hass, freezer, T0 + timedelta(hours=2))
    assert again.sunshine.error is None and again.sunshine.fetched_at == T0 + timedelta(hours=2)
    assert _query(open_meteo)["past_days"] == ["2"]


async def test_turned_off_sends_nothing(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory, open_meteo: AiohttpClientMocker
) -> None:
    runtime = await _setup(hass, freezer, _entry(False))
    await _step(hass, freezer, T0 + timedelta(hours=1))
    assert open_meteo.call_count == 0
    assert runtime.sunshine.history_inputs is None
    assert runtime.states["study"].conditions.sun_source != "open_meteo"
    assert "attribution" not in hass.states.get(FEELS).attributes
    assert hass_storage[storage_key(runtime.entry.entry_id)]["data"].get("sun") is None
