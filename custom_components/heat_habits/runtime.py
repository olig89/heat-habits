"""The hub's runtime: its rooms' engines, their history and the store.

HH-12: load engines from the store, bootstrap new rooms from recorder history, keep the 15-min
history topped up. The engines hold all the logic (``core/engine.py``); this only feeds them.

History for a room is built from snapshot rows (``core/api.md``): stored 15-min quarters for what
the recorder no longer has, then raw rows (from the recorder at start-up, live afterwards), all
through ``snapshot.build_snapshot``.

Every ``now`` handed to ``core`` is UTC: ``core`` adds and subtracts timedeltas, which on a
``zoneinfo`` local time step by wall clock and drift by an hour across a DST change. ``core``
reads local time itself from ``HubConfig.tz``.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .configs import hub_config, neighbour_areas, room_configs, used_entities
from .core.engine import RoomEngine
from .core.snapshot import Snapshot, build_snapshot
from .core.types import HubConfig, RoomConfig, RoomState
from .recorder_adapter import Bootstrap, async_read_rows
from .storage import KEEP, HabitsStore

_LOGGER = logging.getLogger(__name__)

Rows = dict[str, list[dict[str, Any]]]
HOLD = timedelta(seconds=1)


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


class HeatHabitsRuntime:
    """One hub entry's rooms, engines and store."""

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

    @property
    def duty_entities(self) -> set[str]:
        return {r.heating_state for r in self.rooms.values() if r.heating_state}

    # --- loading -------------------------------------------------------------------------

    async def async_load(self) -> None:
        """Load the store, forget removed rooms, restore engines."""
        await self.store.async_load()
        if self.store.prune(set(self.rooms), self.entities):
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
            self.states[room_id] = self.engines[room_id].last_state

    def is_new(self, room_id: str) -> bool:
        return "bootstrapped" not in self.store.room(room_id)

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
        rows = {e: [r for r in rs if _time(r) <= now] for e, rs in rows.items()}
        # Values hold until the snapshot's end: it ends just after now, so the readings at now are known.
        return build_snapshot(self.hub, list(self.rooms.values()), rows, areas=self.areas, start=start,
                              end=now + HOLD)

    # --- bootstrap -----------------------------------------------------------------------

    async def async_bootstrap(self, now: datetime | None = None) -> None:
        """Read the recorder, store its history as quarters, fit new rooms on it, take a step."""
        try:
            await self._async_bootstrap(now or dt_util.utcnow())
        except Exception:  # never take Home Assistant's start down with it
            _LOGGER.exception("Heat Habits could not start learning")
            self.bootstrap["error"] = True

    async def _async_bootstrap(self, now: datetime) -> None:
        await self.async_read_recorder(now)
        snap = await self.hass.async_add_executor_job(self.snapshot, now)
        self.store.add_history(snap, through=now, duty_entities=self.duty_entities)
        for room_id in self.rooms:
            new = self.is_new(room_id)
            state, saved = await self.hass.async_add_executor_job(self._bootstrap_room, room_id, snap, now, new)
            self.states[room_id] = state
            self.store.room(room_id)["engine"] = saved
            if new:
                self.store.room(room_id)["bootstrapped"] = now.isoformat()
        self.bootstrapped = True
        await self.store.async_save()

    def _bootstrap_room(self, room_id: str, snap: Snapshot, now: datetime,
                        new: bool) -> tuple[RoomState, dict[str, Any]]:
        """In an executor job: a new room is fitted on its history first, then every room steps."""
        engine = self.engines[room_id]
        history = snap.room_history(room_id)
        if new:
            engine.nightly_refit(now, history)
        return engine.hourly_step(now, history), engine.to_dict()
