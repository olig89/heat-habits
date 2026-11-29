"""Step series: time-weighted means, duty cycles, resampling, gaps, and the restart filter.

A ``Series`` (``core/types.py``) is a step function: each value holds until
the next point. Every function here reads only ``[start, end)``.
"""

from __future__ import annotations

import statistics
from bisect import bisect_right
from collections.abc import Iterable, Iterator, Sequence
from datetime import UTC, datetime, timedelta

from .types import (
    ChangeSource,
    ClimateRecord,
    RoomConfig,
    RoomHistory,
    Series,
    SetpointChange,
)

QUARTER = timedelta(minutes=15)
HOUR = timedelta(hours=1)
DAY = timedelta(hours=24)
RESTART_MAX_OFF = timedelta(minutes=5)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_SAME = 1e-6

_GONE = {"", "unavailable", "unknown", "none", "null", "nan"}
_ON = {"on", "heating", "preheating", "open", "opening", "home", "detected", "occupied", "true"}
_OFF = {"off", "idle", "closed", "closing", "not_home", "clear", "away", "false"}
_HEATING_ACTIONS = {"heating", "preheating"}


# --- building series -------------------------------------------------------------------------


def parse_state(state: object) -> float | None:
    """A state string as a number: numeric states as floats, on/off-like states as 1/0, else None."""
    if state is None:
        return None
    if isinstance(state, (int, float)) and not isinstance(state, bool):
        return float(state)
    text = str(state).strip().lower()
    if text in _GONE:
        return None
    try:
        value = float(text)
    except ValueError:
        pass
    else:
        return None if value != value else value  # NaN is unknown
    if text in _ON:
        return 1.0
    if text in _OFF:
        return 0.0
    return None


def make_series(points: Iterable[tuple[datetime, float | None]], end: datetime | None = None) -> Series:
    """A ``Series`` from points in any order: sorted, the last of equal times kept, repeats dropped."""
    by_time: dict[datetime, float | None] = {}
    for t, v in points:
        if t.tzinfo is None:
            raise ValueError("naive datetime in series")
        by_time[t] = v
    out: list[tuple[datetime, float | None]] = []
    for t in sorted(by_time):
        v = by_time[t]
        if out and out[-1][1] == v:
            continue
        out.append((t, v))
    return Series(points=tuple(out), end=end)


def climate_series(records: Sequence[ClimateRecord], field: str, end: datetime | None = None) -> Series:
    """One field of a thermostat's records as a series.

    ``field`` is ``"setpoint"``, ``"current_temperature"`` or ``"heating"``
    (1 while ``hvac_action`` is heating, 0 for any other known action). Every
    field is unknown while the thermostat is unavailable.
    """
    pts: list[tuple[datetime, float | None]] = []
    for r in records:
        if r.hvac_mode is None:
            v = None
        elif field == "heating":
            v = None if r.hvac_action is None else float(r.hvac_action in _HEATING_ACTIONS)
        elif field in ("setpoint", "current_temperature"):
            v = getattr(r, field)
        else:
            raise ValueError(f"unknown climate field {field!r}")
        pts.append((r.time, v))
    return make_series(pts, end)


def heating_series(room: RoomConfig, history: RoomHistory) -> Series:
    """The room's heating on/off: its heating-state entity, else the thermostat's ``hvac_action``.

    A valve position in % counts as fully on above 1 (see ``on_fraction``).
    """
    if room.heating_state and room.heating_state in history.series:
        return history.series[room.heating_state]
    return climate_series(history.climate, "heating", history.end)


def median_series(series: Sequence[Series]) -> Series:
    """The median of several series at every moment (of those known then), e.g. a neighbour area's sensors."""
    if not series:
        return Series()
    times = sorted({t for s in series for t, _ in s.points} | {s.end for s in series if s.end})
    ends = [s.end for s in series]
    end = None if any(e is None for e in ends) else max(ends)  # type: ignore[type-var]
    pts = []
    for t in times:
        known = [v for v in (value_at(s, t) for s in series) if v is not None]
        pts.append((t, statistics.median(known) if known else None))
    return make_series(pts, end)


# --- reading series --------------------------------------------------------------------------


def _key(p: tuple[datetime, float | None]) -> datetime:
    return p[0]


def value_at(series: Series, t: datetime) -> float | None:
    """The value holding at ``t``, or None if unknown then."""
    if series.end is not None and t >= series.end:
        return None
    i = bisect_right(series.points, t, key=_key) - 1
    return series.points[i][1] if i >= 0 else None


def segments(series: Series, start: datetime, end: datetime) -> Iterator[tuple[datetime, datetime, float | None]]:
    """``[start, end)`` cut into pieces, each with the value holding in it (None where unknown)."""
    if end <= start:
        return
    pts = series.points
    limit = min(end, series.end) if series.end is not None else end
    if limit > start:
        i = bisect_right(pts, start, key=_key) - 1
        t, v = start, (pts[i][1] if i >= 0 else None)
        j = i + 1
        while t < limit:
            nxt = min(pts[j][0], limit) if j < len(pts) else limit
            if nxt > t:
                yield t, nxt, v
            if j >= len(pts) or pts[j][0] >= limit:
                break
            t, v = nxt, pts[j][1]
            j += 1
    if limit < end:
        yield max(limit, start), end, None


def coverage(series: Series, start: datetime, end: datetime) -> float:
    """Share of ``[start, end)`` with a known value."""
    total = (end - start).total_seconds()
    if total <= 0:
        return 0.0
    known = sum((b - a).total_seconds() for a, b, v in segments(series, start, end) if v is not None)
    return known / total


