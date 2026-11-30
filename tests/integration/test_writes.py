"""HH-37: Auto's writes. Every re-check branch, the grace periods, the caps, the repair issue's
lifecycle, pausing, and unload/remove writing nothing. The thermostat is a fake
``climate.set_temperature`` that records each call (with its context) and can obey, round, ignore
or fail."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import Context, Event, HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.heat_habits.const import AUTO_PARENT_ID, DOMAIN, SUBENTRY_ROOM
from custom_components.heat_habits.core.engine import Decision
from custom_components.heat_habits.core.types import Reason
from custom_components.heat_habits.runtime import AutoNeedsConfirmation, HeatHabitsRuntime
from custom_components.heat_habits.writer import READBACK_DELAY, RESUME_GRACE, issue_id

T0 = datetime(2026, 11, 23, 12, 10, tzinfo=dt_util.UTC)
CLIMATE = "climate.study"
ROOM = "study"


class Thermostat:
    """A fake thermostat service: how it answers ``set_temperature``."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.calls: list[ServiceCall] = []
        self.behaviour = "ok"  # ok | round | ignore | error
        hass.services.async_register("climate", "set_temperature", self._set)

    async def _set(self, call: ServiceCall) -> None:
        self.calls.append(call)
        if self.behaviour == "error":
            raise HomeAssistantError("device offline")
        if self.behaviour == "ignore":
            return
        value = float(call.data["temperature"])
        if self.behaviour == "round":
            value = round(value - 0.2, 1)  # e.g. a degrees-F thermostat showing 20.5 as 20.3
        state = self.hass.states.get(CLIMATE)
        self.hass.states.async_set(CLIMATE, state.state, {**state.attributes, "temperature": value},
                                   context=call.context)


def set_thermostat(hass: HomeAssistant, setpoint: float | None = 20.0, mode: str = "heat", **attrs: Any) -> None:
    hass.states.async_set(CLIMATE, mode, {"temperature": setpoint, "current_temperature": 20.3, "hvac_action": "idle",
                                         "min_temp": 7, "max_temp": 30, "target_temp_step": 0.5, **attrs})


def write(setpoint: float = 20.5, assumed: float | None = 20.0, now: datetime = T0) -> Decision:
    return Decision(time=now, action="write", setpoint=setpoint, assumed_setpoint=assumed,
                    reasons=(Reason(code="write", text=f"raises the setpoint to {setpoint}"),
                             Reason(code="plan_change", text="starts warming at 12:00 so the room feels 21 by 14:00")))


def _entry(**options: Any) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN, title="Heat Habits", data={"outdoor": "sensor.test_outdoor"},
        options={"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5, "open_meteo": False, **options},
        subentries_data=[ConfigSubentryData(
            data={"room_id": ROOM, "name": "Study", "climate": CLIMATE, "temperature_sources": ["sensor.study_air"]},
            subentry_type=SUBENTRY_ROOM, title="Study", unique_id=ROOM)])


@pytest.fixture
def thermostat(hass: HomeAssistant) -> Thermostat:
    return Thermostat(hass)


async def _setup(hass: HomeAssistant, freezer: FrozenDateTimeFactory, entry: MockConfigEntry | None = None, *,
                 auto: bool = True, grace_over: bool = True) -> HeatHabitsRuntime:
    freezer.move_to(T0 - timedelta(hours=2))
    hass.states.async_set("sensor.test_outdoor", "1.0")
    hass.states.async_set("sensor.study_air", "20.5")
    set_thermostat(hass)
    freezer.move_to(T0)
    entry = entry or _entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    runtime: HeatHabitsRuntime = entry.runtime_data
    if auto:
        await runtime.async_set_mode(ROOM, "auto", confirmed=True)
    if grace_over:
        runtime.writer.grace_until = T0 - timedelta(minutes=1)
    return runtime


async def _later(hass: HomeAssistant, freezer: FrozenDateTimeFactory, t: datetime) -> None:
    freezer.move_to(t)
    async_fire_time_changed(hass, t)
    await hass.async_block_till_done(wait_background_tasks=True)


