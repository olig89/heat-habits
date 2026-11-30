"""HH-45: the thermostat's reading exposed twice (as current_temperature and as a sensor entity)."""

import random
from datetime import timedelta

import pytest

from custom_components.heat_habits.core import blend as B
from custom_components.heat_habits.core.blend import blend, find_duplicates, learn_biases, readings_at, sun_at
from custom_components.heat_habits.core.engine import RoomEngine
from custom_components.heat_habits.core.series import make_series
from custom_components.heat_habits.core.types import Series

from .synth import AIR, CLIMATE, HUB, PURIFIER, START, history, room

KNX, NETATMO = AIR, PURIFIER   # the thermostat's own sensor entity, and an independent one


def office(*, knx=lambda t: 0.0, netatmo=lambda t: -1.2, days=4):
    """Climate and its KNX sensor entity read the same; the Netatmo reads 1.2 K lower (the truth)."""
    return history(days=days, offsets={CLIMATE: lambda t: 0.0, KNX: knx, NETATMO: netatmo})


def test_the_thermostats_copy_of_a_named_sensor_is_found_and_counted_once():
    h, r = office(), room(reference_sensor=NETATMO)
    assert find_duplicates(r, h, now=h.end) == {CLIMATE: KNX}
    b = learn_biases(r, HUB, h, now=h.end)
    assert b[CLIMATE].relative_to == "duplicate" and b[CLIMATE].same_as == KNX
    # Two real sources now: the configured reference (Netatmo) anchors the room.
    assert b[NETATMO].relative_to == "reference" and b[NETATMO].steady == 0.0
    assert b[KNX].steady == pytest.approx(1.2, abs=0.05)
    t = START + timedelta(days=3, hours=2)
    res = blend(readings_at(t, r, h), b, room=r, sun_on_facade=sun_at(t, r, HUB, h))
    readings = readings_at(t, r, h)
    assert res.t_room == pytest.approx(readings[NETATMO], abs=0.05)
    assert res.thermostat_sensor_bias == pytest.approx(1.2, abs=0.05)
    rows = {s.entity_id: s for s in res.sources}
    assert rows[CLIMATE].weight == 0.0 and rows[CLIMATE].reason == "same sensor as air: counted once"
    assert rows[KNX].reason.startswith("same sensor as the thermostat")
    assert "2 sensors" in res.reasons[0].text and "anchored on purifier" in res.reasons[0].text


def test_without_the_merge_the_copy_outvotes_the_independent_sensor():
    h, r = office(), room(reference_sensor=NETATMO)
    original = B.find_duplicates
    try:
        B.find_duplicates = lambda *a, **k: {}
        b = learn_biases(r, HUB, h, now=h.end)
    finally:
        B.find_duplicates = original
    t = START + timedelta(days=3, hours=2)
    res = blend(readings_at(t, r, h), b, room=r, sun_on_facade=0.0)
    assert res.t_room == pytest.approx(readings_at(t, r, h)[CLIMATE], abs=0.05)  # the 2:1 the bug report saw
    assert b[NETATMO].steady == pytest.approx(-1.2, abs=0.05)


def test_near_identical_independent_sensors_are_not_merged():
    # Agrees within 0.05 K almost always, but reports on its own clock (every 7 min, its own noise).
    rnd = random.Random(7)
    h = office()
    truth = {t: v for t, v in h.series[KNX].points}
    pts, t = [], START + timedelta(minutes=3)
    while t < h.end:
        base = max(v for tt, v in truth.items() if tt <= t) if any(tt <= t for tt in truth) else 21.0
        pts.append((t, round(base + rnd.uniform(-0.02, 0.02), 2)))
        t += timedelta(minutes=7)
    own_clock = make_series(pts, h.end)
    h2 = type(h)(**{**{f: getattr(h, f) for f in ("start", "end", "climate", "attributes", "neighbours", "sun")},
                    "series": {**h.series, KNX: own_clock}})
    assert find_duplicates(room(), h2, now=h2.end) == {}
    # A flat pair can't be told apart: not merged either.
    flat = history(days=4, truth=lambda t: 21.0, offsets={CLIMATE: lambda t: 0.0, KNX: lambda t: 0.0,
                                                           NETATMO: lambda t: -1.0})
    assert find_duplicates(room(), flat, now=flat.end) == {}


def test_floor_mode_and_missing_series_find_nothing():
    from custom_components.heat_habits.core.types import ThermostatSensor
    h = office()
    assert find_duplicates(room(thermostat_sensor=ThermostatSensor.FLOOR), h, now=h.end) == {}
    h2 = type(h)(start=h.start, end=h.end, climate=(), series={**h.series, KNX: Series()})
    assert find_duplicates(room(), h2, now=h2.end) == {}


