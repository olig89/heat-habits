"""Planning ahead (HH-32): the setpoints for the next 12 h, so slow floors arrive on time.

Inputs per 15-min step (``PlanTarget``, built by the engine): the preferred feels-like for
that half-hour, its confidence, and the expected feels-like correction then (forecast outdoor
and sunshine). The target **room** temperature is ``feels_like - correction``; the comfort
band is ±``BAND`` K of feels-like around it.

**Search** (``docs/v0.2-plan.md``, "Planning ahead"): dynamic programming over (change slot,
setpoint level). Levels are the current setpoint ± 4 × 0.5 K within the clamps; change slots
are spaced by the heating type's minimum hold (screed 2 h, thin underfloor 1 h, radiators
30 min, air 15 min). A change ramps 0.5 K per 15 min (one write each), so a plan never asks
for more than the hard limits allow per write. For each slot and level the best path so far
is kept, with its simulated rows, so extending it simulates one block only. A state is the
setpoint plus the room's temperature and the heat already on its way (``_key``): two paths at
the same setpoint but with different rooms are both kept (the cheapest ``PER_LEVEL`` per level).

Cost per step: below the band ``BELOW_COST`` × the squared shortfall, above it the squared
excess, a small pull to the centre; a **weak** slot (borrowed, confidence below
``WEAK_CONFIDENCE``) has no comfort target and costs only a deviation from the current
setpoint; each write costs ``WRITE_COST``.

**Not plannable** (lane B's ``thermal.plannable``): the heating type's default lead. Each
step's setpoint is what its own target needs, raised ``lead`` early for a coming raise,
lowered on time (no overshoot control), and the plan says so.

**Price advice now:** "hold_back" allows no level above the current setpoint, "boost" none
below. ``price`` (the coming price hours, v0.3) is accepted and ignored.

The thermal model is lane B's (HH-30): ``thermal.simulate`` / ``plannable`` /
``DEFAULT_LEAD``, looked up when called. ``simulate`` can be injected (tests).
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from typing import Any

from .slots import zone
from .types import HeatingType, Reason, RoomConfig, ThermalFit, ThermalRow

PLAN_STEP = timedelta(minutes=15)
PLAN_STEPS = 48                       # 12 h
LEVELS = 4                            # current ± 4 × LEVEL_STEP
LEVEL_STEP = 0.5                      # K between levels; also the most one write may move
MIN_HOLD: Mapping[HeatingType, timedelta] = {
    HeatingType.SCREED_UNDERFLOOR: timedelta(hours=2),
    HeatingType.THIN_UNDERFLOOR: timedelta(hours=1),
    HeatingType.RADIATORS: timedelta(minutes=30),
    HeatingType.AIR: timedelta(minutes=15),
}
BAND = 0.5                            # K feels-like either side of the target
BELOW_COST = 3.0                      # below the band costs this much more than above
CENTRE_COST = 0.01                    # a small pull to the target inside the band
WEAK_CONFIDENCE = 0.3
WEAK_COST = 1.0                       # per step, per K² away from the current setpoint, in a weak slot
WRITE_COST = 0.5                      # per 0.5 K write
ROWS_KEPT = 24                        # simulated rows carried forward (6 h: longer than any lag)
TEMP_BIN = 0.2                        # K: room temperatures this close count as the same state
PIPE_BIN = 0.5                        # duty-steps of heat on its way that count as the same state
TERMINAL_COST = 2.0                   # per K² the plan ends below what its last target needs (beyond the horizon)
PER_LEVEL = 2                         # states kept per setpoint level per change slot (the cheapest)
PHASE_MIN = 0.25                      # K the plan's setpoint is off what the step's own target needs
HOLD_BACK, BOOST = "hold_back", "boost"
_NOUN = {HeatingType.SCREED_UNDERFLOOR: "this floor", HeatingType.THIN_UNDERFLOOR: "this floor",
         HeatingType.RADIATORS: "these radiators", HeatingType.AIR: "this room"}


@dataclass(frozen=True, slots=True, kw_only=True)
class PlanTarget:
    time: datetime
    feels_like: float
    confidence: float
    lessons: int
    correction: float
    bias: float = 0.0
    parts: tuple[Reason, ...] = ()   # the correction's parts then (comfort.feels_like), for the reasons (HH-41)


@dataclass(frozen=True, slots=True, kw_only=True)
class PlanStep:
    time: datetime
    setpoint: float
    target: float
    t_room: float | None
    weak: bool = False
    phase: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"time": self.time.isoformat(), "setpoint": self.setpoint, "target": self.target,
                "t_room": self.t_room, "weak": self.weak, "phase": self.phase}

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> PlanStep:
        return cls(time=datetime.fromisoformat(d["time"]), setpoint=float(d["setpoint"]),
                   target=float(d["target"]), t_room=None if d.get("t_room") is None else float(d["t_room"]),
                   weak=bool(d.get("weak", False)), phase=str(d.get("phase", "")))


@dataclass(frozen=True, slots=True, kw_only=True)
class Plan:
    made_at: datetime
    steps: tuple[PlanStep, ...] = ()
    changes: tuple[tuple[datetime, float], ...] = ()
    default: bool = False
    reasons: tuple[Reason, ...] = ()

    def setpoint_at(self, t: datetime) -> float | None:
        """The planned setpoint in the step holding ``t``; None outside the plan."""
        for s in reversed(self.steps):
            if s.time <= t:
                return s.setpoint if t < s.time + PLAN_STEP else None
        return None

    def step_at(self, t: datetime) -> PlanStep | None:
        for s in reversed(self.steps):
            if s.time <= t < s.time + PLAN_STEP:
                return s
        return None

    def next_change(self, after: datetime) -> tuple[datetime, float] | None:
        """The first planned change strictly after ``after``."""
        return next(((t, v) for t, v in self.changes if t > after), None)

    def to_dict(self) -> dict[str, Any]:
        return {"made_at": self.made_at.isoformat(), "steps": [s.to_dict() for s in self.steps],
                "changes": [[t.isoformat(), v] for t, v in self.changes], "default": self.default,
                "reasons": [r.to_dict() for r in self.reasons]}

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> Plan:
        return cls(made_at=datetime.fromisoformat(d["made_at"]),
                   steps=tuple(PlanStep.from_dict(s) for s in d.get("steps", ())),
                   changes=tuple((datetime.fromisoformat(t), float(v)) for t, v in d.get("changes", ())),
                   default=bool(d.get("default", False)),
                   reasons=tuple(Reason.from_dict(r) for r in d.get("reasons", ())))


# --- lane B's thermal API, looked up when called (HH-30) ---------------------------------------


def _thermal() -> Any:
    from . import thermal
    return thermal


def is_plannable(fit: ThermalFit | None) -> bool:
    """``thermal.plannable(fit)``; until HH-30 is in, a reliable fit with R² ≥ 0.5 over ≥ 7 days."""
    if fit is None:
        return False
    check = getattr(_thermal(), "plannable", None)
    if check is not None:
        return bool(check(fit))
    return bool(fit.reliable and (fit.r2 or 0.0) >= 0.5 and fit.days_used >= 7.0)


def default_lead(heating_type: HeatingType) -> timedelta:
    lead = getattr(_thermal(), "DEFAULT_LEAD", None)
    return (lead or MIN_HOLD)[heating_type]


# --- helpers ------------------------------------------------------------------------------------


def _ramp(frm: float, to: float, n: int) -> list[float]:
    """n step setpoints moving from ``frm`` to ``to`` by at most LEVEL_STEP per step (from the first)."""
    out, v = [], frm
    for _ in range(n):
        if v < to - 1e-9:
            v = min(to, v + LEVEL_STEP)
        elif v > to + 1e-9:
            v = max(to, v - LEVEL_STEP)
        out.append(round(v, 3))
    return out


def _writes(frm: float, to: float) -> int:
    return math.ceil(abs(to - frm) / LEVEL_STEP - 1e-9)


def _shifted(inputs: Any, k: int) -> Any:
    """SimInputs from step k on (a shorter t_out holds its last value)."""
    t_out = tuple(inputs.t_out)
    sun = tuple(getattr(inputs, "sun", ()) or ())
    return dataclasses.replace(inputs, t_out=t_out[k:] or t_out[-1:], sun=sun[k:])


_ROW_FIELDS = {f.name for f in dataclasses.fields(ThermalRow)}


def _rows(times: Sequence[datetime], traj: Any, setpoints: Sequence[float], inputs: Any,
          t_before: float | None) -> list[ThermalRow]:
    """Simulated steps as ThermalRows, so the next block continues from them. A row's t_room is
    the step's mean (as in real rows): halfway between the step's start and end temperatures."""
    t_out = tuple(inputs.t_out)
    sun = tuple(getattr(inputs, "sun", ()) or ())
    out = []
    prev = t_before if t_before is not None else traj.t_room[0]
    for k, t in enumerate(times):
        mean = 0.5 * (prev + traj.t_room[k])
        prev = traj.t_room[k]
        row = {"start": t, "t_room": mean, "duty": traj.duty[k],
               "t_out": t_out[min(k, len(t_out) - 1)] if t_out else None,
               "sun": sun[k] if k < len(sun) else 0.0, "t_flow": getattr(inputs, "t_flow", None),
               "t_neighbour": getattr(inputs, "t_neighbour", None),
               "setpoint": setpoints[k], "t_thermostat": traj.t_thermostat[k]}
        out.append(ThermalRow(**{k2: v for k2, v in row.items() if k2 in _ROW_FIELDS}))
    return out


def _hm(t: datetime, z: tzinfo) -> str:
    return f"{t.astimezone(z):%H:%M}"


def _duration(steps: int) -> str:
    minutes = steps * 15
    if minutes < 60:
        return f"{minutes} min"
    hours = minutes / 60
    return f"{hours:g} h" if hours == int(hours) else f"{hours:.1f} h"


# --- the planner -----------------------------------------------------------------------------


@dataclass
class _Path:
    cost: float
    setpoints: list[float] = field(default_factory=list)
    t_room: list[float | None] = field(default_factory=list)
    rows: list[ThermalRow] = field(default_factory=list)
    t_end: float | None = None        # the room temperature at the end of the path so far
    writes: int = 0


def plan(*, now: datetime, room: RoomConfig, current_setpoint: float, targets: Sequence[PlanTarget],
         fit: ThermalFit | None, start: Sequence[ThermalRow], inputs: Any,
         earliest_change: datetime | None = None, max_changes: int = 8,
         price_now: str | None = None, price: Any = None, band: float = BAND,
         simulate: Callable[..., Any] | None = None, tz: str | tzinfo = "UTC",
         since: PlanTarget | None = None) -> Plan:
    """The setpoints for the next len(targets) steps (see the module docstring). ``since`` is the
    target and correction when the current setpoint was set: a change is explained by what moved
    since then (default: the plan's first step)."""
    del price  # v0.3
    z = zone(tz)
    n = len(targets)
    if n == 0:
        return Plan(made_at=now)
    times = [t.time for t in targets]
    target = [t.feels_like - t.correction for t in targets]
    need = [target[i] + targets[i].bias for i in range(n)]  # the setpoint each step's own target needs
    weak = [t.lessons == 0 and 0.0 < t.confidence < WEAK_CONFIDENCE for t in targets]
    advice = (price_now or "").strip().lower().replace(" ", "_").replace("-", "_")

    levels = sorted({round(current_setpoint + LEVEL_STEP * j, 3) for j in range(-LEVELS, LEVELS + 1)
                     if room.clamp_min - 1e-9 <= current_setpoint + LEVEL_STEP * j <= room.clamp_max + 1e-9}
                    | {round(current_setpoint, 3)})
    if advice == HOLD_BACK:
        levels = [v for v in levels if v <= current_setpoint + 1e-9]
    elif advice == BOOST:
        levels = [v for v in levels if v >= current_setpoint - 1e-9]

    hold = max(1, MIN_HOLD[room.heating_type] // PLAN_STEP)
    first = 0
    if earliest_change is not None and earliest_change > now:
        first = min(n, math.ceil((earliest_change - now) / PLAN_STEP))
    blocks = ([(0, first)] if first else []) + [(s, min(n, s + hold)) for s in range(first, n, hold)]

    reasons: list[Reason] = []
    sim = simulate if simulate is not None else getattr(_thermal(), "simulate", None)
    path: _Path | None = None
    default = not is_plannable(fit) or sim is None
    if not default:
        path = _search(blocks, first, levels, current_setpoint, target, weak, band, max_changes,
                       fit, start, inputs, sim, times, need)
        default = path is None
    if default:
        path = _default_path(room, blocks, first, levels, current_setpoint, need, weak, max_changes,
                             fit, start, inputs, sim, n)
        lead = default_lead(room.heating_type)
        reasons.append(Reason(code="plan_default",
                              text=f"plans with typical values for {room.heating_type.value.replace('_', ' ')} "
                                   f"heating (about {_duration(lead // PLAN_STEP)} ahead): not learnt yet"))

    setpoints = path.setpoints
    changes: list[tuple[datetime, float]] = []
    prev = current_setpoint
    for i, v in enumerate(setpoints):
        if abs(v - prev) > 1e-9:
            changes.append((times[i], v))
        prev = v
    steps = []
    for i in range(n):
        phase = ""
        if not weak[i] and setpoints[i] > need[i] + PHASE_MIN and any(
                need[j] > need[i] + PHASE_MIN for j in range(i + 1, min(n, i + 17))):
            phase = "preheat"
        elif not weak[i] and setpoints[i] < need[i] - PHASE_MIN and any(
                need[j] < need[i] - PHASE_MIN for j in range(i + 1, min(n, i + 17))):
            phase = "coast"
        steps.append(PlanStep(time=times[i], setpoint=setpoints[i], target=round(target[i], 3),
                              t_room=None if path.t_room[i] is None else round(path.t_room[i], 3),
                              weak=weak[i], phase=phase))
    reasons = _change_reasons(changes, times, targets, target, room, z, current_setpoint, since) + reasons
    if any(weak):
        reasons.append(Reason(code="plan_weak", text="keeps the setpoint where little is learnt yet"))
    if advice == HOLD_BACK:
        reasons.append(Reason(code="plan_price", text="price advice is hold back: no raises"))
    elif advice == BOOST:
        reasons.append(Reason(code="plan_price", text="price advice is boost: no lowering"))
    if not changes:
        reasons.insert(0, Reason(code="plan_flat", text="no changes planned for the next 12 h"))
    return Plan(made_at=now, steps=tuple(steps), changes=tuple(changes), default=default, reasons=tuple(reasons))


def _step_cost(e: float, band: float) -> float:
    c = CENTRE_COST * e * e
    if e < -band:
        c += BELOW_COST * (e + band) ** 2
    elif e > band:
        c += (e - band) ** 2
    return c


def _key(level: float, t_room: float | None, rows: Sequence[ThermalRow], lag_steps: int) -> tuple:
    """A state's identity: its setpoint, the room temperature now (to TEMP_BIN) and the heat already
    on its way (the duty of the last lag steps, to PIPE_BIN). Paths that agree on these are
    interchangeable from here on, so only the cheapest is kept."""
    pipe = sum(r.duty or 0.0 for r in rows[-lag_steps:]) if lag_steps else 0.0
    return (level, None if t_room is None else round(t_room / TEMP_BIN), round(pipe / PIPE_BIN))


def _search(blocks, first, levels, current, target, weak, band, max_changes, fit, start, inputs, sim,
            times, need) -> _Path | None:
    lag_steps = int((fit.lag or timedelta(0)) / PLAN_STEP) if fit is not None else 0
    root = _Path(cost=0.0, rows=list(start))
    states: list[tuple[float, _Path]] = [(round(current, 3), root)]
    for s, e in blocks:
        nxt: dict[tuple, tuple[float, _Path]] = {}
        choices = levels if s >= first and not weak[s] else []  # no change starts in a weak slot
        for p, st in states:
            tried: set[float] = set()
            for q in (choices or [p]):
                path_sp = _ramp(p, q, e - s)
                reached = path_sp[-1]  # a short block may end a ramp early: the state is where it got to
                if reached in tried:  # the same ramp as a nearer level: already simulated
                    continue
                tried.add(reached)
                w = _writes(p, reached)
                if st.writes + w > max_changes:
                    continue
                traj = sim(fit, st.rows, path_sp, _shifted(inputs, s))
                if traj is None or len(traj.t_room) < e - s:
                    return None
                cost = st.cost + WRITE_COST * w
                for k, i in enumerate(range(s, e)):
                    if weak[i]:
                        cost += WEAK_COST * (path_sp[k] - current) ** 2
                    else:
                        cost += _step_cost(traj.t_room[k] - target[i], band)
                rows = (st.rows + _rows(times[s:e], traj, path_sp, _shifted(inputs, s), st.t_end))[-ROWS_KEPT:]
                key = _key(reached, traj.t_room[e - s - 1], rows, lag_steps)
                best = nxt.get(key)
                if best is not None and best[1].cost <= cost:
                    continue
                nxt[key] = (reached, _Path(cost=cost, setpoints=st.setpoints + path_sp,
                                           t_room=st.t_room + list(traj.t_room[: e - s]), rows=rows,
                                           writes=st.writes + w, t_end=traj.t_room[e - s - 1]))
        # Keep the cheapest few per setpoint level, not the cheapest overall: a path that coasts
        # early pays its comfort cost early and would be dropped before its savings show.
        by_level: dict[float, list[tuple[float, _Path]]] = {}
        for item in sorted(nxt.values(), key=lambda x: x[1].cost):
            kept = by_level.setdefault(item[0], [])
            if len(kept) < PER_LEVEL:
                kept.append(item)
        states = [x for kept in by_level.values() for x in kept]
    # What happens after the horizon isn't simulated: a plan ending well below what its last target
    # needs would leave the next one a cold start, so that costs too.
    end_need = next((need[i] for i in range(len(need) - 1, -1, -1) if not weak[i]), current)

    def total(p: _Path) -> float:
        short = max(0.0, end_need - p.setpoints[-1]) if p.setpoints else 0.0
        return p.cost + TERMINAL_COST * short * short
    return min((x[1] for x in states), key=lambda x: (total(x), x.writes))


def _nearest(levels: Sequence[float], v: float) -> float:
    return min(levels, key=lambda x: (abs(x - v), x))


def _default_path(room, blocks, first, levels, current, need, weak, max_changes, fit, start, inputs, sim,
                  n) -> _Path:
    """The heating type's default lead: each block at what its steps (and the lead after them) need."""
    lead = default_lead(room.heating_type) // PLAN_STEP
    want = []
    for i in range(n):  # raise `lead` early (the most any strong step within the lead needs), lower on time
        window = [need[j] for j in range(i, min(n, i + lead + 1)) if not weak[j]]
        want.append(max(window) if window else current)
    setpoints: list[float] = []
    level, writes = current, 0
    for s, e in blocks:
        if s >= first and not weak[s]:  # no change starts in a weak slot
            q = _nearest(levels, max(want[s:e]))
            w = _writes(level, q)
            if writes + w <= max_changes:
                path_sp = _ramp(level, q, e - s)
                writes += w
                level = path_sp[-1]
            else:
                path_sp = [level] * (e - s)
        else:
            path_sp = [level] * (e - s)
        setpoints += path_sp
    t_room: list[float | None] = [None] * n
    if sim is not None and fit is None:  # no fit at all: predict with the heating type's typical values
        make = getattr(_thermal(), "default_fit", None)
        fit = make(room.heating_type, now=start[-1].start) if make is not None and start else None
    if sim is not None and fit is not None:
        traj = sim(fit, start, setpoints, inputs)
        if traj is not None and len(traj.t_room) >= n:
            t_room = list(traj.t_room[:n])
    return _Path(cost=0.0, setpoints=setpoints, t_room=t_room, writes=writes)


_PART_GROUP = {"room_type": "floor"}   # the bathroom's extra floor share reads as the floor
PART_MIN = 0.1                          # K: a part that moved less than this doesn't explain a change
WHY_WINDOW = 9                          # steps (2 h) after a change in which the moving part is looked for


def _time_of_day(t: datetime, z: tzinfo) -> str:
    h = t.astimezone(z).hour
    return ("morning" if 5 <= h < 11 else "midday" if 11 <= h < 14 else "afternoon" if 14 <= h < 18
            else "evening" if 18 <= h < 22 else "overnight")


def _parts(target: PlanTarget) -> dict[str, float]:
    out: dict[str, float] = {}
    for p in target.parts:
        if p.delta is not None:
            code = _PART_GROUP.get(p.code, p.code)
            out[code] = out.get(code, 0.0) + p.delta
    return out


def _moved_part(targets: Sequence[PlanTarget], i: int, ref: PlanTarget, rising: bool, z: tzinfo) -> str | None:
    """What in the correction moved between ``ref`` and the next WHY_WINDOW steps from ``i``, in the
    direction the change answers (a raise answers a colder feel, a lowering a warmer one)."""
    base = _parts(ref)
    best: tuple[float, str, int] | None = None
    for k in range(i, min(len(targets), i + WHY_WINDOW)):
        now = _parts(targets[k])
        for code in set(base) | set(now):
            d = now.get(code, 0.0) - base.get(code, 0.0)
            if (d < 0) == rising and abs(d) >= PART_MIN and (best is None or abs(d) > abs(best[0])):
                best = (d, code, k)
    if best is None:
        return None
    d, code, k = best
    tod = _time_of_day(targets[k].time, z)
    when = "overnight" if tod == "overnight" else ("at midday" if tod == "midday" else f"this {tod}")
    size, warmer = abs(d), d > 0
    if code == "sun":
        if warmer:
            return f"the {tod} sun makes it feel {size:.1f} K warmer" if tod != "overnight" else                 f"sun makes it feel {size:.1f} K warmer"
        return (f"the sun going down makes it feel {size:.1f} K cooler" if tod in ("afternoon", "evening")
                else f"less sun makes it feel {size:.1f} K cooler")
    if code == "glass":
        return f"the windows feel {size:.1f} K {'less cold' if warmer else 'colder'} {when}"
    if code == "floor":
        return (f"the warm floor makes it feel {size:.1f} K warmer {when}" if warmer
                else f"the floor cools, so it feels {size:.1f} K cooler {when}")
    if code == "radiators":
        return f"the radiators make it feel {size:.1f} K {'warmer' if warmer else 'cooler'} {when}"
    if code == "humidity":
        return f"humidity makes it feel {size:.1f} K {'warmer' if warmer else 'cooler'}"
    return None


def _change_reasons(changes, times, targets, target, room, z, current, since=None) -> list[Reason]:
    out: list[Reason] = []
    n = len(times)
    index = {t: i for i, t in enumerate(times)}
    prev = current
    shown_until = -1
    ref = since or targets[0]  # when the setpoint was last set: what moved since explains a change
    feels = [x.feels_like for x in targets]
    for t, v in changes:
        i = index[t]
        rising = v > prev
        prev_v, prev = prev, v
        if i <= shown_until:  # the rest of a ramp already explained
            continue
        # Warm on time / ease off: driven by a change in the feels-like target itself.
        j = next((j for j in range(i, min(n, i + 17))
                  if (feels[j] > feels[i] + 0.2 if rising else feels[j] < feels[i] - 0.2)), None)
        end = i
        while end + 1 < n and any(c[0] == times[end + 1] for c in changes):
            end += 1
        shown_until = end
        final = next(val for tt, val in reversed(changes) if index[tt] <= end)
        if rising and j is not None and j > i:
            text = (f"starts warming at {_hm(t, z)} so the room feels {targets[j].feels_like:.1f} by "
                    f"{_hm(times[j], z)}: {_NOUN[room.heating_type]} takes about {_duration(j - i)}")
        elif not rising and j is not None and j > i:
            text = (f"lowers to {final:.1f} at {_hm(t, z)} so the room eases to feel "
                    f"{targets[j].feels_like:.1f} by {_hm(times[j], z)} without overshooting")
        else:
            verb = "raises" if rising else "lowers"
            moved = feels[i] - ref.feels_like
            if (moved > 0) == rising and abs(moved) >= 0.2:  # the target changed before this change
                text = (f"{verb} to {final:.1f} at {_hm(t, z)} to feel like {feels[i]:.1f} "
                        f"instead of {ref.feels_like:.1f}")
            elif why := _moved_part(targets, i, ref, rising, z):  # the correction moved, not the target
                text = f"{verb} to {final:.1f} at {_hm(t, z)}: {why}"
            else:
                text = f"{verb} to {final:.1f} at {_hm(t, z)} to feel like {feels[i]:.1f}"
        out.append(Reason(code="plan_change", text=text, delta=round(final - prev_v, 3)))
        ref = targets[i]
    return out