# --- the write ---------------------------------------------------------------------------------


async def test_a_write_is_marked_logged_and_recorded(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat
) -> None:
    runtime = await _setup(hass, freezer)
    logbook: list[Event] = []
    hass.bus.async_listen("logbook_entry", logbook.append)
    with patch.object(runtime.engines[ROOM], "decide", return_value=write()):
        await runtime.async_decide(T0, [ROOM])
    await hass.async_block_till_done()

    (call,) = thermostat.calls
    assert call.data == {"entity_id": CLIMATE, "temperature": 20.5}
    assert call.context.parent_id == AUTO_PARENT_ID and call.context.user_id is None
    (record,) = runtime.engines[ROOM].write_log
    assert (record.time, record.value, record.context_id) == (T0, 20.5, call.context.id)
    # The thermostat's change reads as an automation (never a person, never a lesson).
    assert runtime.raw[CLIMATE][-1]["context"] == "automation"
    assert logbook[-1].data["message"] == (
        "Auto set the thermostat to 20.5 °C: starts warming at 12:00 so the room feels 21 by 14:00")
    # It reads back: no failure.
    await _later(hass, freezer, T0 + timedelta(seconds=READBACK_DELAY + 1))
    assert not runtime.store.room(ROOM).get("write_failures")


async def test_rounding_thermostat_reads_back_fine(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat
) -> None:
    runtime = await _setup(hass, freezer)
    thermostat.behaviour = "round"
    await runtime.writer.async_act(ROOM, write(20.5), T0)
    await _later(hass, freezer, T0 + timedelta(seconds=READBACK_DELAY + 1))
    assert hass.states.get(CLIMATE).attributes["temperature"] == 20.3
    assert not runtime.store.room(ROOM).get("write_failures")


async def test_a_coarse_step_thermostat_is_never_written(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat
) -> None:
    runtime = await _setup(hass, freezer)
    set_thermostat(hass, 20.0, target_temp_step=1.0)
    await runtime.writer.async_act(ROOM, write(21.0), T0)  # a whole degree: over the 0.5 K cap
    assert thermostat.calls == [] and runtime.writer.skips[ROOM][1] == "too_big"


# --- every re-check branch ---------------------------------------------------------------------


@pytest.mark.parametrize(("why", "arrange", "decision"), [
    ("mode", lambda rt, hass: rt.store.room(ROOM).update(mode="suggest"), write()),
    ("paused", lambda rt, hass: rt.store.data.hub.update(pause_auto=True), write()),
    ("startup", lambda rt, hass: setattr(rt.writer, "grace_until", T0 + timedelta(minutes=5)), write()),
    ("stopped", lambda rt, hass: rt.store.room(ROOM).update(writes_stopped={"why": "x", "config": "?"}), write()),
    ("unavailable", lambda rt, hass: hass.states.async_set(CLIMATE, "unavailable", {}), write()),
    ("hvac_mode", lambda rt, hass: set_thermostat(hass, 20.0, mode="off"), write()),
    ("hvac_mode", lambda rt, hass: set_thermostat(hass, 20.0, mode="heat_cool"), write()),
    ("hvac_mode", lambda rt, hass: set_thermostat(hass, 20.0, mode="cool"), write()),
    ("no_setpoint", lambda rt, hass: set_thermostat(hass, None), write()),
    ("changed", lambda rt, hass: set_thermostat(hass, 21.0), write()),            # a person changed it meanwhile
    ("no_value", lambda rt, hass: None, Decision(time=T0, action="write", setpoint=None, assumed_setpoint=20.0)),
    ("too_big", lambda rt, hass: None, write(21.0)),                               # more than 0.5 K
    ("limits", lambda rt, hass: set_thermostat(hass, 26.0), write(26.5, 26.0)),    # above the room's clamp
    ("limits", lambda rt, hass: set_thermostat(hass, 20.0, max_temp=20.0), write()),  # above the thermostat's max
    ("step", lambda rt, hass: None, write(20.3)),                                  # not on the thermostat's step
    ("spacing", lambda rt, hass: rt.engines[ROOM].record_write(T0 - timedelta(minutes=10), 20.0), write()),
    ("daily_cap", lambda rt, hass: [rt.engines[ROOM].record_write(T0.replace(hour=9) + timedelta(minutes=16 * k), 20.0)
                                    for k in range(8)], write()),
])
async def test_recheck_drops_the_write(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat, why: str, arrange, decision: Decision
) -> None:
    runtime = await _setup(hass, freezer)
    arrange(runtime, hass)
    await runtime.writer.async_act(ROOM, decision, T0)
    assert thermostat.calls == []
    assert runtime.writer.skips[ROOM][1] == why