def test_a_bias_change_at_refit_refreezes_the_default_so_the_suggestion_stays_at_the_setpoint():
    h, r = office(days=6), room(reference_sensor=NETATMO)
    now = h.end - timedelta(days=2)
    eng = RoomEngine(r, HUB)
    original = B.find_duplicates
    try:  # v0.2.1: the copy counted twice; the default is frozen with that blend
        B.find_duplicates = lambda *a, **k: {}
        eng.nightly_refit(now, h)
        old = eng.hourly_step(now, h)
    finally:
        B.find_duplicates = original
    assert old.blend.thermostat_sensor_bias == pytest.approx(0.0, abs=0.1)
    assert old.suggestion.setpoint == 21.0  # the synthetic setpoint
    old_default = dict(eng.default)
    later = now + timedelta(days=1)
    eng.nightly_refit(later, h)  # v0.2.2: the duplicate is merged, the bias becomes ~+1.2 K
    new = eng.hourly_step(later, h)
    assert new.blend.thermostat_sensor_bias == pytest.approx(1.2, abs=0.1)
    assert eng.default != old_default            # re-frozen with the new blend
    assert new.suggestion.setpoint == 21.0       # no jump to ~22 with no lesson behind it
    # Without re-freezing, the old default would have asked for about 1.2 K more.
    assert old_default[new.suggestion.slot] - new.feels_like.correction + new.blend.thermostat_sensor_bias > 21.9


def test_a_room_with_lessons_keeps_its_suggestion_when_the_bias_moves():
    # HH-46: lessons were valued with the old blend; after the merge the thermostat sensor bias moves
    # by about +1.2 K. Their feels-like is re-based by the same shift, so nothing drifts.
    from datetime import datetime

    from custom_components.heat_habits.core.types import ChangeSource
    from .synth import TZ
    raises = {datetime(2026, 11, d, 7, 0, tzinfo=TZ): ChangeSource.APP for d in (16, 17, 18, 19, 20)}
    lows = {datetime(2026, 11, d, 10, 0, tzinfo=TZ): ChangeSource.APP for d in (16, 17, 18, 19, 20)}

    def setpoint(t):
        lt = t.astimezone(TZ)
        return 22.5 if lt.weekday() < 5 and 7 <= lt.hour < 10 else 21.0
    h = history(days=7, offsets={CLIMATE: lambda t: 0.0, KNX: lambda t: 0.0, NETATMO: lambda t: -1.2},
                setpoint=setpoint, sources=raises | lows)
    r = room(reference_sensor=NETATMO)
    now = datetime(2026, 11, 23, 7, 30, tzinfo=TZ) - timedelta(days=1)   # Sun 22 Nov
    when = datetime(2026, 11, 20, 8, 0, tzinfo=TZ)                        # a lesson slot (Friday 08:00)
    eng = RoomEngine(r, HUB)
    original = B.find_duplicates
    try:
        B.find_duplicates = lambda *a, **k: {}
        eng.nightly_refit(now, h)
        eng.hourly_step(now, h)
    finally:
        B.find_duplicates = original
    assert len(eng.lessons) >= 8
    targets_before = [x.feels_like_target for x in eng.lessons]
    before = eng._moment(__import__("custom_components.heat_habits.core.engine", fromlist=["_View"])._View(r, h),
                         when)[0].thermostat_sensor_bias
    from custom_components.heat_habits.core.preferences import preferred
    from custom_components.heat_habits.core.slots import slot_of
    slot = slot_of(when, TZ)
    sugg_before = preferred(eng.preferences, slot)[0] + before
    eng.nightly_refit(now + timedelta(minutes=30), h)   # the merge: bias +1.2 K
    eng.hourly_step(now + timedelta(minutes=30), h)
    view = __import__("custom_components.heat_habits.core.engine", fromlist=["_View"])._View(r, h)
    after = eng._moment(view, when)[0].thermostat_sensor_bias
    assert after - before == pytest.approx(1.2, abs=0.1)
    assert len(eng.lessons) == len(targets_before)                       # no new lesson
    assert all(b - a == pytest.approx(-1.2, abs=0.1) for a, b in
               zip(targets_before, (x.feels_like_target for x in eng.lessons), strict=True))
    sugg_after = preferred(eng.preferences, slot)[0] + after
    # preferred − correction + bias: the correction is the same then, so compare preferred + bias.
    assert abs(sugg_after - sugg_before) <= 0.5 / 2 + 0.05                # within one step (half either way)


def test_a_small_bias_drift_rebases_lessons_and_default_alike():
    from custom_components.heat_habits.core.types import SensorBias
    h, r = office(days=6), room(reference_sensor=NETATMO)
    now = h.end - timedelta(days=1)
    eng = RoomEngine(r, HUB)
    eng.nightly_refit(now, h)
    eng.hourly_step(now, h)
    default_before = dict(eng.default)
    # Pretend last night's biases read the Netatmo 0.1 K differently.
    eng._biases = {**eng._biases, KNX: SensorBias(entity_id=KNX, steady=eng._biases[KNX].steady + 0.1,
                                                  relative_to="reference", samples=500)}
    eng.nightly_refit(now + timedelta(hours=1), h)
    shift = next(iter(eng.default.values())) - next(iter(default_before.values()))
    # Relearnt back: the KNX correction is 0.1 K smaller, so the room (mean of two) reads 0.05 K warmer.
    assert shift == pytest.approx(0.05, abs=0.02)
