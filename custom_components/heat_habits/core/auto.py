"""Auto (HH-33): the core rules for writing a room's thermostat (``docs/v0.2-plan.md``).

The engine (``RoomEngine.decide``) plans; this module holds the persisted state and the rules
that turn a plan into at most one write, whatever the plan wants:

- **A person wins:** a change at the wall, in the app or of unknown origin holds the room for at
  least ``HOLD_MIN`` and until the plan's next planned change after that.
- **Another automation wins too:** its change holds the same way (and is never a lesson;
  ``lessons`` already ignores automation changes).
- **Our own writes** are recognised from the write log: a change to the written value, or to
  the thermostat's rounding of it, within ``ECHO_WINDOW`` of a write. They hold nothing and
  are never lessons.
- A change that comes out of a restart (``after_restart``) never starts a hold.
- **Hard limits:** at most ``MAX_STEP`` per write, one write per ``WRITE_SPACING``,
  ``MAX_WRITES_PER_DAY`` per local day, within the clamps and the thermostat's own limits.
- Nothing is written from a plan older than ``PLAN_MAX_AGE``, nor in a weak slot (borrowed, low
  confidence: no writes on weak data).
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from typing import Any

from .planner import Plan
from .slots import zone
from .types import ChangeSource, Reason, SetpointChange

HOLD_MIN = timedelta(hours=2)
ECHO_WINDOW = timedelta(minutes=10)
ECHO_WINDOW_UNCONFIRMED = timedelta(minutes=30)  # a write the thermostat didn't read back yet (HH-43)
WRITE_SPACING = timedelta(minutes=15)
MAX_WRITES_PER_DAY = 8
MAX_STEP = 0.5
PLAN_MAX_AGE = timedelta(hours=2)
REPLAN_AGE = timedelta(hours=1)
LOG_KEEP = timedelta(days=2)
ROUND_TOL = 0.25            # K a thermostat may round a written value by (its own step is at most 0.5)
LOW_WEIGHT = 0.5             # a person's change while the plan pre-heats or coasts weighs this much less
MODES = ("off", "suggest", "auto")


@dataclass(frozen=True, slots=True, kw_only=True)
class WriteRecord:
    time: datetime
    value: float
    context_id: str | None = None
    confirmed: bool = True       # False: not read back yet; its echo window is ECHO_WINDOW_UNCONFIRMED

    def to_dict(self) -> dict[str, Any]:
        return {"time": self.time.isoformat(), "value": self.value, "context_id": self.context_id,
                "confirmed": self.confirmed}

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> WriteRecord:
        return cls(time=datetime.fromisoformat(d["time"]), value=float(d["value"]), context_id=d.get("context_id"),
                   confirmed=bool(d.get("confirmed", True)))


@dataclass(frozen=True, slots=True, kw_only=True)
class Hold:
    since: datetime
    until: datetime
    why: str                 # "person" | "automation"
    setpoint: float

    def to_dict(self) -> dict[str, Any]:
        return {"since": self.since.isoformat(), "until": self.until.isoformat(), "why": self.why,
                "setpoint": self.setpoint}

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> Hold:
        return cls(since=datetime.fromisoformat(d["since"]), until=datetime.fromisoformat(d["until"]),
                   why=str(d["why"]), setpoint=float(d["setpoint"]))


@dataclass(frozen=True, slots=True, kw_only=True)
class Decision:
    time: datetime
    action: str              # "write" | "hold" | "none"
    setpoint: float | None = None
    assumed_setpoint: float | None = None
    hold_until: datetime | None = None
    next_check: datetime | None = None
    reasons: tuple[Reason, ...] = ()
    plan: Plan | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"time": self.time.isoformat(), "action": self.action, "setpoint": self.setpoint,
                "assumed_setpoint": self.assumed_setpoint,
                "hold_until": self.hold_until.isoformat() if self.hold_until else None,
                "next_check": self.next_check.isoformat() if self.next_check else None,
                "reasons": [r.to_dict() for r in self.reasons], "plan": self.plan.to_dict() if self.plan else None}


@dataclass
class AutoState:
    """What Auto keeps between decisions (persisted with the engine)."""

    hold: Hold | None = None
    write_log: list[WriteRecord] = field(default_factory=list)
    plan: Plan | None = None
    seen: datetime | None = None           # setpoint changes up to here are handled (holds)
    low_weight: list[datetime] = field(default_factory=list)  # people's changes during pre-heat/coast

    @property
    def last_write(self) -> WriteRecord | None:
        return self.write_log[-1] if self.write_log else None

    def to_dict(self) -> dict[str, Any]:
        return {"hold": self.hold.to_dict() if self.hold else None,
                "last_write": self.last_write.to_dict() if self.last_write else None,
                "write_log": [w.to_dict() for w in self.write_log],
                "plan": self.plan.to_dict() if self.plan else None,
                "hold_seen": self.seen.isoformat() if self.seen else None,
                "low_weight": [t.isoformat() for t in self.low_weight]}

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> AutoState:
        return cls(hold=Hold.from_dict(d["hold"]) if d.get("hold") else None,
                   write_log=[WriteRecord.from_dict(w) for w in d.get("write_log") or ()],
                   plan=Plan.from_dict(d["plan"]) if d.get("plan") else None,
                   seen=datetime.fromisoformat(d["hold_seen"]) if d.get("hold_seen") else None,
                   low_weight=[datetime.fromisoformat(t) for t in d.get("low_weight") or ()])

    def record_write(self, time: datetime, value: float, context_id: str | None = None, *,
                     confirmed: bool = True) -> None:
        self.write_log.append(WriteRecord(time=time, value=round(value, 3), context_id=context_id,
                                          confirmed=confirmed))
        self.write_log = [w for w in self.write_log if w.time >= time - LOG_KEEP]


def is_echo(change: SetpointChange, log: Sequence[WriteRecord], *, step: float) -> bool:
    """Our own write coming back: a change to the written value, or to the thermostat's rounding
    of it (within half a step, at least ROUND_TOL), within ECHO_WINDOW after a write
    (ECHO_WINDOW_UNCONFIRMED after one the thermostat hadn't read back)."""
    tol = max(step / 2.0, ROUND_TOL) + 1e-9
    return any(w.time <= change.time <= w.time + (ECHO_WINDOW if w.confirmed else ECHO_WINDOW_UNCONFIRMED)
               and abs(change.new - w.value) <= tol for w in log)


def round_step(value: float, step: float) -> float:
    """Half up to the thermostat's step."""
    return round(math.floor(value / step + 0.5 + 1e-9) * step, 3) if step > 0 else value


def writes_today(log: Sequence[WriteRecord], now: datetime, tz: str | tzinfo) -> int:
    z = zone(tz)
    day = now.astimezone(z).date()
    return sum(1 for w in log if w.time.astimezone(z).date() == day and w.time <= now)


def take_changes(state: AutoState, changes: Sequence[SetpointChange], *, now: datetime, step: float,
                 hold_end: Any) -> list[SetpointChange]:
    """Holds from the changes since the last call (``hold_end(change)`` gives a hold's end).
    Returns the changes that started a hold."""
    started = []
    for c in changes:
        if c.time > now or (state.seen is not None and c.time <= state.seen):
            continue
        state.seen = c.time if state.seen is None else max(state.seen, c.time)
        if c.after_restart or is_echo(c, state.write_log, step=step):
            continue
        why = "automation" if c.source is ChangeSource.AUTOMATION else "person"
        if why == "person" and state.plan is not None:
            ps = state.plan.step_at(c.time)
            if ps is not None and ps.phase in ("preheat", "coast"):
                state.low_weight.append(c.time)
        state.hold = Hold(since=c.time, until=hold_end(c), why=why, setpoint=c.new)
        started.append(c)
    state.low_weight = [t for t in state.low_weight if t >= now - LOG_KEEP]
    return started


def plan_hold_end(plan: Plan | None, change: SetpointChange) -> datetime:
    """At least HOLD_MIN, and until the plan's next planned change after that."""
    end = change.time + HOLD_MIN
    if plan is not None:
        nxt = plan.next_change(end - timedelta(microseconds=1))
        if nxt is not None:
            return nxt[0]
    return end


def choose(state: AutoState, *, now: datetime, mode: str, paused: bool, live: float | None,
           step: float, lo: float, hi: float, tz: str | tzinfo) -> Decision:
    """The decision under the hard limits (the plan is already in ``state.plan``)."""
    plan = state.plan
    reasons: list[Reason] = []
    nxt = plan.next_change(now) if plan else None
    next_check = nxt[0] if nxt else None

    def none(code: str, text: str, check: datetime | None = next_check) -> Decision:
        return Decision(time=now, action="none", assumed_setpoint=live, next_check=check,
                        reasons=(Reason(code=code, text=text), *reasons), plan=plan)

    if mode != "auto":
        return none("mode", f"mode is {mode}: Auto writes nothing")
    if paused:
        return none("paused", "Auto is paused: nothing is written")
    if live is None:
        return none("unavailable", "the thermostat's setpoint isn't known")
    hold = state.hold
    if hold is not None and now < hold.until:
        who = "a person's" if hold.why == "person" else "another automation's"
        text = f"holding {who} change to {hold.setpoint:.1f} until {hold.until.astimezone(zone(tz)):%H:%M}"
        return Decision(time=now, action="hold", assumed_setpoint=live, hold_until=hold.until,
                        next_check=hold.until, reasons=(Reason(code="hold", text=text),), plan=plan)
    if live < lo - 1e-9 or live > hi + 1e-9:
        # Someone else (an away mode, say) left it outside the limits: stepping back in would take
        # more than one write's worth, so Auto leaves it until a person or the other system moves it.
        side = f"below the lowest {lo:.1f}" if live < lo else f"above the highest {hi:.1f}"
        return none("out_of_range", f"the setpoint {live:.1f} is {side}: Auto leaves it as it is")
    if plan is None or now - plan.made_at > PLAN_MAX_AGE:
        return none("no_plan", "no current plan")
    target = plan.setpoint_at(now)
    if target is None:
        return none("no_plan", "the plan doesn't cover now")
    here = plan.step_at(now)
    if here is not None and here.weak:
        return none("weak", "little is learnt for now: the setpoint stays")
    target = min(max(target, lo), hi)
    last = state.last_write
    if abs(target - live) < step / 2.0 - 1e-9:
        return none("on_plan", f"on plan at {live:.1f}")
    if (last is not None and abs(target - last.value) < 1e-6
            and abs(live - last.value) <= max(step / 2.0, ROUND_TOL) + 1e-9):
        return none("rounded", f"the thermostat rounded {last.value:.2f} to {live:.1f}: not written again")
    if last is not None and now - last.time < WRITE_SPACING:
        return none("spacing", "one write per 15 min", check=last.time + WRITE_SPACING)
    if writes_today(state.write_log, now, tz) >= MAX_WRITES_PER_DAY:
        return none("daily_cap", f"{MAX_WRITES_PER_DAY} writes today: no more until tomorrow")
    move = min(max(target - live, -MAX_STEP), MAX_STEP)
    value = round_step(live + move, step)
    if abs(value - live) > MAX_STEP + 1e-9:  # a coarse thermostat step would overshoot the cap: go short
        value = round_step(live + move - math.copysign(step / 2.0, move), step)
    value = min(max(value, lo), hi)
    if abs(value - live) < 1e-9:
        return none("on_plan", f"on plan at {live:.1f}")
    why = next((r for r in plan.reasons if r.code == "plan_change"), None)
    verb = "raises" if value > live else "lowers"
    reasons = [Reason(code="write", text=f"{verb} the setpoint to {value:.1f} (plan: {target:.1f})",
                      delta=round(value - live, 3))]
    if why is not None:
        reasons.append(why)
    return Decision(time=now, action="write", setpoint=value, assumed_setpoint=live,
                    next_check=now + WRITE_SPACING if abs(target - value) >= step / 2.0 else next_check,
                    reasons=tuple(reasons), plan=plan)
