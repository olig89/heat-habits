"""What an HA area holds: its climates and temperature sensors (for the room flow).

Uses only the public entity, device and area registries. An entity is in an area when its
own area is set to it, or it has no area of its own and its device is in the area.
"""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import ATTR_DEVICE_CLASS
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import APPLIANCE_DEVICE_WORDS, APPLIANCE_PLATFORMS, APPLIANCE_WORDS, FLOOR_WORDS, SETPOINT_WORDS


@dataclass(frozen=True, slots=True)
class AreaSensors:
    """Temperature sensors in an area, sorted into what the room form pre-ticks."""

    room: tuple[str, ...]       # pre-ticked as the room's temperature sources
    floor: tuple[str, ...]      # look like floor probes (unticked; one is offered as the floor probe)
    unticked: tuple[str, ...]   # appliances, the thermostat's own device, hub sensors


@callback
def area_name(hass: HomeAssistant, area_id: str) -> str | None:
    area = ar.async_get(hass).async_get_area(area_id)
    return area.name if area else None


@callback
def entities_in_area(hass: HomeAssistant, area_id: str) -> list[er.RegistryEntry]:
    """Enabled registry entries in the area, directly or through their device."""
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    found: dict[str, er.RegistryEntry] = {}
    for entry in er.async_entries_for_area(ent_reg, area_id):
        found[entry.entity_id] = entry
    for device in dr.async_entries_for_area(dev_reg, area_id):
        for entry in er.async_entries_for_device(ent_reg, device.id):
            if entry.area_id is None:
                found[entry.entity_id] = entry
    return sorted((e for e in found.values() if e.disabled_by is None), key=lambda e: e.entity_id)


@callback
def climates_in_area(hass: HomeAssistant, area_id: str) -> list[str]:
    return [e.entity_id for e in entities_in_area(hass, area_id) if e.domain == "climate"]


def _device_class(hass: HomeAssistant, entry: er.RegistryEntry) -> str | None:
    if entry.device_class or entry.original_device_class:
        return entry.device_class or entry.original_device_class
    state = hass.states.get(entry.entity_id)
    return state.attributes.get(ATTR_DEVICE_CLASS) if state else None


def _is_measurement(hass: HomeAssistant, entry: er.RegistryEntry) -> bool:
    state_class = (entry.capabilities or {}).get("state_class")
    if state_class is None and (state := hass.states.get(entry.entity_id)) is not None:
        state_class = state.attributes.get("state_class")
    return state_class in (None, SensorStateClass.MEASUREMENT)


def _names(hass: HomeAssistant, entry: er.RegistryEntry) -> str:
    parts = [entry.entity_id, entry.name or "", entry.original_name or ""]
    if entry.device_id and (device := dr.async_get(hass).async_get(entry.device_id)):
        parts += [device.name_by_user or "", device.name or "", device.model or ""]
    if (state := hass.states.get(entry.entity_id)) is not None:
        parts.append(str(state.attributes.get("friendly_name", "")))
    return " ".join(parts).lower().replace("_", " ").replace(".", " ")


def _device_text(hass: HomeAssistant, entry: er.RegistryEntry) -> str:
    """The entity's device: names, model and maker, lower case ("" without a device)."""
    if not entry.device_id or (device := dr.async_get(hass).async_get(entry.device_id)) is None:
        return ""
    return " ".join(x or "" for x in (device.name_by_user, device.name, device.model,
                                      device.manufacturer)).lower()


def _is_setpoint(entry: er.RegistryEntry, names: str) -> bool:
    raw = f"{entry.entity_id} {entry.name or ''} {entry.original_name or ''}".lower()
    return any(w in raw for w in SETPOINT_WORDS) or _has_word(names, ("target", "setpoint"))


def _has_word(text: str, words: tuple[str, ...]) -> bool:
    tokens = set(text.split())
    return any(w in tokens for w in words)


@callback
def temperature_sensors(hass: HomeAssistant, area_id: str, *, climates: list[str] | tuple[str, ...] = (),
                        exclude: tuple[str, ...] = ()) -> AreaSensors:
    """Temperature sensors (device class temperature, state class measurement) in the area.

    Unticked: appliances (by integration, a word like oven/fridge/flow in the name, or a device
    whose name, model or maker says kettle, oven, fridge, coffee…), set temperatures (target,
    setpoint), sensors on a thermostat's own device (they repeat its reading), and ``exclude``
    (the hub's sensors).
    Floor-named sensors are kept apart as floor probe candidates.
    """
    ent_reg = er.async_get(hass)
    climate_devices = {c.device_id for cid in climates
                       if (c := ent_reg.async_get(cid)) is not None and c.device_id is not None}
    room: list[str] = []
    floor: list[str] = []
    unticked: list[str] = []
    for entry in entities_in_area(hass, area_id):
        if entry.domain != "sensor" or _device_class(hass, entry) != SensorDeviceClass.TEMPERATURE:
            continue
        if not _is_measurement(hass, entry):
            continue
        names = _names(hass, entry)
        device = _device_text(hass, entry)
        if _is_setpoint(entry, names) or any(w in device for w in APPLIANCE_DEVICE_WORDS):
            unticked.append(entry.entity_id)
        elif _has_word(names, FLOOR_WORDS):
            floor.append(entry.entity_id)
        elif (entry.entity_id in exclude or entry.platform in APPLIANCE_PLATFORMS
              or entry.device_id in climate_devices
              or _has_word(names, APPLIANCE_WORDS)):
            unticked.append(entry.entity_id)
        else:
            room.append(entry.entity_id)
    return AreaSensors(room=tuple(room), floor=tuple(floor), unticked=tuple(unticked))
