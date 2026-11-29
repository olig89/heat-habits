"""Thermal model and heating check, on simulated rooms with known physics."""

import math
import time
from datetime import timedelta

import pytest

from custom_components.heat_habits.core import thermal as TH
from custom_components.heat_habits.core.types import HeatingEffect, HeatingType, ThermalFit, ThermalRow

from .sim_rooms import T0, Q, UTC, comfort_schedule, end_of, hall, outdoor, simulate  # noqa: F401

# --- recovering the physics ------------------------------------------------------------------
# Each simulated room carries unmodelled heat (``disturbance``) and sensor rounding; the main
# cases run on three random weathers and disturbances.

SEEDS = [1, 2, 3]


@pytest.mark.parametrize("seed", SEEDS)
def test_radiator_room_recovers_a_b_and_lag(seed):
    rows = simulate(days=21, a=1.5, b=0.04, lag_h=0.5, seed=seed, t_out=outdoor(seed))
    fit = TH.fit_thermal(rows, heating_type=HeatingType.RADIATORS, now=end_of(rows))
    assert fit.heating_effect is HeatingEffect.WORKS
    assert fit.reliable
    assert fit.a == pytest.approx(1.5, rel=0.15)
    # Under thermostat control the room sits near its setpoint, so loss to outdoors (b)
    # and the offset (d) trade off a little; at typical conditions their sum is right.
    assert fit.b == pytest.approx(0.04, rel=0.3)
    assert abs(fit.lag - timedelta(minutes=30)) <= timedelta(minutes=15)
    assert fit.e is None and not fit.uses_flow
    assert fit.r2 > 0.8
    assert fit.days_used > 20
    assert fit.coast is not None and fit.coast >= 0
    assert "responds after" in fit.reason


@pytest.mark.parametrize("seed", SEEDS)
def test_screed_floor_recovers_a_long_lag(seed):
    rows = simulate(days=30, a=0.5, b=0.02, lag_h=2.0, seed=seed, t_out=outdoor(seed + 2))
    fit = TH.fit_thermal(rows, heating_type=HeatingType.SCREED_UNDERFLOOR, now=end_of(rows))
    assert fit.heating_effect is HeatingEffect.WORKS
    assert fit.a == pytest.approx(0.5, rel=0.2)
    assert fit.b == pytest.approx(0.02, rel=0.3)
    assert abs(fit.lag - timedelta(hours=2)) <= timedelta(minutes=30)
    assert fit.coast > 0  # heat already in the slab keeps the room rising


def test_flow_temperature_term():
    # Heat curve from outdoor temperature, so a colder day brings hotter water.
    out = outdoor(5)
    rows = simulate(days=21, a=0.05, b=0.04, lag_h=0.25, t_out=out, flow=lambda h: 45 - 0.8 * out(h))
    fit = TH.fit_thermal(rows, heating_type=HeatingType.RADIATORS, now=end_of(rows))
    assert fit.uses_flow
    assert fit.a == pytest.approx(0.05, rel=0.2)
    assert fit.heating_effect is HeatingEffect.WORKS


@pytest.mark.parametrize("seed", SEEDS)
def test_room_heated_only_by_its_neighbour_reads_none(seed):
    # The valve opens on a schedule but does nothing; the room follows the warm hall.
    rows = simulate(days=21, a=0.0, b=0.03, e=0.25, t_nbr=hall, control="schedule", seed=seed,
                    t_out=outdoor(seed))
    fit = TH.fit_thermal(rows, heating_type=HeatingType.RADIATORS, now=end_of(rows))
    assert fit.heating_effect is HeatingEffect.NONE, fit.reason
    assert fit.e == pytest.approx(0.25, rel=0.25)
    assert fit.lag is None and fit.coast is None
    assert "same with its heating on or off" in fit.reason
    assert TH.heat_up_rate(fit, rows[-1]) is None
    assert TH.time_to_temperature(fit, rows[-16:], target=25.0) is None


@pytest.mark.parametrize("seed", SEEDS)
def test_always_on_week_reads_unknown(seed):
    rows = simulate(days=7, a=0.6, b=0.04, control="always", t_start=18.0, seed=seed, t_out=outdoor(seed))
    fit = TH.fit_thermal(rows, heating_type=HeatingType.RADIATORS, now=end_of(rows))
    assert fit.heating_effect is HeatingEffect.UNKNOWN
    assert not fit.reliable
    assert "on/off contrast" in fit.reason
    assert TH.heat_up_rate(fit, rows[-1]) is None


