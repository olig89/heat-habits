"""``heat_habits.report_comfort``: how a room feels, now or for a past stretch."""

from __future__ import annotations

from datetime import datetime

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .core.types import Feeling
from .runtime import HeatHabitsRuntime

SERVICE_REPORT_COMFORT = "report_comfort"
ATTR_ROOM = "room"
ATTR_FEELING = "feeling"
ATTR_START = "start"
ATTR_END = "end"

REPORT_SCHEMA = vol.Schema({
    vol.Required(ATTR_ROOM): cv.string,
    vol.Required(ATTR_FEELING): vol.In([f.value for f in Feeling]),
    vol.Optional(ATTR_START): cv.datetime,
    vol.Optional(ATTR_END): cv.datetime,
})


def _aware(t: datetime | None) -> datetime | None:
    if t is None:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt_util.get_default_time_zone())
    return dt_util.as_utc(t)


def _error(key: str, **placeholders: str) -> ServiceValidationError:
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=key,
                                  translation_placeholders=placeholders or None)


def _runtime_for(hass: HomeAssistant, room_id: str) -> HeatHabitsRuntime:
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED and room_id in entry.runtime_data.rooms:
            return entry.runtime_data
    raise _error("unknown_room", room=room_id)


@callback
def async_register_services(hass: HomeAssistant) -> None:
    async def report_comfort(call: ServiceCall) -> None:
        room_id = call.data[ATTR_ROOM]
        runtime = _runtime_for(hass, room_id)
        if not runtime.learning(room_id):
            raise _error("room_off", room=runtime.rooms[room_id].name)
        now = dt_util.utcnow()
        start, end = _aware(call.data.get(ATTR_START)), _aware(call.data.get(ATTR_END))
        if end is not None and start is None:
            raise _error("end_without_start")
        if start is not None:
            end = end or now
            if end > now:
                raise _error("in_the_future")
            if start >= end:
                raise _error("start_after_end")
        await runtime.async_report(room_id, Feeling(call.data[ATTR_FEELING]), start=start, end=end,
                                   user_id=call.context.user_id, now=now)

    hass.services.async_register(DOMAIN, SERVICE_REPORT_COMFORT, report_comfort, schema=REPORT_SCHEMA)
