"""How much sun reaches a room's façade, and where that comes from (HH-18).

Precedence per room, first that has a value at ``t``:

1. ``lux``: the room's lux sensor near the window (``RoomConfig.lux``).
2. ``open_meteo``: hourly irradiance in ``RoomHistory.sun`` (``core/open_meteo.py``),
   turned into **plane-of-façade irradiance**: beam ``DNI·cos(incidence)``,
   isotropic sky diffuse ``DHI·½`` and ground-reflected ``GHI·albedo·½`` on a
   vertical wall.
3. ``weather``: a weather entity's cloud cover scaling the clear-sky proxy
   (``sun.sun_on_facade``).
4. ``none``: no sun (a clear sky is never assumed; HH-16).

The value is 0..1, 1 = ``FULL_SUN_W`` on the façade (about the strongest
clear-sky sun on a vertical wall). One value feeds all three sun roles: the
blend (3, sensor bias), the thermal rows (2, sun heating the room) and
feels-like (1, sun on people through the glass).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

from .series import value_at
from .sun import sun_on_facade, sun_position
from .types import HubConfig, RoomConfig, RoomHistory

FULL_SUN_W = 800.0        # W/m² on a vertical façade that counts as full sun
ALBEDO = 0.2              # ground reflectance (grass, paving); snow would be ~0.6
LUX_DARK = 1000.0         # lux at the window with no direct sun (daylight only)
LUX_FULL = 50000.0        # lux at the window in full direct sun
SOURCES = ("lux", "open_meteo", "weather", "none")
SOURCE_TEXT = {"lux": "the lux sensor", "open_meteo": "sunshine from Open-Meteo",
               "weather": "the weather entity's cloud cover"}
_RAD = math.pi / 180.0


@dataclass(frozen=True, slots=True)
class Sunlight:
    value: float          # 0..1 on the façade (0 without a façade, except from lux)
    source: str           # one of SOURCES
    cloud: float | None   # 0..1 when known (Open-Meteo or the weather entity)
    elevation: float
    azimuth: float


def facade_irradiance(elevation: float, azimuth: float, facade: float, dni: float, dhi: float,
                      *, albedo: float = ALBEDO) -> float:
    """W/m² on a vertical wall facing bearing ``facade``: beam + sky diffuse + ground-reflected."""
    if elevation <= 0:
        return max(dhi, 0.0) * 0.5  # twilight: diffuse only
    cos_inc = math.cos(elevation * _RAD) * math.cos((azimuth - facade) * _RAD)
    beam = max(dni, 0.0) * max(cos_inc, 0.0)
    ghi = max(dni, 0.0) * math.sin(elevation * _RAD) + max(dhi, 0.0)
    return beam + 0.5 * max(dhi, 0.0) + 0.5 * albedo * ghi


def weather_cloud_at(t: datetime, hub: HubConfig, history: RoomHistory) -> float | None:
    """The weather entity's ``cloud_coverage`` at ``t`` as 0..1, or None."""
    if not hub.weather:
        return None
    s = history.attributes.get(hub.weather, {}).get("cloud_coverage")
    v = value_at(s, t) if s is not None else None
    return None if v is None else min(max(v / 100.0, 0.0), 1.0)


def sunlight_at(t: datetime, room: RoomConfig, hub: HubConfig, history: RoomHistory) -> Sunlight:
    """The sun on the room's façade at ``t``, from the first source that has a value then."""
    elevation, azimuth = sun_position(t, hub.latitude, hub.longitude)
    om = history.sun
    om_cloud = value_at(om.cloud, t) if om is not None else None
    w_cloud = weather_cloud_at(t, hub, history)
    cloud = om_cloud if om_cloud is not None else w_cloud

    lux = value_at(history.series[room.lux], t) if room.lux and room.lux in history.series else None
    if lux is not None:
        value = min(max((lux - LUX_DARK) / (LUX_FULL - LUX_DARK), 0.0), 1.0)
        return Sunlight(value, "lux", cloud, elevation, azimuth)
    if om is not None:
        dni, dhi = value_at(om.dni, t), value_at(om.dhi, t)
        if dni is not None and dhi is not None:
            value = 0.0 if room.facade is None else min(
                facade_irradiance(elevation, azimuth, room.facade, dni, dhi) / FULL_SUN_W, 1.0)
            return Sunlight(value, "open_meteo", cloud, elevation, azimuth)
    if w_cloud is not None:
        return Sunlight(sun_on_facade(elevation, azimuth, room.facade, w_cloud), "weather", cloud,
                        elevation, azimuth)
    return Sunlight(0.0, "none", cloud, elevation, azimuth)
