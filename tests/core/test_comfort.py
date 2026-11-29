"""Feels-like (HH-04) and the conditions it reads."""

from dataclasses import replace
from datetime import timedelta

import pytest

from custom_components.heat_habits.core.comfort import RADIANT_CLAMP, feels_like
from custom_components.heat_habits.core.conditions import conditions_at
from custom_components.heat_habits.core.series import make_series
from custom_components.heat_habits.core.types import (
    Conditions,
    GlassAmount,
    HeatingType,
    RoomType,
    ThermostatSensor,
)

from .synth import CLIMATE, HUB, START, history, room


def cond(**kw) -> Conditions:
    return Conditions(**({"time": START, "t_room": 21.0, "t_out": 3.0, "duty_24h": 0.3} | kw))


def part(fl, code):
    return next((p.delta for p in fl.parts if p.code == code), None)


def test_none_without_a_room_temperature():
    assert feels_like(cond(t_room=None), room()) is None


def test_parts_add_up_to_the_correction():
    r = room(glass=GlassAmount.HIGH, heating_type=HeatingType.SCREED_UNDERFLOOR, room_type=RoomType.BATHROOM)
    fl = feels_like(cond(sun_on_facade=0.4, cover_open=1.0, humidity=55.0), r)
    assert sum(p.delta or 0 for p in fl.parts) == pytest.approx(fl.correction, abs=1e-3)
    assert fl.value == pytest.approx(fl.t_room + fl.correction)
    assert {p.code for p in fl.parts} >= {"glass", "floor", "room_type", "sun", "humidity"}


def test_colder_outside_lowers_feels_like_with_air_flat():
    r = room(glass=GlassAmount.HIGH)
    mild, cold = feels_like(cond(t_out=3.0), r), feels_like(cond(t_out=-2.0), r)
    assert cold.t_room == mild.t_room
    assert cold.value < mild.value
    assert part(cold, "glass") < part(mild, "glass") < 0
    # The design's figure: lots of glass at -20 °C is 0.4-0.8 K off.
    assert -0.8 <= part(feels_like(cond(t_out=-20.0), r), "glass") <= -0.4
    assert "windows feel" in next(p.text for p in cold.parts if p.code == "glass")


def test_sun_raises_feels_like_with_covers_open_not_closed():
    r = room(glass=GlassAmount.HIGH)
    dark = feels_like(cond(sun_on_facade=0.0, cover_open=1.0), r)
    sunny_open = feels_like(cond(sun_on_facade=0.6, cover_open=1.0), r)
    sunny_closed = feels_like(cond(sun_on_facade=0.6, cover_open=0.0), r)
    assert sunny_open.value > dark.value + 0.5
    assert sunny_closed.value == pytest.approx(dark.value)
    # No covers at all: the glass is bare.
    assert feels_like(cond(sun_on_facade=0.6, cover_open=None), r).value == pytest.approx(sunny_open.value)


def test_bathroom_floor_counts_more_than_living():
    living = feels_like(cond(duty_24h=0.5), room(heating_type=HeatingType.THIN_UNDERFLOOR))
    bath = feels_like(cond(duty_24h=0.5), room(heating_type=HeatingType.THIN_UNDERFLOOR,
                                               room_type=RoomType.BATHROOM))
    assert part(living, "floor") > 0 and part(living, "room_type") is None
    assert part(bath, "floor") + part(bath, "room_type") > part(living, "floor")
    assert bath.value > living.value


def test_floor_probe_replaces_the_duty_prior():
    r = room(heating_type=HeatingType.SCREED_UNDERFLOOR)
    assert part(feels_like(cond(duty_24h=0.9, floor_temp=21.0), r), "floor") == pytest.approx(0.0)
    assert part(feels_like(cond(duty_24h=None, floor_temp=25.0), r), "floor") == pytest.approx(0.5)


def test_radiant_clamp_holds():
    r = room(glass=GlassAmount.HIGH, heating_type=HeatingType.SCREED_UNDERFLOOR, room_type=RoomType.BATHROOM)
    hot = feels_like(cond(sun_on_facade=1.0, cover_open=1.0, duty_24h=1.0, t_out=20.0), r)
    assert hot.correction == pytest.approx(RADIANT_CLAMP)
    assert any(p.code == "clamp" for p in hot.parts)
    cold = feels_like(cond(t_out=-60.0, duty_24h=0.0, t_room=21.0), room(glass=GlassAmount.HIGH))
    assert cold.correction >= -RADIANT_CLAMP - 1e-9


def test_humidity_term_only_with_a_sensor_and_small():
    r = room()
    assert part(feels_like(cond(), r), "humidity") is None
    assert part(feels_like(cond(humidity=50.0), r), "humidity") == pytest.approx(0.12)
    dry = feels_like(cond(humidity=25.0), r)
    assert any(p.code == "dry" for p in dry.parts)


