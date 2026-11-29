"""Lessons, comfort reports and preferences (HH-06)."""

from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.heat_habits.core.comfort import feels_like
from custom_components.heat_habits.core.lessons import (
    FIDDLE_WINDOW,
    lessons_from_changes,
    link_held,
    report_targets,
)
from custom_components.heat_habits.core.preferences import (
    Preferences,
    fit_preferences,
    frozen_default,
    preferred,
)
from custom_components.heat_habits.core.series import make_series, setpoint_changes
from custom_components.heat_habits.core.slots import slot_of
from custom_components.heat_habits.core.types import (
    ChangeSource,
    ClimateRecord,
    ComfortReport,
    Conditions,
    DayType,
    Feeling,
    GlassAmount,
    SetpointChange,
    Slot,
)

from .synth import START, TZ, room

TUESDAY = START + timedelta(days=1)


def local(day: int, hh: int, mm: int = 0) -> datetime:
    return datetime(2026, 11, 16 + day, hh, mm, tzinfo=TZ)


def change(t, old, new, source=ChangeSource.APP, **kw):
    return SetpointChange(time=t, old=old, new=new, source=source, **kw)


def same(t, sp):  # feels-like of a setpoint: the setpoint itself (no correction, no bias)
    return sp, None


def learn(changes, now=None):
    return lessons_from_changes(changes, room_id="room", now=now or local(7, 0), tz=TZ, feels_like_of=same)


