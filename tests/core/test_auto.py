"""Auto in the engine (HH-33): scenarios on synthetic histories, and the hard limits."""

import json
from datetime import datetime, timedelta

import pytest

from custom_components.heat_habits.core.auto import (
    MAX_WRITES_PER_DAY,
    AutoState,
    WriteRecord,
    choose,
    is_echo,
)
from custom_components.heat_habits.core.engine import RoomEngine
from custom_components.heat_habits.core.planner import PLAN_STEP, Plan, PlanStep
from custom_components.heat_habits.core.types import ChangeSource, SetpointChange

from .synth import HUB, TZ, history, room

APP, WALL, AUTO, UNKNOWN = ChangeSource.APP, ChangeSource.WALL, ChangeSource.AUTOMATION, ChangeSource.UNKNOWN


def at(day, hh, mm=0):
    return datetime(2026, 11, day, hh, mm, tzinfo=TZ)


# A week of lessons: weekdays 07:00 up to 22, 10:00 back to 20.
LESSONS = [(at(d, h), v, APP) for d in range(16, 21) for h, v in ((7, 22.0), (10, 20.0))]
MONDAY = 23


def build(*changes, records=None):
    """Eight days to Tue 24 Nov; the setpoint is 20 apart from the lessons and `changes`."""
    pts = sorted([*LESSONS, *changes])

    def setpoint(t):
        v = 20.0
        for tt, vv, _ in pts:
            if tt <= t:
                v = vv
        return v
    h = history(days=8, setpoint=setpoint, sources={tt: src for tt, _, src in pts}, cloud=lambda t: 0.0)
    if records:  # extra raw records (e.g. a restart)
        from dataclasses import replace
        h = replace(h, climate=tuple(sorted([*h.climate, *records], key=lambda r: r.time)))
    return h


def engine(h, now=None):
    eng = RoomEngine(room(), HUB)
    now = now or at(MONDAY, 3)
    eng.nightly_refit(now, h)
    eng.hourly_step(now, h)
    return eng


def test_morning_warm_up_writes_half_a_kelvin_at_a_time():
    h = build()
    eng = engine(h)
    assert eng.decide(at(MONDAY, 3), h, mode="auto").action == "none"     # nothing to do at night
    d = eng.decide(at(MONDAY, 6, 30), h, mode="auto")
    assert d.action == "write" and d.setpoint == 20.5 and d.assumed_setpoint == 20.0
    assert d.reasons[0].code == "write" and "raises the setpoint to 20.5" in d.reasons[0].text
    assert d.plan is eng.plan and eng.plan.changes
    eng.record_write(at(MONDAY, 6, 30), 20.5, context_id="ctx-1")
    # The echo arrives a minute later (an automation's context: ours).
    h = build((at(MONDAY, 6, 35), 20.5, AUTO))
    d = eng.decide(at(MONDAY, 6, 40), h, mode="auto")  # re-planned from 20.5: next change at 06:45
    assert d.action == "none" and d.reasons[0].code in ("spacing", "on_plan")
    assert eng.plan.next_change(at(MONDAY, 6, 40))[0] >= at(MONDAY, 6, 45)
    assert eng.hold is None  # our own write holds nothing
    d = eng.decide(at(MONDAY, 6, 45), h, mode="auto")
    assert d.action == "write" and d.setpoint == 21.0


def test_suggest_off_paused_and_unknown_modes_write_nothing():
    h = build()
    eng = engine(h)
    for mode in ("suggest", "off", "banana"):
        d = eng.decide(at(MONDAY, 6, 30), h, mode=mode)
        assert d.action == "none" and d.reasons[0].code == "mode"
        assert d.plan is not None  # still planned (the day graph)
    assert "suggest" in eng.decide(at(MONDAY, 6, 30), h, mode="banana").reasons[0].text
    d = eng.decide(at(MONDAY, 6, 30), h, mode="auto", paused=True)
    assert d.action == "none" and d.reasons[0].code == "paused"