@pytest.mark.parametrize("seed", SEEDS)
def test_room_open_to_a_warm_hall_is_explained_by_e(seed):
    rows = simulate(days=21, a=1.2, b=0.03, e=0.4, lag_h=0.25, t_nbr=hall, seed=seed, t_out=outdoor(seed))
    fit = TH.fit_thermal(rows, heating_type=HeatingType.RADIATORS, now=end_of(rows))
    assert fit.e == pytest.approx(0.4, rel=0.25)
    assert fit.b == pytest.approx(0.03, abs=0.02)
    assert fit.a == pytest.approx(1.2, rel=0.2)
    assert fit.heating_effect is HeatingEffect.WORKS
    assert fit.r2 > 0.6
    # Without the hall's temperature the same room fits worse and has no e.
    blind = [ThermalRow(start=r.start, t_room=r.t_room, duty=r.duty, t_out=r.t_out) for r in rows]
    fit_blind = TH.fit_thermal(blind, heating_type=HeatingType.RADIATORS, now=end_of(rows))
    assert fit_blind.e is None
    assert fit_blind.r2 < fit.r2


def test_noisy_room_still_reads_right():
    # Twice the default unmodelled heat and coarse 0.5 K readings.
    rows = simulate(days=21, a=1.5, b=0.04, lag_h=0.5, disturbance=0.4, quantum=0.5, seed=4,
                    t_out=outdoor(4))
    fit = TH.fit_thermal(rows, heating_type=HeatingType.RADIATORS, now=end_of(rows))
    assert fit.heating_effect is HeatingEffect.WORKS, fit.reason
    assert fit.a == pytest.approx(1.5, rel=0.15)
    assert abs(fit.lag - timedelta(minutes=30)) <= timedelta(minutes=15)


def test_weak_heating():
    rows = simulate(days=21, a=0.35, b=0.01, lag_h=0.25, setpoint=lambda h: 20.0 if (h % 24) < 12 else 18.0)
    fit = TH.fit_thermal(rows, heating_type=HeatingType.RADIATORS, now=end_of(rows))
    assert fit.heating_effect is HeatingEffect.WEAK, fit.reason
    assert fit.a == pytest.approx(0.35, rel=0.25)


def test_sun_gain_c():
    def sun(h):
        hour = h % 24
        return max(0.0, math.sin(math.pi * (hour - 8) / 8)) if 8 <= hour < 16 else 0.0
    rows = simulate(days=21, a=1.5, b=0.04, c=0.8, sun=sun, lag_h=0.25)
    fit = TH.fit_thermal(rows, heating_type=HeatingType.RADIATORS, now=end_of(rows))
    assert fit.c == pytest.approx(0.8, rel=0.3)


# --- data handling ---------------------------------------------------------------------------


def test_too_little_history_is_unknown():
    rows = simulate(days=1, a=1.5, b=0.04)
    fit = TH.fit_thermal(rows, heating_type=HeatingType.RADIATORS, now=end_of(rows))
    assert fit.heating_effect is HeatingEffect.UNKNOWN and not fit.reliable
    assert "days usable" in fit.reason
    assert TH.fit_thermal([], heating_type=HeatingType.AIR, now=T0).heating_effect is HeatingEffect.UNKNOWN


def test_gaps_break_the_series():
    rows = simulate(days=21, a=1.5, b=0.04, lag_h=0.5)
    clean = TH.fit_thermal(rows, heating_type=HeatingType.RADIATORS, now=end_of(rows))
    # Every day a 2-hour sensor outage, after which the room reads 5 K off for an hour.
    broken = []
    for k, r in enumerate(rows):
        pos = k % 96
        if 40 <= pos < 48:
            broken.append(ThermalRow(start=r.start, t_room=None, duty=r.duty, t_out=r.t_out))
        elif 48 <= pos < 52:
            broken.append(ThermalRow(start=r.start, t_room=r.t_room, duty=None, t_out=r.t_out))
        else:
            broken.append(r)
    fit = TH.fit_thermal(broken, heating_type=HeatingType.RADIATORS, now=end_of(rows))
    assert fit.a == pytest.approx(clean.a, rel=0.1)
    assert fit.days_used < clean.days_used
    # Missing rows (not even sent) also break it.
    sparse = [r for k, r in enumerate(rows) if not 40 <= k % 96 < 44]
    fit2 = TH.fit_thermal(sparse, heating_type=HeatingType.RADIATORS, now=end_of(rows))
    assert fit2.a == pytest.approx(clean.a, rel=0.1)


def test_reads_nothing_at_or_after_now():
    rows = simulate(days=21, a=1.5, b=0.04, lag_h=0.5)
    now = rows[1500].start
    before = TH.fit_thermal(rows[:1500], heating_type=HeatingType.RADIATORS, now=now)
    garbage = [ThermalRow(start=r.start, t_room=40.0 if k % 2 else 5.0, duty=1.0, t_out=-20.0)
               for k, r in enumerate(rows[1500:])]
    after = TH.fit_thermal(rows[:1500] + garbage, heating_type=HeatingType.RADIATORS, now=now)
    assert after == before
    assert after.fitted_at == now


