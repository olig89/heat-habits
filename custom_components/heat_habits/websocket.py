"""The sidebar page's API (websocket commands).

Seeing the rooms and saying how one feels are open to anyone who can
open the page (the room's own buttons offer the same). Everything that changes what Heat Habits
does is for admins only and these commands refuse anyone else: a room's mode (Auto included,
whose confirmation is enforced here, not only in the page), Pause Auto, Try again, the hub's
sources and limits, and adding, changing or removing rooms.

Settings write the same config entry and room subentries as Home Assistant's own flows, with
the same checks, so the two stay in step; every change reloads the entry (its update listener).
"""

from __future__ import annotations

from datetime import timedelta
from types import MappingProxyType
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntry, ConfigEntryState, ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .areas import area_name, climates_in_area, temperature_sensors
from .config_flow import options_errors, room_from_input, windows_from_data
from .const import (
    CONF_CLAMP_MAX,
    CONF_CLAMP_MIN,
    CONF_OPEN_METEO,
    CONF_PAUSE_WHILE_ENTITY,
    CONF_PAUSE_WHILE_STATES,
    CONF_OUTDOOR,
    CONF_STEP,
    DEFAULT_CLAMP_MAX,
    DEFAULT_CLAMP_MIN,
    DEFAULT_OPEN_METEO,
    DEFAULT_STEP,
    DOMAIN,
    HUB_KEYS,
    SIGNAL_CHANGED,
    SUBENTRY_ROOM,
    VERSION,
)
from .core.open_meteo import CREDIT
from .core.planner import BAND
from .core.types import ChangeSource, ComfortReport, Feeling, Lesson, RoomState
from .entity import room_unique_id
from .journal import lesson_message, report_message
from .runtime import MODES, AutoNeedsConfirmation, HeatHabitsRuntime

RECENT_LESSONS = 20
GRAPH_PAST = timedelta(hours=24)
GRAPH_AHEAD = timedelta(hours=12)
GRAPH_PLAN_AGE = timedelta(hours=2)  # an older plan isn't acted on, so it isn't drawn either
RECENT_REPORTS = 10
ENTITY_KEYS = {
    "sensor": ("temperature", "feels_like", "suggested_setpoint", "time_to_temperature", "heat_up_rate",
               "heating_effect", "agreement"),
    "select": ("mode",),
    "button": ("too_cold", "just_right", "too_warm", "reset_learning"),
}


def async_register_websocket(hass: HomeAssistant) -> None:
    for command in (ws_subscribe, ws_room_detail, ws_day_graph, ws_report, ws_set_mode, ws_set_pause, ws_retry_writes,
                    ws_room_defaults, ws_save_hub, ws_save_room, ws_remove_room):
        websocket_api.async_register_command(hass, command)


# --- reading -------------------------------------------------------------------------------


def _entry(hass: HomeAssistant) -> ConfigEntry | None:
    entries = hass.config_entries.async_entries(DOMAIN)
    return entries[0] if entries else None


def _runtime(entry: ConfigEntry | None) -> HeatHabitsRuntime | None:
    if entry is None or entry.state is not ConfigEntryState.LOADED:
        return None
    rt = getattr(entry, "runtime_data", None)
    return rt if isinstance(rt, HeatHabitsRuntime) else None


def _r(v: float | None, digits: int = 2) -> float | None:
    return None if v is None else round(v, digits)


