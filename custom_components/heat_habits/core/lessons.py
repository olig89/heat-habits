"""Lessons: the setpoint changes that teach a preference, and comfort reports as targets.

- ``app`` (a person in HA) and ``wall`` (at the device) changes count;
  ``automation`` changes are ignored; ``unknown`` (old history, exports) count
  at half weight and are flagged. A different setpoint straight after a
  restart (``after_restart``) is a blip, not a lesson.
- Changes less than ``FIDDLE_WINDOW`` apart form one adjustment: if it ends
  where it started, it was fiddling (all skipped); otherwise it is one lesson
  at its first change's time with its final setpoint.
- A lesson holds until the next lesson the same local day (``held_until``);
  how long it weighs in which slots is ``preferences``' business.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta, tzinfo

from .series import align, mean
from .slots import slot_of, zone
from .types import ChangeSource, ComfortReport, Conditions, Feeling, Lesson, Series, SetpointChange

FIDDLE_WINDOW = timedelta(minutes=20)
UNKNOWN_WEIGHT = 0.5
REPORT_STEP = 0.5                     # K of feels-like a too cold / too warm report asks for
REPORT_HOURS = (7, 22)                # local hours a report covers when occupancy is unknown
SLOT = timedelta(minutes=30)
_COUNTED = {ChangeSource.APP, ChangeSource.WALL, ChangeSource.UNKNOWN}
_TINY = timedelta(microseconds=1)
_STEP = {Feeling.TOO_COLD: REPORT_STEP, Feeling.JUST_RIGHT: 0.0, Feeling.TOO_WARM: -REPORT_STEP}

FeelsLikeOf = Callable[[datetime, float], tuple[float, Conditions | None]]


def counts(change: SetpointChange) -> bool:
    """Whether a change can be a lesson (and counts for agreement): a person's, not a restart blip."""
    return change.source in _COUNTED and not change.after_restart


def lessons_from_changes(changes: Sequence[SetpointChange], *, room_id: str, now: datetime,
                         tz: str | tzinfo, feels_like_of: FeelsLikeOf) -> tuple[list[Lesson], datetime]:
    """The changes that count, as lessons, plus the time up to which changes are settled.

    Changes at or after ``now`` are ignored. An adjustment whose last change
    is newer than ``now - FIDDLE_WINDOW`` could still be undone, so it waits:
    the returned time is just before it (else ``now - FIDDLE_WINDOW``), and
    the caller passes only changes after that time next call.
    ``feels_like_of(t, setpoint)`` gives the feels-like that setpoint means at
    ``t`` (setpoint + correction - thermostat sensor bias) and the conditions.
    """
    counted = sorted((c for c in changes if c.time < now and counts(c)), key=lambda c: c.time)
    chains: list[list[SetpointChange]] = []
    for c in counted:
        if chains and c.time - chains[-1][-1].time <= FIDDLE_WINDOW:
            chains[-1].append(c)
        else:
            chains.append([c])
    settled = now - FIDDLE_WINDOW
    out: list[Lesson] = []
    for chain in chains:
        first, last = chain[0], chain[-1]
        if last.time > settled:
            settled = min(settled, first.time - _TINY)
            break
        if first.old is not None and abs(last.new - first.old) < 1e-6:
            continue  # undone within the window: fiddling
        target, conditions = feels_like_of(first.time, last.new)
        unknown = last.source is ChangeSource.UNKNOWN
        out.append(Lesson(time=first.time, room_id=room_id, old_setpoint=first.old, new_setpoint=last.new,
                          source=last.source, feels_like_target=round(target, 3),
                          weight=UNKNOWN_WEIGHT if unknown else 1.0, flagged=unknown,
                          user_id=last.user_id, conditions=conditions))
    return link_held(out, tz), settled


def link_held(lessons: Sequence[Lesson], tz: str | tzinfo) -> list[Lesson]:
    """Each lesson's ``held_until``: the next lesson the same local day, else None."""
    z = zone(tz)
    ordered = sorted(lessons, key=lambda x: x.time)
    out = []
    for i, lesson in enumerate(ordered):
        nxt = ordered[i + 1] if i + 1 < len(ordered) else None
        same_day = nxt is not None and nxt.time.astimezone(z).date() == lesson.time.astimezone(z).date()
        held = nxt.time if same_day else None
        out.append(lesson if lesson.held_until == held else replace(lesson, held_until=held))
    return out


def report_stretch(report: ComfortReport) -> tuple[datetime, datetime]:
    """The stretch a report covers: its start/end, or "now" = the 30-min slot it was made in."""
    if report.start is None and report.end is None:
        start = _floor_slot(report.made_at)
        return start, start + SLOT
    end = report.end or report.made_at
    return report.start or _floor_slot(end), end


def _floor_slot(t: datetime) -> datetime:
    return align(t, SLOT)


def report_targets(report: ComfortReport, *, now: datetime, tz: str | tzinfo, occupied: Series | None,
                   feels_like_at: Callable[[datetime], float | None],
                   preferred_at: Callable[[datetime], float | None] | None = None,
                   ) -> list[tuple[datetime, float, float]]:
    """(slot time, feels-like target, weight) for each slot a report covers.

    The target is the feels-like felt then ± ``REPORT_STEP`` (just right: no
    step, but it confirms the slot). The slots are those the room was
    occupied in (the occupancy series, when it has data for the stretch),
    else the 07:00-22:00 slots; a "now" report covers the slot it was made
    in. Weights: the report weighs like one manual change in each slot of the
    day (slots on several days of the same day type share that weight).
    Nothing before ``report.made_at``: a report takes effect when it is made.

    ``preferred_at(t)`` (the preference in effect then, when the caller has
    one) bounds the direction: "too cold" never asks for less than was
    already preferred (the room may still have been warming up), "too warm"
    never for more.
    """
    if now < report.made_at:
        return []
    z = zone(tz)
    start, end = report_stretch(report)
    end = min(end, report.made_at)
    is_now = report.start is None and report.end is None
    use_occ = (occupied is not None and not is_now
               and mean(occupied, start, end) is not None)
    times = []
    t = _floor_slot(start)
    while t < end:
        local = t.astimezone(z)
        if is_now:
            ok = True
        elif use_occ:
            ok = (mean(occupied, max(t, start), min(t + SLOT, end)) or 0.0) > 0
        else:
            ok = REPORT_HOURS[0] <= local.hour < REPORT_HOURS[1]
        if ok:
            times.append(t)
        t += SLOT
    felt = []
    for t in times:
        probe = min(t + SLOT / 2, report.made_at - _TINY)
        f = feels_like_at(max(probe, t))
        if f is not None:
            felt.append((t, f))
    per_slot = Counter(slot_of(t, z) for t, _ in felt)
    step = _STEP[report.feeling]
    out = []
    for t, f in felt:
        target = f + step
        p = preferred_at(t) if preferred_at is not None else None
        if p is not None and report.feeling is Feeling.TOO_COLD:
            target = max(target, p)
        elif p is not None and report.feeling is Feeling.TOO_WARM:
            target = min(target, p)
        out.append((t, round(target, 3), 1.0 / per_slot[slot_of(t, z)]))
    return out
