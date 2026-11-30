"""Which thermometer to believe: each source's learnt bias, and the room temperature blend.

Sources are the thermostat's own ``current_temperature`` (unless it is a
floor reading) and the room's other temperature sensors. Sun here is role 3
(sensor bias): sun on one sensor, beyond what the room really gains.

- **Steady bias**: with 3+ sources, each source against their consensus
  (iterated median); with 2, the other source against the reference sensor
  (only the difference is known); with 1, nothing.
- **Sun bias**: a source's extra reading, regressed on sun on the façade,
  while the heating is off, measured against the *other* sources, so only
  the part they don't see. Sun only heats, so with 2 sources the sign says
  which one sits in the sun.
- **Blend**: weighted median of the corrected sources (corrections clamped
  to ±2 K); a source's weight drops towards 0 as its expected sun excess
  approaches ``SUN_WEIGHT_K``.
- **Duplicates** (HH-45): many thermostats (KNX, for one) expose their reading
  twice, as the climate's ``current_temperature`` and as a sensor entity. Two
  copies of one sensor would outvote an independent one 2:1, so a named sensor
  found to be the thermostat's own (``find_duplicates``) is kept and the
  thermostat's copy drops out of the blend (``SensorBias.relative_to ==
  "duplicate"``). The thermostat's reading still gives ``thermostat_sensor_bias``.
"""

from __future__ import annotations

import statistics
from bisect import bisect_left
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

from .series import QUARTER, align, climate_series, heating_series, resample, value_at
from .sunlight import sunlight_at, weather_cloud_at
from .types import (
    BlendResult,
    HubConfig,
    Reason,
    RoomConfig,
    RoomHistory,
    SensorBias,
    Series,
    SourceReading,
    ThermostatSensor,
)

MAX_CORRECTION = 2.0                 # K, any one source's correction
SUN_WEIGHT_K = 1.0                   # K of expected sun excess at which a source's weight reaches 0
BIAS_WINDOW = timedelta(days=14)     # history the biases learn from
MIN_BUCKETS = 8                      # 15-min buckets (2 h) needed for a steady bias
SUN_MIN = 0.05                       # sun on façade below this counts as "no sun"
SUN_MIN_EXPOSURE = 1.0               # full-sun hours needed before a sun bias is learnt
SUN_BIAS_MIN = 0.2                   # K at full sun; smaller slopes are noise
SUN_BIAS_MAX = 4.0
HEATING_OFF = 0.1                    # duty at or below this counts as heating off
EXPECTED_WEIGHT = 0.5                # weight of the thermal model's expectation in a one-sensor room
DUP_TOL = 0.05                       # K: two readings this close are "the same"
DUP_SHARE = 0.95                     # share of aligned 15-min means that must be the same
DUP_MIN_BUCKETS = 24                 # 6 h of aligned 15-min means at least
DUP_MIN_CHANGES = 8                  # the named sensor's own changes needed to judge
DUP_CHANGE_SHARE = 0.9               # share of them the thermostat makes at the same moment
DUP_SAME_TIME = timedelta(seconds=60)


def sources(room: RoomConfig) -> tuple[str, ...]:
    """Temperature source ids: ``room.climate`` first (its ``current_temperature``) unless the
    thermostat is a floor reading, then ``room.temperature_sources``."""
    out = [] if room.thermostat_sensor is ThermostatSensor.FLOOR else [room.climate]
    out += [e for e in room.temperature_sources if e != room.climate]
    return tuple(dict.fromkeys(out))


def reference(room: RoomConfig) -> str | None:
    """The source 2-source rooms anchor on: the configured reference, else the first
    non-thermostat source."""
    ids = sources(room)
    if room.reference_sensor in ids:
        return room.reference_sensor
    others = [e for e in ids if e != room.climate]
    return others[0] if others else (ids[0] if ids else None)


def effective_sources(room: RoomConfig, biases: Mapping[str, SensorBias]) -> tuple[str, ...]:
    """The sources that count in the blend: ``sources(room)`` less any duplicate (HH-45)."""
    return tuple(e for e in sources(room) if not _is_duplicate(biases.get(e)))


def _is_duplicate(b: SensorBias | None) -> bool:
    return b is not None and b.relative_to == "duplicate"


def _reference_among(room: RoomConfig, ids: Sequence[str]) -> str | None:
    if room.reference_sensor in ids:
        return room.reference_sensor
    others = [e for e in ids if e != room.climate]
    return others[0] if others else (ids[0] if ids else None)


