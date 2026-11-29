"""The suggested setpoint, its reasons and one-line explanation, and the agreement score.

``setpoint = preferred_feels_like − correction + thermostat_sensor_bias``:
the feels-like the household prefers in this slot, less what the room's
surfaces and sun add to the air (``FeelsLike.correction``), plus what the
thermostat's own sensor reads above the room (it regulates on that). Then
clamped to the room's limits and rounded to the thermostat's step.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from datetime import datetime, timedelta

from .lessons import report_stretch
from .preferences import spread
from .slots import slot_of, zone
from .types import (
    BlendResult,
    ChangeSource,
    ComfortReport,
    Conditions,
    DayType,
    FeelsLike,
    Feeling,
    HeatingEffect,
    Lesson,
    Reason,
    RoomConfig,
    SetpointChange,
    Slot,
    Suggestion,
)

AGREEMENT_WINDOW = timedelta(days=14)
AGREEMENT_MIN_N = 10
EFFECT_BEFORE = timedelta(minutes=1)
LESSONS_SHOWN = 8           # "n of the last 8 ..."
PART_MIN = 0.05             # K: smaller feels-like parts aren't reasons
WARM_IDLE = "the room is warmer than its setpoint without heating: no change suggested"
_MANUAL = {ChangeSource.APP, ChangeSource.WALL}
_DAYS = ("Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays", "Sundays")
_FEELING = {Feeling.TOO_COLD: "too cold", Feeling.JUST_RIGHT: "just right", Feeling.TOO_WARM: "too warm"}


def round_to_step(value: float, step: float) -> float:
    """Round half up to the thermostat's step (22.25 at 0.5 -> 22.5)."""
    if step <= 0:
        return value
    return round(math.floor(value / step + 0.5 + 1e-9) * step, 2)


def _slot_time(slot: Slot) -> str:
    return f"{slot.index // 2:02d}:{30 * (slot.index % 2):02d}"


def _lessons_basis(slot: Slot, lessons: Sequence[Lesson], tz) -> Reason | None:
    z = zone(tz)
    hits = [x for x in lessons if any(slot_of(t, z) == slot for t, _ in spread(x, z))]
    if not hits:
        return None
    hits = sorted(hits, key=lambda x: x.time)[-LESSONS_SHOWN:]
    value, n = Counter(x.new_setpoint for x in hits).most_common(1)[0]
    m = len(hits)
    weekdays = {x.time.astimezone(z).weekday() for x in hits}
    if len(weekdays) == 1:
        noun = _DAYS[next(iter(weekdays))] if m > 1 else _DAYS[next(iter(weekdays))][:-1]
    elif slot.day_type is DayType.WEEKDAY:
        noun = "weekdays" if m > 1 else "weekday"
    else:
        noun = "weekend days" if m > 1 else "weekend day"
    at = _slot_time(slot_of(hits[-1].time, z))
    if n == m:
        text = f"you set {value:.1f} around {at} on {n} {noun}" if m > 1 else f"you set {value:.1f} around {at} on a {noun}"
    else:
        text = f"you set {value:.1f} around {at} on {n} of the last {m} {noun} with a change then"
    flagged = sum(1 for x in hits if x.flagged)
    if flagged:
        text += f" ({flagged} from history of unknown origin, counted at half weight)"
    return Reason(code="lessons", text=text)


def _report_basis(now: datetime, reports: Sequence[ComfortReport], tz) -> Reason | None:
    made = [r for r in reports if r.made_at <= now]
    if not made:
        return None
    r = max(made, key=lambda x: x.made_at)
    z = zone(tz)
    start, end = report_stretch(r)
    if r.start is None and r.end is None:
        when = f"at {r.made_at.astimezone(z):%a %H:%M}"
    else:
        when = f"{start.astimezone(z):%a %d %b %H:%M} to {end.astimezone(z):%a %d %b %H:%M}"
    return Reason(code="report", text=f"you said it was {_FEELING[r.feeling]} ({when})")