def _state(s: RoomState | None) -> dict[str, Any] | None:
    if s is None:
        return None
    out: dict[str, Any] = {
        "time": s.time.isoformat(),
        "temperature": _r(s.blend.t_room) if s.blend else None,
        "sources": [{"entity_id": x.entity_id, "reading": x.reading, "bias": _r(x.bias), "weight": _r(x.weight),
                     "reason": x.reason} for x in (s.blend.sources if s.blend else ())],
        "feels_like": None,
        "suggestion": None,
        "time_to_temperature": None if s.time_to_temperature is None
        else round(s.time_to_temperature.total_seconds() / 60),
        "heat_up_rate": _r(s.heat_up_rate),
        "heating_effect": s.heating_effect.value,
        "agreement": None if s.agreement is None else round(100 * s.agreement, 1),
        "agreement_n": s.agreement_n,
        "lesson_count": s.lesson_count,
        "sun_source": s.conditions.sun_source if s.conditions else None,
        "notes": [r.text for r in s.reasons],
    }
    if (f := s.feels_like) is not None:
        out["feels_like"] = {"value": _r(f.value), "correction": _r(f.correction), "radiant": _r(f.mrt),
                             "parts": [{"code": p.code, "text": p.text, "delta": _r(p.delta)} for p in f.parts]}
    if (g := s.suggestion) is not None:
        out["suggestion"] = {"setpoint": g.setpoint, "raw": _r(g.raw_setpoint), "explanation": g.explanation,
                             "reasons": [r.text for r in g.reasons], "slot": g.slot.label,
                             "lessons": g.lesson_count, "confidence": _r(g.confidence),
                             "preferred_feels_like": _r(g.preferred_feels_like)}
    return out


def _entity_ids(hass: HomeAssistant, entry: ConfigEntry, room_id: str) -> dict[str, str | None]:
    from homeassistant.helpers import entity_registry as er

    reg = er.async_get(hass)
    return {key: reg.async_get_entity_id(domain, DOMAIN, room_unique_id(entry.entry_id, room_id, key))
            for domain, keys in ENTITY_KEYS.items() for key in keys}


def _next(rt: HeatHabitsRuntime, room_id: str) -> dict[str, Any] | None:
    """The plan's next change (time, setpoint, why), for the room page."""
    plan = rt.engines[room_id].plan
    if plan is None:
        return None
    nxt = plan.next_change(dt_util.utcnow())
    if nxt is None:
        return None
    t, value = nxt
    why = next((r.text for r in plan.reasons if r.code == "plan_change"), None)
    return {"time": t.isoformat(), "setpoint": value, "why": why}


def _auto(rt: HeatHabitsRuntime, room_id: str) -> dict[str, Any]:
    """Auto's state for the page: may it be chosen, and is it writing."""
    stored = rt.store.room(room_id)
    stopped = stored.get("writes_stopped")
    skip = rt.writer.skips.get(room_id)
    hold = rt.engines[room_id].hold
    return {
        "allowed": rt.auto_allowed(room_id),
        "unlocked": rt.auto_unlocked(room_id),
        "stopped": bool(stopped),
        "stopped_why": stopped.get("why") if stopped else None,
        "retrying": bool(stored.get("write_retry")),
        "failures": int(stored.get("write_failures", 0)),
        "skip": None if skip is None else {"time": skip[0].isoformat(), "why": skip[1]},
        "hold": None if hold is None else hold.to_dict(),
    }


