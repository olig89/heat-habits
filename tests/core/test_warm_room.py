"""HH-24: a room above its setpoint keeps its setpoint; an empty windows list means no windows."""

from dataclasses import replace
from datetime import timedelta

import pytest

from custom_components.heat_habits.core.comfort import feels_like
from custom_components.heat_habits.core.conditions import conditions_at
from custom_components.heat_habits.core.engine import RoomEngine
from custom_components.heat_habits.core.suggest import WARM_IDLE, suggest
from custom_components.heat_habits.core.types import (
    BlendResult,
    ChangeSource,
    Conditions,
    DayType,
    FeelsLike,
    GlassAmount,
    Lesson,
    Slot,
)

from .synth import AIR, CLIMATE, HUB, START, history, room

SETPOINT = 21.0


def warm_history(*, gap_days=80, thermostat=3.0, valve=0.0, days=6):
    """Setpoint 21, the room 3 K above it, the heating idle. Like the live HA layer, the history
    starts long before the data does (90 days kept, ~10 recorded)."""
    h = history(days=days, truth=lambda t: SETPOINT, offsets={CLIMATE: lambda t: thermostat, AIR: lambda t: 3.0},
                valve=lambda t: valve, setpoint=lambda t: SETPOINT)
    return replace(h, start=h.start - timedelta(days=gap_days))


def warm_room():
    return room(temperature_sources=(AIR,), reference_sensor=AIR, facade=None, windows=())


def bootstrap(h, r):
    eng = RoomEngine(r, HUB)
    now = h.end - timedelta(hours=1)
    eng.nightly_refit(now, h)
    return eng, eng.hourly_step(now, h)


@pytest.mark.parametrize("gap_days", [80, 0])
def test_room_3k_above_its_setpoint_gets_the_setpoint_back(gap_days):
    eng, s = bootstrap(warm_history(gap_days=gap_days), warm_room())
    assert s.blend.t_room == pytest.approx(24.0)
    # The default is the setpoint as felt (no windows: no correction), not the room's 24.
    assert all(v == pytest.approx(SETPOINT) for v in eng.default.values())
    assert s.suggestion.setpoint == SETPOINT
    assert any(x.code == "warm_idle" and x.text == WARM_IDLE for x in s.suggestion.reasons)


def test_warm_idle_room_is_never_raised_by_the_default_alone():
    # The thermostat itself reads the setpoint while the room's sensor reads 3 K more: a negative
    # sensor bias would push the raw suggestion down, never up; a big correction change could push it
    # up, and the guard holds it at the setpoint.
    eng, s = bootstrap(warm_history(thermostat=0.0), warm_room())
    assert s.suggestion.setpoint <= SETPOINT
    f = FeelsLike(t_room=24.0, value=22.0, correction=-2.0, mrt=20.0)
    up = suggest(now=START, room=warm_room(), slot=Slot(day_type=DayType.WEEKDAY, index=20), preferred_feels_like=22.0,
                 confidence=0.0, lesson_count=0, feels_like=f, blend=BlendResult(t_room=24.0), tz="Europe/Berlin",
                 current_setpoint=SETPOINT, warm_idle=True)
    assert up.raw_setpoint == pytest.approx(24.0) and up.setpoint == SETPOINT
    assert up.explanation == f"21.0: {WARM_IDLE}, so the thermostat stays at 21.0"


def test_guard_needs_idle_heating_and_leaves_lessons_alone():
    eng, s = bootstrap(warm_history(valve=1.0), warm_room())
    assert not any(x.code == "warm_idle" for x in s.suggestion.reasons)
    # A person's own change outranks the guard: lessons decide.
    f = FeelsLike(t_room=24.0, value=24.0, correction=0.0, mrt=24.0)
    t = START + timedelta(days=1, hours=10)
    lesson = Lesson(time=t - timedelta(hours=1), room_id="room", old_setpoint=21.0, new_setpoint=23.0,
                    source=ChangeSource.APP, feels_like_target=23.0)
    s = suggest(now=t, room=warm_room(), slot=Slot(day_type=DayType.WEEKDAY, index=20), preferred_feels_like=23.0,
                confidence=0.5, lesson_count=1, feels_like=f, blend=BlendResult(t_room=24.0), tz="Europe/Berlin",
                lessons=[lesson], current_setpoint=SETPOINT, warm_idle=True)
    assert s.setpoint == 23.0 and not any(x.code == "warm_idle" for x in s.reasons)


def test_empty_windows_means_no_glass_and_no_sun():
    h = history(cloud=lambda t: 0.0)
    noon = START + timedelta(days=2, hours=12)
    none = room(facade=None, glass=GlassAmount.HIGH, windows=())
    c = conditions_at(noon, room=none, hub=HUB, history=h, t_room=21.0)
    assert c.sun_walls == () and c.sun_on_facade == 0.0
    codes = {p.code for p in feels_like(c, none).parts}
    assert codes.isdisjoint({"glass", "sun", "sun_ignored"})
    assert feels_like(Conditions(time=noon, t_room=21.0, t_out=-10.0), none).correction == 0.0
    # A room configured before HH-23 (a façade, no windows) keeps its legacy wall.
    legacy = room(facade=180.0, glass=GlassAmount.HIGH, windows=())
    codes = {p.code for p in feels_like(conditions_at(noon, room=legacy, hub=HUB, history=h, t_room=21.0),
                                         legacy).parts}
    assert {"glass", "sun"} <= codes


def test_version_1_state_drops_its_frozen_default():
    h, r = warm_history(), warm_room()
    eng, _ = bootstrap(h, r)
    data = eng.to_dict()
    assert data["version"] == RoomEngine.STORAGE_VERSION and data["default"] is not None
    old = data | {"version": 1, "default": {"weekday": [24.0] * 48, "weekend": [24.0] * 48}}
    back = RoomEngine.from_dict(old, room=r, hub=HUB)
    assert back.default is None and back.preferences is None and back.lessons == eng.lessons
    s = back.hourly_step(h.end - timedelta(minutes=30), h)
    assert back.default is not None and all(v == pytest.approx(SETPOINT) for v in back.default.values())
    assert s.suggestion.setpoint == SETPOINT