def _join(parts: Sequence[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def suggest(*, now: datetime, room: RoomConfig, slot: Slot, preferred_feels_like: float,
            confidence: float, lesson_count: int, feels_like: FeelsLike, blend: BlendResult,
            heating_effect: HeatingEffect = HeatingEffect.UNKNOWN,
            lessons: Sequence[Lesson] = (), conditions: Conditions | None = None,
            reports: Sequence[ComfortReport] = (), tz: str = "UTC",
            beyond_reach: bool = False, current_setpoint: float | None = None,
            warm_idle: bool = False) -> Suggestion:
    """``preferred_feels_like - correction + thermostat_sensor_bias``, clamped and rounded.

    The explanation leads with the setpoint and names the feels-like target in
    words: "25.0: <what it rests on>; to feel like 24.5 while it's -2 °C
    outside: the windows feel 0.5 K colder, so the thermostat gets 25.0".

    Reasons, most important first: what the preference rests on (lessons in
    this slot, a comfort report, or the frozen default), the feels-like
    parts (as their effect on the setpoint), the thermostat's sensor bias,
    the clamp, and the heating check (``heating_effect`` NONE or WEAK, or
    ``beyond_reach``: the heat-up model says it won't get there within its
    horizon). ``tz`` is the hub's, for the lesson and report wording.
    """
    bias = blend.thermostat_sensor_bias
    raw = preferred_feels_like - feels_like.correction + bias
    setpoint = min(max(round_to_step(raw, room.step), room.clamp_min), room.clamp_max)

    reasons: list[Reason] = []
    basis = _lessons_basis(slot, lessons, tz)
    report = _report_basis(now, reports, tz)
    if basis:
        reasons.append(basis)
    if report:
        reasons.append(report)
    held = False
    if not basis and not report:
        reasons.append(Reason(code="default", text=f"no changes learnt for {slot.label} yet, so it keeps "
                                                   "what the current setpoint felt like when it was set"))
        # The default alone never raises the setpoint of a room already above it with the heating idle.
        if warm_idle and current_setpoint is not None:
            reasons.append(Reason(code="warm_idle", text=WARM_IDLE))
            if setpoint > current_setpoint:
                setpoint, held = current_setpoint, True
    parts = sorted((p for p in feels_like.parts if p.delta is not None and abs(p.delta) >= PART_MIN),
                   key=lambda p: -abs(p.delta or 0.0))
    reasons += [Reason(code=p.code, text=p.text, delta=round(-(p.delta or 0.0), 3)) for p in parts]
    if abs(bias) >= 0.1:
        side = "high" if bias > 0 else "low"
        reasons.append(Reason(code="sensor", text=f"the thermostat reads {abs(bias):.1f} K {side}",
                              delta=round(bias, 3)))
    if setpoint in (room.clamp_min, room.clamp_max) and abs(raw - setpoint) > room.step / 2:
        reasons.append(Reason(code="clamp", text=f"limited to {setpoint:.1f} (wanted {raw:.1f})",
                              delta=round(setpoint - raw, 3)))
    if heating_effect is HeatingEffect.NONE:
        reasons.append(Reason(code="heating", text="heating doesn't seem to change this room's temperature, "
                                                   "so it may not get there"))
    elif heating_effect is HeatingEffect.WEAK:
        reasons.append(Reason(code="heating", text="heating is weak here, so it may be slow to get there"))
    elif beyond_reach:
        reasons.append(Reason(code="heating", text="the heating can't get there within 12 hours"))

    # Lead with the setpoint (what the sensor shows), name the feels-like target in words (HH-21).
    why = [p.text for p in parts[:2] if abs(p.delta or 0.0) >= 0.1]
    if abs(bias) >= 0.1:
        why.append(f"the thermostat reads {abs(bias):.1f} K {'high' if bias > 0 else 'low'}")
    lead = (basis or report or reasons[0]).text
    explanation = f"{setpoint:.1f}: {lead}; to feel like {preferred_feels_like:.1f}"
    t_out = conditions.t_out if conditions else None
    if t_out is not None:
        explanation += f" while it's {round(t_out):d} °C outside"  # round first: never "-0 °C"
    if why:
        explanation += f": {_join(why)}"
    explanation += f", so the thermostat gets {setpoint:.1f}"
    if held:  # the setpoint stays where it is
        explanation = f"{setpoint:.1f}: {WARM_IDLE}, so the thermostat stays at {setpoint:.1f}"
    if heating_effect is HeatingEffect.NONE:
        explanation += " (but heating doesn't seem to change this room's temperature)"

    return Suggestion(time=now, setpoint=setpoint, preferred_feels_like=round(preferred_feels_like, 3),
                      correction=feels_like.correction, thermostat_sensor_bias=bias, slot=slot,
                      confidence=confidence, lesson_count=lesson_count, reasons=tuple(reasons),
                      explanation=explanation, raw_setpoint=round(raw, 3))


def agreement(changes: Sequence[SetpointChange], suggestions: Sequence[Suggestion | tuple[datetime, float]], *,
              now: datetime, step: float, window: timedelta = AGREEMENT_WINDOW,
              min_n: int = AGREEMENT_MIN_N) -> tuple[float | None, int]:
    """Share of manual (app/wall) changes in the ``window`` before ``now`` whose new setpoint is
    within ``step / 2`` of the suggestion in effect 1 minute before; ``(None, n)`` while n < min_n.

    ``suggestions`` are ``Suggestion``s or ``(time, setpoint)`` pairs (what the engine stores).
    A change with no suggestion before it isn't counted.
    """
    pts = sorted(((s.time, s.setpoint) if isinstance(s, Suggestion) else (s[0], s[1]) for s in suggestions),
                 key=lambda p: p[0])
    agreed = n = 0
    for c in changes:
        if c.source not in _MANUAL or c.after_restart or not (now - window <= c.time < now):
            continue
        before = c.time - EFFECT_BEFORE
        shown = None
        for t, sp in pts:
            if t > before:
                break
            shown = sp
        if shown is None:
            continue
        n += 1
        agreed += abs(c.new - shown) <= step / 2 + 1e-9
    if n < min_n:
        return None, n
    return agreed / n, n
