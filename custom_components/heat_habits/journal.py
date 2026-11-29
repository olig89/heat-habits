"""Logbook entries for lessons, comfort reports and resets, on the room's suggested setpoint.

(Not named ``logbook.py``: that name is the logbook *platform* Home Assistant looks for.)
"""

from __future__ import annotations

from homeassistant.components.logbook import async_log_entry
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .core.slots import slot_of
from .core.types import ChangeSource, ComfortReport, Feeling, Lesson, RoomConfig
from .entity import room_unique_id
from .runtime import HeatHabitsRuntime

_SOURCE = {
    ChangeSource.APP: "changed in the app",
    ChangeSource.WALL: "changed at the thermostat",
    ChangeSource.UNKNOWN: "found in history, counted at half weight",
}
_FEELING = {Feeling.TOO_COLD: "too cold", Feeling.JUST_RIGHT: "just right", Feeling.TOO_WARM: "too warm"}


def _num(v: float | None) -> str:
    return "?" if v is None else f"{v:g}"


def lesson_message(lesson: Lesson, tz: str) -> str:
    slot = slot_of(lesson.time, tz).label
    old = f" from {_num(lesson.old_setpoint)}" if lesson.old_setpoint is not None else ""
    return f"learnt {_num(lesson.new_setpoint)} °C for {slot} ({_SOURCE.get(lesson.source, lesson.source.value)}{old})"


def report_message(report: ComfortReport) -> str:
    text = f"reported {_FEELING[report.feeling]}"
    if report.start is not None:
        start = dt_util.as_local(report.start).strftime("%d %b %H:%M")
        end = dt_util.as_local(report.end or report.made_at).strftime("%d %b %H:%M")
        text += f" for {start} to {end}"
    return text


@callback
def async_attach(hass: HomeAssistant, runtime: HeatHabitsRuntime) -> None:
    """Log every new lesson and report of the runtime's rooms."""

    def entity_id(room: RoomConfig) -> str | None:
        return er.async_get(hass).async_get_entity_id(
            "sensor", DOMAIN, room_unique_id(runtime.entry.entry_id, room.room_id, "suggested_setpoint"))

    def on_lessons(room: RoomConfig, lessons: tuple[Lesson, ...]) -> None:
        for lesson in lessons:
            async_log_entry(hass, room.name, lesson_message(lesson, runtime.hub.tz), DOMAIN, entity_id(room))

    def on_report(room: RoomConfig, report: ComfortReport) -> None:
        async_log_entry(hass, room.name, report_message(report), DOMAIN, entity_id(room))

    def on_write(room: RoomConfig, text: str, context: Context) -> None:
        async_log_entry(hass, room.name, text, DOMAIN, entity_id(room), context=context)

    runtime.lesson_listeners.append(on_lessons)
    runtime.report_listeners.append(on_report)
    runtime.write_listeners.append(on_write)


@callback
def async_log_reset(hass: HomeAssistant, runtime: HeatHabitsRuntime, room: RoomConfig) -> None:
    async_log_entry(hass, room.name, "learning reset: lessons, reports and preferences forgotten", DOMAIN,
                    er.async_get(hass).async_get_entity_id(
                        "sensor", DOMAIN, room_unique_id(runtime.entry.entry_id, room.room_id, "suggested_setpoint")))
