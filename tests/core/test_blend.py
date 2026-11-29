"""Sensor biases and the room temperature blend (HH-03)."""

from datetime import timedelta

import pytest

from custom_components.heat_habits.core.blend import (
    blend,
    learn_biases,
    readings_at,
    reference,
    sources,
    sun_at,
)
from custom_components.heat_habits.core.types import SensorBias, ThermostatSensor

from .synth import AIR, CLIMATE, HUB, PURIFIER, START, history, room, sun


def _blend_at(r, h, biases, t):
    return blend(readings_at(t, r, h), biases, room=r, sun_on_facade=sun_at(t, r, HUB, h))


def test_sources_and_reference():
    r = room()
    assert sources(r) == (CLIMATE, AIR, PURIFIER)
    assert sources(room(thermostat_sensor=ThermostatSensor.FLOOR)) == (AIR, PURIFIER)
    assert reference(room(reference_sensor=None)) == AIR
    assert reference(room(temperature_sources=(AIR,), reference_sensor=None)) == AIR
    assert reference(room(temperature_sources=())) == CLIMATE


def test_self_heating_sensor_is_corrected_with_three_sources():
    r, h = room(), history()
    now = h.end
    b = learn_biases(r, HUB, h, now=now)
    assert all(x.relative_to == "consensus" for x in b.values())
    # Consensus is the median source (the thermostat, +0.3): the others are measured against it.
    assert b[PURIFIER].steady - b[AIR].steady == pytest.approx(2.0, abs=0.05)
    assert b[CLIMATE].steady - b[AIR].steady == pytest.approx(0.3, abs=0.05)
    assert all(x.sun == 0.0 for x in b.values())  # it's sunny, but nobody reads more in it
    t = START + timedelta(days=3, hours=2)
    res = _blend_at(r, h, b, t)
    readings = readings_at(t, r, h)
    corrected = [readings[e] - s.bias for e, s in zip(sources(r), res.sources, strict=True)]
    assert max(corrected) - min(corrected) < 0.1  # everyone agrees once corrected
    assert res.t_room == pytest.approx(readings[AIR] + 0.3, abs=0.1)
    assert res.thermostat_sensor_bias == pytest.approx(0.0, abs=0.1)
    assert "1.7 K high" in res.sources[2].reason  # against the consensus


def test_one_source_unavailable_does_not_move_the_room_temperature():
    r = room()
    h = history()
    b = learn_biases(r, HUB, h, now=h.end)
    t = START + timedelta(days=3, hours=4)
    full = _blend_at(r, h, b, t)
    for gone in (CLIMATE, AIR, PURIFIER):
        readings = readings_at(t, r, h) | {gone: None}
        res = blend(readings, b, room=r, sun_on_facade=0.0)
        assert res.t_room == pytest.approx(full.t_room, abs=0.06)
        assert next(s for s in res.sources if s.entity_id == gone).weight == 0.0


def test_sun_struck_sensor_is_down_weighted_only_in_sun():
    # The air sensor reads 1.5 K high at full sun on the façade; heating is off in daytime.
    offsets = {CLIMATE: lambda t: 0.3, AIR: lambda t: 1.5 * sun(t), PURIFIER: lambda t: 2.0}
    h = history(offsets=offsets, valve=lambda t: 1.0 if t.astimezone(START.tzinfo).hour < 6 else 0.0)
    r = room()
    b = learn_biases(r, HUB, h, now=h.end)
    assert b[AIR].sun == pytest.approx(1.5, abs=0.25)
    assert b[CLIMATE].sun == 0.0 and b[PURIFIER].sun == 0.0
    noon = START + timedelta(days=3, hours=12, minutes=15)
    night = START + timedelta(days=3, hours=22)
    assert sun(noon) > 0.7 and sun(night) == 0.0
    w_noon = next(s for s in _blend_at(r, h, b, noon).sources if s.entity_id == AIR)
    w_night = next(s for s in _blend_at(r, h, b, night).sources if s.entity_id == AIR)
    assert w_noon.weight < 0.2 and "in sun" in w_noon.reason
    assert w_night.weight == 1.0
    # The blend at noon follows the sources that aren't in the sun.
    res = _blend_at(r, h, b, noon)
    readings = readings_at(noon, r, h)
    assert res.t_room == pytest.approx(readings[CLIMATE] - b[CLIMATE].steady, abs=0.1)


def test_sun_bias_not_learnt_while_heating_runs():
    offsets = {CLIMATE: lambda t: 0.3, AIR: lambda t: 1.5 * sun(t), PURIFIER: lambda t: 2.0}
    h = history(offsets=offsets, valve=lambda t: 1.0)
    b = learn_biases(room(), HUB, h, now=h.end)
    assert b[AIR].sun == 0.0


