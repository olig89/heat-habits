"""Auto's writes to the real thermostats (HH-37): the HA side of ``docs/v0.2-plan.md``'s
"Writing safely" and "Working with other systems".

The engine decides (``RoomEngine.decide``, under its own hard limits); this module re-checks
everything just before writing and writes nothing unless all of it holds:

- the room is in Auto, Auto isn't paused (the Pause Auto switch, "Pause Auto while…", the 15 min
  after "Pause Auto while…" stops matching), the 15 min after Home Assistant started or the
  entry loaded are over, and the room's writes haven't been stopped after failures;
- the thermostat is available, in ``heat``, has a setpoint, and that setpoint is still the one
  the decision assumed;
- the value is at most 0.5 K from it, within the room's clamps and the thermostat's own
  min/max, on the thermostat's step, at least 15 min after the last write and within 8 writes
  today (the engine's limits, checked again here).

A write is ``climate.set_temperature`` with a context whose ``parent_id`` is Heat Habits' fixed
id, so the classifier (and recorder history) sees it as an automation. It goes into the engine's
write log, and the logbook says what and why. A write that errors, or doesn't read back within
``READBACK_DELAY``, counts as a failure; three in a row stop that room's writes and raise a
repair issue, which clears on the next success the user asks for ("Try again") or when the
room is reconfigured.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Context, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util

from .const import AUTO_PARENT_ID, CONF_PAUSE_WHILE_ENTITY, CONF_PAUSE_WHILE_STATES, DOMAIN

GONE = (STATE_UNAVAILABLE, STATE_UNKNOWN)
from .core.auto import MAX_STEP, MAX_WRITES_PER_DAY, ROUND_TOL, WRITE_SPACING, writes_today
from .core.engine import Decision
from .core.types import RoomConfig

if TYPE_CHECKING:
    from .runtime import HeatHabitsRuntime

_LOGGER = logging.getLogger(__name__)

STARTUP_GRACE = timedelta(minutes=15)
RESUME_GRACE = timedelta(minutes=15)
READBACK_DELAY = 90  # seconds for a thermostat (often a cloud one) to show the new setpoint
WRITE_TIMEOUT = 30   # seconds a set_temperature call may take; a hung call never holds the runtime's lock longer
MAX_FAILURES = 3
EPS = 1e-6


def issue_id(room_id: str) -> str:
    return f"writes_failed_{room_id}"


def config_hash(data: Any) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:16]


class AutoWriter:
    """Pausing, grace periods, the pre-write re-check, the write and its failures."""

    def __init__(self, runtime: HeatHabitsRuntime) -> None:
        self.rt = runtime
        self.hass: HomeAssistant = runtime.hass
        options = runtime.entry.options
        self.pause_entity: str | None = options.get(CONF_PAUSE_WHILE_ENTITY) or None
        self.pause_states: tuple[str, ...] = tuple(
            s.strip().lower() for s in options.get(CONF_PAUSE_WHILE_STATES) or () if str(s).strip())
        self.grace_until: datetime = dt_util.utcnow() + STARTUP_GRACE
        self.resume_at: datetime | None = None
        self.skips: dict[str, tuple[datetime, str]] = {}   # room -> (when, why) the last write was dropped
        self._readbacks: dict[str, CALLBACK_TYPE] = {}
        self._interfered: set[str] = set()   # rooms whose thermostat someone else changed since our write
        self._unsubs: list[CALLBACK_TYPE] = []

    # --- lifecycle -----------------------------------------------------------------------

    @callback
    def async_start(self) -> None:
        """Watch the "Pause Auto while…" entity and the price advice; clear stops whose room was
        reconfigured, and raise the repair issue again for every room whose writes stay stopped
        (an issue doesn't survive a restart by itself)."""
        if self.pause_entity:
            self._unsubs.append(async_track_state_change_event(self.hass, [self.pause_entity], self._on_pause_entity))
        if self.rt.hub.price_advice:
            self._unsubs.append(async_track_state_change_event(self.hass, [self.rt.hub.price_advice], self._on_price))
        for room_id in self.rt.rooms:
            stopped = self.rt.store.room(room_id).get("writes_stopped")
            if not stopped:
                continue
            if stopped.get("config") != config_hash(self._room_data(room_id)):
                self._clear_failures(room_id)  # the room was reconfigured: writes may resume
            else:
                self._raise_issue(room_id, stopped.get("why") or "")

    @callback
    def async_stop(self) -> None:
        for unsub in [*self._unsubs, *self._readbacks.values()]:
            unsub()
        self._unsubs.clear()
        self._readbacks.clear()

    def _room_data(self, room_id: str) -> dict[str, Any]:
        sub = next((s for s in self.rt.entry.subentries.values() if s.unique_id == room_id), None)
        return dict(sub.data) if sub else {}

    # --- pausing ---------------------------------------------------------------------------

    @property
    def pause_auto(self) -> bool:
        """The Pause Auto switch."""
        return bool(self.rt.store.data.hub.get("pause_auto"))

    def _pausing(self, state: State | None) -> bool:
        """With a "Pause Auto while…" entity set: a missing, unavailable or unknown state pauses
        (it fails closed); a known state pauses when it's one of the configured states."""
        if state is None or state.state in GONE:
            return True
        return state.state.strip().lower() in self.pause_states

    def pause_while_matches(self) -> bool:
        if not self.pause_entity or not self.pause_states:
            return False
        return self._pausing(self.hass.states.get(self.pause_entity))

    def paused(self, now: datetime | None = None) -> bool:
        """Auto writes nothing anywhere: the switch, "Pause Auto while…", or its resume grace."""
        now = now or dt_util.utcnow()
        return (self.pause_auto or self.pause_while_matches()
                or (self.resume_at is not None and now < self.resume_at))

    def pause_reason(self, now: datetime | None = None) -> str | None:
        now = now or dt_util.utcnow()
        if self.pause_auto:
            return "Pause Auto is on"
        if self.pause_while_matches():
            state = self.hass.states.get(self.pause_entity)
            if state is None or state.state in GONE:
                return f"paused: {self.pause_entity} is {'missing' if state is None else state.state}, so it can't say"
            return f"paused while {self.pause_entity} is {state.state}"
        if self.resume_at is not None and now < self.resume_at:
            return f"resuming at {dt_util.as_local(self.resume_at):%H:%M}"
        return None

    @callback
    def _on_pause_entity(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]

        if not self.pause_states:
            return

        if self._pausing(old) and not self._pausing(new):  # only a known, non-matching state resumes
            # Stopped matching: rooms resume after a grace (the other system's setpoints stay).
            self.resume_at = dt_util.utcnow() + RESUME_GRACE
            self.rt.schedule_all(self.resume_at)
        self.rt.notify()

    @callback
    def _on_price(self, event: Event[EventStateChangedData]) -> None:
        """The price advice changed: every room re-plans soon (no raise in hold back, no lower in boost)."""
        for room_id in self.rt.rooms:
            self.rt.decide_soon(room_id)

    async def async_set_pause(self, on: bool) -> None:
        self.rt.store.data.hub["pause_auto"] = bool(on)
        await self.rt.store.async_save()  # safety state: saved at once, not debounced
        self.rt.notify()
        if not on:
            await self.rt.async_decide()

    # --- the write -----------------------------------------------------------------------

    def recheck(self, room_id: str, decision: Decision, now: datetime) -> str | None:
        """Why the write must not happen now, or None when everything holds."""
        rt = self.rt
        room: RoomConfig = rt.rooms[room_id]
        if rt.closed:
            return "unloaded"
        if rt.mode(room_id) != "auto":
            return "mode"
        if self.paused(now):
            return "paused"
        if now < self.grace_until:
            return "startup"
        stored = rt.store.room(room_id)
        if stored.get("writes_stopped") and not stored.get("write_retry"):
            return "stopped"
        state = self.hass.states.get(room.climate)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return "unavailable"
        if state.state != "heat":
            return "hvac_mode"
        live = _num(state.attributes.get("temperature"))
        if live is None:
            return "no_setpoint"
        if decision.assumed_setpoint is None or abs(live - decision.assumed_setpoint) > EPS:
            return "changed"
        value = decision.setpoint
        if value is None:
            return "no_value"
        if abs(value - live) > MAX_STEP + EPS:
            return "too_big"
        price = rt.price_now()
        if (price == "hold_back" and value > live + EPS) or (price == "boost" and value < live - EPS):
            return "price"
        lo = max(room.clamp_min, _num(state.attributes.get("min_temp")) or room.clamp_min)
        hi = min(room.clamp_max, _num(state.attributes.get("max_temp")) or room.clamp_max)
        if value < lo - EPS or value > hi + EPS:
            return "limits"
        step = _num(state.attributes.get("target_temp_step"))
        if step and abs(value / step - round(value / step)) > 1e-4:
            return "step"
        log = rt.engines[room_id].write_log
        if log and now - max(w.time for w in log) < WRITE_SPACING:
            return "spacing"
        if writes_today(log, now, rt.hub.tz) >= MAX_WRITES_PER_DAY:
            return "daily_cap"
        return None

    async def async_act(self, room_id: str, decision: Decision, now: datetime | None = None) -> datetime | None:
        """Write the decision's setpoint if (and only if) every re-check holds. Returns when to
        check the room again because of the writer (a grace period ending), if earlier.

        Time checks (graces, spacing, the daily cap) and the write log use the real time now, not
        the decision's (an hourly decision's time is truncated to the hour). "Try again" allows
        this one decision only, whether or not it writes."""
        now = dt_util.utcnow()
        stored = self.rt.store.room(room_id)
        try:
            if decision.action != "write":
                return None
            if (why := self.recheck(room_id, decision, now)) is not None:
                self.skips[room_id] = (now, why)
                _LOGGER.debug("Not writing %s for %s: %s", decision.setpoint, room_id, why)
                if why == "startup":
                    return self.grace_until
                if why == "paused" and self.resume_at is not None and now < self.resume_at:
                    return self.resume_at
                return None
            await self._async_write(room_id, decision, now)
            return None
        finally:
            stored.pop("write_retry", None)

    async def _async_write(self, room_id: str, decision: Decision, now: datetime) -> None:
        rt = self.rt
        room = rt.rooms[room_id]
        value = float(decision.setpoint)
        context = Context(parent_id=AUTO_PARENT_ID)
        # Logged before the call: spacing, the daily cap and echo recognition hold even when the
        # call times out after the device acted. Unconfirmed (not read back yet), so the engine
        # recognises its echo for 30 min, not 10, for slow thermostats (HH-43). A record isn't
        # removed after a definite failure: that only makes spacing and the cap stricter.
        rt.engines[room_id].record_write(now, value, context_id=context.id, confirmed=False)
        rt.store.room(room_id)["engine"] = rt.engines[room_id].to_dict()
        self._interfered.discard(room_id)
        try:
            async with asyncio.timeout(WRITE_TIMEOUT):
                await self.hass.services.async_call(
                    "climate", "set_temperature", {"entity_id": room.climate, "temperature": value},
                    blocking=True, context=context)
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            # Not a definite failure: the device may still act. The read-back decides.
            _LOGGER.warning("Auto's write for %s didn't answer within %s s", room.name, WRITE_TIMEOUT)
        except Exception as err:  # noqa: BLE001 - any error from the call counts as a failure
            self._failed(room_id, f"the thermostat refused it: {err}")
            await rt.store.async_save()
            return
        self.skips.pop(room_id, None)
        why = next((r.text for r in decision.reasons if r.code != "write"), None)
        text = f"Auto set the thermostat to {value:.1f} °C" + (f": {why}" if why else "")
        rt.log_write(room, text, context)
        self._expect(room_id, value)
        await rt.store.async_save()  # safety state: saved at once

    def _expect(self, room_id: str, value: float) -> None:
        """Check the thermostat shows the written value (or its rounding) a little later."""
        if (old := self._readbacks.pop(room_id, None)) is not None:
            old()
        climate = self.rt.rooms[room_id].climate

        @callback
        def _check(_now: datetime) -> None:
            self._readbacks.pop(room_id, None)
            if self.rt.closed:
                return
            state = self.hass.states.get(climate)
            live = _num(state.attributes.get("temperature")) if state else None
            step = _num(state.attributes.get("target_temp_step")) if state else None
            tol = max((step or 0.5) / 2.0, ROUND_TOL) + EPS
            if live is not None and abs(live - value) <= tol:
                self._succeeded(room_id)
            elif room_id in self._interfered:
                # Someone (or something) else changed the thermostat meanwhile: not our failure.
                _LOGGER.debug("Read-back for %s skipped: the setpoint was changed by someone else", room_id)
            else:
                self._failed(room_id, f"the thermostat shows {live} instead of {value:.1f}")
            self._interfered.discard(room_id)

        self._readbacks[room_id] = async_call_later(self.hass, READBACK_DELAY, _check)

    @callback
    def on_thermostat_change(self, room_id: str, new: State | None) -> None:
        """A room's thermostat changed: note when it wasn't our write (another context)."""
        if room_id in self._readbacks and new is not None and new.context.parent_id != AUTO_PARENT_ID:
            self._interfered.add(room_id)

    # --- failures --------------------------------------------------------------------------

    def _failed(self, room_id: str, why: str) -> None:
        stored = self.rt.store.room(room_id)
        stored["write_failures"] = int(stored.get("write_failures", 0)) + 1
        stored.pop("write_retry", None)
        self.skips[room_id] = (dt_util.utcnow(), "failed")
        _LOGGER.warning("Auto's write for %s failed (%s of %s): %s", self.rt.rooms[room_id].name,
                        stored["write_failures"], MAX_FAILURES, why)
        if stored["write_failures"] >= MAX_FAILURES and not stored.get("writes_stopped"):
            stored["writes_stopped"] = {"since": dt_util.utcnow().isoformat(), "why": why,
                                        "config": config_hash(self._room_data(room_id))}
            self._raise_issue(room_id, why)
        self.rt.store.schedule_save()
        self.rt.notify()

    def _raise_issue(self, room_id: str, why: str) -> None:
        ir.async_create_issue(
            self.hass, DOMAIN, issue_id(room_id), is_fixable=False, severity=ir.IssueSeverity.WARNING,
            translation_key="writes_failed",
            translation_placeholders={"room": self.rt.rooms[room_id].name, "why": why})

    def _succeeded(self, room_id: str) -> None:
        stored = self.rt.store.room(room_id)
        if stored.get("write_failures") or stored.get("writes_stopped") or stored.get("write_retry"):
            self._clear_failures(room_id)
            self.rt.store.schedule_save()
            self.rt.notify()

    def _clear_failures(self, room_id: str) -> None:
        stored = self.rt.store.room(room_id)
        for key in ("write_failures", "writes_stopped", "write_retry"):
            stored.pop(key, None)
        ir.async_delete_issue(self.hass, DOMAIN, issue_id(room_id))

    async def async_retry(self, room_id: str) -> None:
        """"Try again": allow one attempt; its success clears the issue and resumes writes."""
        stored = self.rt.store.room(room_id)
        if stored.get("writes_stopped"):
            stored["write_retry"] = True
        await self.rt.async_decide(None, [room_id])


def _num(v: Any) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None
