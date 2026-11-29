"""Window walls (HH-23): corner rooms, the legacy single façade, and bounds."""

import csv
import filecmp
import importlib.util
import json
import sys
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from custom_components.heat_habits.core.blend import sun_at
from custom_components.heat_habits.core.comfort import GLASS_K, GLASS_VIEW_MAX, RADIANT_CLAMP, feels_like
from custom_components.heat_habits.core.conditions import conditions_at
from custom_components.heat_habits.core.sun import sun_on_facade
from custom_components.heat_habits.core.sunlight import compass_name, sunlight_at, window_walls
from custom_components.heat_habits.core.types import Compass, Conditions, GlassAmount, RoomConfig, SunInputs

from .synth import HUB, START, history, room

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"
CORNER = FIXTURES / "snapshot_corner"
DAY = START + timedelta(days=2)  # a Wednesday, clear sky in the synthetic history


def at(hh, mm=0):
    return DAY + timedelta(hours=hh, minutes=mm)


def corner(**kw):
    return room(facade=None, windows=((Compass.S, GlassAmount.HIGH), (Compass.W, GlassAmount.MEDIUM)), **kw)


def sun_part(fl):
    return next((p for p in fl.parts if p.code == "sun"), None)


def test_compass_and_walls():
    assert [c.bearing for c in Compass] == [0, 45, 90, 135, 180, 225, 270, 315]
    assert compass_name(225) == "south-west" and compass_name(359) == "north" and compass_name(200) == "south"
    assert window_walls(corner()) == ((180.0, GlassAmount.HIGH), (270.0, GlassAmount.MEDIUM))
    assert window_walls(room(facade=180.0, glass=GlassAmount.LOW)) == ((180.0, GlassAmount.LOW),)
    # HH-24: no windows and no legacy façade = no windows to speak of.
    assert window_walls(room(facade=None)) == ()
    assert window_walls(room(facade=None, glass=GlassAmount.HIGH, windows=())) == ()


def test_windows_load_from_room_json():
    r = RoomConfig.from_dict({"room_id": "r", "name": "R", "climate": "climate.r",
                              "windows": [["sw", "high"], ["e", "low"]]})
    assert r.windows == ((Compass.SW, GlassAmount.HIGH), (Compass.E, GlassAmount.LOW))
    assert RoomConfig.from_dict(json.loads(json.dumps(r.to_dict()))) == r
    assert RoomConfig.from_dict({"room_id": "r", "name": "R", "climate": "climate.r"}).windows == ()


def test_corner_room_gets_sun_on_both_sides_at_the_right_times():
    h, r = history(days=4, cloud=lambda t: 0.0), corner()
    morning, afternoon = sunlight_at(at(10), r, HUB, h), sunlight_at(at(15, 30), r, HUB, h)
    assert morning.walls[0] > 0.5 and morning.walls[1] == 0.0          # sun in the south-east: south wall only
    assert afternoon.walls[1] > 0.2 and afternoon.walls[1] > afternoon.walls[0] * 0.5  # west wall in the afternoon
    assert sun_at(at(15, 30), r, HUB, h) == pytest.approx(min(sum(afternoon.walls), 1.0))  # combined (roles 2, 3)
    fl = feels_like(conditions_at(at(10), room=r, hub=HUB, history=h, t_room=21.0), r)
    assert sun_part(fl).text.startswith("sun through the south windows feels")
    fl = feels_like(conditions_at(at(15, 30), room=r, hub=HUB, history=h, t_room=21.0), r)
    assert sun_part(fl).text.startswith("sun through the south and west windows feels")
    # Open-Meteo walls the same way.
    end = h.end

    def s(v):
        from custom_components.heat_habits.core.series import make_series
        return make_series([(h.start, v)], end)
    om = replace(h, sun=SunInputs(dni=s(600.0), dhi=s(60.0), cloud=s(0.1)))
    lit = sunlight_at(at(10), r, replace(HUB, weather=None), om)
    assert lit.source == "open_meteo" and lit.walls[0] > lit.walls[1] > 0  # west still gets sky diffuse


def test_single_facade_room_is_unchanged():
    h = history(days=4, cloud=lambda t: 0.3)
    legacy = room(facade=180.0, glass=GlassAmount.HIGH)
    walls = room(facade=None, glass=GlassAmount.MEDIUM, windows=((Compass.S, GlassAmount.HIGH),))
    for t in (at(9), at(12), at(15), at(22)):
        light = sunlight_at(t, legacy, HUB, h)
        assert light.value == pytest.approx(sun_on_facade(light.elevation, light.azimuth, 180.0, 0.3))
        assert sun_at(t, walls, HUB, h) == pytest.approx(light.value)
        a = feels_like(conditions_at(t, room=legacy, hub=HUB, history=h, t_room=21.0), legacy)
        b = feels_like(conditions_at(t, room=walls, hub=HUB, history=h, t_room=21.0), walls)
        assert a.correction == b.correction and a.value == b.value
    # The glass term for one wall is what it always was.
    c = Conditions(time=START, t_room=21.0, t_out=-20.0)
    glass = next(p.delta for p in feels_like(c, legacy).parts if p.code == "glass")
    assert glass == pytest.approx(-0.5 * 0.35 * GLASS_K * 41.0, abs=1e-3)


def test_lots_of_windows_stay_bounded():
    many = room(facade=None, windows=tuple((d, GlassAmount.HIGH) for d in Compass))
    c = Conditions(time=START, t_room=21.0, t_out=-20.0)
    fl = feels_like(c, many)
    glass = next(p.delta for p in fl.parts if p.code == "glass")
    assert glass == pytest.approx(-0.5 * GLASS_VIEW_MAX * GLASS_K * 41.0, abs=1e-3)
    assert fl.correction >= -RADIANT_CLAMP - 1e-9
    assert feels_like(replace(c, t_out=-60.0), many).correction >= -RADIANT_CLAMP - 1e-9
    sunny = replace(c, t_out=20.0, sun_on_facade=1.0, sun_walls=(1.0,) * 8)
    assert feels_like(sunny, many).correction <= RADIANT_CLAMP + 1e-9
    # The sun term itself is capped at one wall of full sun through lots of glass.
    one = room(facade=None, windows=((Compass.S, GlassAmount.HIGH),))
    s_many = sun_part(feels_like(replace(sunny, t_out=21.0), many)).delta
    s_one = sun_part(feels_like(replace(sunny, t_out=21.0, sun_walls=(1.0,)), one)).delta
    assert s_many == pytest.approx(s_one)


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_corner_fixture_is_reproducible(tmp_path):
    _load(FIXTURES / "make_corner_room.py", "make_corner_room").main(tmp_path)
    cmp = filecmp.dircmp(CORNER, tmp_path)
    assert sorted(cmp.left_list) == sorted(cmp.right_list)
    _, mismatch, errors = filecmp.cmpfiles(CORNER, tmp_path, cmp.common_files, shallow=False)
    assert not mismatch and not errors, f"regenerate with tests/fixtures/make_corner_room.py: {mismatch}"


def test_replay_of_the_corner_room(tmp_path):
    replay = _load(ROOT / "tools" / "replay.py", "replay_tool_corner")
    assert replay.main([str(CORNER), "--out", str(tmp_path)]) == 0
    with (tmp_path / "replay.csv").open(encoding="utf-8") as fh:
        rows = {r["time"][:13]: r for r in csv.DictReader(fh)}
    assert "sun through the south windows" in rows["2026-11-18T10"]["reasons"]
    assert "sun through the south and west windows" in rows["2026-11-18T15"]["reasons"]
    assert rows["2026-11-18T20"]["sun"] == ""