def find_duplicates(room: RoomConfig, history: RoomHistory, *, now: datetime,
                    series: Mapping[str, Series] | None = None) -> dict[str, str]:
    """``{thermostat: named sensor}`` when the thermostat's own reading is the same physical sensor
    as one of the room's named sensors: their 15-min means agree within DUP_TOL for at least
    DUP_SHARE of the aligned samples in the window before ``now``, and the named sensor's changes
    come from the thermostat at the same moment (within DUP_SAME_TIME, to the same value) for at
    least DUP_CHANGE_SHARE of them. Near-identical independent sensors change at their own times."""
    if room.thermostat_sensor is ThermostatSensor.FLOOR:
        return {}
    src = series if series is not None else source_series(room, history)
    th = src.get(room.climate)
    if th is None or not th.points:
        return {}
    end = align(now, QUARTER)
    start = align(max(history.start, now - BIAS_WINDOW), QUARTER)
    if start < history.start:
        start += QUARTER
    th_means = resample(th, start, end, QUARTER, how="mean")
    th_points = [(t, v) for t, v in th.points if v is not None]
    for e in room.temperature_sources:
        s = src.get(e)
        if e == room.climate or s is None:
            continue
        pairs = [(a, b) for (_, a), (_, b) in zip(th_means, resample(s, start, end, QUARTER, how="mean"),
                                                  strict=True) if a is not None and b is not None]
        if len(pairs) < DUP_MIN_BUCKETS:
            continue
        if sum(abs(a - b) <= DUP_TOL for a, b in pairs) < DUP_SHARE * len(pairs):
            continue
        changes = [(t, v) for t, v in s.points[1:] if v is not None and start <= t < end]
        if len(changes) < DUP_MIN_CHANGES:
            continue
        hits = 0
        for t, v in changes:
            i = bisect_left(th_points, t - DUP_SAME_TIME, key=lambda p: p[0])
            while i < len(th_points) and th_points[i][0] <= t + DUP_SAME_TIME:
                if abs(th_points[i][1] - v) <= DUP_TOL:
                    hits += 1
                    break
                i += 1
        if hits >= DUP_CHANGE_SHARE * len(changes):
            return {room.climate: e}
    return {}


def source_series(room: RoomConfig, history: RoomHistory) -> dict[str, Series]:
    """Each source as a series (the thermostat's from its records)."""
    out: dict[str, Series] = {}
    for e in sources(room):
        if e == room.climate:
            out[e] = climate_series(history.climate, "current_temperature", history.end)
        else:
            out[e] = history.series.get(e, Series())
    return out


def readings_at(t: datetime, room: RoomConfig, history: RoomHistory, *,
                series: Mapping[str, Series] | None = None) -> dict[str, float | None]:
    """Each source's value at ``t`` (the thermostat's under ``room.climate``).

    ``series`` is ``source_series(room, history)`` when the caller has it already.
    """
    src = series if series is not None else source_series(room, history)
    return {e: value_at(src[e], t) if e in src else None for e in sources(room)}


def sun_at(t: datetime, room: RoomConfig, hub: HubConfig, history: RoomHistory) -> float:
    """Sun on the room's façade at ``t`` (0..1), from ``sunlight.sunlight_at``: the lux sensor,
    else Open-Meteo, else the weather entity's cloud cover, else 0 (a clear sky is never
    assumed). The engine uses this one value for the blend (role 3) and the thermal rows
    (role 2); ``conditions_at`` uses the same for feels-like (role 1)."""
    return sunlight_at(t, room, hub, history).value


def cloud_at(t: datetime, hub: HubConfig, history: RoomHistory) -> float | None:
    """The weather entity's cloud cover at ``t`` as 0..1, or None."""
    return weather_cloud_at(t, hub, history)


# --- learning --------------------------------------------------------------------------------


def _median_others(row: Mapping[str, float], i: str, b: Mapping[str, float]) -> float | None:
    others = [v - b[j] for j, v in row.items() if j != i]
    return statistics.median(others) if others else None


def _slope(points: Sequence[tuple[float, float]]) -> float:
    """Least squares through the origin: residual = slope · sun."""
    sxx = sum(s * s for s, _ in points)
    return sum(s * r for s, r in points) / sxx if sxx > 0 else 0.0


