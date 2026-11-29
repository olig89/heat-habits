"""Thermostat model and forward simulation (HH-30), on simulated rooms with known physics.

A room is simulated minute by minute with a PWM thermostat: a history to fit on (with
unmodelled heat and sensor rounding), then 12 quiet hours on a new setpoint path. The fit
plus ``simulate`` must reproduce those 12 hours from the history alone.
"""

import time
from dataclasses import replace
from datetime import timedelta

import pytest

from custom_components.heat_habits.core import thermal as TH
from custom_components.heat_habits.core.types import HeatingType, ThermalFit, ThermalRow

from .sim_rooms import Q, T0, end_of, outdoor, simulate

DAYS = 21


def schedule(h: float) -> float:
    return 21.0 if 6 <= h % 24 < 22 else 17.0


def morning(h: float) -> float:   # hours from "now": a morning warm-up, then a setback
    return 17.0 if h < 2 else 21.0 if h < 8 else 18.0


def evening(h: float) -> float:
    return 20.0 if h < 4 else 22.0 if h < 9 else 17.0


def history_and_future(path, *, seed=1, days=DAYS, **room):
    """(history rows, the next 12 h's rows, the true temperature at each of their ends)."""
    trace: list = []
    hist_h = days * 24
    rows = simulate(days=days + 0.5, control="pwm", seed=seed, t_out=outdoor(seed), quiet_after_h=hist_h,
                    setpoint=lambda h: schedule(h) if h < hist_h else path(h - hist_h), trace=trace, **room)
    n = days * 96
    return rows[:n], rows[n:n + 48], [t for _, t in trace[n:n + 48]]


def run(path, ht, *, seed=1, **room):
    hist, future, truth = history_and_future(path, seed=seed, **room)
    fit = TH.fit_thermal(hist, heating_type=ht, now=end_of(hist))
    setpoints = [path(i * 0.25 + 0.01) for i in range(48)]
    traj = TH.simulate(fit, hist[-24:], setpoints, TH.SimInputs(t_out=[r.t_out for r in future]))
    return fit, traj, truth


RADIATOR = dict(a=1.5, b=0.04, lag_h=0.5, pwm_k=1.0, pwm_band=0.2, thermostat_bias=0.3)
SCREED = dict(a=0.5, b=0.02, lag_h=2.0, pwm_k=1.0, pwm_band=0.1)
THIN_WITH_HALL = dict(a=0.8, b=0.03, lag_h=0.75, pwm_k=1.2, pwm_band=0.15, e=0.2, t_nbr=lambda h: 20.5)
ROOMS = {"radiators": (HeatingType.RADIATORS, RADIATOR),
         "screed": (HeatingType.SCREED_UNDERFLOOR, SCREED),
         "thin underfloor, open to a hall": (HeatingType.THIN_UNDERFLOOR, THIN_WITH_HALL)}


# --- reproducing a room ----------------------------------------------------------------------


@pytest.mark.parametrize("seed", [1, 2])
@pytest.mark.parametrize("path", [morning, evening], ids=["morning", "evening"])
@pytest.mark.parametrize("room", list(ROOMS))
def test_reproduces_twelve_hours_within_0_2_k(room, path, seed):
    ht, physics = ROOMS[room]
    fit, traj, truth = run(path, ht, seed=seed, **physics)
    assert TH.plannable(fit), fit.reason
    assert not traj.default and traj.reason == ""
    assert len(traj.t_room) == len(traj.t_thermostat) == len(traj.duty) == 48
    worst = max(abs(s - t) for s, t in zip(traj.t_room, truth))
    assert worst <= 0.2, f"{room}: {worst:.2f} K off"


def test_air_heating_without_dead_time_is_close():
    # A known limit: with no dead time the thermostat answers within the same 15 min, and
    # the fit reads the gain ~7 % low under closed-loop control; the error stays under 0.5 K.
    fit, traj, truth = run(morning, HeatingType.AIR, a=2.0, b=0.05, lag_h=0.0, pwm_k=2.0, pwm_band=0.1)
    assert fit.lag == timedelta(0)
    assert max(abs(s - t) for s, t in zip(traj.t_room, truth)) <= 0.5


def test_thermostat_model_is_learnt():
    hist, _, _ = history_and_future(morning, **RADIATOR)
    fit = TH.fit_thermal(hist, heating_type=HeatingType.RADIATORS, now=end_of(hist))
    assert fit.heating_type is HeatingType.RADIATORS
    assert fit.duty_k == pytest.approx(1.0, rel=0.25)
    assert fit.duty_band == pytest.approx(0.2, abs=0.1)
    assert fit.thermostat_offset == pytest.approx(0.3, abs=0.05)
    assert fit.duty_r2 > 0.8
    assert ThermalFit.from_dict(fit.to_dict()) == fit


