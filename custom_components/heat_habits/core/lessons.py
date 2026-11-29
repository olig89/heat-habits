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
from datetime import UTC, datetime, timedelta, tzinfo

from .series import align, mean
from .slots import slot_of, zone
from .types import ChangeSource, ComfortReport, Conditions, DayType, Feeling, Lesson, Series, SetpointChange, Slot

FIDDLE_WINDOW = timedelta(minutes=20)
UNKNOWN_WEIGHT = 0.5
REPORT_STEP = 0.5                     # K of feels-like a too cold / too warm report asks for
REPORT_HOURS = (7, 22)                # local hours a report covers when occupancy is unknown
MIN_OCCUPIED_SLOTS = 4                # times of day occupancy must mark before it picks a report's slots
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

    **Which slots.** A "now" report covers the slot it was made in. A
    stretch covers, on each day type it touches, the times of day the room
    was occupied during the stretch (the occupancy series), or else
    07:00-22:00. Occupancy decides only when it marks at least
    ``MIN_OCCUPIED_SLOTS`` times of day: a sensor that rarely triggers says
    little about when the room is used. A time of day the stretch didn't
    reach on a day type it touches (a report made Saturday 14:00 and
    Saturday evening) takes the feels-like felt at that time of day on the
    stretch's latest day that had it.

    **Targets.** The feels-like felt then ± ``REPORT_STEP`` (just right: no
    step, but it confirms the slot). ``preferred_at(t)`` (the preference in
    effect, when the caller has one) bounds it: a report moves a slot by at
    most the step from that preference, and "too cold" never asks for less
    than it (the room may still have been warming up), "too warm" never for
    more.

    **Weights.** Like one manual change in each slot of the day (several days
    of the same day type share it). Nothing before ``report.made_at``: a
    report takes effect when it is made.
    """
    if now < report.made_at:
        return []
    z = zone(tz)
    start, end = report_stretch(report)
    # Step in UTC: adding 30 minutes to a zoneinfo-local time steps the wall clock across DST.
    start, made = start.astimezone(UTC), report.made_at.astimezone(UTC)
    end = min(end.astimezone(UTC), made)
    is_now = report.start is None and report.end is None
    times = []
    t = _floor_slot(start)
    while t < end:
        times.append(t)
        t += SLOT

    def felt_at(t: datetime) -> float | None:
        return feels_like_at(max(min(t + SLOT / 2, made - _TINY), t))

    items: list[tuple[datetime, float]] = []  # (a time in the slot, felt then)
    if is_now:
        items = [(t, f) for t in times if (f := felt_at(t)) is not None]
    else:
        hours = set(range(REPORT_HOURS[0] * 2, REPORT_HOURS[1] * 2))
        if occupied is not None:
            occ = {slot_of(t, z).index for t in times
                   if (mean(occupied, max(t, start), min(t + SLOT, end)) or 0.0) > 0}
            if len(occ) >= MIN_OCCUPIED_SLOTS:
                hours = occ
        latest: dict[int, float] = {}
        for t in times:
            i = slot_of(t, z).index
            if i in hours and (f := felt_at(t)) is not None:
                items.append((t, f))
                latest[i] = f
        covered = {slot_of(t, z) for t, _ in items}
        for d in sorted({slot_of(t, z).day_type for t in times}):
            for i in sorted(hours):
                if Slot(day_type=d, index=i) not in covered and i in latest:
                    t = _slot_time_before(d, i, end, z)
                    if t is not None:
                        items.append((t, latest[i]))

    per_slot = Counter(slot_of(t, z) for t, _ in items)
    step = _STEP[report.feeling]
    out = []
    for t, f in items:
        target = f + step
        p = preferred_at(t) if preferred_at is not None else None
        if p is not None:
            lo, hi = p - REPORT_STEP, p + REPORT_STEP
            if report.feeling is Feeling.TOO_COLD:
                lo = p
            elif report.feeling is Feeling.TOO_WARM:
                hi = p
            target = min(max(target, lo), hi)
        out.append((t, round(target, 3), 1.0 / per_slot[slot_of(t, z)]))
    return sorted(out)


def _slot_time_before(day_type: DayType, index: int, before: datetime, z: tzinfo) -> datetime | None:
    """The latest time in slot (day_type, index) before ``before``, within a week (UTC)."""
    day = before.astimezone(z).date()
    for back in range(8):
        d = day - timedelta(days=back)
        t = datetime(d.year, d.month, d.day, index // 2, 30 * (index % 2), tzinfo=z).astimezone(UTC)
        if t < before and slot_of(t, z) == Slot(day_type=day_type, index=index):
            return t
    return None
