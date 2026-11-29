"""Outdoor temperature forecast for planning ahead (HH-31).

The forecast comes with the Open-Meteo sunshine (``SunInputs.t_out``,
hourly, instantaneous at each point). A forecast is often a degree or two off
the house's own outdoor sensor, so the planner uses it with a **bias offset**:
``measured_now - forecast_now`` added at ``now``, fading linearly to nothing
over ``FORECAST_FADE``. Where there is no forecast, the outdoor temperature
is held at the measured value.
"""

from __future__ import annotations

from bisect import bisect_right
from datetime import datetime, timedelta

from .series import QUARTER
from .types import Series, SunInputs

FORECAST_FADE = timedelta(hours=6)


def forecast_value(series: Series, t: datetime) -> float | None:
    """Linear interpolation between a forecast series' points (instantaneous samples).

    None before the first point, at or after ``series.end``, past the last point when the
    series has no end, or next to an unknown point. Exactly at a point, its value.
    """
    pts = series.points
    if not pts or t < pts[0][0] or (series.end is not None and t >= series.end):
        return None
    i = bisect_right(pts, t, key=lambda p: p[0]) - 1
    t0, v0 = pts[i]
    if t == t0 or i + 1 == len(pts):
        return v0 if (t == t0 or series.end is not None) else None
    t1, v1 = pts[i + 1]
    if v0 is None or v1 is None:
        return None
    return v0 + (v1 - v0) * ((t - t0) / (t1 - t0))


def outdoor_forecast(inputs: SunInputs | None, t: datetime, *, now: datetime,
                     measured_now: float | None) -> float | None:
    """Forecast outdoor temperature at ``t``, offset by ``measured_now - forecast(now)``; the offset
    fades linearly to 0 over ``FORECAST_FADE`` after ``now``. None when there is no forecast at ``t``."""
    if inputs is None:
        return None
    f = forecast_value(inputs.t_out, t)
    if f is None or measured_now is None:
        return f
    f_now = forecast_value(inputs.t_out, now)
    if f_now is None:
        return f
    weight = max(0.0, 1.0 - max(t - now, timedelta(0)) / FORECAST_FADE)
    return f + (measured_now - f_now) * weight


def outdoor_path(inputs: SunInputs | None, *, now: datetime, steps: int, measured_now: float | None,
                 step: timedelta = QUARTER) -> list[tuple[datetime, float | None]]:
    """``outdoor_forecast`` at ``now``, ``now + step``, ... (``steps`` values); held at
    ``measured_now`` where there is no forecast."""
    out = []
    for k in range(steps):
        t = now + k * step
        v = outdoor_forecast(inputs, t, now=now, measured_now=measured_now)
        out.append((t, measured_now if v is None else v))
    return out
