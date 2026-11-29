"""RoomEngine over the synthetic fixture (HH-08)."""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from custom_components.heat_habits.core.engine import RoomEngine
from custom_components.heat_habits.core.snapshot import load_snapshot
from custom_components.heat_habits.core.types import (
    ChangeSource,
    ComfortReport,
    Feeling,
    RoomHistory,
    Series,
)

BASIC = Path(__file__).resolve().parents[1] / "fixtures" / "snapshot_basic"


@pytest.fixture(scope="module")
def snap():
    return load_snapshot(BASIC)


@pytest.fixture(scope="module")
def hist(snap):
    return snap.room_history("test_room")


def local(snap, day, hh, mm=0):
    return snap.start + timedelta(days=day, hours=hh, minutes=mm)


def run(snap, hist, until, *, reports=True, start_day=1):
    eng = RoomEngine(snap.room("test_room"), snap.hub)
    if reports:
        for r in snap.reports:
            eng.add_report(r)
    t = local(snap, start_day, 0)
    eng.nightly_refit(t, hist)
    states = []
    while t <= until:
        if t.astimezone(snap.start.tzinfo).hour == 3:
            eng.nightly_refit(t, hist)
        states.append(eng.hourly_step(t, hist))
        t += timedelta(hours=1)
    return eng, states


@pytest.fixture(scope="module")
def week(snap, hist):
    return run(snap, hist, snap.end - timedelta(hours=1))


def truncated(h: RoomHistory, now: datetime) -> RoomHistory:
    def cut(s: Series) -> Series:
        return Series(points=tuple(p for p in s.points if p[0] < now), end=now)
    return replace(h, end=now, climate=tuple(r for r in h.climate if r.time < now),
                   series={e: cut(s) for e, s in h.series.items()},
                   attributes={e: {k: cut(s) for k, s in a.items()} for e, a in h.attributes.items()},
                   neighbours={k: cut(s) for k, s in h.neighbours.items()})


def test_bootstrap_and_hourly_state(snap, hist, week):
    eng, states = week
    s = states[0]
    assert s.room_id == "test_room" and s.blend.t_room is not None and s.feels_like is not None
    assert s.suggestion is not None and 16.0 <= s.suggestion.setpoint <= 26.0
    assert s.suggestion.setpoint % 0.5 == 0 and s.suggestion.explanation
    # The purifier's +2 K is learnt and corrected; the thermostat reads near the room.
    assert eng.biases["sensor.test_room_purifier_temperature"].steady - \
        eng.biases["sensor.test_room_air_temperature"].steady == pytest.approx(2.0, abs=0.15)
    assert abs(s.blend.thermostat_sensor_bias) < 0.5
    assert eng.fit is not None and eng.default is not None and eng.preferences is not None


def test_lessons_from_the_fixture(snap, week):
    eng, states = week
    got = [(x.time, x.new_setpoint, x.source, x.flagged) for x in eng.lessons]
    assert got == [
        (local(snap, 1, 7), 22.0, ChangeSource.APP, False),
        (local(snap, 1, 22), 21.0, ChangeSource.APP, False),
        (local(snap, 5, 9), 21.5, ChangeSource.UNKNOWN, True),   # half weight
        (local(snap, 6, 20), 22.0, ChangeSource.WALL, False),
    ]  # Wed fiddle, Thu restart blip and Fri automation changes are not lessons
    assert eng.lessons[0].held_until == local(snap, 1, 22)
    # Each lesson is reported once, in the step after it settles.
    reported = [(s.time, x.time) for s in states for x in s.new_lessons]
    assert [t for _, t in reported] == [x.time for x in eng.lessons]
    assert all(timedelta(minutes=20) <= st - lt <= timedelta(minutes=80) for st, lt in reported)


