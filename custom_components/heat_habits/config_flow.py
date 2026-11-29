"""Setup, options and room screens.

Hub (one per Home Assistant): outdoor temperature (required); weather, flow temperature and
price advice (optional; price is unused until v0.3). Location and time zone come from Home
Assistant. Reconfigure changes these; the options hold the limits (lowest and highest
setpoint, step).

Rooms are config subentries, one per HA area (unique_id = area id): pick an area, then its
thermostat, the temperature sensors (those in the area are pre-ticked, appliances left out) and
what else the room has. Each room can be reconfigured; its area stays.

Every change to the entry (options, reconfigure, rooms added, edited or removed) reloads it
through the update listener in ``__init__.py``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import (
    AreaSelector,
    BooleanSelector,
    AreaSelectorConfig,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    ObjectSelector,
    ObjectSelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
)

from .areas import area_name, climates_in_area, temperature_sensors
from .const import (
    CONF_AREA,
    CONF_CLAMP_MAX,
    CONF_CLAMP_MIN,
    CONF_CLIMATE,
    CONF_COVERS,
    CONF_FACADE,
    CONF_FLOOR_PROBE,
    CONF_FLOW_TEMPERATURE,
    CONF_GLASS,
    CONF_WINDOWS,
    CONF_HEATING_STATE,
    CONF_HEATING_TYPE,
    CONF_HUMIDITY,
    CONF_LUX,
    CONF_NEIGHBOURS,
    CONF_OCCUPANCY,
    CONF_OPEN_METEO,
    CONF_PAUSE_WHILE_ENTITY,
    CONF_PAUSE_WHILE_STATES,
    CONF_OUTDOOR,
    CONF_PRICE_ADVICE,
    CONF_REFERENCE_SENSOR,
    CONF_ROOM_TYPE,
    CONF_STEP,
    CONF_TEMPERATURE_SOURCES,
    CONF_THERMOSTAT_SENSOR,
    CONF_WEATHER,
    DEFAULT_CLAMP_MAX,
    DEFAULT_CLAMP_MIN,
    DEFAULT_OPEN_METEO,
    DEFAULT_STEP,
    DOMAIN,
    FACADE_NONE,
    FACADES,
    HUB_KEYS,
    LIMIT_HIGHEST,
    LIMIT_LOWEST,
    NAME,
    OPTION_KEYS,
    SUBENTRY_ROOM,
)
from .core.types import Compass, GlassAmount, HeatingType, RoomConfig, RoomType, ThermostatSensor

# RoomConfig fields the room screen does not store: the limits come from the hub's options.
_NOT_STORED = OPTION_KEYS

_OPTIONAL_ENTITIES = (CONF_REFERENCE_SENSOR, CONF_HUMIDITY, CONF_LUX, CONF_FLOOR_PROBE,
                      CONF_HEATING_STATE, CONF_OCCUPANCY)


def _entity(domain: str | list[str], *, device_class: str | list[str] | None = None,
            multiple: bool = False, include: list[str] | None = None) -> EntitySelector:
    config = EntitySelectorConfig(domain=domain, multiple=multiple)
    if device_class is not None:
        config["device_class"] = device_class
    if include:
        config["include_entities"] = include
    return EntitySelector(config)


def _choice(key: str, values: list[str]) -> SelectSelector:
    return SelectSelector(SelectSelectorConfig(options=values, translation_key=key,
                                               mode=SelectSelectorMode.DROPDOWN))


def _optional(key: str, value: Any) -> vol.Optional:
    """An optional field that shows ``value`` but can be cleared."""
    if value in (None, "", [], ()):
        return vol.Optional(key)
    return vol.Optional(key, description={"suggested_value": list(value) if isinstance(value, tuple) else value})


def _clean(values: Mapping[str, Any]) -> dict[str, Any]:
    """Drop blank optional fields."""
    return {k: v for k, v in values.items() if v not in (None, "", [], ())}


# --- hub -------------------------------------------------------------------------------------


def _hub_schema(values: Mapping[str, Any]) -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_OUTDOOR, default=values.get(CONF_OUTDOOR, vol.UNDEFINED)):
            _entity("sensor", device_class="temperature"),
        _optional(CONF_WEATHER, values.get(CONF_WEATHER)): _entity("weather"),
        _optional(CONF_FLOW_TEMPERATURE, values.get(CONF_FLOW_TEMPERATURE)):
            _entity("sensor", device_class="temperature"),
        _optional(CONF_PRICE_ADVICE, values.get(CONF_PRICE_ADVICE)): _entity("sensor"),
    })


def _hub_data(user_input: Mapping[str, Any]) -> dict[str, Any]:
    return _clean({k: user_input.get(k) for k in HUB_KEYS})


def _hub_errors(data: Mapping[str, Any]) -> dict[str, str]:
    if data.get(CONF_FLOW_TEMPERATURE) and data[CONF_FLOW_TEMPERATURE] == data[CONF_OUTDOOR]:
        return {CONF_FLOW_TEMPERATURE: "same_as_outdoor"}
    return {}


class HeatHabitsConfigFlow(ConfigFlow, domain=DOMAIN):
    """Create the Heat Habits hub."""

    VERSION = 1
    MINOR_VERSION = 2  # 1.2: rooms keep their windows as a list of walls (HH-23b)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return HeatHabitsOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry: ConfigEntry) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_ROOM: RoomSubentryFlow}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            data = _hub_data(user_input)
            if not (errors := _hub_errors(data)):
                return self.async_create_entry(
                    title=NAME, data=data,
                    options={CONF_CLAMP_MIN: DEFAULT_CLAMP_MIN, CONF_CLAMP_MAX: DEFAULT_CLAMP_MAX,
                             CONF_STEP: DEFAULT_STEP, CONF_OPEN_METEO: DEFAULT_OPEN_METEO})
        return self.async_show_form(step_id="user", data_schema=_hub_schema(user_input or {}), errors=errors)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data = _hub_data(user_input)
            if not (errors := _hub_errors(data)):
                return self.async_update_and_abort(entry, data=data)
        return self.async_show_form(step_id="reconfigure",
                                    data_schema=_hub_schema(user_input or entry.data), errors=errors)


def options_errors(options: Mapping[str, Any]) -> dict[str, str]:
    """The limits' errors (the options flow and the sidebar page share them)."""
    lo, hi, step = options[CONF_CLAMP_MIN], options[CONF_CLAMP_MAX], options[CONF_STEP]
    if not (LIMIT_LOWEST <= lo <= LIMIT_HIGHEST and LIMIT_LOWEST <= hi <= LIMIT_HIGHEST and 0.1 <= step <= 1.0):
        return {CONF_CLAMP_MIN: "out_of_range"}
    if lo >= hi:
        return {CONF_CLAMP_MAX: "max_not_above_min"}
    if hi - lo < step:
        return {CONF_STEP: "step_too_large"}
    if options.get(CONF_PAUSE_WHILE_ENTITY) and not options.get(CONF_PAUSE_WHILE_STATES):
        return {CONF_PAUSE_WHILE_STATES: "pause_while_needs_states"}
    return {}


