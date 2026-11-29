"""The outdoor forecast from the hub's weather entity, when Open-Meteo gives none (HH-36).

Open-Meteo's ``temperature_2m`` (fetched with the sunshine) is the first source. Without it
(Open-Meteo turned off, or nothing ahead of now), the hub's weather entity is asked for its
hourly forecast with ``weather.get_forecasts`` (only when the entity supports hourly), converted
to °C. The last good answer is kept when the entity fails.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.weather import WeatherEntityFeature
from homeassistant.const import ATTR_SUPPORTED_FEATURES, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .core.types import Series

_LOGGER = logging.getLogger(__name__)

REFRESH = timedelta(minutes=55)
RETRY = timedelta(minutes=15)


def parse_hourly(response: Any, entity_id: str, unit: str | None) -> Series:
    """``weather.get_forecasts``' response as a series of °C at each forecast time."""
    items = ((response or {}).get(entity_id) or {}).get("forecast") or []
    unit = unit or UnitOfTemperature.CELSIUS
    pts: dict[datetime, float] = {}
    for item in items:
        t = dt_util.parse_datetime(str(item.get("datetime", "")))
        v = item.get("temperature")
        if t is None or not isinstance(v, (int, float)):
            continue
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt_util.get_default_time_zone())
        c = v if unit == UnitOfTemperature.CELSIUS else TemperatureConverter.convert(
            float(v), unit, UnitOfTemperature.CELSIUS)
        pts[dt_util.as_utc(t)] = round(float(c), 2)
    times = sorted(pts)
    return Series(points=tuple((t, pts[t]) for t in times), end=times[-1] + timedelta(hours=1) if times else None)


class WeatherForecast:
    """The hub weather entity's hourly temperature forecast, refreshed about hourly."""

    def __init__(self, hass: HomeAssistant, entity_id: str | None) -> None:
        self.hass = hass
        self.entity_id = entity_id
        self.t_out: Series | None = None
        self.fetched_at: datetime | None = None
        self.tried_at: datetime | None = None
        self.error: str | None = None

    @property
    def supported(self) -> bool:
        if not self.entity_id or (state := self.hass.states.get(self.entity_id)) is None:
            return False
        return bool(int(state.attributes.get(ATTR_SUPPORTED_FEATURES) or 0) & WeatherEntityFeature.FORECAST_HOURLY)

    async def async_refresh(self, now: datetime) -> bool:
        """Ask the entity when due; True when a new forecast came in."""
        if not self.supported:
            return False
        if self.fetched_at is not None and now - self.fetched_at < REFRESH:
            return False
        if self.error is not None and self.tried_at is not None and now - self.tried_at < RETRY:
            return False
        self.tried_at = now
        try:
            response = await self.hass.services.async_call(
                "weather", "get_forecasts", {"entity_id": self.entity_id, "type": "hourly"},
                blocking=True, return_response=True)
        except (HomeAssistantError, ValueError, KeyError) as err:
            if self.error is None:
                _LOGGER.warning("The weather entity %s gave no hourly forecast: %s", self.entity_id, err)
            self.error = str(err)
            return False
        state = self.hass.states.get(self.entity_id)
        series = parse_hourly(response, self.entity_id, state.attributes.get("temperature_unit") if state else None)
        if not series.points:
            self.error = "empty forecast"
            return False
        self.t_out, self.fetched_at, self.error = series, now, None
        return True