def snapshot(hass: HomeAssistant) -> dict[str, Any]:
    """Everything the page shows."""
    entry = _entry(hass)
    if entry is None:
        return {"version": VERSION, "set_up": False}
    rt = _runtime(entry)
    # Floors and areas in the order Home Assistant keeps them (Settings > Areas, drag to reorder).
    area_reg = ar.async_get(hass)
    order = {a.id: i for i, a in enumerate(area_reg.async_list_areas())}
    rooms = []
    for sub in entry.subentries.values():
        if sub.subentry_type != SUBENTRY_ROOM:
            continue
        room_id = sub.unique_id or sub.data.get("room_id")
        area = area_reg.async_get_area(room_id)
        rooms.append({
            "id": room_id,
            "name": sub.title,
            "area_name": area_name(hass, room_id),
            "icon": area.icon if area else None,
            "floor_id": area.floor_id if area else None,
            "config": {**sub.data, "windows": windows_from_data(sub.data)},
            "mode": rt.mode(room_id) if rt else None,
            "auto": _auto(rt, room_id) if rt else None,
            "next": _next(rt, room_id) if rt else None,
            "leak": rt.leaks.get(room_id) if rt else None,
            "state": _state(rt.states.get(room_id)) if rt and rt.learning(room_id) else None,
            "entities": _entity_ids(hass, entry, room_id),
        })
    rooms.sort(key=lambda r: (order.get(r["id"], len(order)), r["name"].lower()))
    used = {r["floor_id"] for r in rooms}
    floors = [{"floor_id": f.floor_id, "name": f.name, "icon": f.icon, "level": f.level}
              for f in fr.async_get(hass).async_list_floors() if f.floor_id in used]
    sun = rt.sunshine if rt else None
    options = entry.options
    return {
        "version": VERSION,
        "set_up": True,
        "loaded": rt is not None,
        "bootstrapped": bool(rt and rt.bootstrapped),
        "hub": {k: entry.data.get(k) for k in HUB_KEYS},
        "options": {
            CONF_CLAMP_MIN: options.get(CONF_CLAMP_MIN, DEFAULT_CLAMP_MIN),
            CONF_CLAMP_MAX: options.get(CONF_CLAMP_MAX, DEFAULT_CLAMP_MAX),
            CONF_STEP: options.get(CONF_STEP, DEFAULT_STEP),
            CONF_OPEN_METEO: options.get(CONF_OPEN_METEO, DEFAULT_OPEN_METEO),
            CONF_PAUSE_WHILE_ENTITY: options.get(CONF_PAUSE_WHILE_ENTITY),
            CONF_PAUSE_WHILE_STATES: list(options.get(CONF_PAUSE_WHILE_STATES) or ()),
        },
        "pause": None if rt is None else {
            "on": rt.writer.pause_auto, "paused": rt.writer.paused(), "reason": rt.writer.pause_reason()},
        "sunshine": {
            "enabled": sun.enabled if sun else options.get(CONF_OPEN_METEO, DEFAULT_OPEN_METEO),
            "fetched_at": sun.fetched_at.isoformat() if sun and sun.fetched_at else None,
            "error": sun.error if sun else None,
            "credit": CREDIT,
        },
        "floors": floors,
        "rooms": rooms,
    }


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The rooms as the page shows them, now and again after every change (at most every 0.5 s)."""
    pending: dict[str, Any] = {"cancel": None}

    @callback
    def _send(_now: Any = None) -> None:
        pending["cancel"] = None
        connection.send_message(websocket_api.event_message(msg["id"], snapshot(hass)))

    @callback
    def _changed() -> None:
        if pending["cancel"] is None:
            pending["cancel"] = async_call_later(hass, 0.5, _send)

    unsub = async_dispatcher_connect(hass, SIGNAL_CHANGED, _changed)

    @callback
    def _unsubscribe() -> None:
        unsub()
        if pending["cancel"]:
            pending["cancel"]()

    connection.subscriptions[msg["id"]] = _unsubscribe
    connection.send_result(msg["id"])
    _send()


def _loaded_room(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
                 ) -> HeatHabitsRuntime | None:
    rt = _runtime(_entry(hass))
    if rt is None:
        connection.send_error(msg["id"], "not_loaded", "Heat Habits isn't running")
        return None
    if msg["room_id"] not in rt.rooms:
        connection.send_error(msg["id"], "unknown_room", "That room no longer exists")
        return None
    return rt


SOMEONE = "Someone"
AT_THE_THERMOSTAT = "At the thermostat"
FEELING_WORDS = {Feeling.TOO_COLD: "too cold", Feeling.JUST_RIGHT: "just right", Feeling.TOO_WARM: "too warm"}


async def user_names(hass: HomeAssistant, user_ids: set[str | None]) -> dict[str, str]:
    """Home Assistant's names for these user ids (its auth users); unknown ids are left out."""
    out: dict[str, str] = {}
    for uid in user_ids:
        if uid and (user := await hass.auth.async_get_user(uid)) is not None and user.name:
            out[uid] = user.name
    return out


def lesson_who(lesson: Lesson, names: dict[str, str]) -> str:
    """Who made the change a lesson came from: the person, "At the thermostat", or "Someone"."""
    if lesson.source is ChangeSource.WALL:
        return AT_THE_THERMOSTAT
    return names.get(lesson.user_id or "", SOMEONE)


