"""Per room: too cold / just right / too warm (a report for now), and reset learning."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .core.types import Feeling, RoomConfig
from .entity import RoomEntity, add_room_entities
from .journal import async_log_reset
from .runtime import HeatHabitsRuntime


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    def make(runtime: HeatHabitsRuntime, room: RoomConfig):
        return [*(FeelingButton(runtime, room, f) for f in Feeling), ResetButton(runtime, room)]

    add_room_entities(entry, async_add_entities, "button", make)


class _RoomButton(RoomEntity, ButtonEntity):
    @property
    def available(self) -> bool:
        return self.runtime.learning(self.room.room_id)


class FeelingButton(_RoomButton):
    """How the room feels right now; the suggestion moves at once."""

    def __init__(self, runtime: HeatHabitsRuntime, room: RoomConfig, feeling: Feeling) -> None:
        super().__init__(runtime, room, feeling.value)
        self.feeling = feeling

    async def async_press(self) -> None:
        # The press's context carries the user (Home Assistant sets it from the service call),
        # as the report_comfort service and the sidebar page already pass theirs.
        user_id = self._context.user_id if self._context is not None else None
        await self.runtime.async_report(self.room.room_id, self.feeling, user_id=user_id)


class ResetButton(_RoomButton):
    """Forget this room's lessons, reports and preferences (its heating model stays)."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, runtime: HeatHabitsRuntime, room: RoomConfig) -> None:
        super().__init__(runtime, room, "reset_learning")

    async def async_press(self) -> None:
        await self.runtime.async_reset(self.room.room_id)
        async_log_reset(self.hass, self.runtime, self.room)