def test_no_thermostat_model_without_setpoints():
    hist, _, _ = history_and_future(morning, **RADIATOR)
    bare = [ThermalRow(start=r.start, t_room=r.t_room, duty=r.duty, t_out=r.t_out) for r in hist]
    fit = TH.fit_thermal(bare, heating_type=HeatingType.RADIATORS, now=end_of(hist))
    assert fit.duty_k is None and fit.duty_band is None and fit.thermostat_offset is None
    traj = TH.simulate(fit, bare[-24:], [21.0] * 48, TH.SimInputs(t_out=[3.0]))
    assert not traj.default
    assert "typical thermostat response" in traj.reason


# --- dead time -------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def screed_fit():
    hist, _, _ = history_and_future(morning, **SCREED)
    fit = TH.fit_thermal(hist, heating_type=HeatingType.SCREED_UNDERFLOOR, now=end_of(hist))
    assert TH.plannable(fit) and fit.lag == timedelta(hours=2)
    return fit


def steady(duty: float, temp: float = 19.0, hours: float = 4) -> list[ThermalRow]:
    return [ThermalRow(start=T0 + Q * k, t_room=temp, duty=duty, t_out=3.0, setpoint=19.0, t_thermostat=temp)
            for k in range(int(hours * 4))]


def test_dead_time_delays_a_raise(screed_fit):
    traj = TH.simulate(screed_fit, steady(0.0), [23.0] * 48, TH.SimInputs(t_out=[3.0]))
    lag = 8  # 2 h
    assert traj.duty[0] == 1.0  # the thermostat calls for heat at once...
    assert all(traj.t_room[i + 1] <= traj.t_room[i] + 1e-9 for i in range(lag - 1))  # ...the room doesn't rise yet
    assert traj.t_room[lag + 4] > traj.t_room[lag] + 0.1                            # ...then it does


def test_heat_on_its_way_keeps_rising_after_a_drop(screed_fit):
    traj = TH.simulate(screed_fit, steady(1.0), [15.0] * 48, TH.SimInputs(t_out=[3.0]))
    assert traj.duty[0] == 0.0
    assert all(traj.t_room[i + 1] > traj.t_room[i] for i in range(7))     # the slab's heat still arrives
    assert traj.t_room[20] < traj.t_room[8]                                # then it cools


def test_missing_past_duty_holds_the_last_known(screed_fit):
    rows = steady(1.0)
    gap = rows[:-4] + [replace(r, duty=None) for r in rows[-4:]]
    held = TH.simulate(screed_fit, gap, [15.0] * 48, TH.SimInputs(t_out=[3.0]))
    full = TH.simulate(screed_fit, rows, [15.0] * 48, TH.SimInputs(t_out=[3.0]))
    assert held.t_room == pytest.approx(full.t_room)


# --- defaults and tiers ----------------------------------------------------------------------


def test_unplannable_fit_uses_flagged_defaults():
    hist, _, _ = history_and_future(morning, days=4, **SCREED)
    fit = TH.fit_thermal(hist, heating_type=HeatingType.SCREED_UNDERFLOOR, now=end_of(hist))
    assert not TH.plannable(fit)  # 4 days < 7
    traj = TH.simulate(fit, hist[-24:], [21.0] * 48, TH.SimInputs(t_out=[3.0]))
    assert traj.default
    assert "typical values for screed underfloor heating" in traj.reason
    # The room model is the type's default; the thermostat model learnt from the history is kept.
    assert fit.duty_k is not None
    typical = replace(TH.default_fit(HeatingType.SCREED_UNDERFLOOR, now=fit.fitted_at), duty_k=fit.duty_k,
                      duty_band=fit.duty_band, thermostat_offset=fit.thermostat_offset)
    assert traj.t_room == TH.simulate(typical, hist[-24:], [21.0] * 48, TH.SimInputs(t_out=[3.0])).t_room


def test_default_fit():
    for ht in HeatingType:
        fit = TH.default_fit(ht, now=T0)
        assert fit.default and not fit.reliable and not TH.plannable(fit)
        assert fit.heating_type is ht and fit.lag == TH.DEFAULT_LAG[ht]
        assert fit.a == TH.TYPE_PRIORS[ht].gain and fit.duty_k == TH.DEFAULT_DUTY_K
        assert "typical values" in fit.reason
        traj = TH.simulate(fit, steady(0.5), [20.0] * 4, TH.SimInputs(t_out=[3.0]))
        assert traj.default
    assert TH.DEFAULT_LEAD[HeatingType.SCREED_UNDERFLOOR] == timedelta(hours=2)
    assert TH.DEFAULT_LEAD[HeatingType.AIR] == timedelta(minutes=15)


