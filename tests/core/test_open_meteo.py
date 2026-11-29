"""Open-Meteo sunshine (HH-18a): URLs, parsing a recorded response, façade irradiance, sun precedence,
and replay's --open-meteo cache. No network: the recorded response is tests/fixtures/open_meteo/basic.json."""

import importlib.util
import json
import shutil
import sys
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from custom_components.heat_habits.core.comfort import feels_like
from custom_components.heat_habits.core.conditions import conditions_at
from custom_components.heat_habits.core.open_meteo import (
    ARCHIVE_URL,
    CREDIT,
    FORECAST_URL,
    archive_url,
    forecast_url,
    merge,
    parse,
    url_for_period,
)
from custom_components.heat_habits.core.series import make_series, value_at
from custom_components.heat_habits.core.sunlight import FULL_SUN_W, facade_irradiance, sunlight_at
from custom_components.heat_habits.core.types import GlassAmount, Series, SunInputs

from .synth import HUB, START, history, room

ROOT = Path(__file__).resolve().parents[2]
RECORDED = ROOT / "tests" / "fixtures" / "open_meteo" / "basic.json"


def query(url):
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}", {k: v[0] for k, v in parse_qs(parts.query).items()}


def test_forecast_url():
    base, q = query(forecast_url(59.43712, 24.75361, past_days=120, forecast_days=2))
    assert base == FORECAST_URL
    assert q == {"latitude": "59.44", "longitude": "24.75", "timeformat": "unixtime", "timezone": "GMT",
                 "hourly": "direct_normal_irradiance,diffuse_radiation,cloud_cover,temperature_2m",
                 "past_days": "92", "forecast_days": "2"}


def test_url_for_period_picks_forecast_or_archive():
    start = datetime(2026, 11, 16, tzinfo=UTC)
    _, q = query(url_for_period(50.0, 10.0, start, start + timedelta(days=7), today=date(2026, 11, 29)))
    assert q["past_days"] == "14" and q["forecast_days"] == "1"
    base, q = query(url_for_period(50.0, 10.0, start, start + timedelta(days=7), today=date(2027, 3, 1)))
    assert base == ARCHIVE_URL and q["start_date"] == "2026-11-16" and q["end_date"] == "2026-11-22"
    assert "past_days" not in q
    assert archive_url(50.0, 10.0, date(2026, 1, 1), date(2026, 1, 2)).startswith(ARCHIVE_URL + "?")


@pytest.fixture(scope="module")
def recorded():
    return json.loads(RECORDED.read_text(encoding="utf-8"))


def test_parse_recorded_response(recorded):
    sun = parse(recorded)
    times = recorded["hourly"]["time"]
    first = datetime.fromtimestamp(times[0], UTC)
    # Radiation is the mean over the hour before its timestamp: it holds from an hour earlier.
    assert sun.dni.points[0][0] == first - timedelta(hours=1)
    assert sun.dni.end == sun.dhi.end == sun.cloud.end == datetime.fromtimestamp(times[-1], UTC) + timedelta(hours=1)
    assert sun.source == "open_meteo"
    assert all(v is None or 0.0 <= v <= 1.0 for _, v in sun.cloud.points)
    assert max(v or 0 for _, v in sun.dni.points) > 200  # some sunshine in a fortnight
    night = datetime(2026, 11, 18, 1, 0, tzinfo=UTC)
    assert value_at(sun.dni, night) == 0.0 and value_at(sun.dhi, night) == 0.0
    # The recording covers snapshot_basic's period (16-23 Nov 2026).
    assert first <= datetime(2026, 11, 15, 23, tzinfo=UTC) and sun.dni.end >= datetime(2026, 11, 23, tzinfo=UTC)


def test_parse_iso_times_nulls_and_bad_columns():
    data = {"utc_offset_seconds": 3600,
            "hourly": {"time": ["2026-11-16T12:00", "2026-11-16T13:00"], "direct_normal_irradiance": [500, None],
                       "diffuse_radiation": [80.0, 70.0], "cloud_cover": [20, 150]}}
    sun = parse(data)
    t0 = datetime(2026, 11, 16, 11, tzinfo=UTC)  # 12:00 at +01:00
    assert sun.dni.points == ((t0 - timedelta(hours=1), 500.0), (t0, None))
    assert value_at(sun.cloud, t0) == 0.2 and value_at(sun.cloud, t0 + timedelta(hours=1)) == 1.0
    with pytest.raises(ValueError):
        parse({"hourly": {"time": [1], "direct_normal_irradiance": [1]}})
    assert parse({"hourly": {"time": []}}) == SunInputs()


def test_merge_later_fetch_wins_and_gaps_stay_unknown():
    t = datetime(2026, 11, 16, tzinfo=UTC)
    h = timedelta(hours=1)

    def inputs(start, n, v):
        s = make_series([(start + k * h, v) for k in range(n)], start + n * h)
        return SunInputs(dni=s, dhi=s, cloud=s)
    a, b, c = inputs(t, 10, 1.0), inputs(t + 5 * h, 10, 2.0), inputs(t + 20 * h, 2, 3.0)
    m = merge(a, b, None, c)
    assert value_at(m.dni, t + 4 * h) == 1.0 and value_at(m.dni, t + 5 * h) == 2.0
    assert value_at(m.dni, t + 16 * h) is None and value_at(m.dni, t + 21 * h) == 3.0
    assert m.dni.end == t + 22 * h and merge() is None


