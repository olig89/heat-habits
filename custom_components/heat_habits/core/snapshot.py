"""Snapshots: saved history for replay, and the one parser live bootstrap shares.

A snapshot folder holds ``room.json`` plus one ``<entity_id>.csv`` per entity
(format in ``core/api.md``). ``build_snapshot`` turns state rows (dicts) into
a ``Snapshot``; ``load_snapshot`` reads the CSVs into rows and calls it, and
the recorder bootstrap (HH-12) builds the same rows from HA states and calls
it too, so replay and live parse history the same way.
"""

from __future__ import annotations

import csv
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .series import climate_series, make_series, median_series, parse_state
from .types import (
    ChangeSource,
    ClimateRecord,
    ComfortReport,
    HubConfig,
    RoomConfig,
    RoomHistory,
    Series,
)

FORMAT_VERSION = 1
ROOM_FILE = "room.json"
BASE_COLUMNS = ("time", "state")
CHANGE_COLUMNS = ("context", "user_id")
CLIMATE_COLUMNS = ("hvac_mode", "setpoint", "current_temperature", "hvac_action")

Row = Mapping[str, Any]


@dataclass(frozen=True, slots=True, kw_only=True)
class Snapshot:
    """History for a hub and its rooms, parsed (see ``RoomHistory`` for what each part holds)."""

    hub: HubConfig
    rooms: tuple[RoomConfig, ...]
    start: datetime
    end: datetime
    series: Mapping[str, Series] = field(default_factory=dict)
    attributes: Mapping[str, Mapping[str, Series]] = field(default_factory=dict)
    climate: Mapping[str, tuple[ClimateRecord, ...]] = field(default_factory=dict)
    areas: Mapping[str, tuple[str, ...]] = field(default_factory=dict)  # neighbour area -> its temperature sensors
    reports: tuple[ComfortReport, ...] = ()

    def room(self, room_id: str) -> RoomConfig:
        for room in self.rooms:
            if room.room_id == room_id:
                return room
        raise KeyError(room_id)

    def room_history(self, room_id: str, *, neighbours: Mapping[str, Series] | None = None) -> RoomHistory:
        """One room's ``RoomHistory``: its entities and the hub's.

        Each neighbour's temperature is ``neighbours[id]`` when given (replay
        passes a configured neighbour room's blended series), else the median
        of that area's sensors (``areas``), else the median of the neighbour
        room's own raw sources. Neighbours with none of these are left out.
        """
        room = self.room(room_id)
        ids = set(room_entities(room)) | set(hub_entities(self.hub))
        nbrs: dict[str, Series] = {}
        for nid in room.neighbours:
            if neighbours and nid in neighbours:
                nbrs[nid] = neighbours[nid]
                continue
            sensors = [self.series[e] for e in self.areas.get(nid, ()) if e in self.series]
            if not sensors and any(r.room_id == nid for r in self.rooms):
                other = self.room(nid)
                sensors = [self.series[e] for e in other.temperature_sources if e in self.series]
                if other.climate in self.climate:
                    sensors.append(climate_series(self.climate[other.climate], "current_temperature", self.end))
            if sensors:
                nbrs[nid] = median_series(sensors)
        return RoomHistory(
            start=self.start,
            end=self.end,
            climate=self.climate.get(room.climate, ()),
            series={e: s for e, s in self.series.items() if e in ids},
            attributes={e: a for e, a in self.attributes.items() if e in ids},
            neighbours=nbrs,
        )


def room_entities(room: RoomConfig) -> list[str]:
    """Every entity a room's config names (climate first)."""
    ids = [room.climate, *room.temperature_sources, *room.covers]
    ids += [e for e in (room.reference_sensor, room.humidity, room.lux, room.floor_probe,
                        room.heating_state, room.occupancy) if e]
    return list(dict.fromkeys(ids))


def hub_entities(hub: HubConfig) -> list[str]:
    return [e for e in (hub.outdoor, hub.weather, hub.flow_temperature, hub.price_advice) if e]


# --- rows -> snapshot ------------------------------------------------------------------------


def _time(value: Any) -> datetime:
    t = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).strip())
    if t.tzinfo is None:
        raise ValueError(f"time without a timezone: {value!r}")
    return t


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == "")


def _source(value: Any) -> ChangeSource:
    try:
        return ChangeSource(str(value).strip().lower())
    except ValueError:
        return ChangeSource.UNKNOWN


def _text(value: Any) -> str | None:
    if _blank(value):
        return None
    text = str(value).strip().lower()
    return None if text in ("unavailable", "unknown", "none") else text


def climate_record(row: Row) -> ClimateRecord:
    """A climate row (``time,state`` plus ``hvac_mode,setpoint,current_temperature``…) as a record."""
    mode = _text(row.get("hvac_mode")) if not _blank(row.get("hvac_mode")) else _text(row.get("state"))
    if _text(row.get("state")) is None:
        mode = None  # the entity itself was unavailable
    return ClimateRecord(
        time=_time(row["time"]),
        hvac_mode=mode,
        setpoint=parse_state(row.get("setpoint")),
        current_temperature=parse_state(row.get("current_temperature")),
        hvac_action=_text(row.get("hvac_action")),
        source=_source(row.get("context")),
        user_id=None if _blank(row.get("user_id")) else str(row["user_id"]).strip(),
    )


