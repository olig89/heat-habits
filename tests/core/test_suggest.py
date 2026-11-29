"""Suggested setpoint, reasons, explanation and agreement (HH-07)."""

from datetime import datetime, timedelta

import pytest

from custom_components.heat_habits.core.comfort import feels_like
from custom_components.heat_habits.core.suggest import agreement, round_to_step, suggest
from custom_components.heat_habits.core.types import (
    BlendResult,
    ChangeSource,
    ComfortReport,
    Conditions,
    DayType,
    FeelsLike,
    Feeling,
    GlassAmount,
    HeatingEffect,
    Lesson,
    Reason,
    SetpointChange,
    Slot,
    Suggestion,
)

from .synth import TZ, room

NOW = datetime(2026, 11, 24, 7, 0, tzinfo=TZ)  # a Tuesday
SLOT = Slot(day_type=DayType.WEEKDAY, index=14)


def fl(correction=0.0, parts=()):
    return FeelsLike(t_room=21.0, value=21.0 + correction, correction=correction, mrt=21.0, parts=tuple(parts))


def run(preferred=21.5, correction=0.0, bias=0.0, r=None, **kw):
    return suggest(now=NOW, room=r or room(), slot=SLOT, preferred_feels_like=preferred, confidence=0.5,
                   lesson_count=0, feels_like=fl(correction, kw.pop("parts", ())),
                   blend=BlendResult(t_room=21.0, thermostat_sensor_bias=bias), tz="Europe/Berlin", **kw)


def lesson(days_ago, sp, hh=7, flagged=False):
    t = NOW.replace(hour=hh) - timedelta(days=days_ago)
    return Lesson(time=t, room_id="room", old_setpoint=21.0, new_setpoint=sp, source=ChangeSource.APP,
                  feels_like_target=sp, flagged=flagged, weight=0.5 if flagged else 1.0)


def test_formula_rounding_and_clamps():
    s = run(preferred=21.5, correction=-0.4, bias=0.3)
    assert s.raw_setpoint == pytest.approx(22.2) and s.setpoint == 22.0
    assert run(preferred=21.5, correction=-0.4, bias=0.3, r=room(step=0.1)).setpoint == pytest.approx(22.2)
    assert run(preferred=21.75).setpoint == 22.0          # half up
    assert round_to_step(22.24, 0.5) == 22.0 and round_to_step(22.25, 0.5) == 22.5
    high = run(preferred=30.0)
    assert high.setpoint == 26.0 and any(x.code == "clamp" for x in high.reasons)
    assert run(preferred=10.0).setpoint == 16.0
    assert run(preferred=23.0, r=room(clamp_max=22.0)).setpoint == 22.0
    s = run(preferred=21.5, correction=-0.4, bias=0.3)
    assert (s.preferred_feels_like, s.correction, s.thermostat_sensor_bias, s.slot) == (21.5, -0.4, 0.3, SLOT)


def test_reasons_and_explanation():
    r = room(glass=GlassAmount.HIGH)
    cond = Conditions(time=NOW, t_room=21.0, t_out=-5.0)
    f = feels_like(cond, r)
    lessons = [lesson(7 * k, 22.5) for k in range(1, 7)] + [lesson(7 * 7, 21.0), lesson(7 * 8, 21.0)]
    s = suggest(now=NOW, room=r, slot=SLOT, preferred_feels_like=22.5, confidence=0.8, lesson_count=8,
                feels_like=f, blend=BlendResult(t_room=21.0, thermostat_sensor_bias=0.0), lessons=lessons,
                conditions=cond, tz="Europe/Berlin")
    assert s.reasons[0].code == "lessons"
    assert s.reasons[0].text == "you set 22.5 around 07:00 on 6 of the last 8 Tuesdays with a change then"
    glass = next(x for x in s.reasons if x.code == "glass")
    assert glass.delta == pytest.approx(-next(p.delta for p in f.parts if p.code == "glass"))
    # Leads with the setpoint; the feels-like target is named in words (HH-21).
    assert s.explanation == ("23.0: you set 22.5 around 07:00 on 6 of the last 8 Tuesdays with a change then; "
                             "to feel like 22.5 while it's -5 °C outside: the windows feel 0.5 K colder, "
                             "so the thermostat gets 23.0")
    assert s.setpoint == 23.0  # 22.5 + 0.46 of cold glass, rounded


