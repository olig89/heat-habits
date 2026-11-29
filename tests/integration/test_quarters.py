"""15-minute stored history: what goes in comes back out with its meaning intact."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.heat_habits.core.series import (
    QUARTER,
    climate_series,
    duty,
    make_series,
    mean,
    resample,
    setpoint_changes,
)
from custom_components.heat_habits.core.snapshot import climate_record
from custom_components.heat_habits.core.types import ChangeSource, ClimateRecord
from custom_components.heat_habits.quarters import (
    ClimateQuarters,
    Quarters,
    climate_rows,
    downsample,
    rows_from_quarters,
)

T0 = datetime(2026, 11, 2, 6, 0, tzinfo=UTC)


def _min(m: float) -> datetime:
    return T0 + timedelta(minutes=m)


def _thermostat() -> list[ClimateRecord]:
    """Six hours of a made-up thermostat: PWM pulses, changes by app and automation, a restart blip,
    a restart that came back with a different setpoint."""
    out: list[ClimateRecord] = []
    setpoint, mode, source, user = 20.0, "heat", ChangeSource.UNKNOWN, None
    events = {
        70: (21.5, "heat", ChangeSource.APP, "u1"),         # 07:10 a person in the app
        125: (None, None, ChangeSource.UNKNOWN, None),      # 08:05 unavailable (restart)
        127: (21.5, "off", ChangeSource.UNKNOWN, None),     # 08:07 brief off
        129: (21.5, "heat", ChangeSource.UNKNOWN, None),    # 08:09 back, same setpoint: a blip
        180: (19.0, "heat", ChangeSource.AUTOMATION, None), # 09:00 an automation
        236: (None, None, ChangeSource.UNKNOWN, None),      # 09:56 unavailable
        240: (20.5, "heat", ChangeSource.WALL, None),       # 10:00 back with a new setpoint
        300: (20.5, "off", ChangeSource.WALL, None),        # 11:00 switched off at the wall
    }
    for m in range(0, 360):
        if m in events:
            setpoint, mode, source, user = events[m]
        if m in events or m % 5 in (0, 2):
            heating = mode == "heat" and m % 5 < 2  # 2 min on, 3 off: duty 0.4
            out.append(ClimateRecord(
                time=_min(m), hvac_mode=mode, setpoint=setpoint if mode else None,
                current_temperature=None if mode is None else 20.0 + m / 100,
                hvac_action=None if mode is None else ("heating" if heating else "idle"),
                source=source, user_id=user))
    return out


def _changes(records):
    return [(c.time, c.old, c.new, c.source, c.user_id, c.after_restart) for c in setpoint_changes(records)]


def test_quarters_extend_trim_round_trip() -> None:
    q = Quarters(start=T0)
    q.extend(T0, [1.0, 2.0])
    q.extend(T0 + 3 * QUARTER, [4.0])  # a hole becomes None
    assert q.values == [1.0, 2.0, None, 4.0]
    q.extend(T0 + QUARTER, [2.5])  # replaces from there on
    assert q.values == [1.0, 2.5]
    q.extend(T0 + 2 * QUARTER, [3.0, 4.0])
    q.trim(T0 + 2 * QUARTER + timedelta(minutes=7))  # partial quarter: kept
    assert (q.start, q.values) == (T0 + 2 * QUARTER, [3.0, 4.0])
    assert Quarters.from_dict(json.loads(json.dumps(q.to_dict()))) == q
    rows = rows_from_quarters(q, attribute="current_position")
    assert rows[0] == {"time": T0 + 2 * QUARTER, "current_position": 3.0}


def test_downsample_mean_and_duty() -> None:
    s = make_series([(T0, 20.0), (_min(5), 22.0), (_min(15), None)])
    assert downsample(s, T0, _min(30), duty=False) == [pytest.approx(21.333, abs=1e-3), None]
    valve = make_series([(T0, 1.0), (_min(6), 0.0), (_min(15), 100.0), (_min(30), 0.0)])  # %: >1 is on
    assert downsample(valve, T0, _min(30), duty=True) == [0.4, 1.0]


def test_thermostat_round_trip_keeps_changes_duty_and_temperature() -> None:
    raw = _thermostat()
    end = _min(360)
    store = ClimateQuarters()
    store.add(raw, T0, end)
    back = store.records()

    assert _changes(back) == _changes(raw)
    assert [c[5] for c in _changes(raw)] == [False, False, True]  # the blip is gone, the new setpoint flagged

    for name, how in (("heating", "duty"), ("current_temperature", "mean")):
        a = resample(climate_series(raw, name, end), T0, end, how=how)
        b = resample(climate_series(back, name, end), T0, end, how=how)
        for (_, x), (_, y) in zip(a, b, strict=True):
            assert (x is None) == (y is None)
            if x is not None:
                assert y == pytest.approx(x, abs=0.006)
    # Over a whole hour the duty is exact.
    assert duty(climate_series(back, "heating", end), _min(180), _min(236)) == pytest.approx(
        duty(climate_series(raw, "heating", end), _min(180), _min(236)), abs=1e-3)
    assert mean(climate_series(back, "setpoint", end), T0, end) == pytest.approx(
        mean(climate_series(raw, "setpoint", end), T0, end), abs=1e-6)


def test_thermostat_added_in_pieces_matches_one_go() -> None:
    raw = _thermostat()
    end = _min(360)
    whole = ClimateQuarters()
    whole.add(raw, T0, end)
    pieces = ClimateQuarters()
    for a, b in ((0, 120), (120, 240), (240, 360)):
        # Each save sees the records from a little before its start (the one in force) onwards.
        pieces.add([r for r in raw if _min(a - 30) <= r.time < _min(b)], _min(a), _min(b))
    assert _changes(pieces.records()) == _changes(whole.records())
    assert pieces.duty == whole.duty and pieces.temperature == whole.temperature


def test_thermostat_trim_keeps_the_setpoint_in_force() -> None:
    store = ClimateQuarters()
    store.add(_thermostat(), T0, _min(360))
    store.trim(_min(200))  # after the 09:00 automation change to 19.0
    first = store.records()[0]
    assert first.time == _min(195)
    assert (first.hvac_mode, first.setpoint) == ("heat", 19.0)
    assert store.duty.start == _min(195)
    assert [c[2] for c in _changes(store.records())] == [20.5]


def test_thermostat_storage_and_rows_round_trip() -> None:
    store = ClimateQuarters()
    store.add(_thermostat(), T0, _min(360))
    again = ClimateQuarters.from_dict(json.loads(json.dumps(store.to_dict())))
    assert again.records() == store.records()
    # As snapshot rows, the one parser reads them back unchanged.
    assert [climate_record(r) for r in climate_rows(store.records())] == store.records()
