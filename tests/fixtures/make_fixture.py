"""Generate ``tests/fixtures/snapshot_basic/``: one synthetic room, seven days, made-up entities.

    python tests/fixtures/make_fixture.py [OUT_DIR]

Deterministic: the test suite regenerates it and checks the committed copy
matches, so edit this script, never the CSVs.

What it holds (local time, Europe/Berlin; Mon 16 Nov 2026 to Mon 23 Nov):
- A screed-heated room, regulated by an on/off thermostat that pulses its
  valve (10-minute PWM cycles); the thermostat reads 0.3 K high, a purifier's
  sensor 2.0 K high, the air sensor true.
- Outdoors ~3 °C, falling 5 K over Friday; cloudy and sunny days; a blind
  closed at night; occupancy mornings and evenings; a warmer hall next door.
- Setpoint changes: Tue 07:00 app raise and 22:00 app lower; Wed 18:00 wall
  raise undone at 18:10 (fiddle); Thu 03:00 a restart blip (unavailable,
  brief off, same setpoint); Fri 06:00/08:00 automation lower and raise;
  Sat 09:00 unknown-context raise; Sun 20:00 wall raise.
- A "too cold" report for Fri 00:00 to Sun 23:00.
"""

from __future__ import annotations

import math
import random
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from custom_components.heat_habits.core.snapshot import write_snapshot  # noqa: E402
from custom_components.heat_habits.core.types import (  # noqa: E402
    ComfortReport,
    Feeling,
    GlassAmount,
    HeatingType,
    HubConfig,
    RoomConfig,
    RoomType,
)

TZ = ZoneInfo("Europe/Berlin")
UTC = ZoneInfo("UTC")
START = datetime(2026, 11, 16, 0, 0, tzinfo=TZ)
DAYS = 7
END = START + timedelta(days=DAYS)
OUT = Path(__file__).resolve().parent / "snapshot_basic"

HUB = HubConfig(latitude=50.0, longitude=10.0, tz="Europe/Berlin",
                outdoor="sensor.test_outdoor_temperature", weather="weather.test_home",
                flow_temperature="sensor.test_flow_temperature")
ROOM = RoomConfig(
    room_id="test_room", name="Test room", climate="climate.test_room",
    temperature_sources=("sensor.test_room_air_temperature", "sensor.test_room_purifier_temperature"),
    reference_sensor="sensor.test_room_air_temperature",
    humidity="sensor.test_room_humidity", covers=("cover.test_room_blind",),
    heating_state="binary_sensor.test_room_valve", occupancy="binary_sensor.test_room_occupancy",
    neighbours=("hall",), facade=180.0, glass=GlassAmount.HIGH,
    heating_type=HeatingType.SCREED_UNDERFLOOR, room_type=RoomType.LIVING,
)
AREAS = {"hall": ["sensor.test_hall_temperature"]}


def local(day: int, hh: int, mm: int = 0) -> datetime:
    return datetime(2026, 11, 16 + day, hh, mm, tzinfo=TZ)


# (when, new setpoint, context, user id)
CHANGES = [
    (local(1, 7), 22.0, "app", "user-a"),
    (local(1, 22), 21.0, "app", "user-a"),
    (local(2, 18), 23.0, "wall", None),
    (local(2, 18, 10), 21.0, "wall", None),
    (local(4, 6), 19.0, "automation", None),
    (local(4, 8), 21.0, "automation", None),
    (local(5, 9), 21.5, "unknown", None),
    (local(6, 20), 22.0, "wall", None),
]
RESTART = (local(3, 3), local(3, 3, 2), local(3, 3, 5))  # unavailable from, off from, back at
REPORT = ComfortReport(room_id="test_room", feeling=Feeling.TOO_COLD,
                       start=local(4, 0), end=local(6, 23), made_at=local(6, 23))


def outdoor(t: datetime) -> float:
    h = (t - START).total_seconds() / 3600
    base = 3.0 - 5.0 * min(max((h - 96) / 24, 0.0), 1.0)  # falls 5 K over Friday
    lt = t.astimezone(TZ)
    return base + 1.5 * math.cos((lt.hour + lt.minute / 60 - 14) / 24 * 2 * math.pi)


def cloud(t: datetime) -> float:
    return 0.2 if (t - START).days % 2 else 0.9


def sun(t: datetime) -> float:
    lt = t.astimezone(TZ)
    x = lt.hour + lt.minute / 60
    return max(0.0, math.sin((x - 8) / 8 * math.pi)) * (1 - cloud(t)) if 8 <= x <= 16 else 0.0


def occupied(t: datetime) -> bool:
    lt = t.astimezone(TZ)
    x = lt.hour + lt.minute / 60
    return 7 <= x < 8.5 or 18 <= x < 23