def build_snapshot(hub: HubConfig, rooms: Sequence[RoomConfig], rows: Mapping[str, Iterable[Row]], *,
                   areas: Mapping[str, Sequence[str]] | None = None,
                   reports: Sequence[ComfortReport] = (),
                   start: datetime | None = None, end: datetime | None = None) -> Snapshot:
    """Parse state rows into a ``Snapshot``.

    ``rows[entity_id]`` is that entity's states: dicts with ``time`` (aware
    datetime or ISO string) and ``state``, plus for ``climate.*`` entities
    ``hvac_mode, setpoint, current_temperature, hvac_action``, optional
    ``context`` / ``user_id``, and for other entities any numeric attribute
    columns. ``start`` / ``end`` default to the first and last row time.
    """
    series: dict[str, Series] = {}
    attributes: dict[str, dict[str, Series]] = {}
    climate: dict[str, tuple[ClimateRecord, ...]] = {}
    parsed: dict[str, list[Row]] = {e: sorted(rs, key=lambda r: _time(r["time"])) for e, rs in rows.items()}
    times = [_time(r["time"]) for rs in parsed.values() for r in rs]
    if start is None or end is None:
        if not times:
            raise ValueError("no rows, and no start/end given")
        start = start or min(times)
        end = end or max(times)
    for entity_id, rs in parsed.items():
        if entity_id.startswith("climate."):
            climate[entity_id] = tuple(climate_record(r) for r in rs)
            continue
        series[entity_id] = make_series(((_time(r["time"]), parse_state(r.get("state"))) for r in rs), end)
        extra = sorted({k for r in rs for k in r} - set(BASE_COLUMNS) - set(CHANGE_COLUMNS))
        if extra:
            attributes[entity_id] = {
                name: make_series(((_time(r["time"]), parse_state(r.get(name))) for r in rs), end)
                for name in extra
            }
    return Snapshot(hub=hub, rooms=tuple(rooms), start=start, end=end, series=series,
                    attributes=attributes, climate=climate,
                    areas={k: tuple(v) for k, v in (areas or {}).items()}, reports=tuple(reports))


# --- folders ---------------------------------------------------------------------------------


def load_snapshot(folder: str | Path) -> Snapshot:
    """Read a snapshot folder. Every entity the config names must have a CSV."""
    folder = Path(folder)
    meta = json.loads((folder / ROOM_FILE).read_text(encoding="utf-8"))
    if meta.get("version", FORMAT_VERSION) > FORMAT_VERSION:
        raise ValueError(f"snapshot format {meta['version']} is newer than {FORMAT_VERSION}")
    hub = HubConfig.from_dict(meta["hub"])
    rooms = [RoomConfig.from_dict(r) for r in meta["rooms"]]
    areas = {k: list(v) for k, v in meta.get("areas", {}).items()}
    reports = [ComfortReport.from_dict(r) for r in meta.get("reports", ())]
    needed = set(hub_entities(hub)) | {e for r in rooms for e in room_entities(r)} \
        | {e for sensors in areas.values() for e in sensors}
    rows: dict[str, list[dict[str, str]]] = {}
    for path in sorted(folder.glob("*.csv")):
        with path.open(newline="", encoding="utf-8") as fh:
            rows[path.stem] = list(csv.DictReader(fh))
    missing = sorted(needed - set(rows))
    if missing:
        raise ValueError(f"snapshot {folder} has no CSV for: {', '.join(missing)}")
    start = _time(meta["start"]) if meta.get("start") else None
    end = _time(meta["end"]) if meta.get("end") else None
    return build_snapshot(hub, rooms, rows, areas=areas, reports=reports, start=start, end=end)


def write_snapshot(folder: str | Path, *, hub: HubConfig, rooms: Sequence[RoomConfig],
                   rows: Mapping[str, Iterable[Row]], areas: Mapping[str, Sequence[str]] | None = None,
                   reports: Sequence[ComfortReport] = (), start: datetime | None = None,
                   end: datetime | None = None) -> Path:
    """Write rows (as ``build_snapshot`` takes them) as a snapshot folder; returns the folder."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {"version": FORMAT_VERSION}
    if start:
        meta["start"] = start.isoformat()
    if end:
        meta["end"] = end.isoformat()
    meta |= {"hub": hub.to_dict(), "rooms": [r.to_dict() for r in rooms],
             "areas": {k: list(v) for k, v in (areas or {}).items()},
             "reports": [r.to_dict() for r in reports]}
    (folder / ROOM_FILE).write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n")
    for entity_id, rs in rows.items():
        rs = list(rs)
        keys = {k for r in rs for k in r}
        columns = [*BASE_COLUMNS, *(c for c in CHANGE_COLUMNS if c in keys)]
        if entity_id.startswith("climate."):
            columns += list(CLIMATE_COLUMNS)
        columns += sorted(keys - set(columns))
        with (folder / f"{entity_id}.csv").open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=columns, lineterminator="\n")
            writer.writeheader()
            for r in rs:
                writer.writerow({c: _cell(r.get(c)) for c in columns})
    return folder


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, ChangeSource):
        return value.value
    return str(value)
