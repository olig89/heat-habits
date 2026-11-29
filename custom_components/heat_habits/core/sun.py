"""Sun position (NOAA's solar position formula) and how much sun reaches a façade.

Used in three roles, never mixed (see ``core/api.md``): 1 feels-like (sun on
people through the glass, ``comfort``), 2 thermal (sun heating the room,
``thermal``), 3 sensor bias (sun on one sensor, ``blend``). This module only
says where the sun is and how strongly it falls on a façade; each caller
names its role.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime

_RAD = math.pi / 180.0


def sun_position(t: datetime, latitude: float, longitude: float) -> tuple[float, float]:
    """(elevation, azimuth) in degrees at ``t``; azimuth clockwise from north.

    NOAA's general solar position formula (the spreadsheet version), without
    atmospheric refraction (under 0.6° near the horizon, which doesn't matter
    here). Good to well under a degree for 1900-2100.
    """
    if t.tzinfo is None:
        raise ValueError("naive datetime")
    u = t.astimezone(UTC)
    jd = u.timestamp() / 86400.0 + 2440587.5
    jc = (jd - 2451545.0) / 36525.0

    mean_long = (280.46646 + jc * (36000.76983 + jc * 0.0003032)) % 360.0
    mean_anom = 357.52911 + jc * (35999.05029 - 0.0001537 * jc)
    ecc = 0.016708634 - jc * (0.000042037 + 0.0000001267 * jc)
    m = mean_anom * _RAD
    centre = (math.sin(m) * (1.914602 - jc * (0.004817 + 0.000014 * jc))
              + math.sin(2 * m) * (0.019993 - 0.000101 * jc)
              + math.sin(3 * m) * 0.000289)
    omega = (125.04 - 1934.136 * jc) * _RAD
    app_long = mean_long + centre - 0.00569 - 0.00478 * math.sin(omega)
    mean_obliq = 23.0 + (26.0 + (21.448 - jc * (46.815 + jc * (0.00059 - jc * 0.001813))) / 60.0) / 60.0
    obliq = (mean_obliq + 0.00256 * math.cos(omega)) * _RAD
    decl = math.asin(math.sin(obliq) * math.sin(app_long * _RAD))

    y = math.tan(obliq / 2) ** 2
    l0 = mean_long * _RAD
    eq_time = 4.0 / _RAD * (y * math.sin(2 * l0) - 2 * ecc * math.sin(m)
                             + 4 * ecc * y * math.sin(m) * math.cos(2 * l0)
                             - 0.5 * y * y * math.sin(4 * l0) - 1.25 * ecc * ecc * math.sin(2 * m))
    minutes = u.hour * 60 + u.minute + (u.second + u.microsecond / 1e6) / 60.0
    solar = (minutes + eq_time + 4.0 * longitude) % 1440.0
    hour_angle = solar / 4.0 - 180.0

    lat = latitude * _RAD
    cos_zen = (math.sin(lat) * math.sin(decl)
               + math.cos(lat) * math.cos(decl) * math.cos(hour_angle * _RAD))
    zen = math.acos(max(-1.0, min(1.0, cos_zen)))
    elevation = 90.0 - zen / _RAD

    denom = math.cos(lat) * math.sin(zen)
    if abs(denom) < 1e-9:  # sun straight overhead, or at a pole
        azimuth = 180.0
    else:
        x = max(-1.0, min(1.0, (math.sin(lat) * math.cos(zen) - math.sin(decl)) / denom))
        a = math.acos(x) / _RAD
        azimuth = (a + 180.0) % 360.0 if hour_angle > 0 else (540.0 - a) % 360.0
    return elevation, azimuth


def _beam(elevation: float) -> float:
    """Clear-sky direct beam strength at this elevation (Meinel's air-mass formula), 0..1."""
    if elevation <= 0:
        return 0.0
    air_mass = 1.0 / max(math.sin(elevation * _RAD), 0.01)
    return 0.7 ** (air_mass ** 0.678) / 0.7


def _on_vertical(elevation: float, off_axis: float) -> float:
    """Beam strength on a vertical wall, before normalising."""
    return _beam(elevation) * math.cos(elevation * _RAD) * math.cos(off_axis * _RAD)


# The strongest sun any vertical façade can get (sun straight onto it at the best elevation).
_PEAK = max(_on_vertical(e / 10.0, 0.0) for e in range(1, 900))


def sun_on_facade(elevation: float, azimuth: float, facade: float | None,
                  cloud: float | None = None) -> float:
    """How much direct sun falls on a vertical façade facing bearing ``facade``, 0..1.

    1 is the strongest sun a vertical wall can get on a clear day. 0 when
    ``facade`` is None, the sun is down, or it is 90° or more off the façade's
    direction. ``cloud`` (0..1, e.g. the weather entity's ``cloud_coverage``
    / 100) scales it down: full cloud means no direct sun.
    """
    if facade is None or elevation <= 0:
        return 0.0
    off = (azimuth - facade + 180.0) % 360.0 - 180.0
    if abs(off) >= 90.0:
        return 0.0
    value = _on_vertical(elevation, off) / _PEAK
    if cloud is not None:
        value *= 1.0 - min(max(cloud, 0.0), 1.0)
    return min(max(value, 0.0), 1.0)