def test_facade_irradiance():
    south = facade_irradiance(20.0, 180.0, 180.0, 700.0, 50.0)
    north = facade_irradiance(20.0, 180.0, 0.0, 700.0, 50.0)
    assert 650 < south < 760 and south / FULL_SUN_W > 0.8
    assert north == pytest.approx(25 + 0.1 * (700 * 0.342 + 50), abs=0.5)  # sky diffuse and ground only
    assert facade_irradiance(-5.0, 180.0, 180.0, 0.0, 0.0) == 0.0
    assert facade_irradiance(20.0, 180.0, 180.0, 0.0, 100.0) == pytest.approx(50 + 10)  # overcast


def _sun(dni, dhi, cloud, h):
    def s(v):
        return make_series([(h.start, v)], h.end)
    return SunInputs(dni=s(dni), dhi=s(dhi), cloud=s(cloud))


def test_precedence_lux_then_open_meteo_then_weather_then_none():
    lux = "sensor.window_lux"
    noon = START + timedelta(days=2, hours=12)
    h = history(cloud=lambda t: 0.0, extra={lux: lambda t: 25500.0})
    r_lux, r = room(lux=lux), room()
    om = replace(h, sun=_sun(700.0, 50.0, 0.1, h))
    s = sunlight_at(noon, r_lux, HUB, om)
    assert s.source == "lux" and s.value == pytest.approx(0.5) and s.cloud == pytest.approx(0.1)
    s = sunlight_at(noon, r, HUB, om)
    assert s.source == "open_meteo" and s.value > 0.8
    # Open-Meteo overcast beats the weather entity's clear sky.
    s = sunlight_at(noon, r, HUB, replace(h, sun=_sun(0.0, 90.0, 1.0, h)))
    assert s.source == "open_meteo" and s.value < 0.1 and s.cloud == 1.0
    # Outside the fetched hours: the weather entity, then none.
    gap = replace(h, sun=SunInputs(dni=Series(), dhi=Series(), cloud=Series()))
    assert sunlight_at(noon, r, HUB, gap).source == "weather"
    assert sunlight_at(noon, r, replace(HUB, weather=None), gap).source == "none"
    assert sunlight_at(noon, r_lux, HUB, replace(h, series={**h.series, lux: Series()})).source == "weather"


def test_feels_like_names_the_sun_source():
    r = room(glass=GlassAmount.HIGH)
    noon = START + timedelta(days=2, hours=12)
    h = history(cloud=lambda t: 0.0)
    om = replace(h, sun=_sun(700.0, 50.0, 0.1, h))
    c = conditions_at(noon, room=r, hub=replace(HUB, weather=None), history=om, t_room=21.0)
    assert c.sun_source == "open_meteo" and c.cloud == pytest.approx(0.1)
    text = next(p.text for p in feels_like(c, r).parts if p.code == "sun")
    assert text.endswith("(sunshine from Open-Meteo)")
    c = conditions_at(noon, room=r, hub=HUB, history=h, t_room=21.0)
    assert c.sun_source == "weather"
    assert next(p.text for p in feels_like(c, r).parts if p.code == "sun").endswith("(the weather entity's cloud cover)")


# --- replay --open-meteo -------------------------------------------------------------------


def _replay():
    spec = importlib.util.spec_from_file_location("replay_tool_om", ROOT / "tools" / "replay.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["replay_tool_om"] = module
    spec.loader.exec_module(module)
    return module


def test_replay_fetches_once_then_uses_the_cache(tmp_path, recorded, monkeypatch):
    replay = _replay()
    snap = tmp_path / "snap"
    shutil.copytree(ROOT / "tests" / "fixtures" / "snapshot_basic", snap)
    urls = []

    def fake_fetch(url):
        urls.append(url)
        return recorded
    monkeypatch.setattr(replay, "fetch_json", fake_fetch)
    assert replay.main([str(snap), "--open-meteo", "--out", str(tmp_path / "a")]) == 0
    assert len(urls) == 1 and urls[0].startswith(FORECAST_URL) and "latitude=50.00" in urls[0]
    assert json.loads((snap / "open_meteo.json").read_text(encoding="utf-8")) == recorded

    def no_fetch(url):
        raise AssertionError("refetched")
    monkeypatch.setattr(replay, "fetch_json", no_fetch)
    assert replay.main([str(snap), "--open-meteo", "--out", str(tmp_path / "b")]) == 0
    a = (tmp_path / "a" / "replay.csv").read_text(encoding="utf-8")
    assert a == (tmp_path / "b" / "replay.csv").read_text(encoding="utf-8")
    rows = a.splitlines()
    col = rows[0].split(",").index("sun_source")
    assert {r.split(",")[col] for r in rows[1:]} == {"open_meteo"}
    md = (tmp_path / "b" / "replay.md").read_text(encoding="utf-8")
    assert CREDIT in md and "Sun from: Open-Meteo" in md
    # Without the flag the weather entity is used as before.
    assert replay.main([str(snap), "--out", str(tmp_path / "c")]) == 0
    assert "Sun from: the weather entity's cloud cover" in (tmp_path / "c" / "replay.md").read_text(encoding="utf-8")
