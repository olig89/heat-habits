"""The learning store: one versioned HA ``Store`` per hub entry (HH-12).

What it holds:

- ``rooms[room_id]``: per room, the engine's state (``RoomEngine.to_dict()``: lessons as a
  one-year ring buffer, reports, preferences, biases, the thermal fit) and when its history was
  bootstrapped;
- ``quarters[key]``: 15-minute history of every entity the hub and its rooms use, for 90 days
  (``quarters.py``), so later refits see more than the recorder keeps; ``key`` is the entity id,
  or ``entity_id@attribute`` for a numeric attribute;
- ``climate[entity_id]``: each thermostat's anchors plus duty and temperature per quarter;
- ``saved_through``: the end of the last stored quarter;
- ``sun``: the Open-Meteo sunshine fetched so far (``sunshine.py``), also kept 90 days.

A room's data goes when its subentry is removed (``prune``), all of it when the entry is
removed (``async_remove``). Version bumps go through ``_async_migrate_func``.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .core.series import QUARTER, align
from .core.snapshot import Snapshot
from .quarters import ATTR_SEP, ClimateQuarters, Quarters, climate_rows, downsample, key_for

STORAGE_VERSION = 1
STORAGE_MINOR_VERSION = 3  # 1.2 adds "sun" (HH-18b), 1.3 "hub" (HH-37: Pause Auto)
KEEP = timedelta(days=90)
SAVE_DELAY = 60.0  # seconds; saves are debounced


def storage_key(entry_id: str) -> str:
    return f"{DOMAIN}.{entry_id}"


class _HabitsStore(Store[dict[str, Any]]):
    async def _async_migrate_func(self, old_major_version: int, old_minor_version: int,
                                  old_data: dict[str, Any]) -> dict[str, Any]:
        """Migrate older data. Minor versions only add keys (``HabitsData.from_dict`` fills
        defaults); a new major version adds its step here."""
        if old_major_version > STORAGE_VERSION:
            raise ValueError(f"stored data version {old_major_version} is newer than {STORAGE_VERSION}")
        return old_data


@dataclass(slots=True)
class HabitsData:
    rooms: dict[str, dict[str, Any]] = field(default_factory=dict)
    quarters: dict[str, Quarters] = field(default_factory=dict)
    climate: dict[str, ClimateQuarters] = field(default_factory=dict)
    saved_through: datetime | None = None
    sun: dict[str, Any] | None = None
    hub: dict[str, Any] = field(default_factory=dict)  # hub-wide state, e.g. {"pause_auto": True}

    def to_dict(self) -> dict[str, Any]:
        return {
            "rooms": self.rooms,
            "quarters": {k: q.to_dict() for k, q in self.quarters.items()},
            "climate": {k: c.to_dict() for k, c in self.climate.items()},
            "saved_through": self.saved_through.isoformat() if self.saved_through else None,
            "sun": self.sun,
            "hub": self.hub,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> HabitsData:
        data = data or {}
        through = data.get("saved_through")
        return cls(
            rooms={k: dict(v) for k, v in data.get("rooms", {}).items()},
            quarters={k: Quarters.from_dict(v) for k, v in data.get("quarters", {}).items()},
            climate={k: ClimateQuarters.from_dict(v) for k, v in data.get("climate", {}).items()},
            saved_through=datetime.fromisoformat(through) if through else None,
            sun=data.get("sun"),
            hub=dict(data.get("hub") or {}),
        )


class HabitsStore:
    """Loads, updates and saves one hub entry's ``HabitsData``."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store = _HabitsStore(hass, STORAGE_VERSION, storage_key(entry_id),
                                   minor_version=STORAGE_MINOR_VERSION)
        self.data = HabitsData()

    async def async_load(self) -> HabitsData:
        self.data = HabitsData.from_dict(await self._store.async_load())
        return self.data

    async def async_save(self) -> None:
        await self._store.async_save(self.data.to_dict())

    def schedule_save(self, delay: float = SAVE_DELAY) -> None:
        self._store.async_delay_save(self.data.to_dict, delay)

    async def async_remove(self) -> None:
        """Delete everything (the entry was removed)."""
        await self._store.async_remove()

    # --- rooms ---------------------------------------------------------------------------

    def room(self, room_id: str) -> dict[str, Any]:
        return self.data.rooms.setdefault(room_id, {})

    def prune(self, room_ids: Collection[str], entities: Collection[str]) -> bool:
        """Forget rooms not in ``room_ids`` and history of entities not in ``entities``.
        True if anything went."""
        changed = False
        for room_id in [r for r in self.data.rooms if r not in room_ids]:
            del self.data.rooms[room_id]
            changed = True
        for key in [k for k in self.data.quarters if k.split(ATTR_SEP, 1)[0] not in entities]:
            del self.data.quarters[key]
            changed = True
        for entity_id in [e for e in self.data.climate if e not in entities]:
            del self.data.climate[entity_id]
            changed = True
        return changed

    # --- history -------------------------------------------------------------------------

    def add_history(self, snapshot: Snapshot, *, through: datetime, duty_entities: Collection[str] = ()) -> None:
        """Store the quarters of ``snapshot`` from the last stored quarter (or the snapshot's
        first quarter) up to ``through`` (rounded down to a quarter), then drop what is older than
        90 days. ``duty_entities`` (heating states) keep their duty, the rest their mean."""
        end = align(through)
        start = self.data.saved_through or align(snapshot.start)
        start = max(start, end - KEEP)
        if end <= start:
            return
        for entity_id, series in snapshot.series.items():
            self._extend(key_for(entity_id), start,
                         downsample(series, start, end, duty=entity_id in duty_entities, digits=3))
        for entity_id, attrs in snapshot.attributes.items():
            for name, series in attrs.items():
                self._extend(key_for(entity_id, name), start, downsample(series, start, end, duty=False, digits=3))
        for entity_id, records in snapshot.climate.items():
            self.data.climate.setdefault(entity_id, ClimateQuarters()).add(records, start, end)
        self.data.saved_through = end
        self._trim(end - KEEP)

    def _extend(self, key: str, start: datetime, values: list[float | None]) -> None:
        q = self.data.quarters.get(key)
        if q is None:
            q = self.data.quarters[key] = Quarters(start=start)
        elif start < q.start:
            return  # can't happen with a monotonic saved_through
        q.extend(start, values)

    def _trim(self, before: datetime) -> None:
        for q in self.data.quarters.values():
            q.trim(before)
        for c in self.data.climate.values():
            c.trim(before)

    def rows(self, entity_ids: Iterable[str], *, before: datetime | None = None) -> dict[str, list[dict[str, Any]]]:
        """Stored history as snapshot rows for ``entity_ids``, up to ``before`` (where fresh
        recorder rows take over), for ``snapshot.build_snapshot``."""
        out: dict[str, list[dict[str, Any]]] = {}
        wanted = set(entity_ids)
        for entity_id in wanted:
            if entity_id.startswith("climate."):
                if (c := self.data.climate.get(entity_id)) is not None and (recs := c.records(before)):
                    out[entity_id] = climate_rows(recs)
                continue
            by_time: dict[datetime, dict[str, Any]] = {}
            for key, q in self.data.quarters.items():
                ent, _, attr = key.partition(ATTR_SEP)
                if ent != entity_id:
                    continue
                for i, v in enumerate(q.values):
                    t = q.start + i * QUARTER
                    if before is not None and t >= before:
                        break
                    by_time.setdefault(t, {"time": t, "state": None})[attr or "state"] = v
            if by_time:
                out[entity_id] = [by_time[t] for t in sorted(by_time)]
        return out