def test_default_and_report_bases():
    s = run()
    assert s.reasons[0].code == "default" and "weekday 07:00" in s.reasons[0].text
    rep = ComfortReport(room_id="room", feeling=Feeling.TOO_COLD, start=NOW - timedelta(days=3),
                        end=NOW - timedelta(hours=1), made_at=NOW - timedelta(hours=1))
    s = run(reports=[rep])
    assert s.reasons[0].code == "report" and s.reasons[0].text.startswith("you said it was too cold (Sat 21 Nov")
    later = ComfortReport(room_id="room", feeling=Feeling.TOO_WARM, made_at=NOW + timedelta(hours=1))
    assert run(reports=[later]).reasons[0].code == "default"  # not made yet
    s = run(lessons=[lesson(1, 22.0, flagged=True)])
    assert "on a Monday" in s.reasons[0].text and "half weight" in s.reasons[0].text


def test_sensor_bias_and_heating_reasons():
    s = run(bias=0.6)
    assert any(x.code == "sensor" and x.text == "the thermostat reads 0.6 K high" for x in s.reasons)
    assert "the thermostat reads 0.6 K high" in s.explanation
    s = run(heating_effect=HeatingEffect.NONE)
    assert s.reasons[-1].code == "heating" and "doesn't seem to change" in s.reasons[-1].text
    assert "heating doesn't seem" in s.explanation
    assert run(heating_effect=HeatingEffect.WEAK).reasons[-1].text.startswith("heating is weak")
    assert run(heating_effect=HeatingEffect.WORKS, beyond_reach=True).reasons[-1].code == "heating"
    assert not any(x.code == "heating" for x in run(heating_effect=HeatingEffect.WORKS).reasons)


def test_parts_are_reasons_ordered_by_size():
    parts = [Reason(code="floor", text="the warm floor feels 0.3 K warmer", delta=0.3),
             Reason(code="glass", text="the windows feel 0.6 K colder", delta=-0.6),
             Reason(code="humidity", text="humidity 41 % feels 0.0 K warmer", delta=0.01)]
    s = run(parts=parts)
    assert [x.code for x in s.reasons] == ["default", "glass", "floor"]
    assert [x.delta for x in s.reasons[1:]] == [0.6, -0.3]


def change(minutes, new, source=ChangeSource.APP):
    return SetpointChange(time=NOW - timedelta(minutes=minutes), old=21.0, new=new, source=source)


def test_agreement():
    # Suggestions every hour for two weeks: 22.0.
    sugg = [(NOW - timedelta(hours=h), 22.0) for h in range(1, 15 * 24)]
    changes = [change(60 * 24 * d + 30, 22.0) for d in range(8)] + [change(60 * 24 * 8 + 30, 23.0)]
    assert agreement(changes, sugg, now=NOW, step=0.5) == (None, 9)
    changes.append(change(60 * 24 * 9 + 30, 22.2))  # within half a step
    assert agreement(changes, sugg, now=NOW, step=0.5) == (pytest.approx(0.9), 10)
    # Automation, after-restart and out-of-window changes don't count.
    extra = [change(100, 25.0, ChangeSource.AUTOMATION), change(60 * 24 * 15, 25.0),
             SetpointChange(time=NOW - timedelta(minutes=200), old=21.0, new=25.0, source=ChangeSource.WALL,
                            after_restart=True)]
    assert agreement(changes + extra, sugg, now=NOW, step=0.5) == (pytest.approx(0.9), 10)
    # The suggestion in effect 1 minute before, not one made after the change.
    s = [(NOW - timedelta(minutes=90), 21.0), (NOW - timedelta(minutes=30), 23.0)]
    full = [Suggestion(time=t, setpoint=sp, preferred_feels_like=sp, correction=0, thermostat_sensor_bias=0,
                       slot=SLOT) for t, sp in s]
    assert agreement([change(31, 21.0), change(30, 21.0)], full, now=NOW, step=0.5, min_n=1) == (1.0, 2)
    assert agreement([change(120, 21.0)], s, now=NOW, step=0.5, min_n=1) == (None, 0)
