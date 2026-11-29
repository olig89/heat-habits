"""The room device and the base entity every room entity shares."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, NAME, SUBENTRY_ROOM
from .core.open_meteo import CREDIT
from .core.types import RoomConfig, RoomState
from .runtime import HeatHabitsRuntime


def room_unique_id(entry_id: str, room_id: str, key: str) -> str:
    return f"{entry_id}_{room_id}_{key}"


def room_device(entry_id: str, room: RoomConfig) -> DeviceInfo:
    """No ``suggested_area``: Home Assistant would put the area in front of every entity id, and
    with the room named after its area that reads ``sensor.bathroom_bathroom_temperature``."""
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry_id}_{room.room_id}")},
        name=room.name,
        manufacturer=NAME,
        model="Room",
    )


def add_room_entities(entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback,
                      make: Callable[[HeatHabitsRuntime, RoomConfig], Iterable[Entity]]) -> None:
    """Each room's entities, attached to its subentry (one device per room)."""
    runtime: HeatHabitsRuntime = entry.runtime_data
    for subentry_id, subentry in entry.subentries.items():
        if subentry.subentry_type != SUBENTRY_ROOM or subentry.unique_id not in runtime.rooms:
            continue
        room = runtime.rooms[subentry.unique_id]
        async_add_entities(list(make(runtime, room)), config_subentry_id=subentry_id)


class RoomEntity(CoordinatorEntity):
    """An entity of one room. Unavailable while the room is off or has no state yet."""

    _attr_has_entity_name = True
    _credits_sun = False  # sensors whose value uses sunshine set this

    def __init__(self, runtime: HeatHabitsRuntime, room: RoomConfig, key: str) -> None:
        super().__init__(runtime.coordinator)
        self.runtime = runtime
        self.room = room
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
