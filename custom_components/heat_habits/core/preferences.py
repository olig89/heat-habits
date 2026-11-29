"""Preferred feels-like per 30-minute slot, weekday / weekend.

Evidence per slot comes from lessons and comfort-report targets:

- A lesson weighs fully in its own slot and the next 2 h, at half weight up
  to 4 h, never past the next lesson the same day (``held_until``) or local
  midnight.
- A report target weighs what ``lessons.report_targets`` gave it.
- Recency: weights halve every ``HALF_LIFE`` before the newest evidence (so
  old evidence keeps its weight when nothing newer contradicts it).

A slot with its own evidence: the weighted mean of it and the slot's
default (which weighs ``DEFAULT_WEIGHT``). A slot without: borrowed from the
neighbouring slots of the same day type and, weakly, the same slot of the
other day type. The default is the **frozen default** (``frozen_default``),
stored by the engine, never recomputed hourly.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from typing import Any

from .lessons import SLOT
from .slots import SLOTS_PER_DAY, slot_of, zone
from .types import DayType, Lesson, Slot

HOLD_FULL_SLOTS = 4                   # own slot + 2 h at full weight
HOLD_HALF_SLOTS = 4                   # then 2 h more at half weight
HALF_LIFE = timedelta(days=30)
DEFAULT_WEIGHT = 0.15                 # the frozen default, against 1 for a manual change
NEIGHBOUR_BORROW = {1: 0.5, 2: 0.25}  # same day type, slots away -> share borrowed
OTHER_DAY_BORROW = 0.03               # same slot, other day type: a pattern needs many lessons to carry over
FALLBACK = 21.0                       # only when there is no default and no evidence at all

ALL_SLOTS = tuple(Slot(day_type=d, index=i) for d in DayType for i in range(SLOTS_PER_DAY))


@dataclass(frozen=True, slots=True, kw_only=True)
class Preferences:
    """Per slot: (preferred feels-like, confidence 0..1, lessons behind it)."""

    fitted_at: datetime
    slots: Mapping[Slot, tuple[float, float, int]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"fitted_at": self.fitted_at.isoformat()}
        for d in DayType:
            out[d.value] = [list(self.slots.get(Slot(day_type=d, index=i), (None, 0.0, 0)))
                            for i in range(SLOTS_PER_DAY)]
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Preferences:
        slots = {}
        for d in DayType:
            for i, row in enumerate(data.get(d.value, ())):
                if row and row[0] is not None:
                    slots[Slot(day_type=d, index=i)] = (float(row[0]), float(row[1]), int(row[2]))
        return cls(fitted_at=datetime.fromisoformat(data["fitted_at"]), slots=slots)


def frozen_default(feels_like_then: float | Mapping[Slot, float]) -> dict[Slot, float]:
    """Before any lesson: each slot's default feels-like.

    A number: every slot gets it (the feels-like when the current setpoint
    was last set, or at the start of the bootstrap). A mapping (per slot, for
    a thermostat on a schedule): slots it leaves out get its median.
    """
    if isinstance(feels_like_then, Mapping):
        given = {s: float(v) for s, v in feels_like_then.items()}
        fill = statistics.median(given.values()) if given else FALLBACK
        return {s: round(given.get(s, fill), 3) for s in ALL_SLOTS}
    return dict.fromkeys(ALL_SLOTS, round(float(feels_like_then), 3))


def _spread(lesson: Lesson, z: tzinfo) -> list[tuple[datetime, float]]:
    """(time, weight factor) for each slot a lesson weighs in."""
    day = lesson.time.astimezone(z).date()
    out = []
    for k in range(HOLD_FULL_SLOTS + HOLD_HALF_SLOTS + 1):
        t = lesson.time + k * SLOT
        if k and (t.astimezone(z).date() != day or (lesson.held_until and t >= lesson.held_until)):
            break
        out.append((t, 1.0 if k <= HOLD_FULL_SLOTS else 0.5))
    return out


def fit_preferences(lessons: Sequence[Lesson], report_targets: Sequence[tuple[datetime, float, float]], *,
                    now: datetime, tz: str | tzinfo, default: Mapping[Slot, float]) -> Preferences:
    """Preferred feels-like per slot from lessons and report targets before ``now``."""
    z = zone(tz)
    items: list[tuple[datetime, float, float, int | None]] = []  # (time, target, weight, lesson index)
    for n, lesson in enumerate(lessons):
        if lesson.time >= now:
            continue
        for t, factor in _spread(lesson, z):
            items.append((t, lesson.feels_like_target, lesson.weight * factor, n))
    items += [(t, target, w, None) for t, target, w in report_targets if t < now]

    newest = max((t for t, *_ in items), default=now)
    own_w: dict[Slot, float] = defaultdict(float)
    own_sum: dict[Slot, float] = defaultdict(float)
    own_lessons: dict[Slot, set[int]] = defaultdict(set)
    for t, target, w, n in items:
        w *= 0.5 ** ((newest - t) / HALF_LIFE)
        s = slot_of(t, z)
        own_w[s] += w
        own_sum[s] += w * target
        if n is not None:
            own_lessons[s].add(n)

    fill = statistics.median(default.values()) if default else (
        statistics.fmean(target for _, target, *_ in items) if items else FALLBACK)
    out: dict[Slot, tuple[float, float, int]] = {}
    for s in ALL_SLOTS:
        d = default.get(s, fill)
        if own_w.get(s, 0.0) > 0:
            w, total = own_w[s], own_sum[s]
            count = len(own_lessons.get(s, ()))
        else:
            w = total = 0.0
            for k, share in NEIGHBOUR_BORROW.items():
                for i in (s.index - k, s.index + k):
                    if 0 <= i < SLOTS_PER_DAY:
                        n = Slot(day_type=s.day_type, index=i)
                        w += share * own_w.get(n, 0.0)
                        total += share * own_sum.get(n, 0.0)
            other = Slot(day_type=DayType.WEEKEND if s.day_type is DayType.WEEKDAY else DayType.WEEKDAY,
                         index=s.index)
            w += OTHER_DAY_BORROW * own_w.get(other, 0.0)
            total += OTHER_DAY_BORROW * own_sum.get(other, 0.0)
            count = 0
        value = (DEFAULT_WEIGHT * d + total) / (DEFAULT_WEIGHT + w)
        out[s] = (round(value, 3), round(w / (w + 1.0), 3), count)
    return Preferences(fitted_at=now, slots=out)


def preferred(prefs: Preferences, slot: Slot) -> tuple[float, float, int]:
    """(preferred feels-like, confidence 0..1, lessons behind it)."""
    if slot in prefs.slots:
        return prefs.slots[slot]
    values = [v for v, _, _ in prefs.slots.values()]
    return (statistics.median(values) if values else FALLBACK, 0.0, 0)
