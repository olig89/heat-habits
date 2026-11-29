"""tools/replay.py --auto (HH-35) on the synthetic fixture: calm and limits, open loop."""

import csv
import importlib.util
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from custom_components.heat_habits.core.auto import WriteRecord
from custom_components.heat_habits.core.series import setpoint_changes
from custom_components.heat_habits.core.types import ChangeSource, ClimateRecord

ROOT = Path(__file__).resolve().parents[2]
BASIC = ROOT / "tests" / "fixtures" / "snapshot_basic"


def load():
    spec = importlib.util.spec_from_file_location("replay_tool_auto", ROOT / "tools" / "replay.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["replay_tool_auto"] = module
    spec.loader.exec_module(module)
    return module


replay = load()


@pytest.fixture(scope="module")
def out(tmp_path_factory):
    folder = tmp_path_factory.mktemp("auto")
    assert replay.main([str(BASIC), "--auto", "--out", str(folder)]) == 0
    with (folder / "auto.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    return rows, (folder / "auto.md").read_text(encoding="utf-8")


def test_decides_every_15_minutes_after_the_warm_up(out):
    rows, _ = out
    assert len(rows) == 6 * 96 and set(replay.AUTO_COLUMNS) == set(rows[0])
    times = [datetime.fromisoformat(r["time"]) for r in rows]
    assert all(b - a == timedelta(minutes=15) for a, b in zip(times, times[1:], strict=False))
    assert {r["action"] for r in rows} <= {"write", "hold", "none"}
    assert all(r["plan_setpoint"] for r in rows)  # always a plan (for the graph)


def test_limits_hold(out):
    rows, md = out
    writes = [r for r in rows if r["action"] == "write"]
    assert writes
    per_day: dict = {}
    last = None
    for r in writes:
        t = datetime.fromisoformat(r["time"])
        assert abs(float(r["written"]) - float(r["setpoint"])) <= 0.5 + 1e-9
        assert 16.0 <= float(r["written"]) <= 26.0 and r["reasons"]
        assert last is None or t - last >= timedelta(minutes=15)
        per_day[t.date()] = per_day.get(t.date(), 0) + 1
        last = t
    assert max(per_day.values()) <= 8
    for check in ("Writes during a hold", "Writes outside the clamps", "Writes without a reason",
                  "Writes on weak slots"):
        assert f"| {check} | 0 | 0 |" in md


def test_people_and_automations_hold_and_auto_waits(out):
    rows, md = out
    tue = [r for r in rows if r["time"].startswith("2026-11-17T07:") or r["time"].startswith("2026-11-17T08:")]
    assert any(r["action"] == "hold" for r in tue)  # the app raise at Tue 07:00
    assert not any(r["action"] == "write" for r in tue)
    assert "a person set 22.0" in md and "another automation set 19.0" in md


def test_overlay_keeps_writes_until_a_recorded_change():
    t0 = datetime.fromisoformat("2026-11-17T00:00:00+00:00")

    def rec(m, sp, src=ChangeSource.WALL):
        return ClimateRecord(time=t0 + timedelta(minutes=m), hvac_mode="heat", setpoint=sp, current_temperature=21.0,
                             source=src)
    records = [rec(0, 21.0), rec(10, 21.0), rec(20, 21.0), rec(30, 23.0, ChangeSource.APP), rec(40, 23.0)]
    laid = replay.overlay(records, [WriteRecord(time=t0 + timedelta(minutes=5), value=21.5)])
    changes = setpoint_changes(laid)
    assert [(c.time - t0, c.new, c.source) for c in changes] == [
        (timedelta(minutes=5), 21.5, ChangeSource.AUTOMATION),   # our write (the engine's echo)
        (timedelta(minutes=30), 23.0, ChangeSource.APP)]         # the person's change wins
    assert laid[-1].setpoint == 23.0
