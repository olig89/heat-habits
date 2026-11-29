"""Simulated rooms with known physics, for the thermal tests (HH-05, HH-30).

``simulate`` runs a room minute by minute and returns its 15-minute rows the way the engine
builds them. Not a test module: test_thermal and test_simulate import it.
"""

import math
import random
from collections.abc import Callable
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.heat_habits.core.types import ThermalRow

UTC = ZoneInfo("UTC")
T0 = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)
Q = timedelta(minutes=15)


def outdoor(seed: int = 1) -> Callable[[float], float]:
    """A daily swing plus a slow weather drift, °C, by hour since T0."""
    rng = random.Random(seed)
    drift = [rng.uniform(-4, 4) for _ in range(200)]

    def at(h: float) -> float:
        day = h / 24
        i = int(day)
        w = drift[i] + (drift[i + 1] - drift[i]) * (day - i)
        return 4 + w + 3 * math.sin(2 * math.pi * (h - 9) / 24)
    return at


def comfort_schedule(h: float) -> float:
    hour = h % 24
    return 21.0 if 6 <= hour < 22 else 17.0


def simulate(*, days: float, a: float, b: float, lag_h: float = 0.0, e: float = 0.0, c: float = 0.0,
             d: float = 0.0, t_out: Callable[[float], float] | None = None,
             t_nbr: Callable[[float], float] | None = None, sun: Callable[[float], float] | None = None,
             flow: Callable[[float], float] | None = None,
             control: str = "thermostat", setpoint: Callable[[float], float] = comfort_schedule,
             on_hours: tuple[tuple[int, int], ...] = ((6, 9), (17, 22)),
             t_start: float = 19.0, quantum: float = 0.1, disturbance: float = 0.2,
             seed: int = 7, start: datetime = T0, pwm_k: float = 1.5, pwm_band: float = 0.2,
             pwm_cycle: int = 10, thermostat_bias: float = 0.0, quiet_after_h: float | None = None,
             trace: list | None = None) -> list[ThermalRow]:
    """Simulate a room minute by minute and return its 15-minute rows, like the engine builds.

    The heating input (duty, or duty·(T_flow − T)) reaches the room ``lag_h`` after the valve.
    ``control``: "thermostat" (on/off with 0.3 K hysteresis on the measured temperature),
    "schedule" (on during ``on_hours``), "random" (on/off for 1-6 h at a time, not daily) or
    "always", or "pwm": a PWM thermostat that every ``pwm_cycle`` minutes opens the valve for
    clip(pwm_k·(setpoint + pwm_band − its reading)) of the cycle. Readings are rounded to
    ``quantum``; the thermostat reads ``thermostat_bias`` high and controls on that reading;
    rows carry its setpoint (thermostat and pwm control) and reading. ``disturbance`` (K/h) is
    unmodelled heat (people, cooking, doors): a random process with a one-hour memory, off
    after ``quiet_after_h``. ``trace``, when given, collects (row end, true temperature).
    """
    rng = random.Random(seed)
    toggle_at = 0
    noise = 0.0
    keep = math.exp(-1 / 60)
    t_out = t_out or outdoor()
    minutes = int(days * 24 * 60)
    lag_m = int(round(lag_h * 60))
    pipe = [0.0] * (lag_m + 1)  # valve state (and flow) entering the room after the lag
    pipe_flow = [0.0] * (lag_m + 1)
    temp = t_start
    on = False
    pwm_on_until = 0
    rows: list[ThermalRow] = []
    acc: dict[str, float] = {}
    for m in range(minutes):
        h = m / 60
        reading = round(temp / quantum) * quantum if quantum else temp
        th_reading = round((temp + thermostat_bias) / quantum) * quantum if quantum else temp + thermostat_bias
        sp = setpoint(h) if control in ("thermostat", "pwm") else None
        if control == "always":
            on = True
        elif control == "random":
            if m >= toggle_at:
                on = not on
                toggle_at = m + rng.randint(60, 360)
        elif control == "schedule":
            hour = h % 24
            on = any(lo <= hour < hi for lo, hi in on_hours)
        elif control == "pwm":
            if m % pwm_cycle == 0:
                frac = min(1.0, max(0.0, pwm_k * (sp + pwm_band - th_reading)))
                pwm_on_until = m + round(frac * pwm_cycle)
            on = m < pwm_on_until
        else:
            if th_reading <= sp - 0.3:
                on = True
            elif th_reading >= sp + 0.3:
                on = False
        fl = flow(h) if flow else 0.0
        pipe.append(1.0 if on else 0.0)
        pipe_flow.append(fl)
        u, uf = pipe.pop(0), pipe_flow.pop(0)
        heat = u * ((uf - temp) if flow else 1.0)
        out = t_out(h)
        nb = t_nbr(h) if t_nbr else None
        s = sun(h) if sun else 0.0
        noise = keep * noise + disturbance * math.sqrt(1 - keep * keep) * rng.gauss(0, 1)
        if quiet_after_h is not None and h >= quiet_after_h:
            noise = 0.0
        rate = a * heat - b * (temp - out) + c * s + d + (e * (nb - temp) if nb is not None else 0.0) + noise
        for key, v in (("t", reading), ("u", 1.0 if on else 0.0), ("o", out), ("s", s),
                       ("f", fl), ("n", nb if nb is not None else 0.0), ("th", th_reading),
                       ("sp", sp if sp is not None else 0.0)):
            acc[key] = acc.get(key, 0.0) + v
        temp += rate / 60
        if (m + 1) % 15 == 0:
            rows.append(ThermalRow(
                start=start + timedelta(minutes=m - 14),
                t_room=acc["t"] / 15, duty=acc["u"] / 15, t_out=acc["o"] / 15, sun=acc["s"] / 15,
                t_flow=acc["f"] / 15 if flow else None,
                t_neighbour=acc["n"] / 15 if t_nbr else None,
                setpoint=acc["sp"] / 15 if sp is not None else None, t_thermostat=acc["th"] / 15))
            if trace is not None:
                trace.append((start + timedelta(minutes=m + 1), temp))
            acc = {}
    return rows


def end_of(rows):
    return rows[-1].start + Q


def hall(h: float) -> float:
    """A heated hall: warm in the day, cooler at night."""
    return 20.5 + 1.5 * math.sin(2 * math.pi * (h - 14) / 24)