def test_plannable_tiers(screed_fit):
    assert TH.plannable(screed_fit)
    assert not TH.plannable(replace(screed_fit, r2=0.49))
    assert not TH.plannable(replace(screed_fit, days_used=6.9))
    assert not TH.plannable(replace(screed_fit, reliable=False))
    assert not TH.plannable(replace(screed_fit, default=True))


def test_loss_index(screed_fit):
    # 15 K × b with the heating off: true b = 0.02 -> 0.3 K/h.
    assert TH.loss_index(screed_fit) == pytest.approx(0.3, abs=0.08)
    assert TH.loss_index(replace(screed_fit, days_used=3)) is None
    assert TH.loss_index(TH.default_fit(HeatingType.RADIATORS, now=T0)) is None


def test_thermostat_duty():
    fit = TH.default_fit(HeatingType.RADIATORS, now=T0)
    learnt = replace(fit, duty_k=2.0, duty_band=0.2)
    assert TH.thermostat_duty(learnt, 21.0, 21.2) == 0.0
    assert TH.thermostat_duty(learnt, 21.0, 21.0) == pytest.approx(0.4)
    assert TH.thermostat_duty(learnt, 21.0, 20.0) == 1.0
    assert TH.thermostat_duty(replace(fit, duty_k=None, duty_band=None), 21.0, 21.0) == pytest.approx(0.4)


# --- inputs ----------------------------------------------------------------------------------


def test_inputs_and_shape(screed_fit):
    rows = steady(0.4)
    cold = TH.simulate(screed_fit, rows, [19.0] * 8, TH.SimInputs(t_out=[-10.0]))
    mild = TH.simulate(screed_fit, rows, [19.0] * 8, TH.SimInputs(t_out=[10.0]))
    assert cold.t_room[-1] < mild.t_room[-1]
    held = TH.simulate(screed_fit, rows, [19.0] * 8, TH.SimInputs(t_out=[10.0, 10.0]))
    assert held.t_room == mild.t_room  # the last forecast value holds
    assert mild.start == end_of(rows) and mild.time(0) == end_of(rows) + Q and mild.time(7) == mild.start + 8 * Q
    # Outdoor temperature from the start rows when no forecast is given.
    assert TH.simulate(screed_fit, rows, [19.0] * 8, TH.SimInputs(t_out=[])).t_room == \
        TH.simulate(screed_fit, rows, [19.0] * 8, TH.SimInputs(t_out=[3.0])).t_room
    assert TH.simulate(screed_fit, [ThermalRow(start=T0, t_room=None, duty=0.0, t_out=3.0)], [19.0],
                       TH.SimInputs(t_out=[3.0])) is None


def test_neighbour_held_or_left_out():
    hist, _, _ = history_and_future(morning, **THIN_WITH_HALL)
    fit = TH.fit_thermal(hist, heating_type=HeatingType.THIN_UNDERFLOOR, now=end_of(hist))
    assert fit.e == pytest.approx(0.2, rel=0.3)
    rows = hist[-24:]
    warm = TH.simulate(fit, rows, [17.0] * 24, TH.SimInputs(t_out=[3.0], t_neighbour=24.0))
    cool = TH.simulate(fit, rows, [17.0] * 24, TH.SimInputs(t_out=[3.0], t_neighbour=16.0))
    assert warm.t_room[-1] > cool.t_room[-1] + 0.5
    blind = [replace(r, t_neighbour=None) for r in rows]
    without = TH.simulate(fit, blind, [17.0] * 24, TH.SimInputs(t_out=[3.0]))
    assert "neighbour" in without.reason


# --- cost ------------------------------------------------------------------------------------


def test_runtime_for_the_planner(screed_fit):
    """The planner (HH-32) budget: ~500 12-h simulations for each of ten rooms in under a second."""
    rows = steady(0.4)
    hist = history_and_future(morning, **RADIATOR)[0]
    radiator = TH.fit_thermal(hist, heating_type=HeatingType.RADIATORS, now=end_of(hist))
    inputs = TH.SimInputs(t_out=[3.0 - 0.1 * i for i in range(48)])
    path = [17.0] * 8 + [21.0] * 32 + [18.0] * 8
    n = 5000
    started = time.perf_counter()
    for k in range(n):
        TH.simulate(screed_fit if k % 2 else radiator, rows, path, inputs)
    took = time.perf_counter() - started
    print(f"\n{n} 12-h simulations in {took:.2f} s ({1e6 * took / n:.0f} µs each)")
    assert took < 2.0  # ~0.2 s on a desktop; generous for CI runners