class HeatHabitsOptionsFlow(OptionsFlow):
    """Limits for every room's suggestions (lowest and highest setpoint, step), and whether to
    fetch sunshine from Open-Meteo."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            options = {CONF_CLAMP_MIN: float(user_input[CONF_CLAMP_MIN]),
                       CONF_CLAMP_MAX: float(user_input[CONF_CLAMP_MAX]),
                       CONF_STEP: float(user_input[CONF_STEP]),
                       CONF_OPEN_METEO: bool(user_input.get(CONF_OPEN_METEO, DEFAULT_OPEN_METEO)),
                       CONF_PAUSE_WHILE_ENTITY: user_input.get(CONF_PAUSE_WHILE_ENTITY) or None,
                       CONF_PAUSE_WHILE_STATES: [s.strip() for s in user_input.get(CONF_PAUSE_WHILE_STATES) or ()
                                                 if str(s).strip()]}
            if not (errors := options_errors(options)):
                return self.async_create_entry(data={**self.config_entry.options, **options})
        values = user_input or self.config_entry.options

        def temp(key: str, default: float) -> tuple[vol.Required, NumberSelector]:
            return (vol.Required(key, default=values.get(key, default)),
                    NumberSelector(NumberSelectorConfig(min=LIMIT_LOWEST, max=LIMIT_HIGHEST, step=0.5,
                                                        unit_of_measurement="°C", mode=NumberSelectorMode.BOX)))

        schema = dict([temp(CONF_CLAMP_MIN, DEFAULT_CLAMP_MIN), temp(CONF_CLAMP_MAX, DEFAULT_CLAMP_MAX)])
        schema[vol.Required(CONF_STEP, default=values.get(CONF_STEP, DEFAULT_STEP))] = NumberSelector(
            NumberSelectorConfig(min=0.1, max=1.0, step=0.1, unit_of_measurement="K", mode=NumberSelectorMode.BOX))
        schema[vol.Required(CONF_OPEN_METEO, default=values.get(CONF_OPEN_METEO, DEFAULT_OPEN_METEO))] = (
            BooleanSelector())
        schema[_optional(CONF_PAUSE_WHILE_ENTITY, values.get(CONF_PAUSE_WHILE_ENTITY))] = EntitySelector(
            EntitySelectorConfig())
        schema[_optional(CONF_PAUSE_WHILE_STATES, values.get(CONF_PAUSE_WHILE_STATES))] = TextSelector(
            TextSelectorConfig(multiple=True))
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema), errors=errors)


# --- rooms -----------------------------------------------------------------------------------


def _facade_key(bearing: float | None) -> str:
    if bearing is None:
        return FACADE_NONE
    return min(FACADES, key=lambda k: abs(((FACADES[k] - bearing) + 180) % 360 - 180))


def _windows_selector() -> ObjectSelector:
    """One row per wall with windows: the direction it faces and how much glass it has."""
    return ObjectSelector(ObjectSelectorConfig(
        multiple=True,
        label_field="direction",
        fields={
            "direction": {"label": "Faces", "required": True,
                          "selector": _choice("direction", [c.value for c in Compass]).serialize()["selector"]},
            "glass": {"label": "Glass", "required": True,
                      "selector": _choice(CONF_GLASS, [g.value for g in GlassAmount]).serialize()["selector"]},
        },
    ))


def windows_from_input(rows: Any) -> tuple[tuple[Compass, GlassAmount], ...] | None:
    """The form's window rows as RoomConfig.windows; None when a row is invalid or a direction
    appears twice."""
    out: list[tuple[Compass, GlassAmount]] = []
    for row in rows or ():
        if isinstance(row, dict):
            direction, glass = row.get("direction"), row.get("glass", GlassAmount.MEDIUM.value)
        elif isinstance(row, (list, tuple)) and len(row) == 2:
            direction, glass = row
        else:
            return None
        try:
            wall = (Compass(direction), GlassAmount(glass))
        except ValueError:
            return None
        if any(w[0] is wall[0] for w in out):
            return None
        out.append(wall)
    return tuple(out)


def windows_from_data(data: Mapping[str, Any]) -> list[dict[str, str]]:
    """Stored room data's window walls as form rows. A room from before HH-23 (``facade`` +
    ``glass``, no ``windows``) becomes one row."""
    rows = [{"direction": d, "glass": g} for d, g in data.get(CONF_WINDOWS) or ()]
    if CONF_WINDOWS not in data and data.get(CONF_FACADE) is not None:  # saved before HH-23 only
        rows = [{"direction": _facade_key(data[CONF_FACADE]),
                 "glass": data.get(CONF_GLASS) or GlassAmount.MEDIUM.value}]
    return rows


def migrate_room_windows(data: Mapping[str, Any]) -> dict[str, Any] | None:
    """A room from before HH-23 with its facade + glass as one window wall, or None if there is
    nothing to move."""
    if CONF_WINDOWS in data or data.get(CONF_FACADE) is None:  # an explicit [] stays empty
        return None
    rows = windows_from_data(data)
    return {**data, CONF_WINDOWS: [[r["direction"], r["glass"]] for r in rows], CONF_FACADE: None,
            CONF_GLASS: GlassAmount.MEDIUM.value}


def _room_schema(values: Mapping[str, Any], *, climates: list[str]) -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_CLIMATE, default=values.get(CONF_CLIMATE, vol.UNDEFINED)):
            _entity("climate", include=climates),
        vol.Required(CONF_THERMOSTAT_SENSOR, default=values.get(CONF_THERMOSTAT_SENSOR, ThermostatSensor.AIR.value)):
            _choice(CONF_THERMOSTAT_SENSOR, [m.value for m in ThermostatSensor]),
        _optional(CONF_TEMPERATURE_SOURCES, values.get(CONF_TEMPERATURE_SOURCES)):
            _entity("sensor", device_class="temperature", multiple=True),
        _optional(CONF_REFERENCE_SENSOR, values.get(CONF_REFERENCE_SENSOR)):
            _entity("sensor", device_class="temperature"),
        _optional(CONF_HUMIDITY, values.get(CONF_HUMIDITY)): _entity("sensor", device_class="humidity"),
        _optional(CONF_LUX, values.get(CONF_LUX)): _entity("sensor", device_class="illuminance"),
        _optional(CONF_COVERS, values.get(CONF_COVERS)): _entity("cover", multiple=True),
        _optional(CONF_FLOOR_PROBE, values.get(CONF_FLOOR_PROBE)): _entity("sensor", device_class="temperature"),
        _optional(CONF_HEATING_STATE, values.get(CONF_HEATING_STATE)):
            _entity(["binary_sensor", "sensor", "switch", "valve", "number", "input_boolean"]),
        _optional(CONF_OCCUPANCY, values.get(CONF_OCCUPANCY)): _entity(["binary_sensor", "input_boolean"]),
        _optional(CONF_NEIGHBOURS, values.get(CONF_NEIGHBOURS)): AreaSelector(AreaSelectorConfig(multiple=True)),
        _optional(CONF_WINDOWS, values.get(CONF_WINDOWS)): _windows_selector(),
        vol.Required(CONF_HEATING_TYPE, default=values.get(CONF_HEATING_TYPE, HeatingType.RADIATORS.value)):
            _choice(CONF_HEATING_TYPE, [h.value for h in HeatingType]),
        vol.Required(CONF_ROOM_TYPE, default=values.get(CONF_ROOM_TYPE, RoomType.LIVING.value)):
            _choice(CONF_ROOM_TYPE, [r.value for r in RoomType]),
    })


def _thermostat_reads_temperature(hass: HomeAssistant, climate: str) -> bool:
    """False only when the thermostat is up and reports no current temperature."""
    state = hass.states.get(climate)
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return True
    return state.attributes.get("current_temperature") is not None


def _room_from_input(hass: HomeAssistant, area_id: str, name: str,
                     user_input: Mapping[str, Any]) -> tuple[dict[str, Any] | None, dict[str, str]]:
    """Subentry data (RoomConfig.to_dict() without the hub's limits), or the form's errors."""
    values = _clean(user_input)
    sources = tuple(dict.fromkeys(values.get(CONF_TEMPERATURE_SOURCES, ())))
    mode = ThermostatSensor(values.get(CONF_THERMOSTAT_SENSOR, ThermostatSensor.AIR))
    climate = values[CONF_CLIMATE]
    reference = values.get(CONF_REFERENCE_SENSOR)
    if not sources and (mode is ThermostatSensor.FLOOR or not _thermostat_reads_temperature(hass, climate)):
        return None, {CONF_TEMPERATURE_SOURCES: "no_temperature"}
    if reference is not None and reference not in sources:
        return None, {CONF_REFERENCE_SENSOR: "reference_not_source"}
    if (windows := windows_from_input(values.get(CONF_WINDOWS))) is None:
        return None, {CONF_WINDOWS: "invalid_windows"}
    room = RoomConfig(
        room_id=area_id,
        name=name,
        climate=climate,
        thermostat_sensor=mode,
        temperature_sources=sources,
        reference_sensor=reference,
        humidity=values.get(CONF_HUMIDITY),
        lux=values.get(CONF_LUX),
        covers=tuple(values.get(CONF_COVERS, ())),
        floor_probe=values.get(CONF_FLOOR_PROBE),
        heating_state=values.get(CONF_HEATING_STATE),
        occupancy=values.get(CONF_OCCUPANCY),
        neighbours=tuple(a for a in values.get(CONF_NEIGHBOURS, ()) if a != area_id),
        windows=windows,  # facade and glass are left at their defaults: windows replaces them
        heating_type=HeatingType(values.get(CONF_HEATING_TYPE, HeatingType.RADIATORS)),
        room_type=RoomType(values.get(CONF_ROOM_TYPE, RoomType.LIVING)),
    )
    data = room.to_dict()
    for key in _NOT_STORED:
        data.pop(key, None)
    return data, {}


def room_from_input(hass: HomeAssistant, area_id: str, name: str,
                    user_input: Mapping[str, Any]) -> tuple[dict[str, Any] | None, dict[str, str]]:
    """``_room_from_input`` for the sidebar page."""
    return _room_from_input(hass, area_id, name, user_input)


def _form_values(data: Mapping[str, Any]) -> dict[str, Any]:
    """Stored room data as the form's values."""
    values = {k: v for k, v in data.items() if k not in (CONF_FACADE, CONF_GLASS)}
    values[CONF_WINDOWS] = windows_from_data(data)
    return values


class RoomSubentryFlow(ConfigSubentryFlow):
    """Add or reconfigure a room (one per area)."""

    def __init__(self) -> None:
        self._area_id: str | None = None
        self._area_name: str = ""

    def _hub_sensors(self) -> tuple[str, ...]:
        data = self._get_entry().data
        return tuple(v for k in (CONF_OUTDOOR, CONF_FLOW_TEMPERATURE) if (v := data.get(k)))

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Pick the room's area."""
        errors: dict[str, str] = {}
        if user_input is not None:
            area_id = user_input[CONF_AREA]
            if any(s.unique_id == area_id for s in self._get_entry().subentries.values()):
                errors[CONF_AREA] = "already_configured"
            elif not climates_in_area(self.hass, area_id):
                errors[CONF_AREA] = "no_climate"
            else:
                self._area_id = area_id
                self._area_name = area_name(self.hass, area_id) or area_id
                return await self.async_step_room()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required(CONF_AREA): AreaSelector(AreaSelectorConfig())}),
            errors=errors,
        )

    async def async_step_room(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """The room's thermostat, sensors and character (new room)."""
        assert self._area_id is not None
        climates = climates_in_area(self.hass, self._area_id)
        errors: dict[str, str] = {}
        if user_input is not None:
            data, errors = _room_from_input(self.hass, self._area_id, self._area_name, user_input)
            if data is not None:
                return self.async_create_entry(title=self._area_name, data=data, unique_id=self._area_id)
            values: Mapping[str, Any] = user_input
        else:
            sensors = temperature_sensors(self.hass, self._area_id, climates=climates, exclude=self._hub_sensors())
            values = {CONF_CLIMATE: climates[0], CONF_TEMPERATURE_SOURCES: list(sensors.room)}
            if len(sensors.floor) == 1:
                values[CONF_FLOOR_PROBE] = sensors.floor[0]
        return self.async_show_form(
            step_id="room",
            data_schema=_room_schema(values, climates=climates),
            errors=errors,
            description_placeholders={"area": self._area_name},
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Change a room's settings; its area stays."""
        subentry = self._get_reconfigure_subentry()
        area_id = subentry.unique_id or subentry.data["room_id"]
        name = area_name(self.hass, area_id) or subentry.title
        climates = climates_in_area(self.hass, area_id)
        if (current := subentry.data.get(CONF_CLIMATE)) and current not in climates:
            climates.append(current)  # the thermostat moved area: still offered
        errors: dict[str, str] = {}
        if user_input is not None:
            data, errors = _room_from_input(self.hass, area_id, name, user_input)
            if data is not None:
                return self.async_update_and_abort(self._get_entry(), subentry, title=name, data=data)
            values: Mapping[str, Any] = user_input
        else:
            values = _form_values(subentry.data)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_room_schema(values, climates=climates),
            errors=errors,
            description_placeholders={"area": name},
        )