async def test_only_write_decisions_write(hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat) -> None:
    runtime = await _setup(hass, freezer)
    for action in ("hold", "none"):
        await runtime.writer.async_act(ROOM, Decision(time=T0, action=action, setpoint=20.5, assumed_setpoint=20.0), T0)
    assert thermostat.calls == []


async def test_startup_grace_then_writes(hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat) -> None:
    runtime = await _setup(hass, freezer, grace_over=False)
    assert runtime.writer.grace_until >= T0 + timedelta(minutes=14)  # 15 min from the entry's setup
    with patch.object(runtime.engines[ROOM], "decide", return_value=write()):
        await runtime.async_decide(T0, [ROOM])
        assert thermostat.calls == [] and runtime.writer.skips[ROOM][1] == "startup"
        # The room is checked again when the grace ends, and then writes.
        end = runtime.writer.grace_until + timedelta(minutes=1)
        with patch.object(runtime.engines[ROOM], "decide", return_value=write(now=end)):
            await _later(hass, freezer, end)
    assert len(thermostat.calls) == 1


# --- pausing -------------------------------------------------------------------------------------


async def test_pause_switch(hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat) -> None:
    runtime = await _setup(hass, freezer)
    assert hass.states.get("switch.heat_habits_pause_auto").state == "off"
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.heat_habits_pause_auto"}, blocking=True)
    assert runtime.writer.paused() and hass.states.get("switch.heat_habits_pause_auto").state == "on"
    await runtime.writer.async_act(ROOM, write(), T0)
    assert thermostat.calls == [] and runtime.writer.skips[ROOM][1] == "paused"
    # The engine is told too (it writes nothing while paused).
    assert runtime.paused()
    # It survives a reload.
    assert await hass.config_entries.async_reload(runtime.entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    again: HeatHabitsRuntime = runtime.entry.runtime_data
    assert again.writer.pause_auto
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.heat_habits_pause_auto"}, blocking=True)
    assert not again.writer.paused()


async def test_pause_while_and_its_resume_grace(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat
) -> None:
    hass.states.async_set("select.away_mode", "home")
    runtime = await _setup(hass, freezer, _entry(pause_while_entity="select.away_mode",
                                                 pause_while_states=["Away", "vacation"]))
    assert not runtime.writer.paused()
    hass.states.async_set("select.away_mode", "away")  # matched case-insensitively
    await hass.async_block_till_done()
    assert runtime.writer.paused()
    await runtime.writer.async_act(ROOM, write(), T0)
    assert thermostat.calls == []
    # Back home: still paused for the grace, then writes resume.
    freezer.move_to(T0 + timedelta(minutes=1))
    hass.states.async_set("select.away_mode", "home")
    await hass.async_block_till_done()
    assert runtime.writer.paused(T0 + timedelta(minutes=10))
    assert runtime.writer.resume_at == T0 + timedelta(minutes=1) + RESUME_GRACE
    freezer.move_to(T0 + timedelta(minutes=10))
    await runtime.writer.async_act(ROOM, write(), T0 + timedelta(minutes=10))
    assert thermostat.calls == []
    after = runtime.writer.resume_at + timedelta(seconds=1)
    freezer.move_to(after)
    await runtime.writer.async_act(ROOM, write(now=after), after)
    assert len(thermostat.calls) == 1


# --- failures and the repair issue ---------------------------------------------------------------


async def test_three_failures_stop_writes_and_raise_an_issue_cleared_by_try_again(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat
) -> None:
    runtime = await _setup(hass, freezer)
    issues = ir.async_get(hass)
    thermostat.behaviour = "error"
    t = T0
    for k in range(3):
        freezer.move_to(t)
        await runtime.writer.async_act(ROOM, write(now=t), t)
        assert runtime.store.room(ROOM)["write_failures"] == k + 1
        t += timedelta(minutes=16)
    assert issues.async_get_issue(DOMAIN, issue_id(ROOM)) is not None
    assert runtime.store.room(ROOM)["writes_stopped"]
    # Stopped: no more attempts.
    freezer.move_to(t)
    await runtime.writer.async_act(ROOM, write(now=t), t)
    assert len(thermostat.calls) == 3 and runtime.writer.skips[ROOM][1] == "stopped"

    # "Try again" that fails again: still stopped, issue stays.
    t += timedelta(minutes=16)
    freezer.move_to(t)
    with patch.object(runtime.engines[ROOM], "decide", return_value=write(now=t)):
        await runtime.writer.async_retry(ROOM)
    assert len(thermostat.calls) == 4 and runtime.store.room(ROOM)["writes_stopped"]
    assert not runtime.store.room(ROOM).get("write_retry")
    # "Try again" that works: the issue clears once the thermostat reads back.
    thermostat.behaviour = "ok"
    t += timedelta(minutes=16)
    freezer.move_to(t)
    with patch.object(runtime.engines[ROOM], "decide", return_value=write(now=t)):
        await runtime.writer.async_retry(ROOM)
    assert len(thermostat.calls) == 5
    await _later(hass, freezer, t + timedelta(seconds=READBACK_DELAY + 1))
    assert issues.async_get_issue(DOMAIN, issue_id(ROOM)) is None
    assert not runtime.store.room(ROOM).get("writes_stopped") and not runtime.store.room(ROOM).get("write_failures")


async def test_no_read_back_counts_as_a_failure(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat
) -> None:
    runtime = await _setup(hass, freezer)
    thermostat.behaviour = "ignore"
    await runtime.writer.async_act(ROOM, write(), T0)
    assert len(thermostat.calls) == 1 and not runtime.store.room(ROOM).get("write_failures")
    await _later(hass, freezer, T0 + timedelta(seconds=READBACK_DELAY + 1))
    assert runtime.store.room(ROOM)["write_failures"] == 1


async def test_reconfiguring_the_room_clears_a_stop(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat
) -> None:
    runtime = await _setup(hass, freezer)
    thermostat.behaviour = "error"
    t = T0
    for _ in range(3):
        freezer.move_to(t)
        await runtime.writer.async_act(ROOM, write(now=t), t)
        t += timedelta(minutes=16)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id(ROOM)) is not None
    entry = runtime.entry
    sub = next(iter(entry.subentries.values()))
    hass.config_entries.async_update_subentry(entry, sub, data={**sub.data, "room_type": "bedroom"})
    await hass.async_block_till_done(wait_background_tasks=True)
    again: HeatHabitsRuntime = entry.runtime_data
    assert again is not runtime
    assert not again.store.room(ROOM).get("writes_stopped")
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id(ROOM)) is None


