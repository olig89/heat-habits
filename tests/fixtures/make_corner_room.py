"""Generate ``tests/fixtures/snapshot_corner/``: a corner room with windows south and west (HH-23).

    python tests/fixtures/make_corner_room.py [OUT_DIR]

Deterministic; a test checks the committed copy matches, so edit this
script, never the CSVs. Made-up entities only.

What it holds (local time, Europe/Berlin, lat 50; Mon 16 Nov 2026 to Fri 20 Nov):
- A living room with lots of glass to the south and some to the west
  (``windows``), radiators; thermostat and one wall sensor flat at 21.0,
  setpoint 21.0, the valve pulsing 2 minutes in 10.
- A weather entity reporting a clear sky all week, outdoors 2 °C.
"""

from __future__ import annotations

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
)

TZ = ZoneInfo("Europe/Berlin")
UTC = ZoneInfo("UTC")
START = datetime(2026, 11, 16, 0, 0, tzinfo=TZ)
END = START + timedelta(days=4)
OUT = Path(__file__).resolve().parent / "snapshot_corner"

HUB = HubConfig(latitude=50.0, longitude=10.0, tz="Europe/Berlin", outdoor="sensor.test_outdoor_temperature",
                weather="weather.test_home")
ROOM = RoomConfig(
    room_id="test_corner", name="Test corner", climate="climate.test_corner",
    temperature_sources=("sensor.test_corner_temperature",), reference_sensor="sensor.test_corner_temperature",
    heating_state="binary_sensor.test_corner_valve", heating_type=HeatingType.RADIATORS,
    windows=((Compass.S, GlassAmount.HIGH), (Compass.W, GlassAmount.MEDIUM)),
)


def rows() -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {e: [] for e in (ROOM.climate, ROOM.temperature_sources[0], ROOM.heating_state,
                                                  HUB.outdoor, HUB.weather)}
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
        on = minute % 10 < 2
        put(ROOM.climate, t, state="heat", context="wall", user_id="", hvac_mode="heat", setpoint="21.0",
            current_temperature="21.0", hvac_action="heating" if on else "idle")
        put(ROOM.heating_state, t, state="on" if on else "off")
        if minute % 10 == 0:
            put(ROOM.temperature_sources[0], t, state="21.0")
            put(HUB.outdoor, t, state="2.0")
        if minute % 60 == 0:
            put(HUB.weather, t, state="sunny", cloud_coverage=0)
        t += timedelta(minutes=1)
    return out


def main(out: Path = OUT) -> Path:
    return write_snapshot(out, hub=HUB, rooms=[ROOM], rows=rows(), start=START, end=END)


if __name__ == "__main__":
    print(main(Path(sys.argv[1]) if len(sys.argv) > 1 else OUT))
