"""HH-39: rooms that lose heat much faster than similar ones are flagged on the page."""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.heat_habits.const import DOMAIN, SUBENTRY_ROOM
from custom_components.heat_habits.core.leak import LeakFlag
from custom_components.heat_habits.core.types import HeatingType
from custom_components.heat_habits.runtime import HeatHabitsRuntime
from custom_components.heat_habits.websocket import snapshot

T0 = datetime(2026, 11, 23, 12, 10, tzinfo=dt_util.UTC)
ROOMS = ("study", "hall", "kitchen")
TEXT = "loses heat about 1.8× faster than similar rooms: check windows, doors and vents"


def _entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN, title="Heat Habits", data={"outdoor": "sensor.test_outdoor"},
        options={"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5, "open_meteo": False},
        subentries_data=[ConfigSubentryData(
            data={"room_id": r, "name": r.title(), "climate": f"climate.{r}", "heating_type": "screed_underfloor"},
            subentry_type=SUBENTRY_ROOM, title=r.title(), unique_id=r) for r in ROOMS])


async def _setup(hass: HomeAssistant, freezer: FrozenDateTimeFactory, entry: MockConfigEntry) -> HeatHabitsRuntime:
    freezer.move_to(T0 - timedelta(hours=2))
    hass.states.async_set("sensor.test_outdoor", "1.0")
    for r in ROOMS:
        hass.states.async_set(f"climate.{r}", "heat", {"temperature": 20.0, "current_temperature": 20.3})
    freezer.move_to(T0)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry.runtime_data


async def test_no_flag_without_enough_plannable_rooms(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    runtime = await _setup(hass, freezer, _entry())
    await runtime.async_refit(T0 + timedelta(hours=1))
    assert runtime.leaks == {}  # a day of made-up history fits nothing plannable
    assert all(r["leak"] is None for r in snapshot(hass)["rooms"])


async def test_flag_after_the_nightly_refit_reaches_the_page_and_sensor(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    runtime = await _setup(hass, freezer, _entry())
    flag = LeakFlag(room_id="hall", ratio=1.8, peers=3, text=TEXT)
    with patch("custom_components.heat_habits.runtime.leak_flags", return_value={"hall": flag}) as flags:
        await runtime.async_refit(T0 + timedelta(hours=1))
    (rooms,) = flags.call_args.args
    assert set(rooms) == set(ROOMS)
    assert all(t is HeatingType.SCREED_UNDERFLOOR for t, _ in rooms.values())
    assert rooms["hall"][1] is runtime.engines["hall"].fit  # each room's own thermal fit

    by_id = {r["id"]: r for r in snapshot(hass)["rooms"]}
    assert by_id["hall"]["leak"] == {"room_id": "hall", "ratio": 1.8, "peers": 3, "text": TEXT}
    assert by_id["study"]["leak"] is None
    await hass.async_block_till_done()
    attrs = hass.states.get("sensor.hall_heat_habits_heating_effect").attributes
    assert attrs["loses_heat_fast"] == TEXT


async def test_flags_come_back_after_a_restart(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    entry = _entry()
    runtime = await _setup(hass, freezer, entry)
    flag = LeakFlag(room_id="study", ratio=2.0, peers=3, text=TEXT)
    with patch("custom_components.heat_habits.runtime.leak_flags", return_value={"study": flag}):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    again: HeatHabitsRuntime = entry.runtime_data
    assert again is not runtime and again.leaks["study"]["ratio"] == 2.0


async def test_a_failing_comparison_never_stops_the_refit(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    runtime = await _setup(hass, freezer, _entry())
    with patch("custom_components.heat_habits.runtime.leak_flags", side_effect=ValueError("bad fit")):
        await runtime.async_refit(T0 + timedelta(hours=1))
    assert runtime.engines["study"].fit is not None
