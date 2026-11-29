"""The planner with lane B's real thermal.simulate (HH-30)."""

import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.heat_habits.core import thermal
from custom_components.heat_habits.core.planner import PLAN_STEP, PLAN_STEPS, PlanTarget, plan
from custom_components.heat_habits.core.types import HeatingType, RoomConfig, ThermalFit, ThermalRow

TZ = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 12, 1, 0, 0, tzinfo=TZ)
LAG = {HeatingType.SCREED_UNDERFLOOR: 2.0, HeatingType.THIN_UNDERFLOOR: 1.0, HeatingType.RADIATORS: 0.5,
       HeatingType.AIR: 0.25}


def fit(heating=HeatingType.SCREED_UNDERFLOOR):
    return ThermalFit(fitted_at=NOW, heating_type=heating, reliable=True, r2=0.8, days_used=10.0,
                      a=1.5, b=0.02, c=0.0, d=0.0, lag=timedelta(hours=LAG[heating]),
                      duty_k=2.0, duty_band=0.2, thermostat_offset=0.0)


def steady(f, setpoint, t_out=0.0):
    """Rows of a room its thermostat holds at `setpoint` (the model's own equilibrium)."""
    t = setpoint
    for _ in range(100):  # a·duty = b·(T − T_out), duty = clip(k·(sp + band − T))
        duty = min(max(f.b * (t - t_out) / f.a, 0.0), 1.0)
        t = setpoint + f.duty_band - duty / f.duty_k
    n = 24
    return [ThermalRow(start=NOW - (n - k) * PLAN_STEP, t_room=t, duty=duty, t_out=t_out, setpoint=setpoint,
                       t_thermostat=t) for k in range(n)], t


def targets(profile):
    out = []
    for k in range(PLAN_STEPS):
        t = NOW + k * PLAN_STEP
        lt = t.astimezone(TZ)
        out.append(PlanTarget(time=t, feels_like=profile(lt.hour + lt.minute / 60), confidence=0.8, lessons=3,
                              correction=0.0))
    return out


def run(profile, *, current=20.0, heating=HeatingType.SCREED_UNDERFLOOR):
    f = fit(heating)
    rows, _ = steady(f, current)
    room = RoomConfig(room_id="r", name="R", climate="climate.r", heating_type=heating)
    return plan(now=NOW, room=room, current_setpoint=current, targets=targets(profile), fit=f, start=rows,
                inputs=thermal.SimInputs(t_out=(0.0,)), tz="Europe/Berlin")


def test_real_fit_is_plannable_and_meets_the_morning_target():
    assert thermal.plannable(fit())
    p = run(lambda h: 21.5 if 7 <= h < 12 else 20.0)
    assert not p.default and p.changes and p.changes[0][0] < NOW.replace(hour=6)
    at7 = next(s for s in p.steps if s.time == NOW.replace(hour=7))
    assert at7.t_room >= 21.0 - 1e-6
    assert p.reasons[0].text.startswith("starts warming at")


def test_real_flat_targets_mean_no_changes():
    f = fit()
    _, t = steady(f, 20.0)
    assert run(lambda h: t).changes == ()


def test_real_ten_rooms_under_a_second():
    t0 = time.perf_counter()
    for i in range(10):
        run(lambda h: 21.5 if 7 <= h < 12 else 20.0, heating=list(HeatingType)[i % 4])
    elapsed = time.perf_counter() - t0
    print(f"ten rooms with thermal.simulate: {elapsed:.3f} s")
    assert elapsed < 1.0
