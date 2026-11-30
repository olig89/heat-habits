"""Diagnostics download: config, what each room learnt, and the store's shape.

Location and user ids are redacted; entity ids stay (they are what the household named).
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

TO_REDACT = {"latitude", "longitude", "user_id"}
RECENT_LESSONS = 50


def _sunshine(runtime: Any) -> dict[str, Any]:
    sun = runtime.sunshine
    dni = sun.inputs.dni.points if sun.inputs else ()
    return {
        "enabled": sun.enabled,
        "fetched_at": sun.fetched_at.isoformat() if sun.fetched_at else None,
        "error": sun.error,
        "from": dni[0][0].isoformat() if dni else None,
        "to": dni[-1][0].isoformat() if dni else None,
        "hours": len(dni),
    }


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    runtime = entry.runtime_data
    store = runtime.store.data
    rooms: dict[str, Any] = {}
    for room_id, room in runtime.rooms.items():
        engine = runtime.engines.get(room_id)
        state = runtime.states.get(room_id)
        rooms[room_id] = {
            "config": room.to_dict(),
            "bootstrapped": store.rooms.get(room_id, {}).get("bootstrapped"),
            "mode": store.rooms.get(room_id, {}).get("mode"),
            "fit": engine.fit.to_dict() if engine and engine.fit else None,
            "biases": {e: b.to_dict() for e, b in engine.biases.items()} if engine else {},
            "preferences": engine.preferences.to_dict() if engine and engine.preferences else None,
            "lesson_count": len(engine.lessons) if engine else 0,
            "recent_lessons": [x.to_dict() for x in engine.lessons[-RECENT_LESSONS:]] if engine else [],
            "reports": [r.to_dict() for r in engine.reports] if engine else [],
            "state": state.to_dict() if state else None,
            "decision": d.to_dict() if (d := runtime.decisions.get(room_id)) is not None else None,
            "leak": runtime.leaks.get(room_id),
        }
    return async_redact_data({
        "entry": {
            "data": dict(entry.data),
            "options": dict(entry.options),
            "rooms": [{"title": s.title, "unique_id": s.unique_id, "data": dict(s.data)}
                      for s in entry.subentries.values()],
        },
        "hub": runtime.hub.to_dict(),
        "bootstrap": runtime.bootstrap,
        "sunshine": _sunshine(runtime),
        "weather_forecast": {
            "entity": runtime.weather.entity_id, "supported": runtime.weather.supported,
            "fetched_at": runtime.weather.fetched_at.isoformat() if runtime.weather.fetched_at else None,
            "error": runtime.weather.error,
            "hours": len(runtime.weather.t_out.points) if runtime.weather.t_out else 0,
        },
        "history": {
            "saved_through": store.saved_through.isoformat() if store.saved_through else None,
            "quarters": {k: {"start": q.start.isoformat(), "count": len(q.values)}
                         for k, q in store.quarters.items()},
            "thermostats": {k: {"anchors": len(c.anchors), "start": c.duty.start.isoformat() if c.duty else None,
                                "count": len(c.duty.values) if c.duty else 0}
                            for k, c in store.climate.items()},
        },
        "rooms": rooms,
    }, TO_REDACT)
