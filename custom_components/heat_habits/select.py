"""Per room: mode, off or suggest (kept in the store, so it survives a restart)."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .core.types import RoomConfig
from .entity import RoomEntity, add_room_entities
from .const import DOMAIN
from .runtime import MODES, AutoNeedsConfirmation, HeatHabitsRuntime


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    add_room_entities(entry, async_add_entities, "select", lambda runtime, room: [ModeSelect(runtime, room)])


class ModeSelect(RoomEntity, SelectEntity):
    """Off: the room stops learning and its sensors go unavailable. Suggest: learns and suggests.
    Auto: also sets the thermostat (once its suggestions have matched, or after a confirmation on
    the Heat Habits page)."""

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
        try:
            await self.runtime.async_set_mode(self.room.room_id, option)
        except AutoNeedsConfirmation as err:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="auto_needs_confirmation",
                                         translation_placeholders={"room": self.room.name}) from err
        self.async_write_ha_state()