def test_conditions_from_history():
    cover = "cover.blind"
    occ = "binary_sensor.occupancy"
    h = history(valve=lambda t: 1.0 if (t - START).total_seconds() // 3600 % 4 == 0 else 0.0,
                cloud=lambda t: 0.5, outdoor=lambda t: -1.0,
                extra={cover: lambda t: 1.0, occ: lambda t: 1.0})
    h = replace(h, attributes=h.attributes | {cover: {"current_position": make_series([(START, 40.0)], h.end)}},
                neighbours={"hall": make_series([(START, 19.0)], h.end)})
    r = room(covers=(cover,), occupancy=occ)
    t = START + timedelta(days=2, hours=12)
    c = conditions_at(t, room=r, hub=HUB, history=h, t_room=21.0)
    assert c.t_out == -1.0 and c.cloud == 0.5 and c.cover_open == pytest.approx(0.4)
    assert c.duty_24h == pytest.approx(0.25, abs=0.01)
    assert c.neighbour_temp == 19.0 and c.occupied is True
    assert c.sun_elevation > 10 and 0 < c.sun_on_facade < 0.6
    # Floor mode: the thermostat's reading is the floor.
    c = conditions_at(t, room=room(thermostat_sensor=ThermostatSensor.FLOOR), hub=HUB, history=h, t_room=21.0)
    assert c.floor_temp is not None and c.floor_temp == pytest.approx(next(
        r.current_temperature for r in reversed(h.climate) if r.time <= t))
    assert conditions_at(t, room=r, hub=HUB, history=h, t_room=21.0).floor_temp is None
    assert CLIMATE  # the synthetic room's thermostat


def test_a_setpoint_step_does_not_move_feels_like_within_the_hour():
    # The valve runs 30 % for two days, then the setpoint steps up and it runs flat out.
    step = START + timedelta(days=2)

    def valve(t):
        return 1.0 if t >= step else (1.0 if (t.minute // 10) % 10 < 3 else 0.0)

    h = history(days=3, valve=valve)
    r = room(heating_type=HeatingType.SCREED_UNDERFLOOR, room_type=RoomType.BATHROOM)
    before = feels_like(conditions_at(step, room=r, hub=HUB, history=h, t_room=21.0), r)
    after = feels_like(conditions_at(step + timedelta(hours=1), room=r, hub=HUB, history=h, t_room=21.0), r)
    assert abs(part(after, "floor") - part(before, "floor")) < 0.05
    assert abs(after.value - before.value) < 0.1


def test_sun_needs_cloud_data():
    # HH-16: with no weather entity, a clear sky is not assumed: no sun on people, a note instead.
    from custom_components.heat_habits.core.suggest import suggest
    from custom_components.heat_habits.core.types import BlendResult

    r = room(glass=GlassAmount.MEDIUM)
    noon = START + timedelta(days=2, hours=12)
    no_weather = replace(HUB, weather=None)
    clear, overcast = history(cloud=lambda t: 0.0), history(cloud=lambda t: 1.0)

    c = conditions_at(noon, room=r, hub=no_weather, history=clear, t_room=21.0)
    assert c.cloud is None and c.sun_elevation > 10 and c.sun_on_facade == 0.0
    f = feels_like(c, r)
    assert part(f, "sun") is None
    note = next(p for p in f.parts if p.code == "sun_ignored")
    assert note.delta is None and "weather entity" in note.text and "Open-Meteo" in note.text
    assert c.sun_source == "none"
    s = suggest(now=noon, room=r, slot=__import__("custom_components.heat_habits.core.slots", fromlist=["x"])
                .slot_of(noon, "Europe/Berlin"), preferred_feels_like=21.0, confidence=0.0, lesson_count=0,
                feels_like=f, blend=BlendResult(t_room=21.0), conditions=c, tz="Europe/Berlin")
    assert "sun" not in s.explanation and all(x.code not in ("sun", "sun_ignored") for x in s.reasons)
    night = conditions_at(START + timedelta(days=2, hours=22), room=r, hub=no_weather, history=clear, t_room=21.0)
    assert not any(p.code == "sun_ignored" for p in feels_like(night, r).parts)

    c = conditions_at(noon, room=r, hub=HUB, history=overcast, t_room=21.0)
    assert c.cloud == 1.0 and c.sun_on_facade == 0.0
    assert {p.code for p in feels_like(c, r).parts}.isdisjoint({"sun", "sun_ignored"})

    c = conditions_at(noon, room=r, hub=HUB, history=clear, t_room=21.0)
    assert c.sun_on_facade > 0.5 and part(feels_like(c, r), "sun") > 0.3
