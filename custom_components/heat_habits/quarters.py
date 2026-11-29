"""History kept as 15-minute quarters, so refits see more than the recorder keeps (HH-12).

No Home Assistant imports: this is plain data work, used by ``storage.py``.

- An entity's state (or one numeric attribute) is kept as one value per quarter: the
  time-weighted mean, or for heating the duty (share on), which ``series.duty`` reads with its
  meaning intact (``on_fraction``).
- A thermostat's records are kept as **anchors** (every record where its mode or setpoint
  changed, exactly, with source and user), plus per quarter the duty of ``hvac_action`` and the
  mean ``current_temperature``. Expanding gives records back in which every setpoint change and
  every restart blip is where it was, and each quarter's heating duty and mean temperature are
  the same (heating for the first ``duty`` share of the quarter, then idle).

Everything comes back out as **snapshot rows** (``core/api.md``), so stored and fresh recorder
history go through the one parser, ``snapshot.build_snapshot``.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .core.series import QUARTER, align, climate_series, resample
from .core.types import ChangeSource, ClimateRecord, Series

ATTR_SEP = "@"  # "cover.blind@current_position": one attribute of an entity


def key_for(entity_id: str, attribute: str | None = None) -> str:
    return f"{entity_id}{ATTR_SEP}{attribute}" if attribute else entity_id


def _round(value: float | None, digits: int) -> float | None:
    return None if value is None else round(value, digits)


@dataclass(slots=True)
class Quarters:
    """One value (or None) per quarter from ``start`` (on the 15-min grid)."""

    start: datetime
    values: list[float | None] = field(default_factory=list)

    @property
    def end(self) -> datetime:
        return self.start + len(self.values) * QUARTER

    def extend(self, start: datetime, values: Sequence[float | None]) -> None:
        """Add quarters from ``start`` on; what was there from ``start`` is replaced, a hole is None."""
        if not self.values:
            self.start = start
        if start < self.start:
            raise ValueError("cannot extend before the start")
        keep = (start - self.start) // QUARTER
        del self.values[keep:]
        self.values.extend([None] * (keep - len(self.values)))
        self.values.extend(values)

    def trim(self, before: datetime) -> None:
        """Drop quarters that end at or before ``before``."""
        drop = max(0, min(len(self.values), (align(before) - self.start) // QUARTER))
        if drop:
            del self.values[:drop]
            self.start += drop * QUARTER

    def to_dict(self) -> dict[str, Any]:
        return {"start": self.start.isoformat(), "values": list(self.values)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Quarters:
        return cls(start=datetime.fromisoformat(data["start"]),
                   values=[None if v is None else float(v) for v in data.get("values", ())])


def downsample(series: Series, start: datetime, end: datetime, *, duty: bool, digits: int = 3) -> list[float | None]:
    """Quarters ``[start, end)`` of a series (start on the grid): means, or duty for heating."""
    return [_round(v, digits) for _, v in resample(series, start, end, QUARTER, how="duty" if duty else "mean")]


def rows_from_quarters(q: Quarters, *, attribute: str | None = None, before: datetime | None = None) -> list[dict[str, Any]]:
    """Snapshot rows (``time``, ``state`` or the attribute's column), one per quarter before ``before``."""
    column = attribute or "state"
    out = []
    for i, v in enumerate(q.values):
        t = q.start + i * QUARTER
        if before is not None and t >= before:
            break
        out.append({"time": t, column: v})
    return out


# --- thermostats -----------------------------------------------------------------------------


@dataclass(slots=True)
class ClimateQuarters:
    """A thermostat's stored history: anchors (exact) plus duty and mean temperature per quarter."""

    anchors: list[ClimateRecord] = field(default_factory=list)
    duty: Quarters | None = None
    temperature: Quarters | None = None

    def add(self, records: Sequence[ClimateRecord], start: datetime, end: datetime) -> None:
        """Keep ``records`` for quarters ``[start, end)`` (start on the grid; ``records`` in time
        order and including the record in force at ``start``), replacing what was there."""
        heating = climate_series(records, "heating", end)
        temps = climate_series(records, "current_temperature", end)
        for name, s, digits in (("duty", heating, 3), ("temperature", temps, 2)):
            values = downsample(s, start, end, duty=name == "duty", digits=digits)
            q = getattr(self, name) or Quarters(start=start)
            q.extend(start, values)
            setattr(self, name, q)
        kept = [x for x in self.anchors if x.time < start]
        prev = kept[-1] if kept else None
        held = None  # the record in force at start
        for r in records:
            if r.time > start:
                break
            held = r
        if held is not None and held.time < start and _differs(held, prev):
            kept.append(_anchor(held, time=start))
            prev = kept[-1]
        for r in records:
            if r.time < start:
                continue
            if r.time >= end:
                break
            if _differs(r, prev):
                kept.append(_anchor(r))
            prev = r
        self.anchors = kept

    def _in_force(self, t: datetime) -> ClimateRecord | None:
        i = bisect_right(self.anchors, t, key=lambda a: a.time) - 1
        return self.anchors[i] if i >= 0 else None

    def trim(self, before: datetime) -> None:
        """Drop history before ``before``; the anchor in force then moves to the first kept quarter."""
        cut = align(before)
        keep = [a for a in self.anchors if a.time >= cut]
        if (held := self._in_force(cut)) is not None and (not keep or keep[0].time > cut):
            keep.insert(0, ClimateRecord(time=cut, hvac_mode=held.hvac_mode, setpoint=held.setpoint,
                                         current_temperature=None, source=held.source, user_id=held.user_id))
        self.anchors = keep
        for q in (self.duty, self.temperature):
            if q is not None:
                q.trim(cut)

    @property
    def end(self) -> datetime | None:
        return self.duty.end if self.duty else None

    def records(self, before: datetime | None = None) -> list[ClimateRecord]:
        """Records back out (see the module docstring), up to ``before``.

        In each quarter the heating runs for its duty's share of the time the thermostat was
        available, from the first available moment, then idles.
        """
        if self.duty is None or self.temperature is None:
            return []
        end = self.duty.end if before is None else min(self.duty.end, before)
        out: list[ClimateRecord] = []

        def emit(t: datetime, held: ClimateRecord, action: str | None, temp: float | None) -> None:
            out.append(ClimateRecord(time=t, hvac_mode=held.hvac_mode, setpoint=held.setpoint,
                                     current_temperature=temp if held.hvac_mode is not None else None,
                                     hvac_action=action if held.hvac_mode is not None else None,
                                     source=held.source, user_id=held.user_id))

        for k, d in enumerate(self.duty.values):
            qs = self.duty.start + k * QUARTER
            if qs >= end:
                break
            qe = min(qs + QUARTER, end)
            temp = self.temperature.values[k] if k < len(self.temperature.values) else None
            cuts = [qs, *sorted(a.time for a in self.anchors if qs < a.time < qe), qe]
            pieces = [(x, y, self._in_force(x)) for x, y in zip(cuts, cuts[1:]) if y > x]
            known = sum((y - x).total_seconds() for x, y, h in pieces if h is not None and h.hvac_mode is not None)
            on_left = None if d is None else d * known
            for x, y, held in pieces:
                if held is None:
                    continue
                if on_left is None or held.hvac_mode is None:
                    emit(x, held, None, temp)
                elif on_left >= 1:
                    emit(x, held, "heating", temp)
                    take = min(on_left, (y - x).total_seconds())
                    on_left -= take
                    if (y - x).total_seconds() - take >= 1:
                        emit(x + timedelta(seconds=take), held, "idle", temp)
                else:
                    emit(x, held, "idle", temp)
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "anchors": [[a.time.isoformat(), a.hvac_mode, a.setpoint, a.source.value, a.user_id]
                        for a in self.anchors],
            "duty": self.duty.to_dict() if self.duty else None,
            "temperature": self.temperature.to_dict() if self.temperature else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ClimateQuarters:
        anchors = [ClimateRecord(time=datetime.fromisoformat(t), hvac_mode=mode,
                                 setpoint=None if sp is None else float(sp), current_temperature=None,
                                 source=ChangeSource(src), user_id=uid)
                   for t, mode, sp, src, uid in data.get("anchors", ())]
        return cls(anchors=anchors,
                   duty=Quarters.from_dict(data["duty"]) if data.get("duty") else None,
                   temperature=Quarters.from_dict(data["temperature"]) if data.get("temperature") else None)


def _differs(r: ClimateRecord, prev: ClimateRecord | None) -> bool:
    return prev is None or (r.hvac_mode, r.setpoint) != (prev.hvac_mode, prev.setpoint)


def _anchor(r: ClimateRecord, *, time: datetime | None = None) -> ClimateRecord:
    return ClimateRecord(time=time or r.time, hvac_mode=r.hvac_mode, setpoint=r.setpoint, current_temperature=None,
                         source=r.source, user_id=r.user_id)


def climate_rows(records: Iterable[ClimateRecord]) -> list[dict[str, Any]]:
    """Records as snapshot rows (``climate_record`` reads them back unchanged)."""
    return [{
        "time": r.time,
        "state": r.hvac_mode if r.hvac_mode is not None else "unavailable",
        "hvac_mode": r.hvac_mode,
        "setpoint": r.setpoint,
        "current_temperature": r.current_temperature,
        "hvac_action": r.hvac_action,
        "context": r.source.value,
        "user_id": r.user_id,
    } for r in records]