def learn_biases(room: RoomConfig, hub: HubConfig, history: RoomHistory, *, now: datetime,
                 prior: Mapping[str, SensorBias] | None = None) -> dict[str, SensorBias]:
    """Steady and sun bias per source from history before ``now``.

    3+ sources: against the consensus; 2: against the reference sensor; 1:
    nothing. Sun bias (role 3) only from buckets with the heating off, and
    only the part the other sources don't see. A source with too little data
    keeps its ``prior`` (or no bias).
    """
    prior = prior or {}
    src = source_series(room, history)
    dups = find_duplicates(room, history, now=now, series=src)
    marked = {d: SensorBias(entity_id=d, relative_to="duplicate", same_as=kept) for d, kept in dups.items()}
    ids = tuple(e for e in sources(room) if e not in dups)  # the thermostat's copy of a named sensor counts once
    if len(ids) < 2:
        return {e: SensorBias(entity_id=e, relative_to="none") for e in ids} | marked

    end = align(now, QUARTER)
    start = align(max(history.start, now - BIAS_WINDOW), QUARTER)
    if start < history.start:
        start += QUARTER
    cols = {e: resample(src[e], start, end, QUARTER, how="mean") for e in ids}
    heat = resample(heating_series(room, history), start, end, QUARTER, how="duty")
    buckets = []
    for k, (t0, _) in enumerate(heat):
        row = {e: cols[e][k][1] for e in ids if cols[e][k][1] is not None}
        mid = t0 + QUARTER / 2
        buckets.append((row, sun_at(mid, room, hub, history), heat[k][1]))

    if len(ids) >= 3:
        steady, counts = _consensus_biases(ids, buckets)
        relative = "consensus"
    else:
        ref = _reference_among(room, ids)
        other = next(e for e in ids if e != ref)
        diffs = [row[other] - row[ref] for row, s, _ in buckets
                 if other in row and ref in row and s < SUN_MIN]
        steady = {ref: 0.0, other: statistics.median(diffs) if diffs else 0.0}
        counts = {ref: len(diffs), other: len(diffs)}
        relative = "reference"

    sun = _sun_biases(ids, buckets, steady, _reference_among(room, ids) if relative == "reference" else None)

    out: dict[str, SensorBias] = dict(marked)
    for e in ids:
        if counts.get(e, 0) < MIN_BUCKETS and e in prior and not _is_duplicate(prior[e]):
            out[e] = prior[e]
            continue
        n = counts.get(e, 0)
        out[e] = SensorBias(entity_id=e, steady=round(steady[e], 3) if n >= MIN_BUCKETS else 0.0,
                            sun=round(sun.get(e, 0.0), 3), relative_to=relative, samples=n)
    return out


def _consensus_biases(ids: Sequence[str], buckets) -> tuple[dict[str, float], dict[str, int]]:
    """Iterated median: consensus = median of corrected sources; bias = median of reading -
    consensus; the biases' median is zero (the consensus is the room)."""
    rows = [row for row, s, _ in buckets if len(row) >= 3 and s < SUN_MIN]
    b = dict.fromkeys(ids, 0.0)
    for _ in range(6):
        cons = [statistics.median(v - b[e] for e, v in row.items()) for row in rows]
        new = {}
        for e in ids:
            res = [row[e] - c for row, c in zip(rows, cons, strict=True) if e in row]
            new[e] = statistics.median(res) if res else 0.0
        shift = statistics.median(new.values())
        new = {e: v - shift for e, v in new.items()}
        done = all(abs(new[e] - b[e]) < 1e-4 for e in ids)
        b = new
        if done:
            break
    counts = {e: sum(1 for row in rows if e in row) for e in ids}
    return b, counts


def _sun_biases(ids: Sequence[str], buckets, steady: Mapping[str, float],
                ref: str | None) -> dict[str, float]:
    """Sun bias per source (role 3), from sunny buckets with the heating off."""
    points: dict[str, list[tuple[float, float]]] = {e: [] for e in ids}
    for row, s, duty in buckets:
        if s < SUN_MIN or (duty is not None and duty > HEATING_OFF) or len(row) < 2:
            continue
        for e in row:
            m = _median_others(row, e, steady)
            if m is not None:
                points[e].append((s, row[e] - steady[e] - m))
    out: dict[str, float] = {}
    if ref is not None:  # two sources: one difference; sun only heats, so its sign says who's in sun
        other = next(e for e in ids if e != ref)
        pts = points[other]
        if sum(s for s, _ in pts) * 0.25 >= SUN_MIN_EXPOSURE:
            slope = _slope(pts)
            if slope >= SUN_BIAS_MIN:
                out[other] = min(slope, SUN_BIAS_MAX)
            elif slope <= -SUN_BIAS_MIN:
                out[ref] = min(-slope, SUN_BIAS_MAX)
        return out
    for e, pts in points.items():
        if sum(s for s, _ in pts) * 0.25 < SUN_MIN_EXPOSURE:
            continue
        slope = _slope(pts)
        if slope >= SUN_BIAS_MIN:
            out[e] = min(slope, SUN_BIAS_MAX)
    return out


# --- blending --------------------------------------------------------------------------------


def _weighted_median(values: Sequence[tuple[float, float]]) -> float:
    """Weighted median of (value, weight); at an exact half, the mean of the two around it."""
    pts = sorted(values)
    total = sum(w for _, w in pts)
    acc = 0.0
    for i, (v, w) in enumerate(pts):
        acc += w
        if abs(acc - total / 2) < 1e-9 and i + 1 < len(pts):
            return (v + pts[i + 1][0]) / 2
        if acc > total / 2:
            return v
    return pts[-1][0]


