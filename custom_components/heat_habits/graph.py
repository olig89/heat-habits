"""The day graph's last 24 h (HH-38, HH-44): room temperature and feels-like at every quarter
hour, computed from the stored history the same way the engine computes them now.

The engine shows only the present (``RoomState``); for the past, this applies the same core
steps to the history at each quarter: each source's reading (``blend.readings_at``), the blend
with the room's learnt sensor biases (``blend.blend``, sun role 3 from ``blend.sun_at``), the
conditions (``conditions.conditions_at``) and the feels-like (``comfort.feels_like``). The
history comes from Heat Habits' own 15-min store and the raw rows, so the graph has the whole
day even right after a restart or an update.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta

from .core.blend import blend, readings_at, source_series, sun_at
from .core.comfort import feels_like
from .core.conditions import conditions_at
from .core.series import QUARTER, align, climate_series, heating_series
from .core.types import HubConfig, RoomConfig, RoomHistory, SensorBias


def past_series(room: RoomConfig, hub: HubConfig, history: RoomHistory, biases: Mapping[str, SensorBias], *,
                start: datetime, end: datetime, step: timedelta = QUARTER
                ) -> list[tuple[datetime, float | None, float | None]]:
    """(time, room temperature, feels-like) at each quarter hour in ``[start, end]`` (None where
    unknown)."""
    src = source_series(room, history)
    heating = heating_series(room, history)
    thermostat = climate_series(history.climate, "current_temperature", history.end)
    out: list[tuple[datetime, float | None, float | None]] = []
    t = align(start, step)
    if t < start:
        t += step
    while t <= end:
        b = blend(readings_at(t, room, history, series=src), biases, room=room,
                  sun_on_facade=sun_at(t, room, hub, history))  # role 3: sun on a sensor
        c = conditions_at(t, room=room, hub=hub, history=history, t_room=b.t_room,
                          heating=heating, thermostat=thermostat)
        f = feels_like(c, room)
        out.append((t, None if b.t_room is None else round(b.t_room, 2), None if f is None else round(f.value, 2)))
        t += step
    return out
