"""Synthetic room histories for lane A's tests (made-up entities, no household data)."""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.heat_habits.core.series import make_series
from custom_components.heat_habits.core.sun import sun_on_facade, sun_position
from custom_components.heat_habits.core.types import (
    ChangeSource,
    ClimateRecord,
    HubConfig,
    RoomConfig,
    RoomHistory,
    Series,
)

TZ = ZoneInfo("Europe/Berlin")
START = datetime(2026, 11, 16, 0, 0, tzinfo=TZ)  # a Monday
HUB = HubConfig(latitude=50.0, longitude=10.0, tz="Europe/Berlin", outdoor="sensor.outdoor",
                weather="weather.home")
CLIMATE = "climate.room"
AIR = "sensor.air"
PURIFIER = "sensor.purifier"
VALVE = "binary_sensor.valve"


def room(**kw) -> RoomConfig:
    base = dict(room_id="room", name="Room", climate=CLIMATE, temperature_sources=(AIR, PURIFIER),
                reference_sensor=AIR, heating_state=VALVE, facade=180.0)
    return RoomConfig(**(base | kw))


def sun(t: datetime, cloud: float = 0.0) -> float:
    e, a = sun_position(t, HUB.latitude, HUB.longitude)
    return sun_on_facade(e, a, 180.0, cloud)


def history(*, days: int = 4, step: int = 5, truth: Callable[[datetime], float] | None = None,
            offsets: dict[str, Callable[[datetime], float | None]] | None = None,
            outdoor: Callable[[datetime], float] = lambda t: 3.0,
            valve: Callable[[datetime], float] = lambda t: 0.0,
            cloud: Callable[[datetime], float] = lambda t: 0.0,
            setpoint: Callable[[datetime], float] = lambda t: 21.0,
            sources: dict[datetime, ChangeSource] | None = None,
            start: datetime = START, extra: dict[str, Callable[[datetime], float | None]] | None = None,
            ) -> RoomHistory:
    """A room sampled every ``step`` minutes. ``offsets[entity](t)`` is what each source reads
    above ``truth(t)`` (None = unavailable); the climate entity's offset is its reading's."""
    truth = truth or (lambda t: 21.0 + 0.3 * math.sin((t - start).total_seconds() / 86400 * 2 * math.pi))
    offsets = offsets if offsets is not None else {CLIMATE: lambda t: 0.3, AIR: lambda t: 0.0,
                                                   PURIFIER: lambda t: 2.0}
    end = start + timedelta(days=days)
    times = [start + timedelta(minutes=step * k) for k in range(days * 24 * 60 // step)]
    pts: dict[str, list] = {e: [] for e in offsets if e != CLIMATE}
    pts |= {HUB.outdoor: [], VALVE: []}
    cloud_pts = []
    extra_pts: dict[str, list] = {e: [] for e in (extra or {})}
    climate: list[ClimateRecord] = []
    sources = sources or {}
    for t in times:
        for e, off in offsets.items():
            o = off(t)
            v = None if o is None else round(truth(t) + o, 2)
            if e == CLIMATE:
                climate.append(ClimateRecord(time=t, hvac_mode="heat", setpoint=setpoint(t),
                                             current_temperature=v,
                                             hvac_action="heating" if valve(t) > 0.5 else "idle",
                                             source=sources.get(t, ChangeSource.WALL)))
            else:
                pts[e].append((t, v))
        pts[HUB.outdoor].append((t, outdoor(t)))
        pts[VALVE].append((t, valve(t)))
        cloud_pts.append((t, cloud(t) * 100))
        for e, f in (extra or {}).items():
            extra_pts[e].append((t, f(t)))
    if CLIMATE not in offsets:
        climate = [ClimateRecord(time=t, hvac_mode="heat", setpoint=setpoint(t), current_temperature=None,
                                 source=sources.get(t, ChangeSource.WALL)) for t in times]
    series: dict[str, Series] = {e: make_series(p, end) for e, p in pts.items()}
    series |= {e: make_series(p, end) for e, p in extra_pts.items()}
    return RoomHistory(start=start, end=end, climate=tuple(climate), series=series,
                       attributes={HUB.weather: {"cloud_coverage": make_series(cloud_pts, end)}})