def test_hold_back_advice_never_raises():
    h = build()
    eng = engine(h)
    d = eng.decide(at(MONDAY, 6, 30), h, mode="auto", price_now="hold_back")
    assert d.action == "none" and all(s.setpoint <= 20.0 for s in eng.plan.steps)


def test_manual_override_holds_then_resumes():
    eng = engine(build())
    h = build((at(MONDAY, 8), 19.0, APP))
    d = eng.decide(at(MONDAY, 8, 5), h, mode="auto")
    assert d.action == "hold" and eng.hold.why == "person" and eng.hold.setpoint == 19.0
    assert d.hold_until >= at(MONDAY, 10) and d.next_check == d.hold_until
    assert "holding a person's change to 19.0 until" in d.reasons[0].text
    assert eng.decide(at(MONDAY, 9, 50), h, mode="auto").action == "hold"
    after = eng.decide(d.hold_until + timedelta(minutes=5), h, mode="auto")
    assert after.action != "hold" and eng.hold is None
    # The person's change is learnt (once it settles).
    eng.hourly_step(at(MONDAY, 9), h)
    assert any(x.time == at(MONDAY, 8) and x.new_setpoint == 19.0 for x in eng.lessons)


def test_another_automations_change_is_held_and_not_learnt():
    eng = engine(build())
    h = build((at(MONDAY, 8), 17.0, AUTO))
    d = eng.decide(at(MONDAY, 8, 5), h, mode="auto")
    assert d.action == "hold" and eng.hold.why == "automation"
    assert "another automation's change to 17.0" in d.reasons[0].text
    eng.hourly_step(at(MONDAY, 9), h)
    assert not any(x.time == at(MONDAY, 8) for x in eng.lessons)


def test_a_restart_mid_hold_keeps_the_hold():
    from custom_components.heat_habits.core.types import ClimateRecord
    eng = engine(build())
    h = build((at(MONDAY, 8), 19.0, APP))
    hold = eng.decide(at(MONDAY, 8, 5), h, mode="auto").hold_until
    back = RoomEngine.from_dict(json.loads(json.dumps(eng.to_dict())), room=room(), hub=HUB)
    assert back.hold == eng.hold and back.plan == eng.plan
    # HA restarts at 09:00: the thermostat is unavailable, then back at another setpoint.
    restart = [ClimateRecord(time=at(MONDAY, 9, 1), hvac_mode=None, setpoint=None, current_temperature=None)]
    h2 = build((at(MONDAY, 8), 19.0, APP), (at(MONDAY, 9, 5), 19.5, UNKNOWN), records=restart)
    from custom_components.heat_habits.core.series import setpoint_changes
    assert any(c.after_restart and c.new == 19.5 for c in setpoint_changes(h2.climate))
    d = back.decide(at(MONDAY, 9, 10), h2, mode="auto")
    assert d.action == "hold" and d.hold_until == hold and back.hold.setpoint == 19.0  # not a new hold


def test_an_echo_of_our_own_write_is_not_a_lesson_or_a_hold():
    eng = engine(build())
    eng.record_write(at(MONDAY, 11), 21.5)
    # The context got lost (e.g. bootstrapped history): the change reads "unknown".
    h = build((at(MONDAY, 11, 5), 21.5, UNKNOWN))
    eng.decide(at(MONDAY, 11, 10), h, mode="auto")
    assert eng.hold is None
    eng.hourly_step(at(MONDAY, 12), h)
    assert not any(x.time == at(MONDAY, 11, 5) for x in eng.lessons)


def test_thermostat_rounding_does_not_cause_rewrites():
    eng = engine(build())
    eng.record_write(at(MONDAY, 11), 21.3)  # the thermostat only takes 0.5 steps: it shows 21.5
    h = build((at(MONDAY, 11, 5), 21.5, AUTO))
    eng.decide(at(MONDAY, 11, 10), h, mode="auto", limits=(None, None, 0.1))
    assert eng.hold is None
    st = eng._auto
    st.plan = flat_plan(at(MONDAY, 11), 21.3)
    d = choose(st, now=at(MONDAY, 11, 30), mode="auto", paused=False, live=21.5, step=0.1, lo=16, hi=26,
               tz="Europe/Berlin")
    assert d.action == "none" and d.reasons[0].code == "rounded"


