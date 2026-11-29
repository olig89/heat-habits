"""Outdoor forecast inputs (HH-31): temperature_2m parsed, merged, interpolated, bias-offset."""

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.heat_habits.core.forecast import (
    FORECAST_FADE,
    forecast_value,
    outdoor_forecast,
    outdoor_path,
)
from custom_components.heat_habits.core.open_meteo import HOURLY, merge, parse
from custom_components.heat_habits.core.types import Series, SunInputs

T0 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
H = timedelta(hours=1)


def response(temps, start=T0):
    n = len(temps)
    return {"utc_offset_seconds": 0,
            "hourly": {"time": [int((start + k * H).timestamp()) for k in range(n)],
                       "direct_normal_irradiance": [0.0] * n, "diffuse_radiation": [0.0] * n,
                       "cloud_cover": [50] * n, "temperature_2m": temps}}


def test_temperature_2m_is_requested_and_parsed_with_every_sample():
    assert "temperature_2m" in HOURLY
    sun = parse(response([1.0, 1.0, 3.0, None, 5.0]))
    assert sun.t_out.points == ((T0, 1.0), (T0 + H, 1.0), (T0 + 2 * H, 3.0), (T0 + 3 * H, None), (T0 + 4 * H, 5.0))
    assert sun.t_out.end == T0 + 5 * H
    # An older cache without it still parses.
    old = response([1.0])
    del old["hourly"]["temperature_2m"]
    assert parse(old).t_out == Series()
    assert SunInputs.from_dict(sun.to_dict()) == sun


def test_merge_keeps_the_forecast_and_lets_the_later_fetch_win():
    a, b = parse(response([1.0, 1.0, 1.0, 1.0])), parse(response([2.0, 2.0, 2.0], start=T0 + 2 * H))
    m = merge(a, b)
    assert m.t_out.points[:5] == ((T0, 1.0), (T0 + H, 1.0), (T0 + 2 * H, 2.0), (T0 + 3 * H, 2.0), (T0 + 4 * H, 2.0))
    assert m.t_out.end == T0 + 5 * H


def test_forecast_value_interpolates():
    s = parse(response([0.0, 4.0, None, 2.0])).t_out
    assert forecast_value(s, T0) == 0.0
    assert forecast_value(s, T0 + H / 4) == pytest.approx(1.0)
    assert forecast_value(s, T0 + H) == 4.0
    assert forecast_value(s, T0 + 1.5 * H) is None         # next to an unknown sample
    assert forecast_value(s, T0 + 3.5 * H) == 2.0           # held after the last sample, until the end
    assert forecast_value(s, T0 + 4 * H) is None and forecast_value(s, T0 - H) is None
    assert forecast_value(Series(), T0) is None


def test_bias_offset_fades_over_six_hours():
    sun = parse(response([0.0] * 13))  # forecast 0 °C all along
    now = T0 + 2 * H
    assert outdoor_forecast(sun, now, now=now, measured_now=3.0) == pytest.approx(3.0)
    assert outdoor_forecast(sun, now + 3 * H, now=now, measured_now=3.0) == pytest.approx(1.5)
    assert outdoor_forecast(sun, now + FORECAST_FADE, now=now, measured_now=3.0) == pytest.approx(0.0)
    assert outdoor_forecast(sun, now + 8 * H, now=now, measured_now=3.0) == pytest.approx(0.0)
    assert outdoor_forecast(sun, now + 3 * H, now=now, measured_now=None) == 0.0
    assert outdoor_forecast(None, now, now=now, measured_now=3.0) is None
    # A forecast trend is kept under the offset: falling 1 K/h, the sensor 2 K above it now.
    falling = parse(response([10.0 - k for k in range(13)]))
    assert outdoor_forecast(falling, now + 3 * H, now=now, measured_now=10.0) == pytest.approx(5.0 + 1.0)


def test_outdoor_path_holds_the_measured_value_without_a_forecast():
    sun = parse(response([0.0] * 3))
    now = T0 + H
    path = outdoor_path(sun, now=now, steps=12, measured_now=2.0)
    assert [t for t, _ in path] == [now + k * timedelta(minutes=15) for k in range(12)]
    assert path[0][1] == pytest.approx(2.0) and path[4][1] == pytest.approx(2.0 * (1 - 1 / 6))
    assert path[-1][1] == pytest.approx(2.0)  # past the forecast's end: held at the sensor
    assert all(v == 2.0 for _, v in outdoor_path(None, now=now, steps=3, measured_now=2.0))
