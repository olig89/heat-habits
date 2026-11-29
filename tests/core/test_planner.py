"""Planner (HH-32), with a stand-in for lane B's simulate (tests/core/fake_thermal.py)."""

import json
import time
from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.heat_habits.core.planner import (
    PLAN_STEP,
    PLAN_STEPS,
    Plan,
    PlanTarget,
    plan,
)
from custom_components.heat_habits.core.types import HeatingType, RoomConfig

from .fake_thermal import Model, SimInputs, holding_setpoint, make_fit, simulator, steady_rows

TZ = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 12, 1, 0, 0, tzinfo=TZ)
T_OUT = 0.0


def room(heating=HeatingType.SCREED_UNDERFLOOR, **kw):
    return RoomConfig(room_id="r", name="R", climate="climate.r", heating_type=heating, **kw)


def targets(profile, *, conf=0.8, lessons=3, now=NOW):
    """profile(local hour as float) -> preferred feels-like."""
    out = []
    for k in range(PLAN_STEPS):
        t = now + k * PLAN_STEP
        lt = t.astimezone(TZ)
        out.append(PlanTarget(time=t, feels_like=profile(lt.hour + lt.minute / 60), confidence=conf,
                              lessons=lessons, correction=0.0))
    return out


MODEL = Model()


def run(profile, *, current=20.0, t_room=None, fit=None, r=None, model=None, sim=True, **kw):
    """A room held at `current` by its thermostat (the start rows are its steady state)."""
    fit = fit or make_fit()
    model = model or MODEL
    r = r or room()
    tg = kw.pop("tg", None) or targets(profile)
    if t_room is None:  # the room temperature this setpoint holds
        t_room = current
        for _ in range(50):
            t_room += current - holding_setpoint(fit, model, t_room, T_OUT)
    start = steady_rows(NOW, t_room=t_room, t_out=T_OUT, fit=fit)
    return plan(now=NOW, room=r, current_setpoint=current, targets=tg, fit=fit, start=start,
                inputs=SimInputs(t_out=(T_OUT,)), simulate=simulator(model) if sim else None,
                tz="Europe/Berlin", **kw)


def at(p: Plan, hh, mm=0):
    return p.step_at(NOW.replace(hour=hh, minute=mm))


def morning(h):
    return 21.5 if 7 <= h < 12 else 20.0


def test_morning_target_is_met_on_time_with_screed_lag():
    p = run(morning)
    first_raise = p.changes[0][0]
    assert first_raise <= NOW.replace(hour=5)              # starts a couple of hours early
    assert at(p, 7, 0).t_room >= 21.5 - 0.5 - 1e-6        # in the band by 07:00
    assert all(at(p, h, 30).t_room >= 21.0 - 1e-6 for h in range(7, 12))
    assert p.reasons[0].code == "plan_change"
    assert p.reasons[0].text.startswith(f"starts warming at {first_raise.astimezone(TZ):%H:%M} so the room "
                                        "feels 21.5 by 07:00: this floor takes about")
    assert any(s.phase == "preheat" for s in p.steps if s.time < NOW.replace(hour=7))
    assert not p.default


def test_no_overshoot_when_a_cooler_target_follows():
    p = run(lambda h: 22.0 if h < 6 else 20.0, current=22.0)
    # It lowers before 06:00 (the heat already on its way arrives late), so the room doesn't rise.
    assert p.changes and p.changes[0][0] < NOW.replace(hour=6)
    assert p.changes[0][1] < 22.0
    assert max(s.t_room for s in p.steps) <= 22.0 + 0.5
    assert any(s.phase == "coast" for s in p.steps if s.time < NOW.replace(hour=6))


def test_flat_targets_mean_no_changes():
    p = run(lambda h: 20.0, current=20.0)
    assert p.changes == () and p.reasons[0].code == "plan_flat"
    assert {s.setpoint for s in p.steps} == {20.0}