def test_two_source_room_anchors_on_the_reference():
    offsets = {CLIMATE: lambda t: 0.4, AIR: lambda t: 0.0}
    r = room(temperature_sources=(AIR,))
    h = history(offsets=offsets)
    b = learn_biases(r, HUB, h, now=h.end)
    assert b[AIR] == SensorBias(entity_id=AIR, steady=0.0, relative_to="reference", samples=b[AIR].samples)
    assert b[CLIMATE].steady == pytest.approx(0.4, abs=0.05) and b[CLIMATE].relative_to == "reference"
    t = START + timedelta(days=3, hours=1)
    res = _blend_at(r, h, b, t)
    assert res.t_room == pytest.approx(readings_at(t, r, h)[AIR], abs=0.05)
    assert res.thermostat_sensor_bias == pytest.approx(0.4, abs=0.05)
    assert "anchored on air" in res.reasons[0].text


def test_two_sources_sign_of_sun_difference_says_who_is_in_sun():
    # The reference is the one in the sun: the thermostat gets no sun bias, the reference does.
    offsets = {CLIMATE: lambda t: 0.0, AIR: lambda t: 1.2 * sun(t)}
    r = room(temperature_sources=(AIR,))
    h = history(offsets=offsets)
    b = learn_biases(r, HUB, h, now=h.end)
    assert b[CLIMATE].sun == 0.0 and b[AIR].sun == pytest.approx(1.2, abs=0.25)


def test_one_source_learns_nothing():
    r = room(temperature_sources=())
    h = history(offsets={CLIMATE: lambda t: 0.0})
    b = learn_biases(r, HUB, h, now=h.end)
    assert b == {CLIMATE: SensorBias(entity_id=CLIMATE, relative_to="none")}
    res = blend({CLIMATE: 21.0}, b, room=r, sun_on_facade=0.5)
    assert res.t_room == 21.0 and res.thermostat_sensor_bias == 0.0
    # The heat-up model's expectation is mixed in for a one-sensor room.
    res = blend({CLIMATE: 21.0}, b, room=r, sun_on_facade=0.0, expected_temp=20.0)
    assert res.t_room == pytest.approx(20.5)


def test_corrections_are_clamped_and_floor_mode_has_no_thermostat_bias():
    b = {AIR: SensorBias(entity_id=AIR, steady=5.0), PURIFIER: SensorBias(entity_id=PURIFIER)}
    r = room(thermostat_sensor=ThermostatSensor.FLOOR)
    res = blend({AIR: 25.0, PURIFIER: 21.0, CLIMATE: 28.0}, b, room=r, sun_on_facade=0.0)
    assert res.sources[0].bias == 2.0
    assert res.t_room == pytest.approx(22.0)
    assert res.thermostat_sensor_bias == 0.0


def test_learning_reads_nothing_at_or_after_now():
    r = room()
    h = history(days=4)
    now = START + timedelta(days=2)
    base = learn_biases(r, HUB, h, now=now)
    # Change everything after now: the biases learnt at now don't move.
    later = {CLIMATE: lambda t: 0.3 if t < now else 3.0, AIR: lambda t: 0.0,
             PURIFIER: lambda t: 2.0 if t < now else -3.0}
    assert learn_biases(r, HUB, history(days=4, offsets=later), now=now) == base


def test_little_data_keeps_the_prior():
    r = room()
    h = history(days=1)
    prior = {e: SensorBias(entity_id=e, steady=0.7, relative_to="consensus", samples=500) for e in sources(r)}
    b = learn_biases(r, HUB, h, now=START + timedelta(minutes=45), prior=prior)
    assert b == prior


def test_no_cloud_data_means_no_sun_bias_and_no_sun_weighting():
    # HH-16: the same sun-struck sensor, but no weather entity: sun is not assumed.
    from dataclasses import replace
    offsets = {CLIMATE: lambda t: 0.3, AIR: lambda t: 1.5 * sun(t), PURIFIER: lambda t: 2.0}
    h = history(offsets=offsets, valve=lambda t: 1.0 if t.astimezone(START.tzinfo).hour < 6 else 0.0)
    hub = replace(HUB, weather=None)
    r = room()
    noon = START + timedelta(days=3, hours=12, minutes=15)
    assert sun_at(noon, r, hub, h) == 0.0 and sun_at(noon, r, HUB, h) > 0.7
    b = learn_biases(r, hub, h, now=h.end)
    assert all(x.sun == 0.0 for x in b.values())