def mean(series: Series, start: datetime, end: datetime) -> float | None:
    """Time-weighted mean over the known part of ``[start, end)``; None if nothing is known."""
    num = den = 0.0
    for a, b, v in segments(series, start, end):
        if v is not None:
            dt = (b - a).total_seconds()
            num += v * dt
            den += dt
    return num / den if den > 0 else None


def on_fraction(value: float) -> float:
    """How "on" a heating value is: clamped to 0..1.

    On/off states (1/0) stay as they are, a valve position in % counts as
    fully on above 1, and a value that is already a duty fraction (a 15-min
    downsampled series) keeps its meaning.
    """
    return min(max(value, 0.0), 1.0)


def duty(series: Series, start: datetime, end: datetime) -> float | None:
    """Share of the known time in ``[start, end)`` that the heating was on; None if nothing is known.

    Reads pulsing (PWM) valves correctly: six 5-minute pulses an hour is 0.5.
    Values go through ``on_fraction``.
    """
    on = den = 0.0
    for a, b, v in segments(series, start, end):
        if v is not None:
            dt = (b - a).total_seconds()
            den += dt
            on += dt * on_fraction(v)
    return on / den if den > 0 else None


def rolling_duty(series: Series, end: datetime, window: timedelta = DAY) -> float | None:
    """Duty over the ``window`` before ``end`` (24 h by default: the floor-warmth input)."""
    return duty(series, end - window, end)


def align(t: datetime, step: timedelta = QUARTER) -> datetime:
    """``t`` rounded down to the ``step`` grid (15 min, 1 h) counted from the Unix epoch in UTC."""
    n = (t - _EPOCH) // step
    return (_EPOCH + n * step).astimezone(t.tzinfo)


def resample(series: Series, start: datetime, end: datetime, step: timedelta = QUARTER, *,
             how: str = "mean", min_coverage: float = 0.5) -> list[tuple[datetime, float | None]]:
    """Buckets ``[start + k·step, start + (k+1)·step)`` up to ``end``, each with its mean or duty.

    ``how`` is ``"mean"`` (time-weighted) or ``"duty"`` (share on). A bucket
    with less than ``min_coverage`` known time is None. Align ``start`` with
    ``align()`` for a clock grid.
    """
    if how not in ("mean", "duty"):
        raise ValueError(f"unknown how {how!r}")
    n = max(0, -(-(end - start) // step))
    num = [0.0] * n
    den = [0.0] * n
    for a, b, v in segments(series, start, start + n * step):
        if v is None:
            continue
        k = (a - start) // step
        while a < b:
            edge = min(b, start + (k + 1) * step)
            dt = (edge - a).total_seconds()
            den[k] += dt
            num[k] += dt * (v if how == "mean" else on_fraction(v))
            a, k = edge, k + 1
    width = step.total_seconds()
    return [(start + k * step,
             num[k] / den[k] if den[k] > 0 and den[k] >= min_coverage * width else None)
            for k in range(n)]


def gaps(series: Series, start: datetime, end: datetime, *,
         min_length: timedelta = timedelta(0)) -> list[tuple[datetime, datetime]]:
    """The unknown stretches of ``[start, end)``, merged, at least ``min_length`` long."""
    out: list[tuple[datetime, datetime]] = []
    for a, b, v in segments(series, start, end):
        if v is not None:
            continue
        if out and out[-1][1] == a:
            out[-1] = (out[-1][0], b)
        else:
            out.append((a, b))
    return [(a, b) for a, b in out if b - a >= min_length and b > a]


# --- setpoint changes ------------------------------------------------------------------------


def classify_context(*, user_id: str | None, parent_id: str | None) -> ChangeSource:
    """Who made a state change, from its HA context.

    A parent context means an automation or script; a user id with no parent
    is a person in the app; neither is a change at the device itself (or in
    the device maker's own app, which HA can't tell apart).
    """
    if parent_id:
        return ChangeSource.AUTOMATION
    if user_id:
        return ChangeSource.APP
    return ChangeSource.WALL


def _same(a: float, b: float) -> bool:
    return abs(a - b) < _SAME


def setpoint_changes(records: Sequence[ClimateRecord], *,
                     max_off: timedelta = RESTART_MAX_OFF) -> list[SetpointChange]:
    """Every setpoint change in a thermostat's records, with restart blips removed.

    **Restart filter**: an unavailable stretch, plus a brief ``off`` (at most
    ``max_off``) straight after it, with the same setpoint before and after,
    is not a change. If the setpoint after it differs, the change is kept
    with ``after_restart=True``. A longer ``off`` is a real switch-off.
    Records without a setpoint (often while off) never make a change.
    ``records`` must be in time order.
    """
    out: list[SetpointChange] = []
    last: float | None = None
    i, n = 0, len(records)

    def note(r: ClimateRecord, after_restart: bool) -> None:
        nonlocal last
        if r.setpoint is None:
            return
        if last is not None and not _same(r.setpoint, last):
            out.append(SetpointChange(time=r.time, old=last, new=r.setpoint, source=r.source,
                                      user_id=r.user_id, hvac_mode=r.hvac_mode,
                                      after_restart=after_restart))
        last = r.setpoint

    while i < n:
        if records[i].hvac_mode is not None:
            note(records[i], False)
            i += 1
            continue
        j = i
        while j < n and records[j].hvac_mode is None:
            j += 1
        if j == n:
            break
        k = j
        while k < n and records[k].hvac_mode == "off":
            k += 1
        if k > j and (k == n or records[k].time - records[j].time > max_off):
            k = j  # off for longer than a restart: a real switch-off
        if k == n:
            break
        note(records[k], True)
        i = k + 1
    return out