@pytest.mark.parametrize("heating", list(HeatingType))
def test_holds_steps_and_caps_are_never_broken(heating):
    zigzag = lambda h: 23.0 if int(h) % 3 == 0 else 18.0  # noqa: E731
    earliest = NOW + timedelta(minutes=50)
    p = run(zigzag, r=room(heating, clamp_min=17.0, clamp_max=22.5), fit=make_fit(lag_h=0.5),
            earliest_change=earliest, max_changes=5)
    sps = [20.0] + [s.setpoint for s in p.steps]
    assert all(abs(b - a) <= 0.5 + 1e-9 for a, b in zip(sps, sps[1:], strict=False))   # one write per 15 min, ≤ 0.5 K
    assert len(p.changes) <= 5 and all(t >= earliest for t, _ in p.changes)
    assert all(17.0 <= s.setpoint <= 22.5 for s in p.steps)
    # Ramps start only on change slots spaced by the heating type's minimum hold.
    from custom_components.heat_habits.core.planner import MIN_HOLD
    hold = MIN_HOLD[heating] // PLAN_STEP
    first = 4  # earliest change at 00:50 -> step 4 (01:00)
    starts = [i for i in range(len(sps) - 1) if sps[i + 1] != sps[i] and (i == 0 or sps[i] == sps[i - 1])]
    assert all((i - first) % hold == 0 for i in starts)


def test_weak_slots_write_nothing():
    weak = targets(lambda h: 22.0, conf=0.2, lessons=0)
    p = run(None, tg=weak)
    assert p.changes == () and all(s.weak for s in p.steps)
    assert any(r.code == "plan_weak" for r in p.reasons)
    # The frozen default (confidence 0, no lessons) isn't weak: weather corrections are planned.
    default = targets(lambda h: 21.0, conf=0.0, lessons=0)
    assert run(None, tg=default).changes


def test_price_advice_now():
    up = run(morning, price_now="hold back")
    assert all(s.setpoint <= 20.0 for s in up.steps) and any(r.code == "plan_price" for r in up.reasons)
    down = run(lambda h: 18.0, current=21.0, price_now="boost")
    assert all(s.setpoint >= 21.0 for s in down.steps)
    assert run(morning, price={"anything": 1}).changes == run(morning).changes  # v0.3 input ignored


def test_not_plannable_uses_the_default_lead():
    fit = replace(make_fit(), reliable=False)
    p = run(lambda h: 21.5 if 7 <= h < 10 else 20.0, fit=fit, sim=False)
    assert p.default and any(r.code == "plan_default" and "about 2 h ahead" in r.text for r in p.reasons)
    # Raises 2 h early (screed), stepping 0.5 K per 15 min; lowers on time (10:00, a change slot).
    assert NOW.replace(hour=4) <= p.changes[0][0] <= NOW.replace(hour=5)  # the change slot holding 05:00
    assert at(p, 5, 45).setpoint == 21.5
    assert at(p, 9, 45).setpoint == 21.5 and at(p, 10, 15).setpoint < 21.5
    # Predictions come from lane B's simulate with the heating type's typical values.
    assert all(s.t_room is not None for s in p.steps)


def test_ten_rooms_plan_in_under_a_second():
    model = Model()
    t0 = time.perf_counter()
    for i in range(10):
        heating = list(HeatingType)[i % 4]
        run(morning, r=room(heating), fit=make_fit(lag_h=[2.0, 1.0, 0.5, 0.25][i % 4]), model=model)
    elapsed = time.perf_counter() - t0
    print(f"ten rooms: {elapsed:.3f} s, {model.calls} simulations")
    assert elapsed < 1.0, f"{elapsed:.2f} s for ten rooms ({model.calls} simulations)"


def test_plan_round_trips_and_answers_questions():
    p = run(morning)
    back = Plan.from_dict(json.loads(json.dumps(p.to_dict())))
    assert back == p
    t, v = p.changes[0]
    assert p.setpoint_at(t) == v and p.next_change(t - timedelta(minutes=1)) == (t, v)
    assert p.setpoint_at(NOW + 13 * timedelta(hours=1)) is None