def test_storage_stays_version_2_with_optional_auto_keys():
    # HH-43: the Auto keys only add to version 2, so v0.1.x (which refuses a newer version) still
    # loads a v0.2 store and keeps what was learnt; and v0.2 loads a v0.1.x store without them.
    eng = engine(build())
    data = eng.to_dict()
    assert data["version"] == 2 and {"hold", "last_write", "write_log", "plan"} <= set(data)
    old = {k: v for k, v in data.items() if k not in ("hold", "last_write", "write_log", "plan", "hold_seen",
                                                    "low_weight")}
    back = RoomEngine.from_dict(old, room=room(), hub=HUB)
    assert back.plan is None and back.hold is None and back.write_log == ()
    assert back.lessons == eng.lessons


# --- the hard limits, whatever the plan wants ---------------------------------------------------


def flat_plan(start, value, hours=12):
    steps = tuple(PlanStep(time=start + k * PLAN_STEP, setpoint=value, target=value, t_room=None)
                  for k in range(hours * 4))
    return Plan(made_at=start, steps=steps, changes=((start, value),))


def decide_at(st, now, live, **kw):
    args = dict(mode="auto", paused=False, step=0.5, lo=16.0, hi=26.0, tz="Europe/Berlin") | kw
    return choose(st, now=now, live=live, **args)


def test_never_more_than_half_a_kelvin_per_write_and_within_limits():
    st = AutoState(plan=flat_plan(at(MONDAY, 6), 30.0))
    d = decide_at(st, at(MONDAY, 6), 20.0)
    assert d.setpoint == 20.5
    st.plan = flat_plan(at(MONDAY, 6), 10.0)
    assert decide_at(st, at(MONDAY, 6), 20.0).setpoint == 19.5
    # Clamps and the thermostat's limits.
    st.plan = flat_plan(at(MONDAY, 6), 30.0)
    assert decide_at(st, at(MONDAY, 6), 21.5, hi=22.0).setpoint == 22.0
    assert decide_at(st, at(MONDAY, 6), 21.8, hi=22.0).action == "none"  # within half a step
    assert decide_at(st, at(MONDAY, 6), 22.0, hi=22.0).action == "none"
    # A coarse thermostat step can't overshoot the cap.
    assert decide_at(st, at(MONDAY, 6), 20.0, step=1.0).action == "none"


def test_one_write_per_15_min_and_8_per_day():
    st = AutoState(plan=flat_plan(at(MONDAY, 0), 26.0, hours=12))
    live, writes, t = 16.0, 0, at(MONDAY, 0)
    while t < at(MONDAY, 12):
        st.plan = flat_plan(t, 26.0)  # always a fresh plan that wants more
        d = decide_at(st, t, live)
        if d.action == "write":
            assert abs(d.setpoint - live) <= 0.5
            assert not st.write_log or t - st.write_log[-1].time >= timedelta(minutes=15)
            st.record_write(t, d.setpoint)
            live, writes = d.setpoint, writes + 1
        t += timedelta(minutes=5)
    assert writes == MAX_WRITES_PER_DAY and live == 20.0
    st.plan = flat_plan(at(MONDAY, 12), 26.0)
    assert decide_at(st, at(MONDAY, 12), live).reasons[0].code == "daily_cap"
    st.plan = flat_plan(at(MONDAY + 1, 0), 26.0)
    assert decide_at(st, at(MONDAY + 1, 0, 5), live).action == "write"  # a new day


def test_stale_plan_is_never_acted_on_and_echo_window():
    st = AutoState(plan=flat_plan(at(MONDAY, 0), 22.0))
    assert decide_at(st, at(MONDAY, 2, 1), 20.0).reasons[0].code == "no_plan"
    log = [WriteRecord(time=at(MONDAY, 6), value=21.0)]
    near = SetpointChange(time=at(MONDAY, 6, 9), old=20.5, new=21.0, source=AUTO)
    late = SetpointChange(time=at(MONDAY, 6, 11), old=20.5, new=21.0, source=AUTO)
    other = SetpointChange(time=at(MONDAY, 6, 1), old=20.5, new=19.0, source=AUTO)
    assert is_echo(near, log, step=0.5) and not is_echo(late, log, step=0.5) and not is_echo(other, log, step=0.5)


