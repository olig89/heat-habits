"""The room device and the base entity every room entity shares."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import slugify

from .const import DOMAIN, NAME, SUBENTRY_ROOM
from .core.open_meteo import CREDIT
from .core.types import RoomConfig, RoomState
from .runtime import HeatHabitsRuntime


def room_unique_id(entry_id: str, room_id: str, key: str) -> str:
    return f"{entry_id}_{room_id}_{key}"


def device_name(room: RoomConfig) -> str:
    """"Bathroom Heat Habits": entity ids come out as ``sensor.bathroom_heat_habits_temperature``,
    clear of the room's own sensors (often ``sensor.bathroom_temperature``)."""
    return f"{room.name} {NAME}"


def object_base(room: RoomConfig) -> str:
    """The start of a room's entity ids: ``<area id>_heat_habits``. From the area id, not the
    device name, so "Mia's Room" gives ``mias_room_heat_habits_*`` rather than
    ``mia_s_room_heat_habits_*`` (HH-25). Only new entities get it: existing ones keep their ids."""
    return f"{slugify(room.room_id)}_heat_habits"


def room_device(entry_id: str, room: RoomConfig) -> DeviceInfo:
    """No ``suggested_area``: Home Assistant would put the area in front of every entity id
    (``sensor.bathroom_bathroom_heat_habits_temperature``)."""
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry_id}_{room.room_id}")},
        name=device_name(room),
        manufacturer=NAME,
        model="Room",
    )


@callback
def async_migrate_entity_ids(hass: HomeAssistant, entry: ConfigEntry, rooms: Iterable[RoomConfig]) -> None:
    """v0.1.0 named the room device after the area, so its entities were ``sensor.<area>_<key>``,
    or ``sensor.<area>_<key>_2`` when the room's own thermometer had the id. Move those to
    ``sensor.<area>_heat_habits_<key>``. Unique ids stay; an id the user chose is left alone,
    as is one whose new id is taken."""
    reg = er.async_get(hass)
    for room in rooms:
        old = slugify(room.name)
        new = object_base(room)
        prefix = room_unique_id(entry.entry_id, room.room_id, "")
        for item in er.async_entries_for_config_entry(reg, entry.entry_id):
            if not item.unique_id.startswith(prefix):
                continue
            key = item.unique_id[len(prefix):]
            if not re.fullmatch(rf"{re.escape(item.domain)}\.{re.escape(old)}_{re.escape(key)}(_\d+)?", item.entity_id):
                continue
            target = f"{item.domain}.{new}_{key}"
            if target != item.entity_id and reg.async_get(target) is None and hass.states.get(target) is None:
                reg.async_update_entity(item.entity_id, new_entity_id=target)


def add_room_entities(entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback, domain: str,
                      make: Callable[[HeatHabitsRuntime, RoomConfig], Iterable[RoomEntity]]) -> None:
    """Each room's entities, attached to its subentry (one device per room). Each suggests the id
    ``<domain>.<area id>_heat_habits_<key>``; Home Assistant uses it only for a new entity."""
    runtime: HeatHabitsRuntime = entry.runtime_data
    for subentry_id, subentry in entry.subentries.items():
        if subentry.subentry_type != SUBENTRY_ROOM or subentry.unique_id not in runtime.rooms:
            continue
        room = runtime.rooms[subentry.unique_id]
        entities = list(make(runtime, room))
        for entity in entities:
            entity.entity_id = f"{domain}.{object_base(room)}_{entity.key}"
        async_add_entities(entities, config_subentry_id=subentry_id)


class RoomEntity(CoordinatorEntity):
    """An entity of one room. Unavailable while the room is off or has no state yet."""

    _attr_has_entity_name = True
    _credits_sun = False  # sensors whose value uses sunshine set this

    def __init__(self, runtime: HeatHabitsRuntime, room: RoomConfig, key: str) -> None:
        super().__init__(runtime.coordinator)
        self.runtime = runtime
        self.room = room
        self.key = key
        self._attr_translation_key = key
        self._attr_unique_id = room_unique_id(runtime.entry.entry_id, room.room_id, key)
        self._attr_device_info = room_device(runtime.entry.entry_id, room)

    @property
    def room_state(self) -> RoomState | None:
        return self.runtime.states.get(self.room.room_id)

    @property
    def available(self) -> bool:
        return self.runtime.learning(self.room.room_id) and self.room_state is not None

    @property
    def attribution(self) -> str | None:
        """Open-Meteo's credit while the room's sunshine comes from it (CC BY 4.0)."""
        s = self.room_state
        if self._credits_sun and s and s.conditions and s.conditions.sun_source == "open_meteo":
            return CREDIT
        return None