def test_report_applies_at_its_end_time_and_raises_the_suggestion(snap, hist):
    made = local(snap, 3, 18)  # Tue to Thu: weekday slots
    report = ComfortReport(room_id="test_room", feeling=Feeling.TOO_COLD, start=local(snap, 2, 0),
                           end=made, made_at=made)
    plain, p_states = run(snap, hist, local(snap, 4, 12), reports=False)
    eng = RoomEngine(snap.room("test_room"), snap.hub)
    eng.add_report(report)
    eng.add_report(report)  # once only
    t = local(snap, 1, 0)
    eng.nightly_refit(t, hist)
    states = []
    while t <= local(snap, 4, 12):
        if t.astimezone(snap.start.tzinfo).hour == 3:
            eng.nightly_refit(t, hist)
        states.append(eng.hourly_step(t, hist))
        t += timedelta(hours=1)
    assert len(eng.reports) == 1
    for a, b in zip(p_states, states, strict=True):
        if a.time < made:
            assert a.suggestion == b.suggestion  # never earlier than its end time
    after = [(a, b) for a, b in zip(p_states, states, strict=True)
             if a.time >= made and 7 <= a.time.astimezone(snap.start.tzinfo).hour < 22]
    assert after
    for a, b in after:
        # Never lowered. Raised in the occupied evening slots (the room's occupancy: 07:00-08:30 and
        # 18:00-23:00; the 07:00 raise already asked for more in the mornings).
        assert b.suggestion.preferred_feels_like >= a.suggestion.preferred_feels_like - 0.01
        if a.time.astimezone(snap.start.tzinfo).hour >= 18:
            assert b.suggestion.preferred_feels_like > a.suggestion.preferred_feels_like + 0.2
            assert b.suggestion.raw_setpoint > a.suggestion.raw_setpoint + 0.2
            assert b.suggestion.reasons[0].code == "report"


def test_round_trip_serialise(snap, hist):
    eng, _ = run(snap, hist, local(snap, 6, 21))
    data = json.loads(json.dumps(eng.to_dict()))
    assert data["version"] == RoomEngine.STORAGE_VERSION
    back = RoomEngine.from_dict(data, room=snap.room("test_room"), hub=snap.hub)
    assert back.to_dict() == eng.to_dict()
    assert back.last_state == eng.last_state
    t = local(snap, 6, 22)
    assert back.hourly_step(t, hist) == eng.hourly_step(t, hist)
    with pytest.raises(ValueError):
        RoomEngine.from_dict(data | {"version": 99}, room=snap.room("test_room"), hub=snap.hub)


def test_refit_uses_only_data_before_now(snap, hist):
    now = local(snap, 4, 3)
    full = RoomEngine(snap.room("test_room"), snap.hub)
    cut = RoomEngine(snap.room("test_room"), snap.hub)
    full.nightly_refit(now, hist)
    cut.nightly_refit(now, truncated(hist, now))
    assert full.biases == cut.biases
    assert full.fit == cut.fit
    assert full.default == cut.default
    assert full.preferences == cut.preferences


def test_same_now_and_history_give_the_same_state(snap, hist):
    eng, _ = run(snap, hist, local(snap, 1, 7))
    t = local(snap, 1, 8)
    first = eng.hourly_step(t, hist)
    assert first.new_lessons  # the 07:00 raise settles here
    assert eng.hourly_step(t, hist) == first


def test_skip_changes_and_reset(snap, hist):
    eng = RoomEngine(snap.room("test_room"), snap.hub)
    eng.skip_changes(local(snap, 2, 0))
    eng.nightly_refit(local(snap, 1, 0), hist)
    eng.hourly_step(local(snap, 7, 0) - timedelta(minutes=1), hist)
    assert [x.time for x in eng.lessons] == [local(snap, 5, 9), local(snap, 6, 20)]
    eng.add_report(snap.reports[0])
    fit, biases = eng.fit, eng.biases
    eng.reset()
    assert eng.lessons == () and eng.reports == () and eng.default is None and eng.preferences is None
    assert eng.fit == fit and eng.biases == biases
    s = eng.hourly_step(local(snap, 7, 0) - timedelta(minutes=1), hist)
    assert eng.lessons == () and s.suggestion.reasons[0].code == "default"  # seen changes stay seen


def test_thermal_rows_have_no_sun_without_cloud_data():
    # HH-16: the thermal input (role 2) follows the same rule.
    from custom_components.heat_habits.core.engine import _View

    from .synth import HUB, START, history, room
    h, r = history(days=2), room()
    t0, t1 = START + timedelta(days=1, hours=8), START + timedelta(days=1, hours=16)
    with_cloud = RoomEngine(r, HUB)._rows(_View(r, h), t0, t1)
    without = RoomEngine(r, replace(HUB, weather=None))._rows(_View(r, h), t0, t1)
    assert max(x.sun for x in with_cloud) > 0.5
    assert all(x.sun == 0.0 for x in without)
