"""Open-Meteo sunshine: request URLs and response parsing, as pure functions (no I/O here).

Open-Meteo is free and needs no account. The HA layer fetches with HA's
aiohttp session (HH-18b), ``tools/replay.py --open-meteo`` with urllib; both
build the URL here and parse the JSON here into ``SunInputs``.

- Hourly ``direct_normal_irradiance``, ``diffuse_radiation`` (W/m², each the
  mean over the hour *before* its timestamp), ``cloud_cover`` (%, at the
  timestamp) and ``temperature_2m`` (°C, at the timestamp: the outdoor
  forecast, HH-31), times as Unix seconds in GMT.
- The forecast API gives up to ``MAX_PAST_DAYS`` past days; older periods
  come from the archive API (ERA5, a few days behind).
- Only the home's approximate location is sent: latitude and longitude
  rounded to 2 decimals (about 1 km).

Credit (shown wherever its data is used): ``CREDIT``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from .series import make_series
from .types import Series, SunInputs

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
CREDIT = "Weather data by Open-Meteo.com (CC BY 4.0)"
HOURLY = ("direct_normal_irradiance", "diffuse_radiation", "cloud_cover", "temperature_2m")
MAX_PAST_DAYS = 92
DEFAULT_FORECAST_DAYS = 2
HOUR = timedelta(hours=1)


def _base(latitude: float, longitude: float) -> dict[str, Any]:
    return {"latitude": f"{round(latitude, 2):.2f}", "longitude": f"{round(longitude, 2):.2f}",
            "hourly": ",".join(HOURLY), "timeformat": "unixtime", "timezone": "GMT"}


def forecast_url(latitude: float, longitude: float, *, past_days: int = MAX_PAST_DAYS,
                 forecast_days: int = DEFAULT_FORECAST_DAYS) -> str:
    """The forecast API: ``past_days`` (0-92) of history plus ``forecast_days`` ahead."""
    params = _base(latitude, longitude) | {"past_days": max(0, min(int(past_days), MAX_PAST_DAYS)),
                                           "forecast_days": max(1, int(forecast_days))}
    return f"{FORECAST_URL}?{urlencode(params)}"


def archive_url(latitude: float, longitude: float, start: date, end: date) -> str:
    """The archive API (any past period; the last few days aren't there yet)."""
    params = _base(latitude, longitude) | {"start_date": start.isoformat(), "end_date": end.isoformat()}
    return f"{ARCHIVE_URL}?{urlencode(params)}"


def url_for_period(latitude: float, longitude: float, start: datetime, end: datetime, *, today: date) -> str:
    """The URL that covers ``[start, end)``: the forecast API while the start is within
    ``MAX_PAST_DAYS`` of ``today``, else the archive API."""
    first = start.astimezone(UTC).date()
    back = (today - first).days + 1
    if back <= MAX_PAST_DAYS:
        ahead = max(1, (end.astimezone(UTC).date() - today).days + 1)
        return forecast_url(latitude, longitude, past_days=max(back, 0), forecast_days=ahead)
    return archive_url(latitude, longitude, first, (end - timedelta(microseconds=1)).astimezone(UTC).date())


def _num(v: Any) -> float | None:
    if v is None:
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(x) else x


def _times(hourly: Mapping[str, Any], offset: int) -> list[datetime]:
    out = []
    for t in hourly["time"]:
        if isinstance(t, (int, float)):
            out.append(datetime.fromtimestamp(t, UTC))
        else:  # ISO local time without an offset (timeformat=iso8601)
            out.append(datetime.fromisoformat(t).replace(tzinfo=UTC) - timedelta(seconds=offset))
    return out


def parse(data: Mapping[str, Any]) -> SunInputs:
    """An Open-Meteo hourly response as ``SunInputs`` (series end an hour after the last time)."""
    hourly = data["hourly"]
    times = _times(hourly, int(data.get("utc_offset_seconds") or 0))
    if not times:
        return SunInputs()
    end = times[-1] + HOUR

    def col(name: str) -> Sequence[Any]:
        values = hourly.get(name)
        if values is None or len(values) != len(times):
            raise ValueError(f"Open-Meteo response has no usable {name!r}")
        return values

    dni = make_series(((t - HOUR, _num(v)) for t, v in zip(times, col("direct_normal_irradiance"))), end)
    dhi = make_series(((t - HOUR, _num(v)) for t, v in zip(times, col("diffuse_radiation"))), end)
    cloud = make_series(((t - HOUR / 2, None if (c := _num(v)) is None else min(max(c / 100.0, 0.0), 1.0))
                         for t, v in zip(times, col("cloud_cover"))), end)
    # Outdoor temperature: instantaneous samples, every one kept (forecast.forecast_value interpolates).
    # Optional: a cache or recording from before HH-31 has none.
    t_out = Series()
    if hourly.get("temperature_2m") is not None:
        t_out = Series(points=tuple(zip(times, (_num(v) for v in col("temperature_2m")))), end=end)
    return SunInputs(dni=dni, dhi=dhi, cloud=cloud, source="open_meteo", t_out=t_out)


def merge(*inputs: SunInputs | None) -> SunInputs | None:
    """Several fetches as one (a later one wins where they overlap), e.g. a stored history plus
    today's fetch. None when given nothing."""
    parts = [x for x in inputs if x is not None]
    if not parts:
        return None

    def join(name: str, *, keep_repeats: bool = False) -> Series:
        pts: dict[datetime, float | None] = {}
        for p in parts:
            s: Series = getattr(p, name)
            if not s.points:
                continue
            first = s.points[0][0]
            pts = {t: v for t, v in pts.items() if t < first}  # the later fetch replaces from its start
            pts.update(dict(s.points))
            if s.end is not None:
                pts.setdefault(s.end, None)  # unknown after this fetch, until a later one starts
        ends = [getattr(p, name).end for p in parts if getattr(p, name).end is not None]
        end = max(ends) if ends else None
        if keep_repeats:  # samples to interpolate between: equal neighbours stay
            return Series(points=tuple(sorted(pts.items())), end=end)
        return make_series(pts.items(), end)

    return SunInputs(dni=join("dni"), dhi=join("dhi"), cloud=join("cloud"), source=parts[-1].source,
                     t_out=join("t_out", keep_repeats=True))