def corrected(profile_corr, *, now=NOW):
    """Flat feels-like 21.0; the correction moves: profile_corr(local hour) -> {part code: delta}."""
    from custom_components.heat_habits.core.types import Reason
    out = []
    for k in range(PLAN_STEPS):
        t = now + k * PLAN_STEP
        lt = t.astimezone(TZ)
        parts = profile_corr(lt.hour + lt.minute / 60)
        out.append(PlanTarget(time=t, feels_like=21.0, confidence=0.8, lessons=3, correction=sum(parts.values()),
                              parts=tuple(Reason(code=c, text=c, delta=d) for c, d in parts.items())))
    return out


def test_a_change_driven_by_the_correction_names_the_part_that_moved():
    # HH-41: the afternoon sun adds 0.6 K from 14:00 (the target itself stays at 21.0).
    noon = datetime(2026, 12, 1, 9, 0, tzinfo=TZ)
    sunny = corrected(lambda h: {"glass": -0.2, "sun": 0.6 if 14 <= h < 17 else 0.0}, now=noon)
    p = plan(now=noon, room=room(HeatingType.RADIATORS), current_setpoint=21.2, targets=sunny, fit=None,
             start=[], inputs=SimInputs(t_out=(T_OUT,)), simulate=None, tz="Europe/Berlin")
    lower = next(r for r in p.reasons if r.code == "plan_change" and (r.delta or 0) < 0)
    assert lower.text.startswith("lowers to ") and lower.text.endswith(": the afternoon sun makes it feel 0.6 K warmer")
    assert "to feel like" not in lower.text
    # The windows get 0.4 K colder from 02:00: a raise that says so.
    cold = corrected(lambda h: {"glass": -0.6 if 2 <= h < 7 else -0.2})
    p = plan(now=NOW, room=room(HeatingType.RADIATORS), current_setpoint=21.2, targets=cold, fit=None,
             start=[], inputs=SimInputs(t_out=(T_OUT,)), simulate=None, tz="Europe/Berlin")
    up = next(r for r in p.reasons if r.code == "plan_change" and (r.delta or 0) > 0)
    assert up.text.endswith(": the windows feel 0.4 K colder overnight")


def test_warm_on_time_wording_is_kept_for_a_target_change():
    p = run(morning)
    assert p.reasons[0].text.startswith("starts warming at") and "so the room feels 21.5 by 07:00" in p.reasons[0].text


def test_a_change_at_the_first_step_is_explained_by_what_moved_since_the_setpoint_was_set():
    from custom_components.heat_habits.core.types import Reason
    afternoon = datetime(2026, 12, 1, 15, 0, tzinfo=TZ)
    sunny = corrected(lambda h: {"sun": 0.6 if 15 <= h < 17 else 0.0}, now=afternoon)
    morning_set = PlanTarget(time=afternoon - timedelta(hours=6), feels_like=21.0, confidence=0.8, lessons=3,
                             correction=0.0, parts=(Reason(code="sun", text="sun", delta=0.0),))
    p = plan(now=afternoon, room=room(HeatingType.RADIATORS), current_setpoint=21.0, targets=sunny, fit=None,
             start=[], inputs=SimInputs(t_out=(T_OUT,)), simulate=None, tz="Europe/Berlin", since=morning_set)
    first = next(r for r in p.reasons if r.code == "plan_change")
    assert first.text == "lowers to 20.5 at 15:00: the afternoon sun makes it feel 0.6 K warmer"
    # The target itself changed before now: say from what to what.
    lower = PlanTarget(time=afternoon - timedelta(hours=2), feels_like=21.6, confidence=0.8, lessons=3,
                       correction=0.0)
    flat = corrected(lambda h: {}, now=afternoon)
    p = plan(now=afternoon, room=room(HeatingType.RADIATORS), current_setpoint=21.6, targets=flat, fit=None,
             start=[], inputs=SimInputs(t_out=(T_OUT,)), simulate=None, tz="Europe/Berlin", since=lower)
    assert next(r for r in p.reasons if r.code == "plan_change").text.endswith(
        "to feel like 21.0 instead of 21.6")
