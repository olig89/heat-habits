"""Open-Meteo sunshine for the hub (HH-18b): fetch, cache, keep the last good data.

The URL and the parsing are core's (``core/open_meteo.py``); this only does the I/O, with Home
Assistant's shared aiohttp session, for HA's configured location (rounded to about 1 km by
core). What was fetched is merged with what is stored and kept for 90 days with the 15-min
history, so the nightly refit sees sun for all the history it gets.

- At start-up: the last 92 days (the most the forecast API gives) plus 2 days ahead.
- Then about hourly, asking only for the days since the last good fetch.
- Unreachable: a warning (once per outage), and the data already held is kept.

Credit, shown on the sensors whose values use it: ``open_meteo.CREDIT``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
from datetime import datetime, timedelta
from typing import Any

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .core import open_meteo
from .core.types import Series, SunInputs

_LOGGER = logging.getLogger(__name__)

REFRESH = timedelta(minutes=55)   # an hourly step fetches when the last good fetch is older than this
RETRY = timedelta(minutes=15)     # after a failure, don't ask again sooner than this
TIMEOUT = 30                      # seconds


def trim(inputs: SunInputs, before: datetime) -> SunInputs:
    """Drop what lies before ``before``, keeping the value in force then. Every series is kept,
    the outdoor forecast ``t_out`` (HH-31) too, and points are kept as they are (``t_out`` is
    interpolated between its points, so repeated values matter)."""

    def cut(s: Series) -> Series:
        pts = list(s.points)
        i = 0
        while i + 1 < len(pts) and pts[i + 1][0] <= before:
            i += 1
        return Series(points=tuple(pts[i:]), end=s.end) if pts else s

    return dataclasses.replace(inputs, dni=cut(inputs.dni), dhi=cut(inputs.dhi), cloud=cut(inputs.cloud),
                               t_out=cut(inputs.t_out))


class Sunshine:
    """The hub's Open-Meteo sun inputs."""

    def __init__(self, hass: HomeAssistant, *, enabled: bool, stored: dict[str, Any] | None = None) -> None:
        self.hass = hass
        self.enabled = enabled
        self.inputs: SunInputs | None = None
        self.fetched_at: datetime | None = None
        self.tried_at: datetime | None = None
        self.error: str | None = None
        if enabled and stored:
            try:
                self.inputs = SunInputs.from_dict(stored["inputs"]) if stored.get("inputs") else None
                self.fetched_at = datetime.fromisoformat(stored["fetched_at"]) if stored.get("fetched_at") else None
            except (KeyError, TypeError, ValueError):
                _LOGGER.warning("Stored Open-Meteo sunshine could not be read; fetching it again")

    def to_dict(self) -> dict[str, Any] | None:
        if not self.enabled or self.inputs is None:
            return None
        return {"inputs": self.inputs.to_dict(),
                "fetched_at": self.fetched_at.isoformat() if self.fetched_at else None}

    @property
    def history_inputs(self) -> SunInputs | None:
        """What goes into every room's ``RoomHistory.sun``: None when off or nothing fetched."""
        return self.inputs if self.enabled else None

    def due(self, now: datetime) -> bool:
        if not self.enabled:
            return False
        if self.tried_at is not None and self.error is not None and now - self.tried_at < RETRY:
            return False
        return self.fetched_at is None or now - self.fetched_at >= REFRESH

    async def async_refresh(self, now: datetime, *, keep: timedelta, full: bool = False) -> bool:
        """Fetch when due (always when ``full``), merge, drop what is older than ``keep``.
        True when new data came in."""
        if not self.enabled or not (full or self.due(now)):
            return False
        if full or self.fetched_at is None:
            past_days = open_meteo.MAX_PAST_DAYS
        else:
            past_days = min(open_meteo.MAX_PAST_DAYS, math.ceil((now - self.fetched_at) / timedelta(days=1)) + 1)
        url = open_meteo.forecast_url(self.hass.config.latitude, self.hass.config.longitude, past_days=past_days)
        self.tried_at = now
        try:
            async with asyncio.timeout(TIMEOUT):
                async with async_get_clientsession(self.hass).get(url) as resp:
                    resp.raise_for_status()
                    body = await resp.json()
            new = open_meteo.parse(body)
        except (aiohttp.ClientError, TimeoutError, KeyError, TypeError, ValueError) as err:
            if self.error is None:
                _LOGGER.warning("Couldn't reach Open-Meteo for sunshine (%s): %s", err.__class__.__name__,
                                "keeping the data from earlier" if self.inputs else "rooms use the weather's "
                                "cloud cover, if any, until it answers")
            self.error = f"{err.__class__.__name__}: {err}"
            return False
        if self.error is not None:
            _LOGGER.info("Open-Meteo answers again")
        self.error = None
        self.inputs = trim(open_meteo.merge(self.inputs, new), now - keep)
        self.fetched_at = now
        return True
