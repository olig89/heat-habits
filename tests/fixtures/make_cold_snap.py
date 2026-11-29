"""Generate ``tests/fixtures/snapshot_cold_snap/``: outdoor falls 5 K while the air stays flat.

    python tests/fixtures/make_cold_snap.py [OUT_DIR]

Deterministic; a test checks the committed copy matches, so edit this
script, never the CSVs. Made-up entities only.

What it holds (local time, Europe/Berlin; Mon 16 Nov 2026 to Tue 24 Nov):
- A bathroom with thin underfloor heating and lots of glass (a north window
  wall); one wall sensor plus the thermostat, both reading a flat 22.0 °C; setpoint 22.0
  throughout (no manual changes). The valve pulses 3 minutes in every 10, all
  week, so the floor term stays put and only the glass changes.
- Outdoors 3 °C (± 0.5 daily) until Thursday, falling 5 K over Thursday,
  then -2 °C. No weather entity or Open-Meteo data: no sun.
- No reports in the snapshot; the test and CI add one on the command line.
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
    Compass,
    GlassAmount,
    HeatingType,
    HubConfig,
    RoomConfig,
    RoomType,
)

TZ = ZoneInfo("Europe/Berlin")
UTC = ZoneInfo("UTC")
START = datetime(2026, 11, 16, 0, 0, tzinfo=TZ)
DAYS = 8
END = START + timedelta(days=DAYS)
OUT = Path(__file__).resolve().parent / "snapshot_cold_snap"

HUB = HubConfig(latitude=50.0, longitude=10.0, tz="Europe/Berlin", outdoor="sensor.test_outdoor_temperature")
ROOM = RoomConfig(
    room_id="test_bathroom", name="Test bathroom", climate="climate.test_bathroom",
    temperature_sources=("sensor.test_bathroom_temperature",),
    reference_sensor="sensor.test_bathroom_temperature",
    heating_state="binary_sensor.test_bathroom_valve",
    windows=((Compass.N, GlassAmount.HIGH),),  # no sun source here, so the glass only loses heat
    heating_type=HeatingType.THIN_UNDERFLOOR, room_type=RoomType.BATHROOM,
)
AIR = 22.0
SETPOINT = 22.0
COLD_FROM = START + timedelta(days=3)  # Thursday


def outdoor(t: datetime) -> float:
    h = (t - COLD_FROM).total_seconds() / 3600
    base = 3.0 - 5.0 * min(max(h / 24, 0.0), 1.0)
    lt = t.astimezone(TZ)
    return base + 0.5 * math.cos((lt.hour + lt.minute / 60 - 14) / 24 * 2 * math.pi)


def rows() -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {ROOM.climate: [], ROOM.temperature_sources[0]: [], ROOM.heating_state: [],
                                  HUB.outdoor: []}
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
        on = minute % 10 < 3
        put(ROOM.climate, t, state="heat", context="wall", user_id="", hvac_mode="heat",
            setpoint=f"{SETPOINT:.1f}", current_temperature=f"{AIR:.1f}",
            hvac_action="heating" if on else "idle")
        put(ROOM.heating_state, t, state="on" if on else "off")
        if minute % 10 == 0:
            put(ROOM.temperature_sources[0], t, state=f"{AIR:.1f}")
            put(HUB.outdoor, t, state=f"{outdoor(t):.1f}")
        t += timedelta(minutes=1)
    return out


def main(out: Path = OUT) -> Path:
    return write_snapshot(out, hub=HUB, rooms=[ROOM], rows=rows(), start=START, end=END)


if __name__ == "__main__":
    print(main(Path(sys.argv[1]) if len(sys.argv) > 1 else OUT))
