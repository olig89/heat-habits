"""A stand-in for lane B's ``thermal.simulate`` (HH-30), following its documented interface in
``core/api.md``, so the planner can be tested before (and independently of) the real one.

Model, per 15-min step: the thermostat commands ``duty = clip(k·(setpoint + band − T_thermostat))``
with ``T_thermostat = T_room + offset``; that duty reaches the room ``lag`` later (before that,
the start rows' duty); ``dT/dt = a·duty − b·(T − T_out) + c·sun + d``, integrated in small steps.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from custom_components.heat_habits.core.types import HeatingType, ThermalFit

STEP = timedelta(minutes=15)


@dataclass(frozen=True, slots=True, kw_only=True)
class SimInputs:
    t_out: tuple[float, ...]
    sun: tuple[float, ...] = ()
    t_flow: float | None = None
    t_neighbour: float | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Trajectory:
    start: datetime
    t_room: tuple[float, ...]
    t_thermostat: tuple[float, ...]
    duty: tuple[float, ...]
    default: bool = False
    reason: str = ""


@dataclass
class Model:
    k: float = 2.0
    band: float = 0.2
    offset: float = 0.0
    calls: int = 0


def make_fit(*, a=1.5, b=0.02, lag_h=2.0, now=datetime(2026, 12, 1), heating=HeatingType.SCREED_UNDERFLOOR):
    return ThermalFit(fitted_at=now, reliable=True, r2=0.9, days_used=10.0, a=a, b=b, c=0.0, d=0.0,
                      lag=timedelta(hours=lag_h))


def simulator(model: Model | None = None):
    model = model or Model()

    def simulate(fit: ThermalFit, start, setpoint_path, inputs):
        model.calls += 1
        rows = [r for r in start if r.t_room is not None]
        if not rows:
            return None
        lag = int((fit.lag or timedelta(0)) / STEP)
        t = rows[-1].t_room  # like thermal._start_temperature: the last mean, carried half a step on
        if len(rows) > 1 and rows[-1].start - rows[-2].start == STEP:
            t += 0.5 * (rows[-1].t_room - rows[-2].t_room)
        past = [r.duty if r.duty is not None else 0.0 for r in start]
        commanded: list[float] = []
        out_t, out_th, out_d = [], [], []
        t_out = tuple(inputs.t_out)
        sub = 5
        for i, sp in enumerate(setpoint_path):
            th = t + model.offset
            duty = min(max(model.k * (sp + model.band - th), 0.0), 1.0)
            commanded.append(duty)
            j = i - lag
            eff = commanded[j] if j >= 0 else (past[j] if past and -j <= len(past) else (past[0] if past else 0.0))
            to = t_out[min(i, len(t_out) - 1)]
            for _ in range(sub):
                t += (STEP.total_seconds() / 3600 / sub) * (fit.a * eff - fit.b * (t - to) + (fit.d or 0.0))
            out_t.append(t)
            out_th.append(t + model.offset)
            out_d.append(duty)
        return Trajectory(start=start[-1].start + STEP, t_room=tuple(out_t), t_thermostat=tuple(out_th),
                          duty=tuple(out_d))

    return simulate


def equilibrium_duty(fit: ThermalFit, t_room: float, t_out: float) -> float:
    return min(max(fit.b * (t_room - t_out) / fit.a, 0.0), 1.0)


def holding_setpoint(fit: ThermalFit, model: Model, t_room: float, t_out: float) -> float:
    """The setpoint at which the thermostat model holds the room at t_room."""
    return t_room + model.offset - model.band + equilibrium_duty(fit, t_room, t_out) / model.k


def steady_rows(now: datetime, *, t_room: float, t_out: float, fit: ThermalFit, hours: int = 6):
    from custom_components.heat_habits.core.types import ThermalRow
    d = equilibrium_duty(fit, t_room, t_out)
    n = hours * 4
    return [ThermalRow(start=now - (n - k) * STEP, t_room=t_room, duty=d, t_out=t_out) for k in range(n)]