def _num(v: float | None) -> str:
    return "?" if v is None else f"{v:g}"


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/day_graph", vol.Required("room_id"): str})
@websocket_api.async_response
async def ws_day_graph(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The room's day graph: the last 24 h (room temperature and feels-like at every quarter hour,
    computed from Heat Habits' stored history; the thermostat's setpoint from its history) and the
    next 12 h from the stored plan (targets with the comfort band, predicted temperature, planned
    setpoints)."""
    if (rt := _loaded_room(hass, connection, msg)) is None:
        return
    room_id = msg["room_id"]
    now = dt_util.utcnow()
    start = now - GRAPH_PAST
    past = await rt.async_past(room_id, now, GRAPH_PAST)
    plan = rt.engines[room_id].plan
    steps = []
    if plan is not None and now - plan.made_at <= GRAPH_PLAN_AGE:
        steps = [{"time": s.time.isoformat(), "setpoint": s.setpoint, "target": None if s.weak else _r(s.target),
                  "t_room": _r(s.t_room), "weak": s.weak, "phase": s.phase} for s in plan.steps]
    connection.send_result(msg["id"], {
        "now": now.isoformat(),
        "start": start.isoformat(),
        "end": (now + GRAPH_AHEAD).isoformat(),
        "band": BAND,
        "past": {
            "t_room": [[t.isoformat(), v] for t, v, _ in past],
            "feels_like": [[t.isoformat(), f] for t, _, f in past],
            "setpoint": [[t.isoformat(), v] for t, v in rt.setpoint_history(room_id, start)],
        },
        "plan": None if not steps else {
            "made_at": plan.made_at.isoformat(), "default": plan.default, "steps": steps,
            "changes": [[t.isoformat(), v] for t, v in plan.changes],
        },
    })


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/room_detail", vol.Required("room_id"): str})
@websocket_api.async_response
async def ws_room_detail(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """A room's last lessons and reports, with who and when, and what its heating model found."""
    if (rt := _loaded_room(hass, connection, msg)) is None:
        return
    engine = rt.engines[msg["room_id"]]
    fit = engine.fit
    lessons = list(reversed(engine.lessons[-RECENT_LESSONS:]))
    reports = list(reversed(engine.reports[-RECENT_REPORTS:]))
    names = await user_names(hass, {x.user_id for x in lessons} | {r.user_id for r in reports})

    def report_what(r: ComfortReport) -> str:
        if r.start is None:
            return FEELING_WORDS[r.feeling]
        return f"{FEELING_WORDS[r.feeling]} for {report_message(r).split(' for ', 1)[1]}"

    connection.send_result(msg["id"], {
        "lessons": [{"time": x.time.isoformat(), "old": x.old_setpoint, "new": x.new_setpoint,
                     "source": x.source.value, "flagged": x.flagged, "who": lesson_who(x, names),
                     "what": f"set {_num(x.new_setpoint)} °C" + (f" (was {_num(x.old_setpoint)})"
                                                                 if x.old_setpoint is not None else "")
                     + (", from history" if x.flagged else ""),
                     "text": lesson_message(x, rt.hub.tz)}
                    for x in lessons],
        "lesson_count": len(engine.lessons),
        "reports": [{"made_at": r.made_at.isoformat(), "feeling": r.feeling.value,
                     "who": names.get(r.user_id or "", SOMEONE), "what": report_what(r),
                     "text": report_message(r)}
                    for r in reports],
        "fit": None if fit is None else {
            "heating_effect": fit.heating_effect.value, "reason": fit.reason, "days_used": _r(fit.days_used, 1),
            "r2": _r(fit.r2), "lag_minutes": round(fit.lag.total_seconds() / 60) if fit.lag is not None else None,
            "fitted_at": fit.fitted_at.isoformat()},
    })


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/report",
    vol.Required("room_id"): str,
    vol.Required("feeling"): vol.In([f.value for f in Feeling]),
})
@websocket_api.async_response
async def ws_report(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Too cold / just right / too warm, now (the room's buttons)."""
    if (rt := _loaded_room(hass, connection, msg)) is None:
        return
    if not rt.learning(msg["room_id"]):
        connection.send_error(msg["id"], "room_off", "The room is off")
        return
    await rt.async_report(msg["room_id"], Feeling(msg["feeling"]), user_id=connection.user.id)
    connection.send_result(msg["id"], {})


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/set_mode",
    vol.Required("room_id"): str,
    vol.Required("mode"): vol.In(list(MODES)),
    vol.Optional("confirm", default=False): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_set_mode(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Off, Suggest or Auto (the room's mode select). Auto needs ``confirm`` until the room's
    suggestions have matched what people set."""
    if (rt := _loaded_room(hass, connection, msg)) is None:
        return
    try:
        await rt.async_set_mode(msg["room_id"], msg["mode"], confirmed=msg["confirm"])
    except AutoNeedsConfirmation:
        connection.send_error(msg["id"], "auto_needs_confirmation", "Auto needs a confirmation")
        return
    connection.send_result(msg["id"], {})


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/set_pause", vol.Required("on"): bool})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_set_pause(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Pause Auto everywhere (the hub's switch)."""
    if (rt := _runtime(_entry(hass))) is None:
        connection.send_error(msg["id"], "not_loaded", "Heat Habits isn't running")
        return
    await rt.writer.async_set_pause(msg["on"])
    connection.send_result(msg["id"], {})


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/retry_writes", vol.Required("room_id"): str})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_retry_writes(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """"Try again" after writes were stopped: the next successful write clears the problem."""
    if (rt := _loaded_room(hass, connection, msg)) is None:
        return
    await rt.writer.async_retry(msg["room_id"])
    connection.send_result(msg["id"], {})


# --- settings (admins only) ----------------------------------------------------------------


def _set_up(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
            ) -> ConfigEntry | None:
    entry = _entry(hass)
    if entry is None:
        connection.send_error(msg["id"], "not_set_up", "Heat Habits isn't set up")
    return entry


def _room_subentry(entry: ConfigEntry, room_id: str) -> ConfigSubentry | None:
    return next((s for s in entry.subentries.values()
                 if s.subentry_type == SUBENTRY_ROOM and s.unique_id == room_id), None)


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/room_defaults", vol.Required("area_id"): str})
@websocket_api.require_admin
@callback
def ws_room_defaults(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """What an area holds, for a new room: its thermostats and the sensors the flow would tick."""
    if (entry := _set_up(hass, connection, msg)) is None:
        return
    area_id = msg["area_id"]
    climates = climates_in_area(hass, area_id)
    hub = tuple(v for k in (CONF_OUTDOOR, "flow_temperature") if (v := entry.data.get(k)))
    sensors = temperature_sensors(hass, area_id, climates=climates, exclude=hub)
    connection.send_result(msg["id"], {
        "area_name": area_name(hass, area_id),
        "taken": _room_subentry(entry, area_id) is not None,
        "climates": climates,
        "temperature_sources": list(sensors.room),
        "floor_probe": sensors.floor[0] if len(sensors.floor) == 1 else None,
        "floor_candidates": list(sensors.floor),
        "unticked": list(sensors.unticked),
    })


HUB_SCHEMA = vol.Schema({
    vol.Required(CONF_OUTDOOR): str,
    vol.Optional("weather"): vol.Any(None, str),
    vol.Optional("flow_temperature"): vol.Any(None, str),
    vol.Optional("price_advice"): vol.Any(None, str),
})
OPTIONS_SCHEMA = vol.Schema({
    vol.Required(CONF_CLAMP_MIN): vol.Coerce(float),
    vol.Required(CONF_CLAMP_MAX): vol.Coerce(float),
    vol.Required(CONF_STEP): vol.Coerce(float),
    vol.Required(CONF_OPEN_METEO): bool,
    vol.Optional(CONF_PAUSE_WHILE_ENTITY): vol.Any(None, str),
    vol.Optional(CONF_PAUSE_WHILE_STATES): [str],
})


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/save_hub",
    vol.Required("hub"): HUB_SCHEMA,
    vol.Required("options"): OPTIONS_SCHEMA,
})
@websocket_api.require_admin
@callback
def ws_save_hub(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The hub's sources and limits (the same as its reconfigure and options screens)."""
    if (entry := _set_up(hass, connection, msg)) is None:
        return
    hub = {k: v for k, v in msg["hub"].items() if v}
    if not hub.get(CONF_OUTDOOR, "").startswith("sensor."):
        connection.send_error(msg["id"], "no_outdoor", "Pick an outdoor temperature sensor")
        return
    if hub.get("flow_temperature") and hub["flow_temperature"] == hub[CONF_OUTDOOR]:
        connection.send_error(msg["id"], "same_as_outdoor", "The flow temperature can't be the outdoor sensor")
        return
    options = dict(msg["options"])
    if CONF_PAUSE_WHILE_ENTITY in options:
        options[CONF_PAUSE_WHILE_ENTITY] = options[CONF_PAUSE_WHILE_ENTITY] or None
        options[CONF_PAUSE_WHILE_STATES] = [s.strip() for s in options.get(CONF_PAUSE_WHILE_STATES) or () if s.strip()]
    if errors := options_errors(options):
        key = next(iter(errors.values()))
        connection.send_error(msg["id"], key, key)
        return
    hass.config_entries.async_update_entry(entry, data=hub, options={**entry.options, **options})
    connection.send_result(msg["id"], {})


ROOM_FIELDS = vol.Schema({
    vol.Required("climate"): vol.All(str, vol.Match(r"^climate\.")),
    vol.Optional("thermostat_sensor", default="air"): vol.In(["air", "floor"]),
    vol.Optional("temperature_sources", default=list): [str],
    vol.Optional("reference_sensor"): vol.Any(None, str),
    vol.Optional("humidity"): vol.Any(None, str),
    vol.Optional("lux"): vol.Any(None, str),
    vol.Optional("covers", default=list): [str],
    vol.Optional("floor_probe"): vol.Any(None, str),
    vol.Optional("heating_state"): vol.Any(None, str),
    vol.Optional("occupancy"): vol.Any(None, str),
    vol.Optional("neighbours", default=list): [str],
    # One [direction, glass] per window wall (HH-23); checked like the room screens check theirs.
    vol.Optional("windows", default=list): [vol.Any([str], dict)],
    vol.Optional("heating_type", default="radiators"): vol.In(
        ["screed_underfloor", "thin_underfloor", "radiators", "air"]),
    vol.Optional("room_type", default="living"): vol.In(["living", "bedroom", "bathroom"]),
}, extra=vol.REMOVE_EXTRA)


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/save_room",
    vol.Required("area_id"): str,
    vol.Optional("new", default=False): bool,
    vol.Required("room"): ROOM_FIELDS,
})
@websocket_api.require_admin
@callback
def ws_save_room(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Add a room (``new``) or change one, with the checks the room screens make."""
    if (entry := _set_up(hass, connection, msg)) is None:
        return
    area_id = msg["area_id"]
    existing = _room_subentry(entry, area_id)
    if msg["new"] and existing is not None:
        connection.send_error(msg["id"], "already_configured", "This area is already a room")
        return
    if not msg["new"] and existing is None:
        connection.send_error(msg["id"], "unknown_room", "That room no longer exists")
        return
    name = area_name(hass, area_id)
    if name is None:
        connection.send_error(msg["id"], "unknown_area", "That area no longer exists")
        return
    if msg["new"] and not climates_in_area(hass, area_id):
        connection.send_error(msg["id"], "no_climate", "This area has no thermostat")
        return
    data, errors = room_from_input(hass, area_id, name, msg["room"])
    if data is None:
        key = next(iter(errors.values()))
        connection.send_error(msg["id"], key, key)
        return
    if existing is None:
        hass.config_entries.async_add_subentry(entry, ConfigSubentry(
            data=MappingProxyType(data), subentry_type=SUBENTRY_ROOM, title=name, unique_id=area_id))
    else:
        hass.config_entries.async_update_subentry(entry, existing, data=data, title=name)
    connection.send_result(msg["id"], {"room_id": area_id})


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/remove_room", vol.Required("room_id"): str})
@websocket_api.require_admin
@callback
def ws_remove_room(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Remove a room; what it learnt goes with it."""
    if (entry := _set_up(hass, connection, msg)) is None:
        return
    if (sub := _room_subentry(entry, msg["room_id"])) is None:
        connection.send_error(msg["id"], "unknown_room", "That room no longer exists")
        return
    hass.config_entries.async_remove_subentry(entry, sub.subentry_id)
    connection.send_result(msg["id"], {})
