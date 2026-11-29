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
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
    async_track_utc_time_change,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .configs import hub_config, neighbour_areas, room_configs, used_entities
from .const import CONF_OPEN_METEO, DEFAULT_OPEN_METEO, DOMAIN, SIGNAL_CHANGED
from .core.engine import RoomEngine
from .core.series import classify_context
from .core.snapshot import Snapshot, build_snapshot
from .core.types import ComfortReport, Feeling, HubConfig, Lesson, RoomConfig, RoomHistory, RoomState
from .recorder_adapter import Bootstrap, async_read_rows, state_to_row
from .storage import KEEP, HabitsStore
from .sunshine import Sunshine

_LOGGER = logging.getLogger(__name__)

Rows = dict[str, list[dict[str, Any]]]
HOLD = timedelta(seconds=1)
STEP_SPAN = timedelta(days=15)  # an hourly step's history: 24 h + lag, and 14 days for agreement and the default
RAW_KEEP = STEP_SPAN            # raw rows kept in memory; older history is in the 15-min store
NIGHTLY = {"hour": 3, "minute": 30, "second": 0}  # local time
MODE_OFF = "off"
MODE_SUGGEST = "suggest"
MODES = (MODE_OFF, MODE_SUGGEST)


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
        for room_id, room in self.rooms.items():
            saved = self.store.room(room_id).get("engine")
            engine = None
            if saved:
                try:
                    engine = RoomEngine.from_dict(saved, room=room, hub=self.hub)
                except (ValueError, KeyError, TypeError):
                    _LOGGER.exception("Could not restore what %s learnt; starting it afresh", room.name)
            self.engines[room_id] = engine or RoomEngine(room, self.hub)
            self.states[room_id] = self.engines[room_id].last_state if self.learning(room_id) else None
            self._logged.update((room_id, x.time) for x in self.engines[room_id].lessons)
        if self.entities:
            self._unsubs.append(async_track_state_change_event(self.hass, sorted(self.entities), self._on_change))

    def is_new(self, room_id: str) -> bool:
        return "bootstrapped" not in self.store.room(room_id)

    # --- modes, reports, reset (HH-14) ---------------------------------------------------

    def mode(self, room_id: str) -> str:
        return self.store.room(room_id).get("mode", MODE_SUGGEST)

    def learning(self, room_id: str) -> bool:
        return self.mode(room_id) != MODE_OFF

    async def async_set_mode(self, room_id: str, mode: str) -> None:
        """Off: the room stops learning and shows nothing. Back on: what changed while it was off
        is never learnt, and it steps at once."""
        if mode not in MODES:
            raise ValueError(mode)
        if mode == self.mode(room_id):
            return
        now = dt_util.utcnow()
        self.store.room(room_id)["mode"] = mode
        if mode == MODE_OFF:
            self.states[room_id] = None
            self.store.schedule_save()
            self._publish()
            return
        self.engines[room_id].skip_changes(now)
        await self.async_step(now, [room_id])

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
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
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

    def history(self, snap: Snapshot, room_id: str) -> RoomHistory:
        """One room's history, with the hub's sunshine (the same for every room)."""
        return dataclasses.replace(snap.room_history(room_id), sun=self.sunshine.history_inputs)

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

    async def _async_bootstrap(self, now: datetime) -> None:
        if await self.sunshine.async_refresh(now, keep=KEEP, full=True):
            self.store.data.sun = self.sunshine.to_dict()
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
        if await self.sunshine.async_refresh(now, keep=KEEP):
            self.store.data.sun = self.sunshine.to_dict()
        async with self._lock:
            snap = await self.hass.async_add_executor_job(self.snapshot, now, STEP_SPAN)
            for room_id in [r for r in (room_ids if room_ids is not None else self.rooms) if self.learning(r)]:
                state, saved = await self.hass.async_add_executor_job(self._step_room, room_id, snap, now)
                self._stepped(room_id, state, saved)
            self.store.add_history(snap, through=now, duty_entities=self.duty_entities)
            self._trim_raw(now - RAW_KEEP)
            self.store.schedule_save()
        self._publish()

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
            self.store.schedule_save()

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

    @callback
    def _publish(self) -> None:
        self.coordinator.async_set_updated_data(dict(self.states))
        async_dispatcher_send(self.hass, SIGNAL_CHANGED)
