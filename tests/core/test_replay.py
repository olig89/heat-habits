"""The replay tool on the synthetic cold snap (HH-09): outdoor falls 5 K, air stays flat."""

import csv
import filecmp
import importlib.util
import statistics
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"
COLD = FIXTURES / "snapshot_cold_snap"
REPORT = "too_cold:2026-11-19T00:00:2026-11-22T00:00"


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look their module up while the file runs
    spec.loader.exec_module(module)
    return module


replay = load(ROOT / "tools" / "replay.py", "replay_tool")


def test_cold_snap_fixture_is_reproducible(tmp_path):
    load(FIXTURES / "make_cold_snap.py", "make_cold_snap").main(tmp_path)
    cmp = filecmp.dircmp(COLD, tmp_path)
    assert sorted(cmp.left_list) == sorted(cmp.right_list)
    _, mismatch, errors = filecmp.cmpfiles(COLD, tmp_path, cmp.common_files, shallow=False)
    assert not mismatch and not errors, f"regenerate with tests/fixtures/make_cold_snap.py: {mismatch}"


def rows_of(out: Path) -> list[dict]:
    with (out / "replay.csv").open(encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def day_mean(rows, day: date, col: str, hours=range(24)) -> float:
    vals = [float(r[col]) for r in rows
            if datetime.fromisoformat(r["time"]).date() == day and datetime.fromisoformat(r["time"]).hour in hours]
    return statistics.fmean(vals)


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    plain, reported = tmp_path_factory.mktemp("plain"), tmp_path_factory.mktemp("reported")
    assert replay.main([str(COLD), "--out", str(plain)]) == 0
    assert replay.main([str(COLD), "--report", REPORT, "--out", str(reported)]) == 0
    return rows_of(plain), rows_of(reported), (reported / "replay.md").read_text(encoding="utf-8")


def test_feels_like_falls_and_the_suggestion_rises_with_no_report(runs):
    rows, _, _ = runs
    assert len(rows) == 7 * 24 and set(replay.COLUMNS) == set(rows[0])
    mild, cold = date(2026, 11, 17), date(2026, 11, 23)
    assert day_mean(rows, cold, "air") == day_mean(rows, mild, "air") == 22.0
    assert day_mean(rows, cold, "t_out") < day_mean(rows, mild, "t_out") - 4.5
    assert day_mean(rows, cold, "feels_like") < day_mean(rows, mild, "feels_like") - 0.05
    assert day_mean(rows, cold, "glass") < day_mean(rows, mild, "glass")
    assert day_mean(rows, cold, "suggestion_raw") > day_mean(rows, mild, "suggestion_raw") + 0.05
    assert all(r["lessons"] == "0" for r in rows)


def test_a_too_cold_report_raises_it_more_from_its_end_time(runs):
    plain, reported, md = runs
    before = [r for r in reported if datetime.fromisoformat(r["time"]) < datetime.fromisoformat(
        "2026-11-22T00:00:00+01:00")]
    assert before == plain[:len(before)]  # nothing changes before the report's end time
    cold = date(2026, 11, 23)
    day = range(7, 22)
    rise_plain = day_mean(plain, cold, "suggestion_raw", day)
    rise_reported = day_mean(reported, cold, "suggestion_raw", day)
    assert rise_reported > rise_plain + 0.2
    assert day_mean(reported, cold, "suggestion", day) > day_mean(plain, cold, "suggestion", day)
    noon = next(r for r in reported if r["time"].startswith("2026-11-23T12:00"))
    assert noon["explanation"].startswith(noon["suggestion"] + ": ") and "too cold" in noon["explanation"]
    assert f"to feel like {float(noon['preferred']):.1f}" in noon["explanation"]
    assert noon["explanation"].endswith(f"so the thermostat gets {noon['suggestion']}")
    night = next(r for r in reported if r["time"].startswith("2026-11-23T02:00"))
    assert "too cold" not in night["explanation"]  # the report covered 07:00-22:00 only
    assert "## Test bathroom" in md and "too_cold, Thu 19 Nov 00:00 to Sun 22 Nov 00:00" in md


def test_report_argument_parsing():
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Berlin")
    r = replay.parse_report("too_cold:2026-11-19T00:00:2026-11-22T23:30", "room", tz)
    assert r.start == datetime(2026, 11, 19, tzinfo=tz) and r.end == r.made_at == datetime(2026, 11, 22, 23, 30,
                                                                                        tzinfo=tz)
    r = replay.parse_report("just_right:2026-11-19:2026-11-20T06:00+00:00", "room", tz)
    assert r.start == datetime(2026, 11, 19, tzinfo=tz) and r.end.utcoffset().total_seconds() == 0
    for bad in ("freezing:2026-11-19:2026-11-20", "too_cold:2026-11-20", "too_cold:2026-11-20:2026-11-19"):
        with pytest.raises(Exception):
            replay.parse_report(bad, "room", tz)
