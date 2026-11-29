"""The hub's Pause Auto switch (HH-37): on = Auto writes nothing anywhere; setpoints stay."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, NAME, SIGNAL_CHANGED
from .runtime import HeatHabitsRuntime


def hub_device(entry_id: str) -> DeviceInfo:
    return DeviceInfo(identifiers={(DOMAIN, entry_id)}, name=NAME, manufacturer=NAME, model="Hub")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([PauseAutoSwitch(entry.runtime_data)])


class PauseAutoSwitch(SwitchEntity):
    """Pause Auto in every room: no writes while on (rooms keep their setpoints)."""

    _attr_has_entity_name = True
    _attr_translation_key = "pause_auto"
    _attr_should_poll = False

    def __init__(self, runtime: HeatHabitsRuntime) -> None:
        self.runtime = runtime
        self._attr_unique_id = f"{runtime.entry.entry_id}_pause_auto"
        self._attr_device_info = hub_device(runtime.entry.entry_id)
        self.entity_id = "switch.heat_habits_pause_auto"

    async def async_added_to_hass(self) -> None:
        @callback
        def _changed() -> None:
            self.async_write_ha_state()

        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_CHANGED, _changed))

    @property
    def is_on(self) -> bool:
        return self.runtime.writer.pause_auto

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"reason": self.runtime.writer.pause_reason()}

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.runtime.writer.async_set_pause(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.runtime.writer.async_set_pause(False)