def test_non_negative_a_b_e():
    # "Heating" that cools the room is unphysical: a pins at 0 rather than going negative.
    rows = simulate(days=14, a=-0.5, b=0.03, e=0.2, t_nbr=hall, control="random")
    fit = TH.fit_thermal(rows, heating_type=HeatingType.RADIATORS, now=end_of(rows))
    assert fit.a >= 0 and fit.b >= 0 and fit.e >= 0
    assert fit.heating_effect is HeatingEffect.NONE, fit.reason
    # A room warmer when it's colder outside: b pins at 0.
    flipped = [ThermalRow(start=r.start, t_room=r.t_room, duty=r.duty, t_out=2 * r.t_room - r.t_out,
                          t_neighbour=r.t_neighbour) for r in rows]
    assert TH.fit_thermal(flipped, heating_type=HeatingType.RADIATORS, now=end_of(rows)).b == 0.0


def test_prior_fit_is_accepted():
    rows = simulate(days=21, a=1.5, b=0.04, lag_h=0.5)
    first = TH.fit_thermal(rows, heating_type=HeatingType.RADIATORS, now=end_of(rows))
    again = TH.fit_thermal(rows, heating_type=HeatingType.RADIATORS, now=end_of(rows), prior=first)
    assert again.a == pytest.approx(first.a, rel=0.02)


def test_fit_round_trips():
    rows = simulate(days=14, a=1.5, b=0.04, lag_h=0.5)
    fit = TH.fit_thermal(rows, heating_type=HeatingType.RADIATORS, now=end_of(rows))
    assert ThermalFit.from_dict(fit.to_dict()) == fit


def test_ninety_days_fit_fast():
    rows = simulate(days=90, a=0.5, b=0.02, lag_h=2.0, quantum=0.1)
    started = time.perf_counter()
    fit = TH.fit_thermal(rows, heating_type=HeatingType.SCREED_UNDERFLOOR, now=end_of(rows))
    took = time.perf_counter() - started
    assert fit.heating_effect is HeatingEffect.WORKS
    assert took < 1.0, f"fit took {took:.2f} s"


# --- rates and times -------------------------------------------------------------------------


@pytest.fixture(scope="module")
def radiator():
    rows = simulate(days=21, a=1.5, b=0.04, lag_h=0.5)
    return rows, TH.fit_thermal(rows, heating_type=HeatingType.RADIATORS, now=end_of(rows))


def test_heat_up_rate(radiator):
    rows, fit = radiator
    row = ThermalRow(start=rows[-1].start, t_room=19.0, duty=0.0, t_out=4.0)
    assert TH.heat_up_rate(fit, row) == pytest.approx(1.5 - 0.04 * 15, abs=0.25)
    assert TH.heat_up_rate(fit, ThermalRow(start=row.start, t_room=None, duty=0.0, t_out=4.0)) is None
    unreliable = ThermalFit(fitted_at=fit.fitted_at, heating_effect=HeatingEffect.WORKS, a=1.5, b=0.04)
    assert TH.heat_up_rate(unreliable, row) is None


def test_time_to_temperature(radiator):
    rows, fit = radiator
    # The last 4 h held at 17 °C with the heating off, 4 °C outside.
    recent = [ThermalRow(start=end_of(rows) + Q * k, t_room=17.0, duty=0.0, t_out=4.0) for k in range(16)]
    ttt = TH.time_to_temperature(fit, recent, target=19.0)
    # True physics: 30 min of lag, then ~0.98 K/h falling as the room warms.
    truth = simulate(days=0.25, a=1.5, b=0.04, lag_h=0.5, t_out=lambda h: 4.0, control="always",
                     t_start=17.0, quantum=0)
    reached = next(k for k, r in enumerate(truth) if r.t_room >= 19.0)
    expected = timedelta(minutes=15 * reached + 7.5)
    assert abs(ttt - expected) <= timedelta(minutes=20)
    assert TH.time_to_temperature(fit, recent, target=16.5) == timedelta(0)
    assert TH.time_to_temperature(fit, recent, target=40.0) is None
    # Heating already on for the last hour: it arrives sooner (the lag is already served).
    warm = recent[:-4] + [ThermalRow(start=r.start, t_room=17.0, duty=1.0, t_out=4.0) for r in recent[-4:]]
    assert TH.time_to_temperature(fit, warm, target=19.0) < ttt


def test_predict(radiator):
    rows, fit = radiator
    window = rows[-96:]
    got = TH.predict(fit, window, t_start=window[0].t_room)
    assert got == pytest.approx(rows[-1].t_room, abs=0.5)
    unreliable = ThermalFit(fitted_at=fit.fitted_at, a=1.5, b=0.04)
    assert TH.predict(unreliable, window, t_start=20.0) is None
