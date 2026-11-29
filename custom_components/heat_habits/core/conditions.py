"""The conditions in and around a room at one moment, from its history."""

from __future__ import annotations

import statistics
from datetime import datetime

from .blend import cloud_at
from .series import climate_series, heating_series, rolling_duty, value_at
from .sun import sun_on_facade, sun_position
from .types import Conditions, HubConfig, RoomConfig, RoomHistory, Series, ThermostatSensor


def _at(history: RoomHistory, entity_id: str | None, t: datetime) -> float | None:
    if not entity_id or entity_id not in history.series:
        return None
    return value_at(history.series[entity_id], t)


def cover_open_at(t: datetime, room: RoomConfig, history: RoomHistory) -> float | None:
    """Mean open fraction of the room's covers: ``current_position`` / 100, else open/closed."""
    if not room.covers:
        return None
    values = []
    for c in room.covers:
        pos = history.attributes.get(c, {}).get("current_position")
        v = value_at(pos, t) if pos is not None else None
        if v is not None:
            values.append(min(max(v / 100.0, 0.0), 1.0))
            continue
        v = _at(history, c, t)
        if v is not None:
            values.append(min(max(v, 0.0), 1.0))
    return statistics.fmean(values) if values else None


def conditions_at(t: datetime, *, room: RoomConfig, hub: HubConfig, history: RoomHistory,
                  t_room: float | None, heating: Series | None = None,
                  thermostat: Series | None = None) -> Conditions:
    """Fill ``Conditions`` from the history at ``t``.

    ``heating`` (``series.heating_series``) and ``thermostat`` (the climate's
    ``current_temperature`` series) can be passed when the caller has them,
    to save rebuilding them from the records.
    """
    elevation, azimuth = sun_position(t, hub.latitude, hub.longitude)
    cloud = cloud_at(t, hub, history)
    if heating is None:
        heating = heating_series(room, history)
    floor = _at(history, room.floor_probe, t)
    if floor is None and room.thermostat_sensor is ThermostatSensor.FLOOR:
        if thermostat is None:
            thermostat = climate_series(history.climate, "current_temperature", history.end)
        floor = value_at(thermostat, t)
    nbrs = [v for v in (value_at(s, t) for s in history.neighbours.values()) if v is not None]
    occ = _at(history, room.occupancy, t)
    return Conditions(
        time=t,
        t_room=t_room,
        t_out=_at(history, hub.outdoor, t),
        sun_elevation=round(elevation, 2),
        sun_azimuth=round(azimuth, 2),
        # No cloud cover known: no sun (a clear sky is never assumed; same rule as blend.sun_at).
        sun_on_facade=0.0 if cloud is None else round(sun_on_facade(elevation, azimuth, room.facade, cloud), 4),
        cloud=cloud,
        cover_open=cover_open_at(t, room, history),
        humidity=_at(history, room.humidity, t),
        lux=_at(history, room.lux, t),
        duty_24h=rolling_duty(heating, t),
        floor_temp=floor,
        flow_temp=_at(history, hub.flow_temperature, t),
        neighbour_temp=statistics.fmean(nbrs) if nbrs else None,
        occupied=None if occ is None else occ > 0,
    )
