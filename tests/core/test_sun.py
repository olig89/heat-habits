"""Sun position (NOAA) and sun on a façade."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from custom_components.heat_habits.core.sun import sun_on_facade, sun_position

UTC = ZoneInfo("UTC")


def test_solar_noon_elevation_matches_declination():
    # 50° N, 10° E: solar noon is near 11:20 UTC; elevation = 90 - lat + declination.
    e, a = sun_position(datetime(2026, 6, 21, 11, 20, tzinfo=UTC), 50.0, 10.0)
    assert e == pytest.approx(63.4, abs=0.3) and a == pytest.approx(180, abs=3)
    e, a = sun_position(datetime(2026, 12, 21, 11, 30, tzinfo=UTC), 50.0, 10.0)
    assert e == pytest.approx(16.6, abs=0.3) and a == pytest.approx(180, abs=3)
    e, _ = sun_position(datetime(2026, 3, 20, 11, 30, tzinfo=UTC), 50.0, 10.0)
    assert e == pytest.approx(40.0, abs=0.5)


def test_east_in_the_morning_west_in_the_evening_down_at_night():
    e, a = sun_position(datetime(2026, 6, 21, 6, 0, tzinfo=UTC), 50.0, 10.0)
    assert e > 0 and 60 < a < 120
    e, a = sun_position(datetime(2026, 6, 21, 17, 0, tzinfo=UTC), 50.0, 10.0)
    assert e > 0 and 240 < a < 300
    e, _ = sun_position(datetime(2026, 6, 21, 23, 0, tzinfo=UTC), 50.0, 10.0)
    assert e < 0
    # Southern hemisphere: the noon sun is in the north.
    _, a = sun_position(datetime(2026, 6, 21, 2, 0, tzinfo=UTC), -33.9, 151.2)
    assert a < 30 or a > 330


def test_naive_time_is_refused():
    with pytest.raises(ValueError):
        sun_position(datetime(2026, 6, 21, 12, 0), 50.0, 10.0)


def test_sun_on_facade():
    assert sun_on_facade(20.0, 180.0, None) == 0.0          # no façade
    assert sun_on_facade(-1.0, 180.0, 180.0) == 0.0         # sun down
    assert sun_on_facade(20.0, 0.0, 180.0) == 0.0           # behind the façade
    assert sun_on_facade(20.0, 271.0, 180.0) == 0.0         # 91° off
    full = sun_on_facade(20.0, 180.0, 180.0)
    assert 0.8 < full <= 1.0
    assert 0 < sun_on_facade(20.0, 240.0, 180.0) < full     # oblique
    assert sun_on_facade(20.0, 180.0, 180.0, cloud=1.0) == 0.0
    assert sun_on_facade(20.0, 180.0, 180.0, cloud=0.5) == pytest.approx(full / 2)
    assert sun_on_facade(85.0, 180.0, 180.0) < 0.2          # high summer sun grazes a wall
    # Bearings wrap around north.
    assert sun_on_facade(20.0, 10.0, 350.0) == pytest.approx(sun_on_facade(20.0, 200.0, 180.0))
