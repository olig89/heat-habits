"""Generate ``tests/fixtures/snapshot_report_stretch/``: a past-stretch "too cold" report (HH-17).

    python tests/fixtures/make_report_stretch.py [OUT_DIR]

Deterministic; a test checks the committed copy matches, so edit this
script, never the CSVs. Made-up entities only.

What it holds (local time, Europe/Tallinn, lat 59.4; Mon 16 Nov 2026 to Thu 26 Nov):
- An underfloor bathroom, south façade, medium glass, no weather entity.
  The thermostat and one wall sensor read a flat 25.0 °C, the setpoint is
  25.0 throughout (no manual changes); the valve pulses 4 minutes in 10.
- An occupancy sensor that rarely triggers: Mon and Tue 07:10-07:20, and
  Sat 13:40-14:05 (someone in the room when the report was made).
- Outdoors about 0 °C with a small daily wave.
- No report in the snapshot: the test adds "too cold, Wed 00:00 to Sat 14:00,
  made Sat 14:00".
"""

from __future__ import annotations

import math
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from custom_components.heat_habits.core.snapshot import write_snapshot  # noqa: E402
from custom_components.heat_habits.core.types import (  # noqa: E402
    GlassAmount,
    HeatingType,
    HubConfig,
    RoomConfig,
    RoomType,
)

TZ = ZoneInfo("Europe/Tallinn")
UTC = ZoneInfo("UTC")
START = datetime(2026, 11, 16, 0, 0, tzinfo=TZ)
DAYS = 10
END = START + timedelta(days=DAYS)
OUT = Path(__file__).resolve().parent / "snapshot_report_stretch"

HUB = HubConfig(latitude=59.4, longitude=24.7, tz="Europe/Tallinn", outdoor="sensor.test_outdoor_temperature")
ROOM = RoomConfig(
    room_id="test_bath", name="Test bath", climate="climate.test_bath",
    temperature_sources=("sensor.test_bath_temperature",), reference_sensor="sensor.test_bath_temperature",
    heating_state="binary_sensor.test_bath_valve", occupancy="binary_sensor.test_bath_occupancy",
    facade=180.0, glass=GlassAmount.MEDIUM, heating_type=HeatingType.THIN_UNDERFLOOR,
    room_type=RoomType.BATHROOM,
)
AIR = SETPOINT = 25.0
REPORT = ("2026-11-18T00:00", "2026-11-21T14:00")  # Wed 00:00 to Sat 14:00, local
OCCUPIED = [(datetime(2026, 11, d, h, m1, tzinfo=TZ), datetime(2026, 11, d, h2, m2, tzinfo=TZ))
            for d, h, m1, h2, m2 in ((16, 7, 10, 7, 20), (17, 7, 10, 7, 20), (21, 13, 40, 14, 5))]


def outdoor(t: datetime) -> float:
    lt = t.astimezone(TZ)
    return 0.5 * math.cos((lt.hour + lt.minute / 60 - 14) / 24 * 2 * math.pi)


def rows() -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {e: [] for e in (ROOM.climate, ROOM.temperature_sources[0], ROOM.heating_state,
                                                  ROOM.occupancy, HUB.outdoor)}
    last: dict[str, tuple] = {}

    def put(entity: str, t: datetime, **cols) -> None:
        key = tuple(v for k, v in cols.items() if k not in ("context", "user_id"))
        if last.get(entity) == key:
            return
        last[entity] = key
        out[entity].append({"time": t.astimezone(UTC).isoformat(), **cols})

    t = START
    while t < END:
        minute = int((t - START).total_seconds() // 60)
        on = minute % 10 < 4
        put(ROOM.climate, t, state="heat", context="wall", user_id="", hvac_mode="heat",
            setpoint=f"{SETPOINT:.1f}", current_temperature=f"{AIR:.1f}", hvac_action="heating" if on else "idle")
        put(ROOM.heating_state, t, state="on" if on else "off")
        put(ROOM.occupancy, t, state="on" if any(a <= t < b for a, b in OCCUPIED) else "off")
        if minute % 10 == 0:
            put(ROOM.temperature_sources[0], t, state=f"{AIR:.1f}")
            put(HUB.outdoor, t, state=f"{outdoor(t):.1f}")
        t += timedelta(minutes=1)
    return out


def main(out: Path = OUT) -> Path:
    return write_snapshot(out, hub=HUB, rooms=[ROOM], rows=rows(), start=START, end=END)


if __name__ == "__main__":
    print(main(Path(sys.argv[1]) if len(sys.argv) > 1 else OUT))
