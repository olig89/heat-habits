"""Per room: mode, off or suggest (kept in the store, so it survives a restart)."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .core.types import RoomConfig
from .entity import RoomEntity, add_room_entities
from .runtime import MODES, HeatHabitsRuntime


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    add_room_entities(entry, async_add_entities, "select", lambda runtime, room: [ModeSelect(runtime, room)])


class ModeSelect(RoomEntity, SelectEntity):
    """Off: the room stops learning and its sensors go unavailable. Suggest: learns and suggests."""

    _attr_options = list(MODES)
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, runtime: HeatHabitsRuntime, room: RoomConfig) -> None:
        super().__init__(runtime, room, "mode")

    @property
    def available(self) -> bool:
        return True

    @property
    def current_option(self) -> str:
        return self.runtime.mode(self.room.room_id)

    async def async_select_option(self, option: str) -> None:
        await self.runtime.async_set_mode(self.room.room_id, option)
        self.async_write_ha_state()
