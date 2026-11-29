"""Frozen types: keyword-only, immutable, and every one round-trips through to_dict/from_dict."""

import dataclasses
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.heat_habits.core import types as T

UTC = ZoneInfo("UTC")
NOW = datetime(2026, 11, 17, 7, 0, tzinfo=UTC)


def _examples():
    cond = T.Conditions(time=NOW, t_room=20.8, t_out=-5.0, sun_on_facade=0.3, cover_open=1.0, occupied=True)
    reason = T.Reason(code="glass", text="the windows feel 0.4 K colder", delta=-0.4)
    slot = T.Slot(day_type=T.DayType.WEEKDAY, index=14)
    return [
        T.Series(points=((NOW, 20.0), (NOW + timedelta(minutes=5), None)), end=NOW + timedelta(hours=1)),
        T.ClimateRecord(time=NOW, hvac_mode="heat", setpoint=21.0, current_temperature=20.5,
                        source=T.ChangeSource.APP, user_id="u"),
        T.SetpointChange(time=NOW, old=21.0, new=22.0, source=T.ChangeSource.WALL, after_restart=True),
        T.RoomHistory(start=NOW, end=NOW + timedelta(hours=1),
                      climate=(T.ClimateRecord(time=NOW, hvac_mode=None, setpoint=None, current_temperature=None),),
                      series={"sensor.a": T.Series(points=((NOW, 1.0),))},
                      attributes={"cover.b": {"current_position": T.Series(points=((NOW, 50.0),))}},
                      neighbours={"hall": T.Series()}),
        T.HubConfig(latitude=50.0, longitude=10.0, tz="Europe/Berlin", outdoor="sensor.out"),
        T.RoomConfig(room_id="r", name="R", climate="climate.r", temperature_sources=("sensor.a", "sensor.b"),
                     neighbours=("hall",), facade=180.0, room_type=T.RoomType.BATHROOM),
        reason, slot, cond,
        T.ComfortReport(room_id="r", feeling=T.Feeling.TOO_COLD, made_at=NOW, start=NOW - timedelta(days=3),
                        end=NOW),
        T.Lesson(time=NOW, room_id="r", old_setpoint=21.0, new_setpoint=22.0, source=T.ChangeSource.APP,
                 feels_like_target=21.6, held_until=NOW + timedelta(hours=15), conditions=cond),
        T.SensorBias(entity_id="sensor.b", steady=2.0, relative_to="consensus", samples=96),
        T.SourceReading(entity_id="sensor.b", reading=22.8, bias=2.0, weight=1.0, reason="reads 2.0 K high"),
        T.BlendResult(t_room=20.8, sources=(T.SourceReading(entity_id="sensor.a", reading=20.8, bias=0.0,
                                                            weight=1.0, reason=""),),
                      thermostat_sensor_bias=0.3, reasons=(reason,)),
        T.FeelsLike(t_room=20.8, value=20.4, correction=-0.4, mrt=20.0, parts=(reason,)),
        T.ThermalRow(start=NOW, t_room=20.8, duty=0.3, t_out=-5.0, sun=0.1),
        T.SunInputs(dni=T.Series(points=((NOW, 700.0),)), dhi=T.Series(points=((NOW, 60.0),)),
                    cloud=T.Series(points=((NOW, 0.2),), end=NOW + timedelta(hours=1))),
        T.ThermalFit(fitted_at=NOW, heating_effect=T.HeatingEffect.WORKS, reliable=True, a=0.5, b=0.05,
                     lag=timedelta(hours=2)),
        T.Suggestion(time=NOW, setpoint=22.0, preferred_feels_like=21.6, correction=-0.4,
                     thermostat_sensor_bias=0.3, slot=slot, reasons=(reason,), explanation="22.0: ..."),
        T.RoomState(time=NOW, room_id="r", conditions=cond, time_to_temperature=timedelta(minutes=40),
                    new_lessons=(T.Lesson(time=NOW, room_id="r", old_setpoint=None, new_setpoint=22.0,
                                          source=T.ChangeSource.WALL, feels_like_target=21.7),)),
    ]


@pytest.mark.parametrize("obj", _examples(), ids=lambda o: type(o).__name__)
def test_round_trip_through_json(obj):
    data = json.loads(json.dumps(obj.to_dict()))
    assert type(obj).from_dict(data) == obj


def test_every_public_dataclass_is_covered_frozen_and_keyword_only():
    covered = {type(o) for o in _examples()}
    public = {v for k, v in vars(T).items() if dataclasses.is_dataclass(v) and not k.startswith("_")}
    assert public == covered
    for cls in public:
        params = dataclasses.fields(cls)
        assert all(f.kw_only for f in params), cls
        assert cls.__dataclass_params__.frozen, cls


def test_from_dict_ignores_unknown_keys_and_defaults_missing_ones():
    room = T.RoomConfig.from_dict({"room_id": "r", "name": "R", "climate": "climate.r", "future_field": 1})
    assert room.step == 0.5 and room.glass is T.GlassAmount.MEDIUM


def test_naive_datetimes_are_rejected():
    with pytest.raises(ValueError):
        T.ComfortReport.from_dict({"room_id": "r", "feeling": "too_cold", "made_at": "2026-11-17T07:00:00"})


def test_slot_label():
    assert T.Slot(day_type=T.DayType.WEEKEND, index=47).label == "weekend 23:30"