# --- unload and remove write nothing ---------------------------------------------------------------


async def test_unload_writes_nothing(hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat) -> None:
    runtime = await _setup(hass, freezer)
    thermostat.behaviour = "ignore"
    await runtime.writer.async_act(ROOM, write(), T0)  # a read-back is pending
    assert await hass.config_entries.async_unload(runtime.entry.entry_id)
    await hass.async_block_till_done()
    calls = len(thermostat.calls)
    freezer.move_to(T0 + timedelta(minutes=20))
    await runtime.writer.async_act(ROOM, write(now=T0 + timedelta(minutes=20)), T0 + timedelta(minutes=20))
    assert runtime.writer.skips[ROOM][1] == "unloaded"
    set_thermostat(hass, 21.0)  # a thermostat change after unload starts nothing
    await _later(hass, freezer, T0 + timedelta(hours=2))
    assert len(thermostat.calls) == calls
    assert not runtime.store.room(ROOM).get("write_failures")  # the pending read-back was cancelled


async def test_remove_deletes_issues_and_writes_nothing(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat
) -> None:
    runtime = await _setup(hass, freezer)
    thermostat.behaviour = "error"
    t = T0
    for _ in range(3):
        freezer.move_to(t)
        await runtime.writer.async_act(ROOM, write(now=t), t)
        t += timedelta(minutes=16)
    calls = len(thermostat.calls)
    assert await hass.config_entries.async_remove(runtime.entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id(ROOM)) is None
    await _later(hass, freezer, T0 + timedelta(hours=3))
    assert len(thermostat.calls) == calls


