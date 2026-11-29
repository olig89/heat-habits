"""HH-17 regression: a "too cold" report over a past stretch, in a room whose occupancy sensor rarely triggers.

Case (synthetic, ``snapshot_report_stretch``): underfloor bathroom, air held at the 25.0 setpoint for
10 days, no manual changes, a too-cold report Wed 00:00 to Sat 14:00, made Sat 14:00. Before the fix only
the weekend 13:30/14:00 slots moved, by up to +1.1 K, and 15:00 not at all.
"""

import csv
import filecmp
import importlib.util
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"
SNAP = FIXTURES / "snapshot_report_stretch"
REPORT = "too_cold:2026-11-18T00:00:2026-11-21T14:00"
MADE = datetime.fromisoformat("2026-11-21T14:00:00+02:00")


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_fixture_is_reproducible(tmp_path):
    load(FIXTURES / "make_report_stretch.py", "make_report_stretch").main(tmp_path)
    cmp = filecmp.dircmp(SNAP, tmp_path)
    assert sorted(cmp.left_list) == sorted(cmp.right_list)
    _, mismatch, errors = filecmp.cmpfiles(SNAP, tmp_path, cmp.common_files, shallow=False)
    assert not mismatch and not errors, f"regenerate with tests/fixtures/make_report_stretch.py: {mismatch}"


@pytest.fixture(scope="module")
def pairs(tmp_path_factory):
    replay = load(ROOT / "tools" / "replay.py", "replay_tool_hh17")
    plain, reported = tmp_path_factory.mktemp("plain"), tmp_path_factory.mktemp("reported")
    replay.main([str(SNAP), "--out", str(plain)])
    replay.main([str(SNAP), "--report", REPORT, "--out", str(reported)])

    def rows(out):
        with (out / "replay.csv").open(encoding="utf-8") as fh:
            return list(csv.DictReader(fh))
    a, b = rows(plain), rows(reported)
    assert [x["time"] for x in a] == [x["time"] for x in b]
    return [(datetime.fromisoformat(x["time"]), x, y) for x, y in zip(a, b, strict=True)]


def delta(x, y, col):
    return float(y[col]) - float(x[col])


def test_nothing_moves_before_the_report_is_made(pairs):
    assert all(x == y for t, x, y in pairs if t < MADE)


def test_no_slot_moves_by_more_than_the_step(pairs):
    assert max(delta(x, y, "preferred") for _, x, y in pairs) <= 0.5 + 1e-9
    assert min(delta(x, y, "preferred") for _, x, y in pairs) >= -1e-9


def test_the_room_is_raised_broadly_on_both_day_types(pairs):
    after = [(t, x, y) for t, x, y in pairs if t >= MADE]
    day = [(t, x, y) for t, x, y in after if 7 <= t.hour < 22]
    assert {x["slot"].split()[0] for _, x, _ in day} == {"weekday", "weekend"}
    assert all(delta(x, y, "preferred") >= 0.35 for _, x, y in day)
    night = [(t, x, y) for t, x, y in after if 1 <= t.hour < 6]
    assert all(abs(delta(x, y, "preferred")) < 0.01 for _, x, y in night)


def test_saturday_afternoon_and_evening(pairs):
    sat = {t.hour: (x, y) for t, x, y in pairs if t.date().isoformat() == "2026-11-21" and 14 <= t.hour <= 22}
    for hour, (x, y) in sat.items():
        assert 0.35 <= delta(x, y, "preferred") <= 0.5, hour
        assert x["suggestion"] == "25.0" and y["suggestion"] == "25.5", hour
        assert "too cold" in y["explanation"]
        assert y["sun"] == ""  # no weather entity: no sun (HH-16)
