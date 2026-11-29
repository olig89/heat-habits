"""HH-36: the outdoor forecast reaches the engine, and decisions run at the right times."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import pytest
from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.util import dt as dt_util

from custom_components.heat_habits.const import DOMAIN, SUBENTRY_ROOM
from custom_components.heat_habits.core.forecast import forecast_value
from custom_components.heat_habits.core.types import Series, SunInputs
from custom_components.heat_habits.runtime import DECIDE_DEBOUNCE, HeatHabitsRuntime, price_now, thermostat_limits
from custom_components.heat_habits.sunshine import trim
from custom_components.heat_habits.weather_forecast import parse_hourly

T0 = datetime(2026, 11, 23, 12, 10, tzinfo=dt_util.UTC)  # inside the recorded Open-Meteo reply
CLIMATE = "climate.study"


def _entry(**options: Any) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN, title="Heat Habits",
        data={"outdoor": "sensor.test_outdoor", "weather": "weather.home", "price_advice": "sensor.advice"},
        options={"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5, **options},
        subentries_data=[ConfigSubentryData(
            data={"room_id": "study", "name": "Study", "climate": CLIMATE, "temperature_sources": ["sensor.study_air"]},
            subentry_type=SUBENTRY_ROOM, title="Study", unique_id="study")])


def _thermostat(hass: HomeAssistant, setpoint: float = 20.0, action: str = "idle") -> None:
    hass.states.async_set(CLIMATE, "heat", {"temperature": setpoint, "current_temperature": 20.3,
                                           "hvac_action": action, "min_temp": 7, "max_temp": 30,
                                           "target_temp_step": 0.5})


async def _setup(hass: HomeAssistant, freezer: FrozenDateTimeFactory, entry: MockConfigEntry) -> HeatHabitsRuntime:
    freezer.move_to(T0 - timedelta(hours=2))
    hass.states.async_set("sensor.test_outdoor", "1.0")
    hass.states.async_set("sensor.study_air", "20.5")
    hass.states.async_set("sensor.advice", "Hold back")
    _thermostat(hass)
    freezer.move_to(T0)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry.runtime_data


async def _at(hass: HomeAssistant, freezer: FrozenDateTimeFactory, t: datetime) -> None:
    freezer.move_to(t)
    async_fire_time_changed(hass, t)
    await hass.async_block_till_done(wait_background_tasks=True)


def test_trim_keeps_the_forecast() -> None:
    t = [T0 + timedelta(hours=h) for h in range(6)]
    inputs = SunInputs(dni=Series(points=tuple((x, 100.0) for x in t)), dhi=Series(points=tuple((x, 50.0) for x in t)),
                       t_out=Series(points=tuple((x, 5.0) for x in t)))  # equal values: interpolation needs them all
    out = trim(inputs, T0 + timedelta(hours=2, minutes=30))
    assert [p[0] for p in out.t_out.points] == t[2:]
    assert out.source == inputs.source and out.dni.points[0][0] == t[2]


def test_helpers() -> None:
    from homeassistant.core import State

    assert price_now(State("sensor.a", "Hold back")) == "hold_back"
    assert price_now(State("sensor.a", "boost")) == "boost"
    assert price_now(State("sensor.a", "unavailable")) is None
    assert thermostat_limits(State(CLIMATE, "heat", {"min_temp": 5, "max_temp": "30", "target_temp_step": 0.5})) == (5.0, 30.0, 0.5)
    assert thermostat_limits(None) == (None, None, None)
    reply = {"weather.home": {"forecast": [{"datetime": "2026-11-23T13:00:00+00:00", "temperature": 50.0},
                                           {"datetime": "2026-11-23T14:00:00+00:00", "temperature": 41.0}]}}
    series = parse_hourly(reply, "weather.home", "°F")
    assert [v for _, v in series.points] == [10.0, 5.0]


async def test_open_meteo_forecast_reaches_the_engine(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, open_meteo: AiohttpClientMocker
) -> None:
    runtime = await _setup(hass, freezer, _entry())
    query = parse_qs(str(open_meteo.mock_calls[0][1]).split("?", 1)[1])
    assert "temperature_2m" in query["hourly"][0]
    sun = runtime.sun_inputs(T0)
    assert sun is not None and forecast_value(sun.t_out, T0 + timedelta(hours=6)) is not None
    # The engine planned for the room (Suggest: a plan, nothing to write) with the price advice.
    decision = runtime.decisions["study"]
    assert decision.action != "write"
    assert decision.plan is not None and decision.plan.made_at <= T0
    assert runtime.engines["study"].plan is not None
    assert runtime._checks["study"]  # the next check is scheduled


async def test_weather_entity_forecast_when_open_meteo_is_off(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    calls: list[ServiceCall] = []

    async def get_forecasts(call: ServiceCall) -> dict[str, Any]:
        calls.append(call)
        start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        return {"weather.home": {"forecast": [
            {"datetime": (start + timedelta(hours=h)).isoformat(), "temperature": 41.0 + h} for h in range(24)]}}

    hass.services.async_register("weather", "get_forecasts", get_forecasts, supports_response=SupportsResponse.ONLY)
    hass.states.async_set("weather.home", "cloudy", {"supported_features": 2, "temperature_unit": "°F"})
    runtime = await _setup(hass, freezer, _entry(open_meteo=False))
    assert calls and calls[0].data == {"entity_id": "weather.home", "type": "hourly"}
    sun = runtime.sun_inputs(T0)
    assert sun is not None and sun.source == "weather" and not sun.dni.points
    assert forecast_value(sun.t_out, T0.replace(minute=0) + timedelta(hours=1)) == 5.56  # 42 °F
    assert runtime.decisions["study"].plan is not None


async def test_no_hourly_support_no_call(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    hass.states.async_set("weather.home", "cloudy", {"supported_features": 1, "temperature_unit": "°C"})  # daily only
    runtime = await _setup(hass, freezer, _entry(open_meteo=False))
    assert runtime.weather.t_out is None and runtime.sun_inputs(T0) is None


async def test_decisions_follow_the_thermostat_and_next_check(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    runtime = await _setup(hass, freezer, _entry())
    first = runtime.decisions["study"].time

    # The heating going on (hvac_action only) is no reason to decide again.
    freezer.move_to(T0 + timedelta(minutes=2))
    _thermostat(hass, 20.0, "heating")
    await _at(hass, freezer, T0 + timedelta(minutes=2, seconds=DECIDE_DEBOUNCE + 1))
    assert runtime.decisions["study"].time == first

    # A new setpoint is: the room decides again shortly after.
    freezer.move_to(T0 + timedelta(minutes=3))
    _thermostat(hass, 21.0, "heating")
    await hass.async_block_till_done()
    assert runtime.decisions["study"].time == first  # debounced
    later = T0 + timedelta(minutes=3, seconds=DECIDE_DEBOUNCE + 1)
    await _at(hass, freezer, later)
    assert runtime.decisions["study"].time == later

    # A decision's next_check is scheduled (here before the next hourly step) and decides then.
    assert runtime.decisions["study"].next_check is not None
    when = T0 + timedelta(minutes=20)
    runtime._schedule_check("study", when, later)
    await _at(hass, freezer, when + timedelta(seconds=1))
    assert runtime.decisions["study"].time == when + timedelta(seconds=1)


async def test_unload_stops_the_checks(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    runtime = await _setup(hass, freezer, _entry())
    assert await hass.config_entries.async_unload(runtime.entry.entry_id)
    await hass.async_block_till_done()
    assert not runtime._checks and not runtime._soon
    before = runtime.decisions["study"].time
    freezer.move_to(T0 + timedelta(minutes=5))
    _thermostat(hass, 22.0)
    await _at(hass, freezer, T0 + timedelta(hours=3))
    assert runtime.decisions["study"].time == before


@pytest.mark.parametrize("advice", ["Hold back", "boost"])
async def test_price_advice_reaches_the_plan(hass: HomeAssistant, freezer: FrozenDateTimeFactory, advice: str) -> None:
    runtime = await _setup(hass, freezer, _entry())
    hass.states.async_set("sensor.advice", advice)
    await runtime.async_decide(T0 + timedelta(minutes=5), ["study"])
    assert runtime.engines["study"]._plan_price == price_now(hass.states.get("sensor.advice"))