# --- choosing Auto ----------------------------------------------------------------------------------


async def test_auto_needs_a_confirmation_until_unlocked(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat
) -> None:
    runtime = await _setup(hass, freezer, auto=False)
    select = "select.study_heat_habits_mode"
    assert hass.states.get(select).attributes["options"] == ["off", "suggest", "auto"]
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call("select", "select_option", {"entity_id": select, "option": "auto"}, blocking=True)
    assert err.value.translation_key == "auto_needs_confirmation"
    assert runtime.mode(ROOM) == "suggest"

    with pytest.raises(AutoNeedsConfirmation):
        await runtime.async_set_mode(ROOM, "auto")
    await runtime.async_set_mode(ROOM, "auto", confirmed=True)  # the page's confirmation
    assert runtime.mode(ROOM) == "auto"
    # Confirmed once: the select may switch it back and forth from now on.
    await hass.services.async_call("select", "select_option", {"entity_id": select, "option": "suggest"}, blocking=True)
    await hass.services.async_call("select", "select_option", {"entity_id": select, "option": "auto"}, blocking=True)
    assert runtime.mode(ROOM) == "auto"
    # Leaving Auto leaves the thermostat as it is.
    await hass.services.async_call("select", "select_option", {"entity_id": select, "option": "suggest"}, blocking=True)
    assert thermostat.calls == [] and hass.states.get(CLIMATE).attributes["temperature"] == 20.0


async def test_auto_unlocked_by_agreement(hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat) -> None:
    runtime = await _setup(hass, freezer, auto=False)
    with patch.object(type(runtime), "auto_unlocked", return_value=True):
        await hass.services.async_call("select", "select_option",
                                       {"entity_id": "select.study_heat_habits_mode", "option": "auto"}, blocking=True)
    assert runtime.mode(ROOM) == "auto"


