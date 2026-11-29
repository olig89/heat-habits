"""Heat Habits: a learning thermostat that suggests setpoints that feel right.

This module imports Home Assistant only inside functions (and for type hints),
so ``custom_components.heat_habits.core`` can be imported on a machine without
Home Assistant: importing a subpackage runs this file first.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.typing import ConfigType

PLATFORMS: list[str] = []


def _config_entry_only(config: dict[str, Any]) -> dict[str, Any]:
    """Heat Habits is set up from the UI only; YAML under ``heat_habits:`` is ignored with a warning.

    Built on first use so that importing this module needs no Home Assistant.
    """
    from homeassistant.helpers import config_validation as cv

    return cv.config_entry_only_config_schema(DOMAIN)(config)


CONFIG_SCHEMA = _config_entry_only


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the integration (services are registered here from HH-14 on)."""
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the hub entry."""
    from .configs import hub_config, neighbour_areas, room_configs, used_entities
    from .storage import HabitsStore

    store = HabitsStore(hass, entry.entry_id)
    await store.async_load()
    hub, rooms = hub_config(hass, entry), room_configs(entry)
    # A removed room's data (and history nothing uses any more) goes now.
    if store.prune({r.room_id for r in rooms}, used_entities(hub, rooms, neighbour_areas(hass, hub, rooms))):
        await store.async_save()
    entry.runtime_data = store

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
    return True


async def _async_entry_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Options, hub settings or rooms changed (a room added, edited or removed): reload."""
    hass.config_entries.async_schedule_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the hub entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """The hub was deleted: delete everything it learnt."""
    from .storage import HabitsStore

    await HabitsStore(hass, entry.entry_id).async_remove()
