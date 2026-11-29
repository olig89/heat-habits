"""The hub entry and its room subentries as core configs (``core/api.md``, lane C contract)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .areas import temperature_sensors
from .const import HUB_KEYS, OPTION_KEYS, SUBENTRY_ROOM
from .core.snapshot import hub_entities, room_entities
from .core.types import HubConfig, RoomConfig


def hub_config(hass: HomeAssistant, entry: ConfigEntry) -> HubConfig:
    """The entry's data plus location and time zone from Home Assistant."""
    return HubConfig(
        latitude=hass.config.latitude,
        longitude=hass.config.longitude,
        tz=str(hass.config.time_zone),
        **{k: entry.data.get(k) for k in HUB_KEYS},
    )


def room_configs(entry: ConfigEntry) -> list[RoomConfig]:
    """Every room subentry, with the hub's limits copied in."""
    options = {k: entry.options[k] for k in OPTION_KEYS if k in entry.options}
    return [RoomConfig.from_dict({**sub.data, **options})
            for sub in entry.subentries.values() if sub.subentry_type == SUBENTRY_ROOM]


def neighbour_areas(hass: HomeAssistant, hub: HubConfig, rooms: Iterable[RoomConfig]) -> dict[str, tuple[str, ...]]:
    """Temperature sensors of each neighbour area that is not itself a room (``Snapshot.areas``)."""
    rooms = list(rooms)
    configured = {r.room_id for r in rooms}
    exclude = tuple(hub_entities(hub))
    return {nid: temperature_sensors(hass, nid, exclude=exclude).room
            for r in rooms for nid in r.neighbours if nid not in configured}


def used_entities(hub: HubConfig, rooms: Iterable[RoomConfig], areas: Mapping[str, Iterable[str]]) -> set[str]:
    """Every entity whose history Heat Habits keeps."""
    out = set(hub_entities(hub))
    for room in rooms:
        out.update(room_entities(room))
    for sensors in areas.values():
        out.update(sensors)
    return out