def blind_open(t: datetime) -> bool:
    return 7 <= t.astimezone(TZ).hour < 22


def hall(t: datetime) -> float:
    lt = t.astimezone(TZ)
    return 19.5 + 0.5 * math.sin((lt.hour - 9) / 24 * 2 * math.pi)


def simulate() -> dict[str, list[dict]]:
    rnd = random.Random(20261116)
    rows: dict[str, list[dict]] = {e: [] for e in (
        ROOM.climate, *ROOM.temperature_sources, ROOM.humidity, ROOM.covers[0], ROOM.heating_state,
        ROOM.occupancy, HUB.outdoor, HUB.weather, HUB.flow_temperature, *AREAS["hall"])}
    last: dict[str, tuple] = {}

    def put(entity: str, t: datetime, **cols) -> None:
        key = tuple(v for k, v in cols.items() if k not in ("context", "user_id"))
        if last.get(entity) == key:
            return
        last[entity] = key
        rows[entity].append({"time": t.astimezone(UTC).isoformat(), **cols})

    air, slab = 21.0, 23.0
    setpoint, pending = 21.0, None  # pending: (context, user) of a change not yet written
    changes = list(CHANGES)
    valve, cycle_on = False, 0
    t = START - timedelta(hours=6)  # warm up the simulation before the snapshot starts
    while t < END:
        while changes and changes[0][0] <= t:
            _, setpoint, *who = changes.pop(0)
            pending = tuple(who)
        t_out, t_flow = outdoor(t), 30.0 + 0.6 * (18.0 - outdoor(t))
        reading = air + 0.3
        minute = int((t - START).total_seconds() // 60)
        if minute % 10 == 0:  # PWM: a 10-minute cycle, on-time from the error
            cycle_on = round(10 * min(max((setpoint - reading) * 1.5 + 0.35, 0.0), 1.0))
        valve = (minute % 10) < cycle_on
        # Two nodes: the screed slab heated by the valve, the air by the slab, sun, hall and outdoors.
        slab += (0.9 * valve * (t_flow - slab) - 0.8 * (slab - air)) / 60
        air += (0.8 * (slab - air) - 0.12 * (air - t_out) + 0.05 * (hall(t) - air) + 0.6 * sun(t)) / 60

        if t >= START:
            down = RESTART[0] <= t < RESTART[2]
            if minute % 5 == 0 or down or t == RESTART[2]:
                if t < RESTART[1] and down:
                    put(ROOM.climate, t, state="unavailable", hvac_mode="", setpoint="",
                        current_temperature="", hvac_action="", context="unknown", user_id="")
                elif down:
                    put(ROOM.climate, t, state="off", hvac_mode="off", setpoint="",
                        current_temperature=f"{reading:.1f}", hvac_action="off", context="unknown",
                        user_id="")
                else:  # the device's own updates carry no user: "wall"; a change carries its own context
                    context, user = pending or ("wall", None)
                    put(ROOM.climate, t, state="heat", hvac_mode="heat", setpoint=f"{setpoint:.1f}",
                        current_temperature=f"{reading:.1f}",
                        hvac_action="heating" if valve else "idle",
                        context=context, user_id=user or "")
                    pending = None
            put(ROOM.heating_state, t, state="on" if valve else "off")
            if minute % 5 == 0:
                put(ROOM.temperature_sources[0], t, state=f"{air + rnd.gauss(0, 0.03):.1f}")
                put(ROOM.temperature_sources[1], t, state=f"{air + 2.0 + rnd.gauss(0, 0.03):.1f}")
                put(ROOM.humidity, t, state=f"{45 + 3 * math.sin(minute / 720 * math.pi):.0f}")
                put(ROOM.occupancy, t, state="on" if occupied(t) else "off")
                put(ROOM.covers[0], t, state="open" if blind_open(t) else "closed",
                    current_position=100 if blind_open(t) else 0)
            if minute % 10 == 0:
                put(HUB.outdoor, t, state=f"{t_out:.1f}")
                put(AREAS["hall"][0], t, state=f"{hall(t):.1f}")
            if minute % 15 == 0:
                put(HUB.flow_temperature, t, state=f"{t_flow:.1f}")
            if minute % 60 == 0:
                put(HUB.weather, t, state="cloudy" if cloud(t) > 0.5 else "sunny",
                    cloud_coverage=round(cloud(t) * 100))
        t += timedelta(minutes=1)
    return rows


def main(out: Path = OUT) -> Path:
    return write_snapshot(out, hub=HUB, rooms=[ROOM], rows=simulate(), areas=AREAS,
                          reports=[REPORT], start=START, end=END)


if __name__ == "__main__":
    print(main(Path(sys.argv[1]) if len(sys.argv) > 1 else OUT))