def _name(entity_id: str) -> str:
    return entity_id.split(".", 1)[-1].replace("_", " ")


def blend(readings: Mapping[str, float | None], biases: Mapping[str, SensorBias], *,
          room: RoomConfig, sun_on_facade: float, expected_temp: float | None = None) -> BlendResult:
    """Room temperature: weighted median of corrected sources.

    Each correction (steady + sun bias × ``sun_on_facade``, role 3) is
    clamped to ±2 K; a source's weight falls linearly to 0 as its expected
    sun excess reaches ``SUN_WEIGHT_K``. ``expected_temp`` (the thermal
    model's expectation) is mixed in when only one source is known.
    ``thermostat_sensor_bias`` = thermostat reading - room temperature.
    """
    ids = effective_sources(room, biases)
    ref = _reference_among(room, ids)
    copies = {b.same_as: d for d, b in biases.items() if _is_duplicate(b) and b.same_as}
    s = min(max(sun_on_facade, 0.0), 1.0)
    out: list[SourceReading] = []
    corrected: list[tuple[float, float]] = []
    for e in sources(room):
        x = readings.get(e)
        b = biases.get(e) or SensorBias(entity_id=e)
        if _is_duplicate(b):  # the thermostat's copy of a named sensor: shown, not counted
            out.append(SourceReading(entity_id=e, reading=x, bias=0.0, weight=0.0,
                                     reason=f"same sensor as {_name(b.same_as or '')}: counted once"))
            continue
        excess = b.sun * s
        corr = min(max(b.steady + excess, -MAX_CORRECTION), MAX_CORRECTION)
        weight = min(max(1.0 - excess / SUN_WEIGHT_K, 0.0), 1.0)
        if x is None:
            out.append(SourceReading(entity_id=e, reading=None, bias=round(corr, 3), weight=0.0,
                                     reason="unavailable"))
            continue
        why = _source_reason(e, b, excess, weight, ref)
        if e in copies:
            why = "same sensor as the thermostat" + ("" if why in ("agrees with the others", "the only sensor")
                                                     else f"; {why}")
        out.append(SourceReading(entity_id=e, reading=x, bias=round(corr, 3), weight=round(weight, 3),
                                 reason=why))
        corrected.append((x - corr, weight))

    reasons: list[Reason] = []
    if not corrected:
        t_room = expected_temp
        if expected_temp is not None:
            reasons.append(Reason(code="expected", text="no sensor available: using the heat-up model's estimate"))
    elif len(corrected) == 1 and expected_temp is not None:
        x, w = corrected[0]
        w = w * (1 - EXPECTED_WEIGHT)
        t_room = w * x + (1 - w) * expected_temp
        reasons.append(Reason(code="expected", text="one sensor: checked against the heat-up model",
                              delta=round(t_room - x, 3)))
    else:
        if sum(w for _, w in corrected) <= 0:  # every known source is in sun: fall back to equal weights
            corrected = [(v, 1.0) for v, _ in corrected]
            reasons.append(Reason(code="all_in_sun", text="every sensor is in the sun"))
        t_room = _weighted_median(corrected)

    if len(ids) >= 3:
        reasons.insert(0, Reason(code="sources", text=f"{len(ids)} sensors, biases learnt against their consensus"))
    elif len(ids) == 2:
        reasons.insert(0, Reason(code="sources",
                                 text=f"2 sensors: only their difference is known, anchored on {_name(ref)}"))
    elif ids:
        reasons.insert(0, Reason(code="sources", text="one sensor: nothing to compare it with"))

    bias = 0.0
    if room.thermostat_sensor is not ThermostatSensor.FLOOR and t_room is not None:
        th = readings.get(room.climate)
        if th is not None:
            bias = min(max(th - t_room, -MAX_CORRECTION), MAX_CORRECTION)
    return BlendResult(t_room=None if t_room is None else round(t_room, 3), sources=tuple(out),
                       thermostat_sensor_bias=round(bias, 3), reasons=tuple(reasons))


def _source_reason(e: str, b: SensorBias, excess: float, weight: float, ref: str | None) -> str:
    parts = []
    if b.relative_to == "reference" and e == ref:
        parts.append("the reference")
    if abs(b.steady) >= 0.2:
        side = "high" if b.steady > 0 else "low"
        against = f" against {_name(ref or '')}" if b.relative_to == "reference" else ""
        parts.append(f"reads {abs(b.steady):.1f} K {side} all the time{against}")
    if excess >= 0.1:
        parts.append(f"in sun: reads {excess:.1f} K high, weight {weight:.1f}")
    return "; ".join(parts) or ("agrees with the others" if b.relative_to != "none" else "the only sensor")
