"""Step series: means, PWM duty, rolling duty, resampling, gaps, the restart filter."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.heat_habits.core import series as S
from custom_components.heat_habits.core.types import ChangeSource, ClimateRecord, RoomConfig, RoomHistory

UTC = ZoneInfo("UTC")
T0 = datetime(2026, 11, 16, 0, 0, tzinfo=UTC)


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def series(*pts, end=None):
    return S.make_series([(at(m), v) for m, v in pts], end=at(end) if end is not None else None)


def test_parse_state():
    assert S.parse_state("21.5") == 21.5
    assert S.parse_state("on") == 1.0 and S.parse_state("heating") == 1.0 and S.parse_state("open") == 1.0
    assert S.parse_state("off") == 0.0 and S.parse_state("idle") == 0.0 and S.parse_state("closed") == 0.0
    for gone in (None, "", "unavailable", "unknown", "nan", "sunny"):
        assert S.parse_state(gone) is None


def test_make_series_sorts_and_drops_repeats():
    s = S.make_series([(at(10), 2.0), (at(0), 1.0), (at(5), 1.0), (at(10), 3.0)])
    assert s.points == ((at(0), 1.0), (at(10), 3.0))
    with pytest.raises(ValueError):
        S.make_series([(datetime(2026, 1, 1), 1.0)])


def test_value_at_holds_until_next_point_and_end():
    s = series((0, 20.0), (30, 21.0), end=60)
    assert S.value_at(s, at(-1)) is None
    assert S.value_at(s, at(0)) == 20.0
    assert S.value_at(s, at(29.9)) == 20.0
    assert S.value_at(s, at(30)) == 21.0
    assert S.value_at(s, at(60)) is None


def test_time_weighted_mean():
    s = series((0, 20.0), (45, 24.0))  # 45 min at 20, 15 min at 24
    assert S.mean(s, at(0), at(60)) == pytest.approx(21.0)
    assert S.mean(s, at(45), at(60)) == pytest.approx(24.0)


def test_mean_ignores_gaps_and_unknown_before_first_point():
    s = series((0, 20.0), (30, None), (40, 22.0))
    assert S.mean(s, at(-30), at(60)) == pytest.approx((20 * 30 + 22 * 20) / 50)
    assert S.coverage(s, at(-30), at(60)) == pytest.approx(50 / 90)
    assert S.mean(s, at(30), at(40)) is None


def test_pwm_duty_cycle():
    # Ten-minute PWM cycles, 3 min on, 7 min off, for an hour: duty 0.3.
    pts = []
    for k in range(6):
        pts += [(10 * k, 1.0), (10 * k + 3, 0.0)]
    s = series(*pts)
    assert S.duty(s, at(0), at(60)) == pytest.approx(0.3)
    assert S.duty(s, at(0), at(3)) == pytest.approx(1.0)


def test_duty_treats_valve_position_as_on_and_skips_unknown():
    s = series((0, 0.0), (10, 35.0), (20, None), (40, 0.0))
    assert S.duty(s, at(0), at(60)) == pytest.approx(10 / 40)
    assert S.duty(series((0, None)), at(0), at(60)) is None


def test_duty_of_downsampled_fractions_keeps_its_meaning():
    pts = []
    for k in range(6):
        pts += [(10 * k, 1.0), (10 * k + 3, 0.0)]
    quarters = S.make_series(S.resample(series(*pts), at(0), at(60), how="duty"))
    assert S.duty(quarters, at(0), at(60)) == pytest.approx(0.3)
    assert S.rolling_duty(quarters, at(60), window=timedelta(hours=1)) == pytest.approx(0.3)


def test_rolling_duty_is_last_24_hours():
    # On 06:00-12:00 on day one only.
    s = S.make_series([(T0 + timedelta(hours=6), 1.0), (T0 + timedelta(hours=12), 0.0)])
    s = S.make_series([(T0, 0.0), *s.points])
    assert S.rolling_duty(s, T0 + timedelta(hours=24)) == pytest.approx(6 / 24)
    assert S.rolling_duty(s, T0 + timedelta(hours=36)) == pytest.approx(0.0)
    assert S.rolling_duty(s, T0 + timedelta(hours=12), window=timedelta(hours=12)) == pytest.approx(0.5)


def test_resample_15_min_means_and_coverage():
    s = series((0, 20.0), (10, 23.0), (20, None), (28, 21.0), end=60)
    out = S.resample(s, at(0), at(60))
    assert [t for t, _ in out] == [at(0), at(15), at(30), at(45)]
    assert out[0][1] == pytest.approx((20 * 10 + 23 * 5) / 15)
    assert out[1][1] is None  # only 7 of 15 minutes known
    assert S.resample(s, at(0), at(60), min_coverage=0.4)[1][1] == pytest.approx((23 * 5 + 21 * 2) / 7)
    assert out[2][1] == pytest.approx(21.0)


def test_resample_hourly_duty():
    pts = []
    for k in range(12):  # two hours of 10-min cycles: 5 min on in hour one, 2 min on in hour two
        on = 5 if k < 6 else 2
        pts += [(10 * k, 1.0), (10 * k + on, 0.0)]
    out = S.resample(series(*pts), at(0), at(120), S.HOUR, how="duty")
    assert [round(v, 3) for _, v in out] == [0.5, 0.2]
    with pytest.raises(ValueError):
        S.resample(series(*pts), at(0), at(120), how="max")


def test_align_to_clock_grid():
    berlin = ZoneInfo("Europe/Berlin")
    t = datetime(2026, 11, 16, 7, 22, 13, tzinfo=berlin)
    assert S.align(t) == datetime(2026, 11, 16, 7, 15, tzinfo=berlin)
    assert S.align(t, S.HOUR) == datetime(2026, 11, 16, 7, 0, tzinfo=berlin)


def test_gaps_merged_and_filtered():
    s = series((0, 20.0), (10, None), (20, None), (30, 21.0), (50, None), (52, 21.0), end=70)
    assert S.gaps(s, at(-5), at(80)) == [(at(-5), at(0)), (at(10), at(30)), (at(50), at(52)), (at(70), at(80))]
    assert S.gaps(s, at(0), at(70), min_length=timedelta(minutes=5)) == [(at(10), at(30))]


def test_median_series():
    a = series((0, 20.0), (30, 22.0))
    b = series((0, 21.0), (10, None))
    c = series((0, 25.0))
    m = S.median_series([a, b, c])
    assert S.value_at(m, at(5)) == 21.0
    assert S.value_at(m, at(15)) == 22.5
    assert S.value_at(m, at(40)) == 23.5


# --- climate records and the restart filter --------------------------------------------------


def rec(minutes, mode="heat", sp=21.0, temp=20.8, action="idle", source=ChangeSource.WALL, user=None):
    return ClimateRecord(time=at(minutes), hvac_mode=mode, setpoint=sp, current_temperature=temp,
                         hvac_action=action, source=source, user_id=user)


def test_climate_series_heating_from_hvac_action():
    records = [rec(0, action="heating"), rec(3, action="idle"), rec(10, mode=None, sp=None, action=None),
               rec(20, action="heating")]
    heat = S.climate_series(records, "heating", end=at(30))
    assert S.duty(heat, at(0), at(10)) == pytest.approx(0.3)
    assert S.coverage(heat, at(0), at(30)) == pytest.approx(20 / 30)
    assert S.value_at(S.climate_series(records, "setpoint"), at(12)) is None
    with pytest.raises(ValueError):
        S.climate_series(records, "humidity")


def test_heating_series_prefers_the_heating_state_entity():
    valve = series((0, 1.0), (30, 0.0))
    room = RoomConfig(room_id="r", name="R", climate="climate.r", heating_state="binary_sensor.v")
    history = RoomHistory(start=at(0), end=at(60), climate=(rec(0, action="idle"),),
                          series={"binary_sensor.v": valve})
    assert S.heating_series(room, history) is valve
    no_valve = RoomConfig(room_id="r", name="R", climate="climate.r")
    assert S.duty(S.heating_series(no_valve, history), at(0), at(60)) == 0.0


def test_plain_changes_carry_their_source():
    records = [rec(0), rec(5, temp=20.9), rec(60, sp=22.0, source=ChangeSource.APP, user="u1"),
               rec(65, sp=22.0), rec(120, sp=21.5, source=ChangeSource.AUTOMATION)]
    changes = S.setpoint_changes(records)
    assert [(c.old, c.new, c.source, c.user_id) for c in changes] == [
        (21.0, 22.0, ChangeSource.APP, "u1"), (22.0, 21.5, ChangeSource.AUTOMATION, None)]
    assert changes[0].time == at(60) and not changes[0].after_restart


def test_restart_blip_is_not_a_change():
    records = [rec(0), rec(60, mode=None, sp=None, temp=None, action=None),
               rec(62, mode="off", sp=None, action="off"), rec(65), rec(90)]
    assert S.setpoint_changes(records) == []
    # Unavailable alone, back on the same setpoint: also nothing.
    assert S.setpoint_changes([rec(0), rec(60, mode=None, sp=None), rec(61)]) == []


def test_restart_with_a_different_setpoint_is_flagged():
    records = [rec(0), rec(60, mode=None, sp=None), rec(62, mode="off", sp=None), rec(64, sp=20.0)]
    (change,) = S.setpoint_changes(records)
    assert (change.old, change.new, change.after_restart, change.time) == (21.0, 20.0, True, at(64))


def test_long_off_after_unavailable_is_a_real_switch_off():
    records = [rec(0), rec(60, mode=None, sp=None), rec(61, mode="off", sp=None),
               rec(120, sp=23.0, source=ChangeSource.APP)]
    (change,) = S.setpoint_changes(records)
    assert (change.new, change.after_restart, change.source) == (23.0, False, ChangeSource.APP)


def test_off_without_setpoint_then_same_setpoint_is_not_a_change():
    records = [rec(0), rec(10, mode="off", sp=None), rec(200)]
    assert S.setpoint_changes(records) == []


def test_classify_context():
    assert S.classify_context(user_id="u", parent_id=None) is ChangeSource.APP
    assert S.classify_context(user_id=None, parent_id=None) is ChangeSource.WALL
    assert S.classify_context(user_id=None, parent_id="p") is ChangeSource.AUTOMATION
    assert S.classify_context(user_id="u", parent_id="p") is ChangeSource.AUTOMATION