@pytest.mark.parametrize("live", [None])
def test_unknown_setpoint_writes_nothing(live):
    st = AutoState(plan=flat_plan(at(MONDAY, 6), 22.0))
    assert decide_at(st, at(MONDAY, 6), live).reasons[0].code == "unavailable"


def test_a_change_during_preheat_is_a_low_weight_lesson():
    eng = engine(build())
    start = at(MONDAY, 5)
    steps = tuple(PlanStep(time=start + k * PLAN_STEP, setpoint=21.0, target=20.0, t_room=None,
                           phase="preheat" if k < 8 else "") for k in range(48))
    eng._auto.plan = Plan(made_at=start, steps=steps, changes=((start, 21.0),))
    h = build((at(MONDAY, 5, 30), 19.0, APP), (at(MONDAY, 13), 21.0, APP))
    eng.decide(at(MONDAY, 5, 35), h, mode="auto")
    eng.hourly_step(at(MONDAY, 14), h)
    by_time = {x.time: x for x in eng.lessons}
    assert by_time[at(MONDAY, 5, 30)].weight == 0.5      # maybe a reaction to the pre-heat
    assert by_time[at(MONDAY, 13)].weight == 1.0


def test_never_writes_in_a_weak_slot():
    start = at(MONDAY, 6)
    steps = tuple(PlanStep(time=start + k * PLAN_STEP, setpoint=22.0, target=22.0, t_room=None, weak=k < 4)
                  for k in range(48))
    st = AutoState(plan=Plan(made_at=start, steps=steps, changes=((start, 22.0),)))
    assert decide_at(st, at(MONDAY, 6, 30), 20.0).reasons[0].code == "weak"
    assert decide_at(st, at(MONDAY, 7, 0), 20.0).action == "write"


def test_a_setpoint_left_outside_the_limits_is_left_alone():
    # HH-43: an away mode left 15.0 with a 16.0 minimum: no 1 K "step" back in, no retry loop.
    st = AutoState(plan=flat_plan(at(MONDAY, 6), 21.0))
    d = decide_at(st, at(MONDAY, 6), 15.0)
    assert d.action == "none" and d.reasons[0].code == "out_of_range"
    assert d.reasons[0].text == "the setpoint 15.0 is below the lowest 16.0: Auto leaves it as it is"
    d = decide_at(st, at(MONDAY, 6), 24.0, hi=23.0)
    assert d.reasons[0].code == "out_of_range" and "above the highest 23.0" in d.reasons[0].text
    assert decide_at(st, at(MONDAY, 6), 16.0).action == "write"  # back in range: Auto resumes


def test_an_unconfirmed_write_has_a_wider_echo_window():
    late = SetpointChange(time=at(MONDAY, 6, 25), old=20.5, new=21.0, source=AUTO)
    assert not is_echo(late, [WriteRecord(time=at(MONDAY, 6), value=21.0)], step=0.5)
    unconfirmed = WriteRecord(time=at(MONDAY, 6), value=21.0, confirmed=False)
    assert is_echo(late, [unconfirmed], step=0.5)
    assert not is_echo(replace_time(late, at(MONDAY, 6, 31)), [unconfirmed], step=0.5)
    assert WriteRecord.from_dict(unconfirmed.to_dict()) == unconfirmed
    assert WriteRecord.from_dict({"time": at(MONDAY, 6).isoformat(), "value": 21.0}).confirmed  # older stores
    eng = engine(build())
    eng.record_write(at(MONDAY, 6), 21.0, confirmed=False)
    assert eng.write_log[-1].confirmed is False


def replace_time(change, t):
    from dataclasses import replace
    return replace(change, time=t)
