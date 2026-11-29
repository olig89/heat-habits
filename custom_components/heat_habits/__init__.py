"""Heat Habits: a learning thermostat that suggests setpoints that feel right.

This module imports Home Assistant only inside functions (and for type hints),
so ``custom_components.heat_habits.core`` can be imported on a machine without
Home Assistant: importing a subpackage runs this file first.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from .const import DOMAIN, NAME, PANEL_COMPONENT, PANEL_URL, SIGNAL_CHANGED, STATIC_URL

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.typing import ConfigType

PLATFORMS: list[str] = ["button", "select", "sensor", "switch"]


def _config_entry_only(config: dict[str, Any]) -> dict[str, Any]:
    """Heat Habits is set up from the UI only; YAML under ``heat_habits:`` is ignored with a warning.

    Built on first use so that importing this module needs no Home Assistant.
    """
    from homeassistant.helpers import config_validation as cv

    return cv.config_entry_only_config_schema(DOMAIN)(config)


CONFIG_SCHEMA = _config_entry_only


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the integration: its service and the sidebar page's API (registered here, so they
    exist even before a hub loads)."""
    from .services import async_register_services
    from .websocket import async_register_websocket

    async_register_services(hass)
    async_register_websocket(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """1.1 -> 1.2: a room's single facade + glass becomes its first window wall (HH-23b)."""
    if entry.version > 1:
        return False  # a newer Heat Habits made this entry
    if entry.minor_version < 2:
        from .config_flow import migrate_room_windows
        from .const import SUBENTRY_ROOM

        for sub in list(entry.subentries.values()):
            if sub.subentry_type == SUBENTRY_ROOM and (data := migrate_room_windows(sub.data)) is not None:
                hass.config_entries.async_update_subentry(entry, sub, data=data)
        hass.config_entries.async_update_entry(entry, minor_version=2)
    return True


async def _async_register_panel(hass: HomeAssistant) -> None:
    """The sidebar page, for everyone (its Settings tab is for admins: the page hides it from
    other users and the websocket refuses their changes). Skipped where the frontend isn't
    loaded (tests)."""
    if hass.data.get(f"{DOMAIN}_panel") or "frontend" not in hass.config.components:
        return
    from homeassistant.components import panel_custom
    from homeassistant.components.http import StaticPathConfig

    www = Path(__file__).parent / "www"
    if not hass.data.get(f"{DOMAIN}_static"):  # a route can't be registered twice
        await hass.http.async_register_static_paths([StaticPathConfig(STATIC_URL, str(www), False)])
        hass.data[f"{DOMAIN}_static"] = True
    version = (await hass.async_add_executor_job((www / "heat-habits-panel.js").stat)).st_mtime_ns
    await panel_custom.async_register_panel(
        hass,
        frontend_url_path=PANEL_URL,
        webcomponent_name=PANEL_COMPONENT,
        sidebar_title=NAME,
        sidebar_icon="mdi:home-thermometer-outline",
        module_url=f"{STATIC_URL}/heat-habits-panel.js?v={version}",
        require_admin=False,
    )
    hass.data[f"{DOMAIN}_panel"] = True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the hub entry."""
    from homeassistant.helpers.start import async_at_started

    from .journal import async_attach
    from .runtime import HeatHabitsRuntime

    runtime = HeatHabitsRuntime(hass, entry)
    async_attach(hass, runtime)  # logbook entries for lessons and reports
    await runtime.async_load()  # a removed room's data (and history nothing uses any more) goes here
    entry.runtime_data = runtime

    async def _start(_hass: HomeAssistant) -> None:
        entry.async_create_background_task(hass, runtime.async_bootstrap(), "heat_habits bootstrap")

    entry.async_on_unload(async_at_started(hass, _start))

    from .entity import async_migrate_entity_ids

    async_migrate_entity_ids(hass, entry, runtime.rooms.values())  # v0.1.0 ids -> <area>_heat_habits_<key>
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
    await _async_register_panel(hass)
    _changed(hass)
    return True


def _changed(hass: HomeAssistant) -> None:
    from homeassistant.helpers.dispatcher import async_dispatcher_send

    async_dispatcher_send(hass, SIGNAL_CHANGED)


async def _async_entry_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Options, hub settings or rooms changed (a room added, edited or removed): reload."""
    hass.config_entries.async_schedule_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the hub entry: stop listening and the schedules, save what was learnt."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_shutdown()
        _changed(hass)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """The hub was deleted: delete everything it learnt."""
    from .storage import HabitsStore

    await HabitsStore(hass, entry.entry_id).async_remove()
    from homeassistant.helpers import issue_registry as ir

    for sub in entry.subentries.values():  # no repair issue outlives the hub
        if sub.unique_id:
            ir.async_delete_issue(hass, DOMAIN, f"writes_failed_{sub.unique_id}")
    if hass.data.pop(f"{DOMAIN}_panel", None):
        from homeassistant.components import frontend

        frontend.async_remove_panel(hass, PANEL_URL)
    _changed(hass)
