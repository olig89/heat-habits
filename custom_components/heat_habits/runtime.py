"""The hub's runtime (coordinator): its rooms' engines, their history and the store.

- Start-up (HH-12): load engines from the store, read the recorder, fit new rooms on it.
- Live (HH-13): every state change of a used entity becomes a raw row (a thermostat's with its
  source from the event's context: app, wall or automation); hourly each room's
  ``hourly_step`` runs, nightly its ``nightly_refit``, both in executor jobs and one at a time;
  the 15-min history is topped up and the store saved (debounced).

The engines hold all the logic (``core/engine.py``); this only feeds them.

History for a room is built from snapshot rows (``core/api.md``): stored 15-min quarters for what
the recorder no longer has, then raw rows (from the recorder at start-up, live afterwards), all
through ``snapshot.build_snapshot``.

Every ``now`` handed to ``core`` is UTC: ``core`` adds and subtracts timedeltas, which on a
``zoneinfo`` local time step by wall clock and drift by an hour across a DST change. ``core``
reads local time itself from ``HubConfig.tz``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, Context, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_utc_time,
    async_track_state_change_event,
    async_track_time_change,
    async_track_utc_time_change,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .configs import hub_config, neighbour_areas, room_configs, used_entities
from .graph import past_series
from .const import CONF_OPEN_METEO, DEFAULT_OPEN_METEO, DOMAIN, SIGNAL_CHANGED
from .core.engine import Decision, RoomEngine
from .core.leak import leak_flags
from .core.series import classify_context
from .core.snapshot import Snapshot, build_snapshot
from .core.types import ComfortReport, Feeling, HubConfig, Lesson, RoomConfig, RoomHistory, RoomState, SunInputs
from .recorder_adapter import Bootstrap, async_read_rows, state_to_row
from .storage import KEEP, HabitsStore
from .sunshine import Sunshine
from .weather_forecast import WeatherForecast
from .writer import AutoWriter

_LOGGER = logging.getLogger(__name__)

Rows = dict[str, list[dict[str, Any]]]
HOLD = timedelta(seconds=1)
STEP_SPAN = timedelta(days=15)  # an hourly step's history: 24 h + lag, and 14 days for agreement and the default
RAW_KEEP = STEP_SPAN            # raw rows kept in memory; older history is in the 15-min store
NIGHTLY = {"hour": 3, "minute": 30, "second": 0}  # local time
MODE_OFF = "off"
MODE_SUGGEST = "suggest"
MODE_AUTO = "auto"
MODES = (MODE_OFF, MODE_SUGGEST, MODE_AUTO)
AUTO_UNLOCK_AGREEMENT = 0.8   # Auto unlocks on its own at 80 % agreement…
AUTO_UNLOCK_N = 10            # …over at least 10 manual changes in 14 days (else it needs a confirmation)


class AutoNeedsConfirmation(Exception):
    """Auto was asked for without the confirmation it needs (its suggestions haven't matched yet)."""
# Decisions (HH-36): after every step, at each room's next_check, and soon after its thermostat's
# setpoint or mode changes (debounced: a change often arrives as several state writes).
DECIDE_DEBOUNCE = 30          # seconds
DECIDE_MIN_GAP = timedelta(minutes=1)
DECIDE_FALLBACK = timedelta(hours=1)  # no next_check: the hourly step decides anyway
FORECAST_AHEAD = timedelta(hours=6)   # a source with less forecast than this ahead counts as none
PRICE_ADVICE = ("hold_back", "boost", "normal")


def price_now(state: State | None) -> str | None:
    """The price advice sensor's state as the planner reads it: hold_back, boost, normal or None."""
    if state is None:
        return None
    text = state.state.strip().lower().replace("-", "_").replace(" ", "_")
    return text if text in PRICE_ADVICE else None


def thermostat_limits(state: State | None) -> tuple[float | None, float | None, float | None]:
    """The thermostat's own min_temp, max_temp and target_temp_step (any may be None)."""
    if state is None:
        return None, None, None

    def num(key: str) -> float | None:
        try:
            v = state.attributes.get(key)
            return None if v is None else float(v)
        except (TypeError, ValueError):
            return None

    return num("min_temp"), num("max_temp"), num("target_temp_step")


def has_forecast(inputs: SunInputs | None, now: datetime) -> bool:
    pts = inputs.t_out.points if inputs is not None else ()
    return bool(pts) and pts[-1][0] >= now + FORECAST_AHEAD


def _time(row: Mapping[str, Any]) -> datetime:
    t = row["time"]
    return t if isinstance(t, datetime) else datetime.fromisoformat(t)


def merge_rows(stored: Mapping[str, Sequence[dict[str, Any]]],
               fresh: Mapping[str, Sequence[dict[str, Any]]]) -> Rows:
    """Per entity: the stored rows before its first fresh row, then the fresh rows."""
    out: Rows = {}
    for entity_id in set(stored) | set(fresh):
        new = list(fresh.get(entity_id, ()))
        cut = _time(new[0]) if new else None
        old = [r for r in stored.get(entity_id, ()) if cut is None or _time(r) < cut]
        out[entity_id] = old + new
    return out


def trim_rows(rows: list[dict[str, Any]], before: datetime) -> list[dict[str, Any]]:
    """Rows from ``before`` on, plus the one in force at ``before``."""
    i = 0
    while i + 1 < len(rows) and _time(rows[i + 1]) <= before:
        i += 1
    return rows[i:]


def live_row(entity_id: str, state: State | None, time: datetime) -> dict[str, Any]:
    """A state-change event's new state as a snapshot row. A thermostat's carries its source,
    classified from the event's context (``series.classify_context``)."""
    if state is None:  # the entity was removed
        return {"time": time, "state": "unavailable"}
    row = state_to_row(entity_id, state)
    if entity_id.startswith("climate."):
        ctx = state.context
        row["context"] = classify_context(user_id=ctx.user_id, parent_id=ctx.parent_id).value
        row["user_id"] = ctx.user_id
    return row


def _setpoint_or_mode_changed(old: State | None, new: State | None) -> bool:
    """A thermostat change that matters to a plan: its setpoint, its mode, or it (un)available.
    Not the heating going on and off or the reading moving (they change all the time)."""
    if old is None or new is None:
        return True
    return old.state != new.state or old.attributes.get("temperature") != new.attributes.get("temperature")


class HeatHabitsRuntime:
    """One hub entry's rooms, engines, live history and store."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.store = HabitsStore(hass, entry.entry_id)
        self.hub: HubConfig = hub_config(hass, entry)
        self.rooms: dict[str, RoomConfig] = {r.room_id: r for r in room_configs(entry)}
        self.areas: dict[str, tuple[str, ...]] = neighbour_areas(hass, self.hub, self.rooms.values())
        self.entities: set[str] = used_entities(self.hub, self.rooms.values(), self.areas)
        self.engines: dict[str, RoomEngine] = {}
        self.states: dict[str, RoomState | None] = {}
        self.raw: Rows = {}  # recent raw rows per entity (recorder at start-up, then live)
        self.bootstrap: dict[str, Any] = {}
        self.bootstrapped = False
        self.coordinator: DataUpdateCoordinator[dict[str, RoomState | None]] = DataUpdateCoordinator(
            hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=None)
        self.lesson_listeners: list[Callable[[RoomConfig, tuple[Lesson, ...]], None]] = []
        self._logged: set[tuple[str, datetime]] = set()  # lessons already passed to the listeners
        self.report_listeners: list[Callable[[RoomConfig, ComfortReport], None]] = []
        self._live: Rows = {}  # changes seen before the recorder has been read
        self._lock = asyncio.Lock()
        self._unsubs: list[CALLBACK_TYPE] = []
        self._closed = False
        self.sunshine = Sunshine(hass, enabled=entry.options.get(CONF_OPEN_METEO, DEFAULT_OPEN_METEO))
        self.weather = WeatherForecast(hass, self.hub.weather)
        self.decisions: dict[str, Decision] = {}
        self.leaks: dict[str, dict[str, Any]] = {}     # room -> LeakFlag.to_dict() (HH-39)
        self._checks: dict[str, CALLBACK_TYPE] = {}   # room -> its scheduled next_check
        self._soon: dict[str, CALLBACK_TYPE] = {}     # room -> a debounced decide after a thermostat change
        self._climates: dict[str, str] = {r.climate: r.room_id for r in self.rooms.values()}
        self._sun: SunInputs | None = None            # the hub's sun inputs for the jobs running now
        self.write_listeners: list[Callable[[RoomConfig, str, Context], None]] = []
        self.writer = AutoWriter(self)

    @property
    def duty_entities(self) -> set[str]:
        return {r.heating_state for r in self.rooms.values() if r.heating_state}

    # --- loading and unloading -----------------------------------------------------------

    async def async_load(self) -> None:
        """Load the store, forget removed rooms, restore engines, start listening for changes."""
        await self.store.async_load()
        self.sunshine = Sunshine(self.hass, enabled=self.sunshine.enabled, stored=self.store.data.sun)
        changed = self.store.prune(set(self.rooms), self.entities)
        if not self.sunshine.enabled and self.store.data.sun is not None:
            self.store.data.sun = None  # turned off: what was fetched goes
            changed = True
        if changed:
            await self.store.async_save()
        self.writer.async_start()
        for room_id, room in self.rooms.items():
            saved = self.store.room(room_id).get("engine")
            engine = None
            if saved:
                try:
                    engine = RoomEngine.from_dict(saved, room=room, hub=self.hub)
                except (ValueError, KeyError, TypeError):
                    _LOGGER.exception("Could not restore what %s learnt; starting it afresh", room.name)
            self.store.room(room_id).pop("trace", None)  # v0.2.0's own trace: the graph computes the past now
            self.engines[room_id] = engine or RoomEngine(room, self.hub)
            self.states[room_id] = self.engines[room_id].last_state if self.learning(room_id) else None
            self._logged.update((room_id, x.time) for x in self.engines[room_id].lessons)
        self.update_leaks()  # from the fits restored with the engines
        if self.entities:
            self._unsubs.append(async_track_state_change_event(self.hass, sorted(self.entities), self._on_change))

    def is_new(self, room_id: str) -> bool:
        return "bootstrapped" not in self.store.room(room_id)

    # --- modes, reports, reset (HH-14) ---------------------------------------------------

    @property
    def closed(self) -> bool:
        return self._closed

    def mode(self, room_id: str) -> str:
        """The room's mode. An unknown stored mode (e.g. after a downgrade) reads as Suggest."""
        mode = self.store.room(room_id).get("mode", MODE_SUGGEST)
        return mode if mode in MODES else MODE_SUGGEST

    def auto_unlocked(self, room_id: str) -> bool:
        """Its suggestions have matched what people set: >= 80 % of >= 10 changes in 14 days."""
        s = self.states.get(room_id)
        return bool(s and s.agreement is not None and s.agreement >= AUTO_UNLOCK_AGREEMENT
                    and s.agreement_n >= AUTO_UNLOCK_N)

    def auto_allowed(self, room_id: str) -> bool:
        """Auto may be chosen without asking: unlocked, or confirmed once for this room."""
        return self.auto_unlocked(room_id) or bool(self.store.room(room_id).get("auto_confirmed"))

    def learning(self, room_id: str) -> bool:
        return self.mode(room_id) != MODE_OFF

    async def async_set_mode(self, room_id: str, mode: str, *, confirmed: bool = False) -> None:
        """Off: the room stops learning and shows nothing. Back on: what changed while it was off
        is never learnt, and it steps at once. Auto needs ``confirmed`` until it unlocks on
        agreement; leaving Auto leaves the thermostat where it is."""
        if mode not in MODES:
            raise ValueError(mode)
        if mode == MODE_AUTO and not self.auto_allowed(room_id):
            if not confirmed:
                raise AutoNeedsConfirmation(room_id)
        if mode == MODE_AUTO and confirmed:
            self.store.room(room_id)["auto_confirmed"] = True
        old = self.mode(room_id)
        if mode == old:
            return
        now = dt_util.utcnow()
        self.store.room(room_id)["mode"] = mode
        await self.store.async_save()  # safety state: saved at once, not debounced
        if mode == MODE_OFF:
            self.states[room_id] = None
            self.store.schedule_save()
            self._publish()
            return
        if old == MODE_OFF:
            self.engines[room_id].skip_changes(now)
            await self.async_step(now, [room_id])
            return
        self.store.schedule_save()
        await self.async_decide(now, [room_id])

    async def async_report(self, room_id: str, feeling: Feeling, *, start: datetime | None = None,
                           end: datetime | None = None, user_id: str | None = None,
                           now: datetime | None = None) -> ComfortReport:
        """A comfort report, now or for a past stretch; it applies at the step taken right away."""
        now = now or dt_util.utcnow()
        report = ComfortReport(room_id=room_id, feeling=feeling, made_at=now, start=start, end=end, user_id=user_id)
        self.engines[room_id].add_report(report)
        for listener in self.report_listeners:
            listener(self.rooms[room_id], report)
        await self.async_step(now, [room_id])
        return report

    async def async_reset(self, room_id: str) -> None:
        """Forget what the room learnt (lessons, reports, preferences); the physics stays."""
        async with self._lock:
            self.engines[room_id].reset()
        await self.async_step(None, [room_id])

    async def async_shutdown(self) -> None:
        """Stop listening and the schedules, let a running step finish, save."""
        self._closed = True
        self.writer.async_stop()
        for unsub in [*self._unsubs, *self._checks.values(), *self._soon.values()]:
            unsub()
        self._unsubs.clear()
        self._checks.clear()
        self._soon.clear()
        async with self._lock:
            await self.store.async_save()

    # --- live ----------------------------------------------------------------------------

    @callback
    def _on_change(self, event: Event[EventStateChangedData]) -> None:
        entity_id = event.data["entity_id"]
        new = event.data["new_state"]
        row = live_row(entity_id, new, new.last_updated if new else event.time_fired)
        target = self.raw if self.bootstrapped else self._live
        target.setdefault(entity_id, []).append(row)
        room_id = self._climates.get(entity_id)
        if room_id is not None:
            self.writer.on_thermostat_change(room_id, new)
        if room_id is not None and self.bootstrapped and _setpoint_or_mode_changed(event.data["old_state"], new):
            self._decide_soon(room_id)

    @callback
    def _decide_soon(self, room_id: str) -> None:
        """Decide for the room shortly (the thermostat's setpoint or mode changed)."""
        if self._closed or room_id in self._soon:
            return

        async def _run(_now: datetime) -> None:
            self._soon.pop(room_id, None)
            await self.async_decide(None, [room_id])

        self._soon[room_id] = async_call_later(self.hass, DECIDE_DEBOUNCE, _run)

    def _merge_live(self) -> None:
        """After what the recorder returned: each entity's current state (if newer; the recorder
        may be off or exclude it), then the changes seen while it was being read."""
        for entity_id in self.entities:
            if (state := self.hass.states.get(entity_id)) is not None:
                self._live.setdefault(entity_id, []).insert(0, live_row(entity_id, state, state.last_updated))
        for entity_id, rows in self._live.items():
            have = self.raw.setdefault(entity_id, [])
            for r in sorted(rows, key=_time):
                if not have or _time(r) > _time(have[-1]):
                    have.append(r)
        self._live = {}

    def _trim_raw(self, before: datetime) -> None:
        self.raw = {e: trim_rows(rows, before) for e, rows in self.raw.items()}

    # --- history -------------------------------------------------------------------------

    async def async_read_recorder(self, now: datetime) -> Bootstrap:
        """Raw rows for every entity from the recorder (what it still has of the last 90 days)."""
        boot = await async_read_rows(self.hass, self.entities, now - KEEP, now)
        self.raw = {e: list(r) for e, r in boot.rows.items()}
        self.bootstrap = {
            "at": now.isoformat(),
            "found_nothing": boot.found_nothing,
            "reason": boot.reason,
            "missing": list(boot.missing),
        }
        if boot.found_nothing:
            _LOGGER.warning(
                "Bootstrap found nothing in the recorder (%s): Heat Habits starts learning from now. "
                "Is the recorder on, and does it record the rooms' thermostats and sensors?", boot.reason)
        return boot

    def snapshot(self, now: datetime, span: timedelta = KEEP) -> Snapshot:
        """Everything known from ``now - span`` to ``now``: stored quarters, then raw rows."""
        start = now - span
        rows = merge_rows(self.store.rows(self.entities), self.raw)
        rows = {e: trim_rows([r for r in rs if _time(r) <= now], start) for e, rs in rows.items()}
        # Values hold until the snapshot's end: it ends just after now, so the readings at now are known.
        return build_snapshot(self.hub, list(self.rooms.values()), rows, areas=self.areas, start=start,
                              end=now + HOLD)

    def sun_inputs(self, now: datetime) -> SunInputs | None:
        """The hub's sun and outdoor forecast: Open-Meteo's, with the weather entity's hourly
        forecast as ``t_out`` when Open-Meteo has no forecast ahead (off, or failing)."""
        sun = self.sunshine.history_inputs
        if has_forecast(sun, now) or self.weather.t_out is None:
            return sun
        if sun is None:
            return SunInputs(source="weather", t_out=self.weather.t_out)
        return dataclasses.replace(sun, t_out=self.weather.t_out)

    async def _async_refresh_inputs(self, now: datetime, *, full: bool = False) -> None:
        """Open-Meteo when due; the weather entity's forecast when Open-Meteo gives none ahead."""
        if await self.sunshine.async_refresh(now, keep=KEEP, full=full):
            self.store.data.sun = self.sunshine.to_dict()
        if not has_forecast(self.sunshine.history_inputs, now):
            await self.weather.async_refresh(now)
        self._sun = self.sun_inputs(now)

    def history(self, snap: Snapshot, room_id: str) -> RoomHistory:
        """One room's history, with the hub's sunshine and forecast (the same for every room)."""
        sun = self._sun if self._sun is not None else self.sunshine.history_inputs
        return dataclasses.replace(snap.room_history(room_id), sun=sun)

    # --- bootstrap -----------------------------------------------------------------------

    async def async_bootstrap(self, now: datetime | None = None) -> None:
        """Read the recorder, store its history as quarters, fit new rooms on it, take a step;
        then start the hourly and nightly schedules."""
        try:
            async with self._lock:
                await self._async_bootstrap(now or dt_util.utcnow())
        except Exception:  # never take Home Assistant's start down with it
            _LOGGER.exception("Heat Habits could not start learning")
            self.bootstrap["error"] = True
            self._merge_live()
            self.bootstrapped = True
        if self._closed:  # unloaded meanwhile
            return
        self._unsubs.append(async_track_utc_time_change(self.hass, self._on_hour, minute=0, second=0))
        self._unsubs.append(async_track_time_change(self.hass, self._on_night, **NIGHTLY))
        self._publish()
        await self.async_decide()

    async def _async_bootstrap(self, now: datetime) -> None:
        await self._async_refresh_inputs(now, full=True)
        await self.async_read_recorder(now)
        self._merge_live()
        self.bootstrapped = True
        snap = await self.hass.async_add_executor_job(self.snapshot, now)
        self.store.add_history(snap, through=now, duty_entities=self.duty_entities)
        for room_id in [r for r in self.rooms if self.learning(r)]:
            new = self.is_new(room_id)
            state, saved = await self.hass.async_add_executor_job(self._bootstrap_room, room_id, snap, now, new)
            self._stepped(room_id, state, saved, log=not new)  # history's lessons go unlogged
            if new:
                self.store.room(room_id)["bootstrapped"] = now.isoformat()
        self.update_leaks()  # new rooms were fitted
        await self.store.async_save()

    def _bootstrap_room(self, room_id: str, snap: Snapshot, now: datetime,
                        new: bool) -> tuple[RoomState, dict[str, Any]]:
        """In an executor job: a new room is fitted on its history first, then every room steps."""
        engine = self.engines[room_id]
        history = self.history(snap, room_id)
        if new:
            engine.nightly_refit(now, history)
        return engine.hourly_step(now, history), engine.to_dict()

    # --- schedules -----------------------------------------------------------------------

    async def _on_hour(self, now: datetime) -> None:
        await self.async_step(dt_util.as_utc(now).replace(minute=0, second=0, microsecond=0))

    async def _on_night(self, now: datetime) -> None:
        await self.async_refit(dt_util.as_utc(now).replace(second=0, microsecond=0))

    async def async_step(self, now: datetime | None = None, room_ids: Sequence[str] | None = None) -> None:
        """An hourly step for the rooms (all by default), then store and publish. Also used right
        after a report or a reset (the engine allows steps off the hour)."""
        now = now or dt_util.utcnow()
        await self._async_refresh_inputs(now)
        async with self._lock:
            snap = await self.hass.async_add_executor_job(self.snapshot, now, STEP_SPAN)
            for room_id in [r for r in (room_ids if room_ids is not None else self.rooms) if self.learning(r)]:
                state, saved = await self.hass.async_add_executor_job(self._step_room, room_id, snap, now)
                self._stepped(room_id, state, saved)
            self.store.add_history(snap, through=now, duty_entities=self.duty_entities)
            self._trim_raw(now - RAW_KEEP)
            self.store.schedule_save()
        self._publish()
        await self.async_decide(now, room_ids)

    # --- decisions (HH-36) ---------------------------------------------------------------

    def price_now(self) -> str | None:
        """The hub's price advice now (hold_back, boost, normal or None)."""
        return price_now(self.hass.states.get(self.hub.price_advice)) if self.hub.price_advice else None

    @callback
    def decide_soon(self, room_id: str) -> None:
        if self.bootstrapped:
            self._decide_soon(room_id)

    def engine_mode(self, room_id: str) -> str:
        """The mode the engine decides in (it plans in every mode, writes only in auto)."""
        return self.mode(room_id)

    async def async_decide(self, now: datetime | None = None, room_ids: Sequence[str] | None = None) -> None:
        """Let the rooms' engines decide (plan; in Auto, what to write), then schedule each room's
        next check. Rooms that are off are left alone."""
        if self._closed or not self.bootstrapped:
            return
        now = now or dt_util.utcnow()
        rooms = [r for r in (room_ids if room_ids is not None else list(self.rooms)) if self.learning(r)]
        if not rooms:
            return
        recheck: dict[str, datetime] = {}
        async with self._lock:
            price = self.price_now()  # read under the lock: the advice may have changed while waiting
            if self._sun is None:
                self._sun = self.sun_inputs(now)
            snap = await self.hass.async_add_executor_job(self.snapshot, now, STEP_SPAN)
            for room_id in rooms:
                limits = thermostat_limits(self.hass.states.get(self.rooms[room_id].climate))
                try:
                    decision, saved = await self.hass.async_add_executor_job(
                        self._decide_room, room_id, snap, now, self.engine_mode(room_id), price, limits)
                except Exception:  # one room's trouble must not stop the others
                    _LOGGER.exception("Heat Habits could not plan %s", self.rooms[room_id].name)
                    continue
                self.decisions[room_id] = decision
                self.store.room(room_id)["engine"] = saved
                try:
                    if (again := await self._async_act(room_id, decision, now)) is not None:
                        recheck[room_id] = again
                except Exception:  # one room's write trouble must not stop the others or their checks
                    _LOGGER.exception("Heat Habits could not act for %s", self.rooms[room_id].name)
            self.store.schedule_save()
        for room_id in rooms:
            if (decision := self.decisions.get(room_id)) is not None:
                times = [t for t in (decision.next_check, recheck.get(room_id)) if t is not None]
                self._schedule_check(room_id, min(times) if times else None, now)
        self._publish()

    def _decide_room(self, room_id: str, snap: Snapshot, now: datetime, mode: str, price: str | None,
                     limits: tuple[float | None, float | None, float | None]) -> tuple[Decision, dict[str, Any]]:
        engine = self.engines[room_id]
        decision = engine.decide(now, self.history(snap, room_id), mode=mode, paused=self.paused(),
                                 price_now=price, limits=limits)
        return decision, engine.to_dict()

    def paused(self) -> bool:
        """Auto may not write anywhere right now (Pause Auto, "Pause Auto while…" and its grace)."""
        return self.writer.paused()

    async def _async_act(self, room_id: str, decision: Decision, now: datetime) -> datetime | None:
        """Carry out a decision: a write only after the writer's re-check (HH-37). Returns an
        earlier time to check again (a grace period ending), if any."""
        return await self.writer.async_act(room_id, decision, now)

    @callback
    def schedule_all(self, when: datetime) -> None:
        """Decide again for every Auto room at ``when`` (a grace period ends)."""
        now = dt_util.utcnow()
        for room_id in self.rooms:
            if self.mode(room_id) == MODE_AUTO:
                self._schedule_check(room_id, when, now)

    @callback
    def notify(self) -> None:
        """Something the page shows changed (a pause, a failure)."""
        self._publish()

    def log_write(self, room: RoomConfig, text: str, context: Context) -> None:
        for listener in self.write_listeners:
            listener(room, text, context)

    @callback
    def _schedule_check(self, room_id: str, when: datetime | None, now: datetime) -> None:
        """Decide for the room again at ``when`` (its plan's next change, a hold's end, the write
        spacing); at the latest with the next hourly step."""
        if (old := self._checks.pop(room_id, None)) is not None:
            old()
        if self._closed:
            return
        when = when or now + DECIDE_FALLBACK
        when = max(when, dt_util.utcnow() + DECIDE_MIN_GAP)

        async def _run(_now: datetime) -> None:
            self._checks.pop(room_id, None)
            await self.async_decide(None, [room_id])

        self._checks[room_id] = async_track_point_in_utc_time(self.hass, _run, when)

    def _step_room(self, room_id: str, snap: Snapshot, now: datetime) -> tuple[RoomState, dict[str, Any]]:
        engine = self.engines[room_id]
        return engine.hourly_step(now, self.history(snap, room_id)), engine.to_dict()

    async def async_refit(self, now: datetime | None = None) -> None:
        """The nightly refit on everything kept (90 days), in executor jobs."""
        now = now or dt_util.utcnow()
        async with self._lock:
            snap = await self.hass.async_add_executor_job(self.snapshot, now)
            for room_id in [r for r in self.rooms if self.learning(r)]:
                saved = await self.hass.async_add_executor_job(self._refit_room, room_id, snap, now)
                self.store.room(room_id)["engine"] = saved
            self.update_leaks()
            self.store.schedule_save()
        self._publish()

    def _refit_room(self, room_id: str, snap: Snapshot, now: datetime) -> dict[str, Any]:
        engine = self.engines[room_id]
        engine.nightly_refit(now, self.history(snap, room_id))
        return engine.to_dict()

    def _stepped(self, room_id: str, state: RoomState, saved: dict[str, Any], *, log: bool = True) -> None:
        self.states[room_id] = state
        self.store.room(room_id)["engine"] = saved
        new = tuple(x for x in state.new_lessons if (room_id, x.time) not in self._logged)
        if not log:
            self._logged.update((room_id, x.time) for x in new)
        elif new:
            self._logged.update((room_id, x.time) for x in new)
            for listener in self.lesson_listeners:
                listener(self.rooms[room_id], new)

    def update_leaks(self) -> None:
        """Rooms that lose heat much faster than similar rooms (``core/leak.py``): compared within
        each heating type over every room's thermal fit, after each nightly refit and at load."""
        try:
            flags = leak_flags({r: (room.heating_type, self.engines[r].fit)
                                for r, room in self.rooms.items() if r in self.engines})
        except Exception:  # a warning must never stop the refit
            _LOGGER.exception("Heat Habits could not compare the rooms' heat loss")
            return
        self.leaks = {r: f.to_dict() for r, f in flags.items()}

    async def async_past(self, room_id: str, now: datetime, span: timedelta) -> list[tuple[datetime, float | None, float | None]]:
        """The day graph's past for a room: room temperature and feels-like per quarter hour over
        ``span``, computed from the stored history (``graph.past_series``) in an executor job."""
        room = self.rooms[room_id]
        biases = self.engines[room_id].biases

        def job() -> list[tuple[datetime, float | None, float | None]]:
            snap = self.snapshot(now, span + timedelta(hours=1))
            return past_series(room, self.hub, self.history(snap, room_id), biases, start=now - span, end=now)

        async with self._lock:  # the snapshot reads the store, which steps change
            return await self.hass.async_add_executor_job(job)

    def setpoint_history(self, room_id: str, start: datetime) -> list[tuple[datetime, float | None]]:
        """The thermostat's setpoint since ``start`` (and the one in force then): the stored
        quarters where the raw rows don't reach (after a restart, or past the recorder's purge)."""
        climate = self.rooms[room_id].climate
        rows = merge_rows(self.store.rows([climate]), {climate: self.raw.get(climate, [])} if self.raw.get(climate) else {})
        rows = trim_rows(rows.get(climate, []), start)
        out: list[tuple[datetime, float | None]] = []
        for r in rows:
            v = r.get("setpoint")
            try:
                v = None if v is None or r.get("state") in ("unavailable", "unknown") else float(v)
            except (TypeError, ValueError):
                v = None
            if not out or out[-1][1] != v:
                out.append((max(_time(r), start), v))
        return out

    @callback
    def _publish(self) -> None:
        self.coordinator.async_set_updated_data(dict(self.states))
        async_dispatcher_send(self.hass, SIGNAL_CHANGED)