async def test_unknown_stored_mode_reads_as_suggest(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    runtime = await _setup(hass, freezer, auto=False)
    runtime.store.room(ROOM)["mode"] = "turbo"  # e.g. written by a newer version
    assert runtime.mode(ROOM) == "suggest"



# --- HH-42: the safety audit's fixes ------------------------------------------------------------


async def test_any_error_counts_and_the_write_is_logged_first(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat
) -> None:
    """1, 6: a non-HA error from the call counts as a failure; the write was logged before the
    call, at the real time (not the decision's)."""
    runtime = await _setup(hass, freezer)

    async def broken(call: ServiceCall) -> None:
        raise RuntimeError("integration bug")

    hass.services.async_register("climate", "set_temperature", broken)
    real = T0 + timedelta(seconds=3)
    freezer.move_to(real)
    await runtime.writer.async_act(ROOM, write(now=T0), T0)  # an hourly decision truncated to T0
    assert runtime.store.room(ROOM)["write_failures"] == 1
    (record,) = runtime.engines[ROOM].write_log
    assert record.time == real and record.value == 20.5  # kept: spacing and the cap count it
    assert record.confirmed is False  # its echo is recognised for 30 min (HH-43)


async def test_a_hung_call_times_out_and_the_read_back_decides(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat
) -> None:
    """1: a call that doesn't answer in time (``asyncio.timeout`` raises TimeoutError) isn't a
    definite failure: the device may still act, so the read-back decides."""
    runtime = await _setup(hass, freezer)

    async def slow(call: ServiceCall) -> None:
        state = hass.states.get(CLIMATE)
        hass.states.async_set(CLIMATE, "heat", {**state.attributes, "temperature": 20.5}, context=call.context)
        raise TimeoutError  # what asyncio.timeout(WRITE_TIMEOUT) raises around a hung call

    hass.services.async_register("climate", "set_temperature", slow)
    await runtime.writer.async_act(ROOM, write(), T0)
    assert not runtime.store.room(ROOM).get("write_failures")
    assert len(runtime.engines[ROOM].write_log) == 1
    await _later(hass, freezer, T0 + timedelta(seconds=READBACK_DELAY + 1))
    assert not runtime.store.room(ROOM).get("write_failures")  # the device did act


async def test_one_room_failing_to_act_doesnt_stop_its_checks(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat
) -> None:
    """1: an error while acting is caught per room; its next check is still scheduled."""
    runtime = await _setup(hass, freezer)
    with patch.object(runtime.engines[ROOM], "decide", return_value=write()), \
            patch.object(runtime.writer, "async_act", side_effect=RuntimeError("boom")):
        await runtime.async_decide(T0, [ROOM])
    assert ROOM in runtime._checks


@pytest.mark.parametrize("state", [None, "unavailable", "unknown"])
async def test_pause_while_fails_closed(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat, state: str | None
) -> None:
    """2: with a pause entity set, a missing / unavailable / unknown state pauses; only a known,
    non-matching state resumes (after the grace)."""
    if state is not None:
        hass.states.async_set("select.away_mode", state)
    runtime = await _setup(hass, freezer, _entry(pause_while_entity="select.away_mode", pause_while_states=["away"]))
    assert runtime.writer.paused()
    assert "can't say" in runtime.writer.pause_reason()
    await runtime.writer.async_act(ROOM, write(), T0)
    assert thermostat.calls == [] and runtime.writer.skips[ROOM][1] == "paused"
    hass.states.async_set("select.away_mode", "unavailable")
    await hass.async_block_till_done()
    assert runtime.writer.resume_at is None  # unavailable -> unavailable/unknown: no resume
    hass.states.async_set("select.away_mode", "home")
    await hass.async_block_till_done()
    assert runtime.writer.resume_at == T0 + RESUME_GRACE
    assert runtime.writer.paused(T0 + timedelta(minutes=5))
    assert not runtime.writer.paused(T0 + RESUME_GRACE + timedelta(seconds=1))


@pytest.mark.parametrize(("advice", "value", "live", "written"), [
    ("hold_back", 20.5, 20.0, False),   # no raise during a hold back
    ("hold_back", 19.5, 20.0, True),
    ("boost", 19.5, 20.0, False),       # no lowering during a boost
    ("boost", 20.5, 20.0, True),
    ("normal", 20.5, 20.0, True),
])
async def test_price_rule_at_write_time(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat,
    advice: str, value: float, live: float, written: bool
) -> None:
    """3: the price advice is read again just before writing."""
    entry = MockConfigEntry(
        domain=DOMAIN, title="Heat Habits", data={"outdoor": "sensor.test_outdoor", "price_advice": "sensor.advice"},
        options={"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5, "open_meteo": False},
        subentries_data=[ConfigSubentryData(
            data={"room_id": ROOM, "name": "Study", "climate": CLIMATE}, subentry_type=SUBENTRY_ROOM,
            title="Study", unique_id=ROOM)])
    hass.states.async_set("sensor.advice", "normal")
    runtime = await _setup(hass, freezer, entry)
    hass.states.async_set("sensor.advice", advice.replace("_", " ").title())
    await hass.async_block_till_done()
    await runtime.writer.async_act(ROOM, write(value, live), T0)
    assert (len(thermostat.calls) == 1) is written
    if not written:
        assert runtime.writer.skips[ROOM][1] == "price"


async def test_a_price_change_decides_soon(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """3: every room re-plans soon after the price advice changes."""
    entry = MockConfigEntry(
        domain=DOMAIN, title="Heat Habits", data={"outdoor": "sensor.test_outdoor", "price_advice": "sensor.advice"},
        options={"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5, "open_meteo": False},
        subentries_data=[ConfigSubentryData(
            data={"room_id": ROOM, "name": "Study", "climate": CLIMATE}, subentry_type=SUBENTRY_ROOM,
            title="Study", unique_id=ROOM)])
    hass.states.async_set("sensor.advice", "normal")
    runtime = await _setup(hass, freezer, entry, auto=False)
    hass.states.async_set("sensor.advice", "hold_back")
    await hass.async_block_till_done()
    assert ROOM in runtime._soon


async def test_the_issue_comes_back_after_a_restart(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat
) -> None:
    """4: a repair issue doesn't survive a restart by itself; it's raised again while the room's
    writes stay stopped."""
    runtime = await _setup(hass, freezer)
    thermostat.behaviour = "error"
    t = T0
    for _ in range(3):
        freezer.move_to(t)
        await runtime.writer.async_act(ROOM, write(now=t), t)
        t += timedelta(minutes=16)
    ir.async_delete_issue(hass, DOMAIN, issue_id(ROOM))  # what a restart does to it
    assert await hass.config_entries.async_reload(runtime.entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id(ROOM)) is not None


async def test_safety_state_is_saved_at_once(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat, hass_storage: dict[str, Any]
) -> None:
    """7: a pause change, a mode change and a write are saved at once (not after the debounce)."""
    from custom_components.heat_habits.storage import storage_key

    runtime = await _setup(hass, freezer)
    key = storage_key(runtime.entry.entry_id)
    assert hass_storage[key]["data"]["rooms"][ROOM]["mode"] == "auto"
    await runtime.writer.async_set_pause(True)
    assert hass_storage[key]["data"]["hub"]["pause_auto"] is True
    await runtime.writer.async_set_pause(False)
    await runtime.writer.async_act(ROOM, write(), T0)
    assert hass_storage[key]["data"]["rooms"][ROOM]["engine"]["write_log"]


async def test_someone_elses_change_is_no_write_failure(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat
) -> None:
    """8: a different setpoint at read-back isn't our failure when someone else changed it."""
    runtime = await _setup(hass, freezer)
    thermostat.behaviour = "ignore"
    await runtime.writer.async_act(ROOM, write(), T0)
    hass.states.async_set(CLIMATE, "heat", {**hass.states.get(CLIMATE).attributes, "temperature": 22.0},
                          context=Context(user_id="person1"))
    await _later(hass, freezer, T0 + timedelta(seconds=READBACK_DELAY + 1))
    assert not runtime.store.room(ROOM).get("write_failures")


async def test_try_again_lasts_one_decision(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, thermostat: Thermostat
) -> None:
    """9: the Try again flag is cleared after the next decision even when it writes nothing."""
    runtime = await _setup(hass, freezer)
    runtime.store.room(ROOM)["writes_stopped"] = {"why": "x", "config": "?"}
    with patch.object(runtime.engines[ROOM], "decide",
                      return_value=Decision(time=T0, action="none", assumed_setpoint=20.0)):
        await runtime.writer.async_retry(ROOM)
    assert "write_retry" not in runtime.store.room(ROOM)
    await runtime.writer.async_act(ROOM, write(), T0)
    assert thermostat.calls == [] and runtime.writer.skips[ROOM][1] == "stopped"


async def test_pause_switch_id_comes_from_its_name(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """10: the switch's entity id isn't hard-coded: the hub device's name and the switch's name make it."""
    from homeassistant.helpers import entity_registry as er

    runtime = await _setup(hass, freezer, auto=False)
    entry = er.async_get(hass).async_get(
        er.async_get(hass).async_get_entity_id("switch", DOMAIN, f"{runtime.entry.entry_id}_pause_auto"))
    assert entry.entity_id == "switch.heat_habits_pause_auto"
    assert entry.has_entity_name and entry.translation_key == "pause_auto"
