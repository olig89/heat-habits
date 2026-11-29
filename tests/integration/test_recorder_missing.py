"""The recorder adapter without a recorder."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.heat_habits.recorder_adapter import async_read_rows

AIR = "sensor.test_room_air"


async def test_without_recorder(hass: HomeAssistant) -> None:
    boot = await async_read_rows(hass, [AIR], dt_util.utcnow() - timedelta(days=1))
    assert boot.found_nothing
    assert boot.reason == "recorder_not_loaded"
    assert boot.missing == (AIR,)