def pref(prefs, day_type, hh, mm=0):
    return preferred(prefs, Slot(day_type=day_type, index=hh * 2 + mm // 30))[0]


DEFAULT = frozen_default(21.0)


def test_app_and_wall_count_automation_is_ignored_unknown_half_flagged():
    lessons, _ = learn([
        change(local(1, 7), 21.0, 22.0, ChangeSource.APP, user_id="u1"),
        change(local(1, 22), 22.0, 21.0, ChangeSource.WALL),
        change(local(2, 6), 21.0, 19.0, ChangeSource.AUTOMATION),
        change(local(2, 9), 19.0, 21.5, ChangeSource.UNKNOWN),
    ])
    assert [(x.time, x.new_setpoint, x.source) for x in lessons] == [
        (local(1, 7), 22.0, ChangeSource.APP), (local(1, 22), 21.0, ChangeSource.WALL),
        (local(2, 9), 21.5, ChangeSource.UNKNOWN)]
    assert lessons[0].user_id == "u1" and lessons[0].weight == 1.0 and not lessons[0].flagged
    assert lessons[2].weight == 0.5 and lessons[2].flagged
    assert lessons[0].held_until == local(1, 22) and lessons[1].held_until is None


def test_fiddling_is_ignored_and_a_quick_series_is_one_lesson():
    lessons, _ = learn([
        change(local(2, 18), 21.0, 23.0, ChangeSource.WALL),
        change(local(2, 18, 10), 23.0, 21.0, ChangeSource.WALL),       # undone: fiddling
        change(local(3, 7), 21.0, 21.5), change(local(3, 7, 5), 21.5, 22.0),  # one adjustment
    ])
    assert [(x.time, x.old_setpoint, x.new_setpoint) for x in lessons] == [(local(3, 7), 21.0, 22.0)]


def test_restart_blip_is_not_a_lesson():
    recs = [ClimateRecord(time=local(3, 2, 50), hvac_mode="heat", setpoint=21.0, current_temperature=21.0),
            ClimateRecord(time=local(3, 3), hvac_mode=None, setpoint=None, current_temperature=None),
            ClimateRecord(time=local(3, 3, 2), hvac_mode="off", setpoint=None, current_temperature=21.0),
            ClimateRecord(time=local(3, 3, 5), hvac_mode="heat", setpoint=21.0, current_temperature=21.0),
            ClimateRecord(time=local(4, 3), hvac_mode=None, setpoint=None, current_temperature=None),
            ClimateRecord(time=local(4, 3, 5), hvac_mode="heat", setpoint=18.0, current_temperature=21.0,
                          source=ChangeSource.WALL)]
    changes = setpoint_changes(recs)
    assert len(changes) == 1 and changes[0].after_restart
    assert learn(changes)[0] == []


def test_recent_changes_wait_until_settled():
    t = local(3, 7)
    changes = [change(local(2, 7), 21.0, 22.0), change(t, 22.0, 23.0)]
    lessons, settled = learn(changes, now=t + timedelta(minutes=10))
    assert [x.time for x in lessons] == [local(2, 7)] and settled < t
    # Undone 15 minutes later: fiddling, never a lesson.
    undo = changes + [change(t + timedelta(minutes=15), 23.0, 22.0)]
    lessons, settled = learn([c for c in undo if c.time > settled], now=t + timedelta(minutes=40))
    assert lessons == [] and settled == t + timedelta(minutes=40) - FIDDLE_WINDOW
    # Kept: a lesson once the window has passed.
    lessons, _ = learn([c for c in changes if c.time > local(2, 8)], now=t + timedelta(minutes=21))
    assert [x.time for x in lessons] == [t]
    # Nothing at or after now.
    assert learn(changes, now=t)[0][-1].time == local(2, 7)


def test_feels_like_target_comes_from_the_callback():
    def corrected(t, sp):
        return sp + 0.4 - 0.3, Conditions(time=t, t_room=21.0)

    (lesson,), _ = lessons_from_changes([change(local(1, 7), 21.0, 22.0)], room_id="room", now=local(2, 0),
                                        tz=TZ, feels_like_of=corrected)
    assert lesson.feels_like_target == pytest.approx(22.1) and lesson.conditions.t_room == 21.0


def test_weekday_morning_raise_is_learnt_for_weekdays_only_and_holds_about_two_hours():
    lessons, _ = learn([change(TUESDAY.replace(hour=7), 21.0, 22.0)])
    p = fit_preferences(lessons, [], now=local(7, 0), tz=TZ, default=DEFAULT)
    wd, we = DayType.WEEKDAY, DayType.WEEKEND
    for hh, mm in ((7, 0), (7, 30), (8, 0), (8, 30), (9, 0)):
        assert pref(p, wd, hh, mm) > 21.8, (hh, mm)
    assert 21.5 < pref(p, wd, 10, 0) < 22.0           # half weight up to 4 h
    assert pref(p, wd, 13, 0) == pytest.approx(21.0)  # gone by early afternoon
    assert pref(p, wd, 7, 0) - 21.0 > 5 * (pref(p, we, 7, 0) - 21.0)  # weekends barely move
    assert pref(p, wd, 6, 30) > 21.3                  # the slot before borrows a little
    v, conf, n = preferred(p, Slot(day_type=wd, index=14))
    assert n == 1 and 0.4 < conf < 0.7
    assert preferred(p, Slot(day_type=wd, index=26))[1:] == (0.0, 0)


def test_hold_ends_at_the_next_lesson():
    lessons, _ = learn([change(TUESDAY.replace(hour=7), 21.0, 23.0), change(TUESDAY.replace(hour=8), 23.0, 21.0)])
    p = fit_preferences(lessons, [], now=local(7, 0), tz=TZ, default=DEFAULT)
    assert pref(p, DayType.WEEKDAY, 7, 30) > 22.5 and pref(p, DayType.WEEKDAY, 8, 30) < 21.2


def test_recency_newer_lessons_weigh_more():
    lessons, _ = learn([change(local(1, 7) - timedelta(days=42), 21.0, 20.0),
                        change(local(1, 7), 20.0, 23.0)])
    p = fit_preferences(lessons, [], now=local(7, 0), tz=TZ, default=DEFAULT)
    assert pref(p, DayType.WEEKDAY, 7) > 22.0


def test_too_cold_report_raises_daytime_slots_by_the_bounded_step():
    report = ComfortReport(room_id="room", feeling=Feeling.TOO_COLD, start=local(4, 0), end=local(6, 23),
                           made_at=local(6, 23))
    assert report_targets(report, now=local(6, 22), tz=TZ, occupied=None, feels_like_at=lambda t: 21.0) == []
    targets = report_targets(report, now=local(7, 0), tz=TZ, occupied=None, feels_like_at=lambda t: 21.0)
    assert {t.astimezone(TZ).hour for t, _, _ in targets} == set(range(7, 22))
    assert all(target == 21.5 for _, target, _ in targets)
    # Each slot of the day weighs like one manual change, shared over the days it covers.
    by_slot: dict = {}
    for t, _, w in targets:
        by_slot[slot_of(t, TZ)] = by_slot.get(slot_of(t, TZ), 0) + w
    assert all(w == pytest.approx(1.0) for w in by_slot.values())
    p = fit_preferences([], targets, now=local(7, 0), tz=TZ, default=DEFAULT)
    for dt in DayType:
        for hh in (8, 12, 18):
            assert 21.4 <= pref(p, dt, hh) <= 21.5, (dt, hh)
    assert pref(p, DayType.WEEKEND, 3) == pytest.approx(21.0)  # night slots unchanged


def test_reports_use_occupancy_when_known_and_just_right_confirms():
    occupied = make_series([(local(4, 0), 0.0), (local(4, 18), 1.0), (local(4, 20), 0.0)], local(7, 0))
    report = ComfortReport(room_id="room", feeling=Feeling.JUST_RIGHT, start=local(4, 0), end=local(5, 0),
                           made_at=local(5, 0))
    targets = report_targets(report, now=local(5, 0), tz=TZ, occupied=occupied, feels_like_at=lambda t: 21.7)
    assert [t.astimezone(TZ).hour for t, _, _ in targets] == [18, 18, 19, 19]
    assert all(x == 21.7 for _, x, _ in targets)
    # "Now": the slot the report was made in, from then on.
    now_report = ComfortReport(room_id="room", feeling=Feeling.TOO_WARM, made_at=local(5, 23, 40))
    (t, target, w), = report_targets(now_report, now=local(5, 23, 40), tz=TZ, occupied=occupied,
                                     feels_like_at=lambda t: 22.0)
    assert t == local(5, 23, 30) and target == 21.5 and w == 1.0


def test_frozen_default_gives_a_raised_suggestion_when_it_gets_colder_outside():
    r = room(glass=GlassAmount.HIGH)
    then = feels_like(Conditions(time=START, t_room=21.0, t_out=3.0), r)
    default = frozen_default(21.0 + then.correction)  # the setpoint 21.0, set at those conditions
    p = fit_preferences([], [], now=local(5, 0), tz=TZ, default=default)
    target = pref(p, DayType.WEEKDAY, 12)
    assert target == pytest.approx(then.value)
    mild = feels_like(Conditions(time=START, t_room=21.0, t_out=3.0), r)
    cold = feels_like(Conditions(time=START, t_room=21.0, t_out=-2.0), r)
    # setpoint = preferred - correction + bias (bias 0 here)
    assert target - mild.correction == pytest.approx(21.0)
    assert target - cold.correction > 21.0 + 0.05


def test_per_slot_default_and_serialisation():
    night = {Slot(day_type=DayType.WEEKDAY, index=i): 18.0 for i in range(12)}
    d = frozen_default(night | {Slot(day_type=DayType.WEEKDAY, index=30): 21.0})
    assert d[Slot(day_type=DayType.WEEKDAY, index=3)] == 18.0 and len(d) == 96
    lessons, _ = learn([change(local(1, 7), 21.0, 22.0)])
    p = fit_preferences(lessons, [], now=local(7, 0), tz=TZ, default=d)
    assert Preferences.from_dict(p.to_dict()) == p


def test_link_held_recomputes_over_batches():
    a, _ = learn([change(local(1, 7), 21.0, 22.0)], now=local(1, 12))
    b, _ = learn([change(local(1, 18), 22.0, 21.0)], now=local(1, 20))
    linked = link_held(a + b, TZ)
    assert linked[0].held_until == local(1, 18) and linked[1].held_until is None


def test_report_direction_is_bounded_by_the_preference_then():
    report = ComfortReport(room_id="room", feeling=Feeling.TOO_COLD, start=local(1, 7), end=local(1, 8),
                           made_at=local(1, 8))
    # Still warming up after a raise to 22: felt 21, so "too cold" mustn't ask for 21.5.
    targets = report_targets(report, now=local(1, 8), tz=TZ, occupied=None, feels_like_at=lambda t: 21.0,
                             preferred_at=lambda t: 22.0)
    assert [x for _, x, _ in targets] == [22.0, 22.0]
    warm = replace(report, feeling=Feeling.TOO_WARM)
    targets = report_targets(warm, now=local(1, 8), tz=TZ, occupied=None, feels_like_at=lambda t: 23.0,
                             preferred_at=lambda t: 22.0)
    assert [x for _, x, _ in targets] == [22.0, 22.0]
    targets = report_targets(report, now=local(1, 8), tz=TZ, occupied=None, feels_like_at=lambda t: 21.0,
                             preferred_at=lambda t: 21.2)
    assert [x for _, x, _ in targets] == [21.5, 21.5]


def test_report_moves_a_slot_by_at_most_the_step():
    # HH-17: the felt feels-like was well above the preference (sun, a warm floor): +0.5 at most.
    report = ComfortReport(room_id="room", feeling=Feeling.TOO_COLD, start=local(1, 7), end=local(1, 8),
                           made_at=local(1, 8))
    targets = report_targets(report, now=local(1, 8), tz=TZ, occupied=None, feels_like_at=lambda t: 26.1,
                             preferred_at=lambda t: 25.0)
    assert [x for _, x, _ in targets] == [25.5, 25.5]
    ok = replace(report, feeling=Feeling.JUST_RIGHT)
    targets = report_targets(ok, now=local(1, 8), tz=TZ, occupied=None, feels_like_at=lambda t: 23.0,
                             preferred_at=lambda t: 22.0)
    assert [x for _, x, _ in targets] == [22.5, 22.5]


def test_sparse_occupancy_falls_back_to_daytime():
    # One occupied half-hour in a 3-day stretch says nothing about when the room is used.
    occupied = make_series([(local(2, 0), 0.0), (local(4, 13, 40), 1.0), (local(4, 14, 5), 0.0)], local(7, 0))
    report = ComfortReport(room_id="room", feeling=Feeling.TOO_COLD, start=local(2, 0), end=local(5, 0),
                           made_at=local(5, 0))
    targets = report_targets(report, now=local(5, 0), tz=TZ, occupied=occupied, feels_like_at=lambda t: 21.0)
    assert {t.astimezone(TZ).hour for t, _, _ in targets} == set(range(7, 22))


def test_occupied_times_of_day_cover_every_day_type_the_stretch_touches():
    # Occupied 07:00-09:00 on weekdays only; the stretch runs Thu 00:00 to Sat 12:00.
    occupied = make_series([(local(d, h), v) for d in range(3, 5) for h, v in ((0, 0.0), (7, 1.0), (9, 0.0))],
                           local(7, 0))
    report = ComfortReport(room_id="room", feeling=Feeling.TOO_COLD, start=local(3, 0), end=local(5, 12),
                           made_at=local(5, 12))
    targets = report_targets(report, now=local(5, 12), tz=TZ, occupied=occupied, feels_like_at=lambda t: 21.0)
    slots = {slot_of(t, TZ) for t, _, _ in targets}
    assert slots == {Slot(day_type=d, index=i) for d in DayType for i in range(14, 18)}
    by_slot: dict = {}
    for t, _, w in targets:
        by_slot[slot_of(t, TZ)] = by_slot.get(slot_of(t, TZ), 0) + w
    assert all(w == pytest.approx(1.0) for w in by_slot.values())


def test_saturday_evening_after_a_report_made_saturday_afternoon():
    report = ComfortReport(room_id="room", feeling=Feeling.TOO_COLD, start=local(2, 0), end=local(5, 14),
                           made_at=local(5, 14))
    targets = report_targets(report, now=local(5, 14), tz=TZ, occupied=None, feels_like_at=lambda t: 21.0)
    weekend = {slot_of(t, TZ).index for t, _, _ in targets if slot_of(t, TZ).day_type is DayType.WEEKEND}
    assert weekend == set(range(14, 44))  # 07:00-22:00, the evening included
    assert all(t < local(5, 14) for t, _, _ in targets)


def test_report_slots_step_through_dst_in_utc():
    tz = ZoneInfo("Europe/Berlin")
    start = datetime(2026, 10, 24, 0, 0, tzinfo=tz)  # clocks go back on Sun 25 Oct
    report = ComfortReport(room_id="room", feeling=Feeling.TOO_COLD, start=start,
                           end=datetime(2026, 10, 26, 0, 0, tzinfo=tz), made_at=datetime(2026, 10, 26, 0, 0, tzinfo=tz))
    targets = report_targets(report, now=report.made_at, tz=tz, occupied=None, feels_like_at=lambda t: 21.0)
    hours = [t.astimezone(tz).strftime("%a %H:%M") for t, _, _ in targets]
    assert len(hours) == 60 and len(set(hours)) == 60
    assert hours[0] == "Sat 07:00" and hours[-1] == "Sun 21:30"
