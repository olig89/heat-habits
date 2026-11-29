"""Snapshot format: the synthetic fixture loads, round-trips, and is reproducible from its generator."""

import filecmp
import importlib.util
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from custom_components.heat_habits.core import series as S
from custom_components.heat_habits.core.slots import slot_of
from custom_components.heat_habits.core.snapshot import (
    build_snapshot,
    climate_record,
    load_snapshot,
    write_snapshot,
)
from custom_components.heat_habits.core.types import (
    ChangeSource,
    DayType,
    Feeling,
    HeatingType,
    HubConfig,
    RoomConfig,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
BASIC = FIXTURES / "snapshot_basic"
TZ = ZoneInfo("Europe/Berlin")


@pytest.fixture(scope="module")
def snap():
    return load_snapshot(BASIC)


def test_fixture_loads(snap):
    assert snap.hub.tz == "Europe/Berlin" and snap.hub.outdoor == "sensor.test_outdoor_temperature"
    room = snap.room("test_room")
    assert room.heating_type is HeatingType.SCREED_UNDERFLOOR and room.facade == 180.0
    assert snap.start == datetime(2026, 11, 16, tzinfo=TZ)
    assert snap.end - snap.start == timedelta(days=7)
    (report,) = snap.reports
    assert report.feeling is Feeling.TOO_COLD and report.made_at == report.end


def test_room_history_has_the_rooms_and_hubs_entities(snap):
    h = snap.room_history("test_room")
    assert set(h.series) == {
        "sensor.test_room_air_temperature", "sensor.test_room_purifier_temperature",
        "sensor.test_room_humidity", "cover.test_room_blind", "binary_sensor.test_room_valve",
        "binary_sensor.test_room_occupancy", "sensor.test_outdoor_temperature",
        "sensor.test_flow_temperature", "weather.test_home"}
    assert h.attributes["cover.test_room_blind"]["current_position"].points[0][1] in (0.0, 100.0)
    assert S.value_at(h.attributes["weather.test_home"]["cloud_coverage"], snap.start) == 90.0
    assert S.value_at(h.series["weather.test_home"], snap.start) is None  # a condition string, not a number
    assert set(h.neighbours) == {"hall"}
    assert 19.0 <= S.mean(h.neighbours["hall"], snap.start, snap.end) <= 20.0
    assert all(s.end == snap.end for s in h.series.values())


def test_fixture_sensors_and_valve(snap):
    h = snap.room_history("test_room")
    day = (snap.start, snap.start + timedelta(days=1))
    air = S.mean(h.series["sensor.test_room_air_temperature"], *day)
    purifier = S.mean(h.series["sensor.test_room_purifier_temperature"], *day)
    thermostat = S.mean(S.climate_series(h.climate, "current_temperature", snap.end), *day)
    assert purifier - air == pytest.approx(2.0, abs=0.1)
    assert thermostat - air == pytest.approx(0.3, abs=0.1)
    valve = S.heating_series(snap.room("test_room"), h)
    assert 0.05 < S.duty(valve, *day) < 0.6
    assert len(valve.points) > 500  # pulses, not a smooth signal


def test_fixture_changes_after_the_restart_filter(snap):
    changes = S.setpoint_changes(snap.room_history("test_room").climate)
    got = [(c.time.astimezone(TZ).strftime("%a %H:%M"), c.old, c.new, c.source) for c in changes]
    assert got == [
        ("Tue 07:00", 21.0, 22.0, ChangeSource.APP),
        ("Tue 22:00", 22.0, 21.0, ChangeSource.APP),
        ("Wed 18:00", 21.0, 23.0, ChangeSource.WALL),
        ("Wed 18:10", 23.0, 21.0, ChangeSource.WALL),
        ("Fri 06:00", 21.0, 19.0, ChangeSource.AUTOMATION),
        ("Fri 08:00", 19.0, 21.0, ChangeSource.AUTOMATION),
        ("Sat 09:00", 21.0, 21.5, ChangeSource.UNKNOWN),
        ("Sun 20:00", 21.5, 22.0, ChangeSource.WALL),
    ]
    assert changes[0].user_id == "user-a"
    # The Thursday 03:00 restart is in the records but makes no change.
    climate = snap.room_history("test_room").climate
    assert any(r.hvac_mode is None for r in climate)


def test_fixture_is_reproducible(tmp_path):
    spec = importlib.util.spec_from_file_location("make_fixture", FIXTURES / "make_fixture.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.main(tmp_path)
    cmp = filecmp.dircmp(BASIC, tmp_path)
    assert sorted(cmp.left_list) == sorted(cmp.right_list)
    _, mismatch, errors = filecmp.cmpfiles(BASIC, tmp_path, cmp.common_files, shallow=False)
    assert not mismatch and not errors, f"regenerate with tests/fixtures/make_fixture.py: {mismatch}"


def test_write_then_load_round_trips(tmp_path):
    hub = HubConfig(latitude=1.0, longitude=2.0, tz="UTC", outdoor="sensor.out")
    room = RoomConfig(room_id="r", name="R", climate="climate.r", temperature_sources=("sensor.t",))
    t0 = datetime(2026, 1, 5, tzinfo=ZoneInfo("UTC"))
    rows = {
        "sensor.out": [{"time": t0, "state": "1.5"}],
        "sensor.t": [{"time": t0, "state": "20.0"}, {"time": t0 + timedelta(hours=1), "state": "unavailable"}],
        "climate.r": [{"time": t0, "state": "heat", "setpoint": 21, "current_temperature": 20.5,
                       "hvac_action": "heating", "context": "app", "user_id": "u"}],
    }
    built = build_snapshot(hub, [room], rows, end=t0 + timedelta(hours=2))
    loaded = load_snapshot(write_snapshot(tmp_path / "s", hub=hub, rooms=[room], rows=rows,
                                          end=t0 + timedelta(hours=2)))
    assert loaded == built
    assert loaded.start == t0
    (r,) = loaded.climate["climate.r"]
    assert (r.hvac_mode, r.setpoint, r.source, r.user_id) == ("heat", 21.0, ChangeSource.APP, "u")


def test_missing_csv_is_a_clear_error(tmp_path):
    hub = HubConfig(latitude=1.0, longitude=2.0, tz="UTC", outdoor="sensor.out")
    room = RoomConfig(room_id="r", name="R", climate="climate.r", humidity="sensor.rh")
    t0 = datetime(2026, 1, 5, tzinfo=ZoneInfo("UTC"))
    write_snapshot(tmp_path, hub=hub, rooms=[room], rows={"sensor.out": [{"time": t0, "state": "1"}],
                                                          "climate.r": [{"time": t0, "state": "heat"}]})
    with pytest.raises(ValueError, match="sensor.rh"):
        load_snapshot(tmp_path)


def test_climate_rows():
    t = "2026-01-05T07:00:00+00:00"
    gone = climate_record({"time": t, "state": "unavailable", "hvac_mode": "heat", "setpoint": "21"})
    assert gone.hvac_mode is None
    plain = climate_record({"time": t, "state": "heat", "setpoint": "21.5", "context": "bogus"})
    assert (plain.hvac_mode, plain.setpoint, plain.source, plain.hvac_action) == (
        "heat", 21.5, ChangeSource.UNKNOWN, None)
    with pytest.raises(ValueError):
        climate_record({"time": "2026-01-05T07:00:00", "state": "heat"})


def test_slots_follow_the_local_wall_clock():
    s = slot_of(datetime(2026, 11, 17, 6, 10, tzinfo=ZoneInfo("UTC")), "Europe/Berlin")  # 07:10 local
    assert (s.day_type, s.index, s.label) == (DayType.WEEKDAY, 14, "weekday 07:00")
    assert slot_of(datetime(2026, 11, 21, 12, 0, tzinfo=TZ), TZ).day_type is DayType.WEEKEND
    # Autumn DST: 02:30 happens twice, both in slot 5.
    first = datetime(2026, 10, 25, 0, 30, tzinfo=ZoneInfo("UTC"))  # 02:30 CEST
    second = first + timedelta(hours=1)                              # 02:30 CET
    assert slot_of(first, TZ) == slot_of(second, TZ)
    with pytest.raises(ValueError):
        slot_of(datetime(2026, 1, 1), TZ)
