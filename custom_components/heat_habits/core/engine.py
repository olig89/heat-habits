"""``RoomEngine``: one room's learning state, driven hourly and nightly.

The HA runtime (lane C) and the replay tool drive the same engine; neither
has logic of its own. Each call takes a ``RoomHistory`` and a ``now`` and
reads nothing at or after ``now`` for learning (the current state, at
``now``, is what an hourly step shows).

- ``hourly_step``: learn settled setpoint changes (once each, behind a
  watermark), apply comfort reports made by now, then blend, feels-like,
  suggestion, heating check, time to temperature and agreement.
- ``nightly_refit``: sensor biases, the thermal fit and preferences from the
  history before now. On a new engine this is the bootstrap.

Sun roles (see ``core/api.md``): the blend uses sun on the façade as role 3
(sensor bias), the thermal rows as role 2 (sun heating the room), and
feels-like as role 1 (sun on people). They are the same geometric quantity
(``sun_on_facade``, cloud-scaled) feeding three different terms.
"""

from __future__ import annotations

import statistics
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from functools import cached_property
from typing import Any

from .auto import MODES, REPLAN_AGE, WRITE_SPACING, AutoState, Decision, Hold, WriteRecord, choose, is_echo
from .auto import LOW_WEIGHT, plan_hold_end, take_changes, writes_today
from .auto import MAX_WRITES_PER_DAY as _MAX_WRITES
from .blend import blend, effective_sources, learn_biases, readings_at, source_series, sources, sun_at
from .comfort import feels_like
from .conditions import conditions_at
from .forecast import outdoor_path
from .planner import PLAN_STEP, PLAN_STEPS, Plan, PlanTarget
from .planner import plan as make_plan
from .lessons import lessons_from_changes, link_held, report_targets
from .preferences import NEIGHBOUR_BORROW, Preferences, fit_preferences, frozen_default, preferred
from .series import (
    DAY,
    QUARTER,
    align,
    climate_series,
    duty,
    heating_series,
    make_series,
    resample,
    setpoint_changes,
    value_at,
)
from .slots import SLOTS_PER_DAY, slot_of, zone
from .suggest import agreement, suggest
from .sunlight import sunlight_at
from .thermal import SimInputs, fit_thermal, heat_up_rate, predict, time_to_temperature
from .types import (
    BlendResult,
    ComfortReport,
    Conditions,
    DayType,
    FeelsLike,
    HeatingEffect,
    HubConfig,
    Lesson,
    Reason,
    RoomConfig,
    RoomHistory,
    RoomState,
    SensorBias,
    Series,
    SetpointChange,
    Slot,
    ThermalFit,
    ThermalRow,
)

LESSON_KEEP = timedelta(days=365)
SUGGESTION_KEEP = timedelta(days=15)
THERMAL_WINDOW = timedelta(days=90)
DEFAULT_LOOKBACK = 14            # days searched back for each slot's setpoint (frozen default)
EXPECTED_WINDOW = timedelta(hours=4)
REBASE_MIN = 0.01                # K: a smaller blend shift leaves stored targets as they are
REFREEZE_BIAS = 0.2              # K change in the thermostat sensor bias at a refit that re-freezes the default
IDLE_DUTY = 0.05                 # heating duty over the last hour at or below this counts as idle
SUN_SENSOR_NOTE = 0.5            # K at full sun: the only sensor is "often in sun"
_EFFECTIVE = (HeatingEffect.WORKS, HeatingEffect.WEAK)


class _View:
    """One history, with the series the engine reads built once."""

    def __init__(self, room: RoomConfig, history: RoomHistory) -> None:
        self.room = room
        self.history = history

    @cached_property
    def src(self) -> dict[str, Series]:
        return source_series(self.room, self.history)

    @cached_property
    def heating(self) -> Series:
        return heating_series(self.room, self.history)

    @cached_property
    def thermostat(self) -> Series:
        return climate_series(self.history.climate, "current_temperature", self.history.end)

    @cached_property
    def setpoint(self) -> Series:
        return climate_series(self.history.climate, "setpoint", self.history.end)

    @cached_property
    def heat_setpoint(self) -> Series:
        """The setpoint while the thermostat is heating (None in any other mode): the thermal rows."""
        return make_series(((r.time, r.setpoint if r.hvac_mode == "heat" else None) for r in self.history.climate),
                           self.history.end)

    @cached_property
    def changes(self) -> list[SetpointChange]:
        return setpoint_changes(self.history.climate)

    def series(self, entity_id: str | None) -> Series | None:
        return self.history.series.get(entity_id) if entity_id else None


def _report_key(r: ComfortReport) -> str:
    return "|".join((r.made_at.isoformat(), r.feeling.value, r.start.isoformat() if r.start else "",
                     r.end.isoformat() if r.end else "", r.user_id or ""))


class RoomEngine:
    """One room's learning state. Only this class holds state; the models are pure."""

    # 2 (HH-24): frozen defaults remade. Auto's state (HH-33) only adds keys, which older versions
    # ignore, so it stays 2 (HH-43): a downgrade to v0.1.x keeps what was learnt.
    STORAGE_VERSION = 2

    def __init__(self, room: RoomConfig, hub: HubConfig) -> None:
        self._room = room
        self._hub = hub
        self._biases: dict[str, SensorBias] = {}
        self._fit: ThermalFit | None = None
        self._prefs: Preferences | None = None
        self._default: dict[Slot, float] | None = None
        self._lessons: list[Lesson] = []
        self._reports: list[ComfortReport] = []
        self._targets: dict[str, list[tuple[datetime, float, float]]] = {}
        self._watermark: datetime | None = None
        self._skip_until: datetime | None = None
        self._suggestions: list[tuple[datetime, float]] = []
        self._last_state: RoomState | None = None
        self._last_new: tuple[datetime, tuple[Lesson, ...]] | None = None
        self._dirty = True
        self._auto = AutoState()
        self._plan_price: str | None = None

    # --- properties ----------------------------------------------------------------------

    @property
    def room(self) -> RoomConfig:
        return self._room

    @property
    def lessons(self) -> tuple[Lesson, ...]:
        return tuple(self._lessons)

    @property
    def reports(self) -> tuple[ComfortReport, ...]:
        return tuple(self._reports)

    @property
    def fit(self) -> ThermalFit | None:
        return self._fit

    @property
    def biases(self) -> Mapping[str, SensorBias]:
        return dict(self._biases)

    @property
    def last_state(self) -> RoomState | None:
        return self._last_state

    @property
    def preferences(self) -> Preferences | None:
        return self._prefs

    @property
    def plan(self) -> Plan | None:
        """The current plan (the day graph's next 12 h)."""
        return self._auto.plan

    @property
    def hold(self) -> Hold | None:
        """The hold in force, if any (it may have ended: compare ``until`` with now)."""
        return self._auto.hold

    @property
    def write_log(self) -> tuple[WriteRecord, ...]:
        return tuple(self._auto.write_log)

    @property
    def default(self) -> Mapping[Slot, float] | None:
        return None if self._default is None else dict(self._default)

    # --- moments -------------------------------------------------------------------------

    def _blend(self, view: _View, t: datetime, *, expected: float | None = None) -> BlendResult:
        readings = readings_at(t, self._room, view.history, series=view.src)
        return blend(readings, self._biases, room=self._room,
                     sun_on_facade=sun_at(t, self._room, self._hub, view.history),  # role 3
                     expected_temp=expected)

    def _moment(self, view: _View, t: datetime, *, expected: float | None = None
                ) -> tuple[BlendResult, Conditions, FeelsLike | None]:
        b = self._blend(view, t, expected=expected)
        c = conditions_at(t, room=self._room, hub=self._hub, history=view.history, t_room=b.t_room,
                          heating=view.heating, thermostat=view.thermostat)
        return b, c, feels_like(c, self._room)

    def _feels_like_of(self, view: _View):
        def of(t: datetime, setpoint: float) -> tuple[float, Conditions | None]:
            b, c, f = self._moment(view, t)
            if f is None:
                return setpoint, c
            return setpoint + f.correction - b.thermostat_sensor_bias, c
        return of

    def _feels_like_at(self, view: _View):
        def at(t: datetime) -> float | None:
            f = self._moment(view, t)[2]
            return None if f is None else f.value
        return at

    def _rows(self, view: _View, start: datetime, end: datetime) -> list[ThermalRow]:
        """15-min thermal rows over ``[start, end)``: blended room temperature, duty, inputs."""
        start = align(max(start, view.history.start), QUARTER)
        if start < view.history.start:
            start += QUARTER
        end = align(end, QUARTER)
        if end <= start:
            return []
        ids = sources(self._room)
        cols = {e: resample(view.src[e], start, end, QUARTER, how="mean") for e in ids}
        duty = resample(view.heating, start, end, QUARTER, how="duty")

        def col(s: Series | None) -> list[float | None]:
            return [v for _, v in resample(s, start, end, QUARTER, how="mean")] if s else [None] * len(duty)

        t_out = col(view.series(self._hub.outdoor))
        t_flow = col(view.series(self._hub.flow_temperature))
        setpoint = col(view.heat_setpoint)   # HH-30's thermostat model learns from these two
        t_thermostat = col(view.thermostat)
        nbr_cols = [col(s) for s in view.history.neighbours.values()]
        rows = []
        for k, (t0, d) in enumerate(duty):
            s = sun_at(t0 + QUARTER / 2, self._room, self._hub, view.history)
            b = blend({e: cols[e][k][1] for e in ids}, self._biases, room=self._room, sun_on_facade=s)  # role 3
            nb = [c[k] for c in nbr_cols if c[k] is not None]
            rows.append(ThermalRow(start=t0, t_room=b.t_room, duty=d, t_out=t_out[k],
                                   sun=s,  # role 2: sun heating the room's air and slab
                                   t_flow=t_flow[k], t_neighbour=statistics.fmean(nb) if nb else None,
                                   setpoint=setpoint[k], t_thermostat=t_thermostat[k]))
        return rows

    # --- learning ------------------------------------------------------------------------

    def _learn(self, view: _View, now: datetime) -> tuple[Lesson, ...]:
        wm = self._watermark
        if self._skip_until is not None and (wm is None or self._skip_until > wm):
            wm = self._skip_until
        # Our own writes coming back (even without their context) are never lessons.
        new_changes = [c for c in view.changes if (wm is None or c.time > wm)
                       and not is_echo(c, self._auto.write_log, step=self._room.step)]
        found, settled = lessons_from_changes(new_changes, room_id=self._room.room_id, now=now,
                                              tz=self._hub.tz, feels_like_of=self._feels_like_of(view))
        self._watermark = settled if wm is None else max(wm, settled)
        low = set(self._auto.low_weight)  # a reaction to the plan's pre-heat or coast, maybe not a preference
        found = [replace(x, weight=x.weight * LOW_WEIGHT) if x.time in low else x for x in found]
        known = {x.time for x in self._lessons}
        found = [x for x in found if x.time not in known]
        if found:
            self._lessons = link_held(self._lessons + found, self._hub.tz)
            self._dirty = True
        cutoff = now - LESSON_KEEP
        if self._lessons and self._lessons[0].time < cutoff:
            self._lessons = [x for x in self._lessons if x.time >= cutoff]
            self._dirty = True
        mine = {x.time for x in found}
        return tuple(x for x in self._lessons if x.time in mine)

    def _apply_reports(self, view: _View, now: datetime) -> None:
        for r in self._reports:
            key = _report_key(r)
            if key in self._targets or r.made_at > now:
                continue
            prefs = self._prefs
            self._targets[key] = report_targets(
                r, now=now, tz=self._hub.tz, occupied=view.series(self._room.occupancy),
                feels_like_at=self._feels_like_at(view),
                preferred_at=None if prefs is None else (
                    lambda t, p=prefs: preferred(p, slot_of(t, self._hub.tz))[0]))
            self._dirty = True

    def _make_default(self, view: _View, now: datetime) -> dict[Slot, float]:
        """Frozen default: per slot, **the setpoint as felt** when it was set: ``setpoint +
        correction - thermostat_sensor_bias`` at the conditions then (sun on people left out: it
        comes and goes). Never the room's own temperature: a room running above its setpoint
        (heat from neighbours, sun) must not pull the suggestion up to where it already is.

        A setpoint set before the data starts is valued a day into the data (not into the
        history, which can start long before the data), once the 24 h duty behind the floor
        term is known. Where the room temperature is unknown then, the setpoint stands in for it.
        """
        z = zone(self._hub.tz)
        h = view.history
        firsts = [next((t for t, v in s.points if v is not None), None) for s in view.src.values()]
        data_start = min((t for t in firsts if t is not None), default=h.start)
        earliest = min(max(h.start, data_start) + DAY, now)
        cache: dict[tuple[datetime, float], float] = {}

        def value(t_set: datetime, sp: float) -> float:
            t = min(max(t_set, earliest), now)
            if (t, sp) not in cache:
                b, c, _ = self._moment(view, t)
                c = replace(c, t_room=sp if c.t_room is None else c.t_room, sun_on_facade=0.0,
                            sun_walls=tuple(0.0 for _ in c.sun_walls))
                f = feels_like(c, self._room)
                cache[(t, sp)] = sp + (f.correction if f else 0.0) - b.thermostat_sensor_bias
            return cache[(t, sp)]

        def set_at(t: datetime, sp: float) -> datetime:
            last = h.start
            for c in view.changes:
                if c.time > t:
                    break
                if abs(c.new - sp) < 1e-6:
                    last = c.time
            return last

        out: dict[Slot, float] = {}
        today = now.astimezone(z).date()
        for d in DayType:
            for i in range(SLOTS_PER_DAY):
                for back in range(DEFAULT_LOOKBACK + 1):
                    day = today - timedelta(days=back)
                    t = datetime(day.year, day.month, day.day, i // 2, 30 * (i % 2) + 15, tzinfo=z)
                    if t >= now or slot_of(t, z) != Slot(day_type=d, index=i):
                        continue
                    if t < h.start:
                        break
                    sp = value_at(view.setpoint, t)
                    if sp is None:
                        continue
                    out[Slot(day_type=d, index=i)] = round(value(set_at(t, sp), sp), 3)
                    break
        if not out:  # no setpoint in the lookback: the last one known, as felt when it was set
            last = next((r.setpoint for r in reversed(h.climate) if r.time < now and r.setpoint is not None),
                        None)
            if last is not None:
                return frozen_default(round(value(set_at(now, last), last), 3))
        return frozen_default(out)

    def _refit_preferences(self, now: datetime) -> None:
        targets = [x for ts in self._targets.values() for x in ts]
        self._prefs = fit_preferences(self._lessons, targets, now=now, tz=self._hub.tz,
                                      default=self._default or {})
        self._dirty = False

    # --- the two schedules ---------------------------------------------------------------

    def hourly_step(self, now: datetime, history: RoomHistory) -> RoomState:
        """Learn new settled changes, apply reports made by now, then blend, feels-like, suggestion,
        heating check, time to temperature and agreement. Safe to call off the hour; the same
        now and history give the same state."""
        view = _View(self._room, history)
        if self._last_new is not None and self._last_new[0] == now:
            self._learn(view, now)
            new = self._last_new[1]
        else:
            new = self._learn(view, now)
            self._last_new = (now, new)
        if self._default is None:
            self._default = self._make_default(view, now)
            self._dirty = True
        if self._dirty or self._prefs is None:
            self._refit_preferences(now)
        self._apply_reports(view, now)  # bounded by the preferences in effect before it
        if self._dirty:
            self._refit_preferences(now)

        expected = self._expected(view, now)
        b, c, f = self._moment(view, now, expected=expected)
        fit = self._fit
        effect = fit.heating_effect if fit else HeatingEffect.UNKNOWN
        notes = self._notes()
        if f is None:
            state = RoomState(time=now, room_id=self._room.room_id, conditions=c, blend=b,
                              heating_effect=effect, lesson_count=len(self._lessons), new_lessons=new,
                              reasons=notes + (Reason(code="no_temperature", text="no room temperature now"),))
            self._last_state = state
            return state

        slot = slot_of(now, self._hub.tz)
        pref, conf, count = preferred(self._prefs, slot)
        # A room above its setpoint with the heating idle (warmed by neighbours, sun, appliances).
        sp_now = value_at(view.setpoint, now)
        idle = duty(view.heating, now - timedelta(hours=1), now)
        warm_idle = (sp_now is not None and b.t_room is not None and b.t_room > sp_now
                     and (idle is None or idle <= IDLE_DUTY))
        args = dict(now=now, room=self._room, slot=slot, preferred_feels_like=pref, confidence=conf,
                    lesson_count=count, feels_like=f, blend=b, heating_effect=effect, lessons=self._lessons,
                    conditions=c, reports=self._reports_for(slot), tz=self._hub.tz,
                    current_setpoint=sp_now, warm_idle=warm_idle)
        s = suggest(**args)

        rate = ttt = None
        if fit is not None and fit.reliable and effect in _EFFECTIVE:
            lag = fit.lag or timedelta(0)
            rows = self._rows(view, now - lag - timedelta(hours=1), now)
            if rows:
                rate = heat_up_rate(fit, rows[-1])
                target = s.setpoint - b.thermostat_sensor_bias
                ttt = time_to_temperature(fit, rows, target=target)
                if ttt is None and b.t_room is not None and b.t_room < target:
                    s = suggest(**args, beyond_reach=True)

        self._suggestions = [p for p in self._suggestions if now - SUGGESTION_KEEP <= p[0] < now]
        self._suggestions.append((now, s.setpoint))
        agree, n = agreement(view.changes, self._suggestions, now=now, step=self._room.step)

        state = RoomState(time=now, room_id=self._room.room_id, conditions=c, blend=b, feels_like=f,
                          suggestion=s, heating_effect=effect, heat_up_rate=rate, time_to_temperature=ttt,
                          agreement=agree, agreement_n=n, lesson_count=len(self._lessons), new_lessons=new,
                          reasons=notes)
        self._last_state = state
        return state

    def _reports_for(self, slot: Slot) -> list[ComfortReport]:
        """The applied reports that cover this slot or one it borrows from (±2 slots, same day
        type): the ones a suggestion here may cite."""
        z = self._hub.tz

        def near(s: Slot) -> bool:
            return s.day_type is slot.day_type and abs(s.index - slot.index) <= max(NEIGHBOUR_BORROW)
        return [r for r in self._reports
                if any(near(slot_of(t, z)) for t, _, _ in self._targets.get(_report_key(r), ()))]

    def _expected(self, view: _View, now: datetime) -> float | None:
        """The heat-up model's expectation for a one-sensor room (blend's ``expected_temp``)."""
        fit = self._fit
        if len(effective_sources(self._room, self._biases)) != 1 or fit is None or not fit.reliable:
            return None
        rows = self._rows(view, now - EXPECTED_WINDOW, now)
        start = next((r.t_room for r in rows if r.t_room is not None), None)
        if not rows or start is None:
            return None
        return predict(fit, rows, t_start=start)

    def _notes(self) -> tuple[Reason, ...]:
        notes = []
        ids = effective_sources(self._room, self._biases)
        if len(ids) == 1 and (b := self._biases.get(ids[0])) and b.sun >= SUN_SENSOR_NOTE:
            notes.append(Reason(code="sensor_in_sun", text="the only sensor is often in the sun: "
                                                           "another sensor in the room would help"))
        if self._fit is not None and self._fit.reason:
            notes.append(Reason(code="thermal", text=self._fit.reason))
        return tuple(notes)

    # --- Auto (HH-33) --------------------------------------------------------------------

    def decide(self, now: datetime, history: RoomHistory, *, mode: str, paused: bool = False,
               price_now: str | None = None,
               limits: tuple[float | None, float | None, float | None] | None = None) -> Decision:
        """What Auto does now (see ``core/auto.py`` for the rules). Plans when the plan is missing,
        an hour old, past a planned change, the price advice changed, or the thermostat changed;
        never writes from a plan older than 2 h. ``limits`` = the thermostat's (min_temp,
        max_temp, target_temp_step), any of them None."""
        mode = mode if mode in MODES else "suggest"
        view = _View(self._room, history)
        t_min, t_max, t_step = limits or (None, None, None)
        step = t_step or self._room.step
        lo = max(self._room.clamp_min, t_min) if t_min is not None else self._room.clamp_min
        hi = min(self._room.clamp_max, t_max) if t_max is not None else self._room.clamp_max
        live = value_at(view.setpoint, now)
        st = self._auto
        started = take_changes(st, view.changes, now=now, step=step,
                               hold_end=lambda c: plan_hold_end(st.plan, c))
        if st.hold is not None and now >= st.hold.until:
            st.hold = None
        plan = st.plan
        stale = (plan is None or now - plan.made_at >= REPLAN_AGE or bool(started)
                 or price_now != self._plan_price
                 or any(plan.made_at < t <= now for t, _ in plan.changes))
        if stale and live is not None:
            st.plan = self._make_plan(view, now, live, price_now=price_now, step=step, lo=lo, hi=hi)
            self._plan_price = price_now
        return choose(st, now=now, mode=mode, paused=paused, live=live, step=step, lo=lo, hi=hi,
                      tz=self._hub.tz)

    def record_write(self, time: datetime, value: float, *, context_id: str | None = None,
                     confirmed: bool = True) -> None:
        """The HA layer wrote ``value`` (after its own re-check): the write log and last write.
        ``confirmed=False`` when the thermostat didn't read it back yet: its echo is then
        recognised for ``ECHO_WINDOW_UNCONFIRMED`` (30 min) instead of 10 min (HH-43)."""
        self._auto.record_write(time, value, context_id, confirmed=confirmed)

    def _make_plan(self, view: _View, now: datetime, live: float, *, price_now: str | None, step: float,
                   lo: float, hi: float) -> Plan:
        """The next 12 h: targets from the preferences, corrections from the forecast."""
        h = view.history
        if self._default is None:
            self._default = self._make_default(view, now)
            self._dirty = True
        if self._dirty or self._prefs is None:
            self._refit_preferences(now)
        t0 = align(now, QUARTER)
        start = self._rows(view, t0 - timedelta(hours=6), t0)
        b, c, _ = self._moment(view, now)
        bias = b.thermostat_sensor_bias
        outdoor = outdoor_path(h.sun, now=t0, steps=PLAN_STEPS, measured_now=c.t_out)
        targets, sun = [], []
        for k in range(PLAN_STEPS):
            t = t0 + k * PLAN_STEP
            light = sunlight_at(t + PLAN_STEP / 2, self._room, self._hub, h)  # forecast sunshine
            ck = replace(c, time=t, t_out=outdoor[k][1], sun_on_facade=light.value, sun_walls=light.walls,
                         sun_source=light.source, sun_elevation=light.elevation, sun_azimuth=light.azimuth,
                         cloud=light.cloud)
            fl = feels_like(ck, self._room)
            pref, conf, count = preferred(self._prefs, slot_of(t, self._hub.tz))
            targets.append(PlanTarget(time=t, feels_like=pref, confidence=conf, lessons=count,
                                      correction=fl.correction if fl else 0.0, bias=bias,
                                      parts=fl.parts if fl else ()))
            sun.append(light.value)  # role 2: sun heating the room
        t_out = tuple(v for _, v in outdoor) if all(v is not None for _, v in outdoor) else ()
        st = self._auto
        earliest = now
        if st.hold is not None and st.hold.until > earliest:
            earliest = st.hold.until
        if st.last_write is not None and st.last_write.time + WRITE_SPACING > earliest:
            earliest = st.last_write.time + WRITE_SPACING
        left = max(0, _MAX_WRITES - writes_today(st.write_log, now, self._hub.tz))
        # What the target and correction were when the current setpoint was set (a person, an
        # automation or our last write): the reasons explain a change by what moved since.
        since = None
        last = next((ch for ch in reversed(view.changes) if ch.time <= now), None)
        if last is not None and last.time >= h.start:
            _, c_set, f_set = self._moment(view, last.time)
            p_set = preferred(self._prefs, slot_of(last.time, self._hub.tz))
            if f_set is not None:
                since = PlanTarget(time=last.time, feels_like=p_set[0], confidence=p_set[1], lessons=p_set[2],
                                   correction=f_set.correction, parts=f_set.parts)
        return make_plan(now=t0, room=replace(self._room, clamp_min=lo, clamp_max=hi), current_setpoint=live,
                         targets=targets, fit=self._fit, start=start, inputs=SimInputs(t_out=t_out, sun=tuple(sun)),
                         earliest_change=earliest, max_changes=left, price_now=price_now, tz=self._hub.tz,
                         since=since)

    def _rebase(self, view: _View, now: datetime, old: Mapping[str, SensorBias]) -> None:
        """Keep everything stored in feels-like terms consistent with a changed blend (HH-46).

        A lesson's feels-like target (and a report's, and the frozen default) was valued through the
        blend of its time. If the biases now say the room is ``shift`` K warmer or colder on the same
        readings, those targets meant ``shift`` K more or less too: shift them alike, so the
        suggestion doesn't drift by the bias change with no new information. ``shift`` is the median,
        over the last 24 h hourly, of new minus old room temperature on the same readings, sun left
        out (only the steady part carries over to other times)."""
        diffs = []
        for k in range(24):
            t = now - timedelta(hours=k, minutes=1)
            if t < view.history.start:
                break
            readings = readings_at(t, self._room, view.history, series=view.src)
            a = blend(readings, old, room=self._room, sun_on_facade=0.0).t_room
            b = blend(readings, self._biases, room=self._room, sun_on_facade=0.0).t_room
            if a is not None and b is not None:
                diffs.append(b - a)
        if not diffs:
            return
        shift = statistics.median(diffs)
        if abs(shift) < REBASE_MIN:
            return
        self._lessons = [replace(x, feels_like_target=round(x.feels_like_target + shift, 3)) for x in self._lessons]
        self._targets = {k: [(t, round(v + shift, 3), w) for t, v, w in ts] for k, ts in self._targets.items()}
        if self._default is not None:
            self._default = {sl: round(v + shift, 3) for sl, v in self._default.items()}
        self._dirty = True

    def nightly_refit(self, now: datetime, history: RoomHistory) -> None:
        """Refit sensor biases, the thermal model and preferences from history before ``now``.
        On a new engine this is the bootstrap: call it, then ``hourly_step``."""
        view = _View(self._room, history)
        probe = now - timedelta(minutes=1)
        old_biases = dict(self._biases)
        before = self._blend(view, probe).thermostat_sensor_bias if old_biases else None
        self._biases = learn_biases(self._room, self._hub, history, now=now, prior=self._biases)
        if old_biases:
            self._rebase(view, now, old_biases)
        # A material change in how the room is measured (e.g. a duplicate sensor no longer counted
        # twice, HH-45) changes the thermostat sensor bias: re-freeze the default with the new
        # biases (exact), so a room with no lessons stays at its current setpoint.
        after = self._blend(view, probe).thermostat_sensor_bias
        if before is not None and abs(after - before) > REFREEZE_BIAS and self._default is not None:
            self._default = None
            self._dirty = True
        rows = self._rows(view, now - THERMAL_WINDOW, now)
        self._fit = fit_thermal(rows, heating_type=self._room.heating_type, now=now, prior=self._fit)
        if self._default is None:
            self._default = self._make_default(view, now)
        self._refit_preferences(now)

    # --- inputs --------------------------------------------------------------------------

    def add_report(self, report: ComfortReport) -> None:
        """A comfort report; it takes effect at the first step at or after ``report.made_at``."""
        if all(_report_key(r) != _report_key(report) for r in self._reports):
            self._reports.append(report)
            self._reports.sort(key=lambda r: r.made_at)

    def skip_changes(self, until: datetime) -> None:
        """Never learn changes at or before ``until`` (the room was in mode off)."""
        if self._skip_until is None or until > self._skip_until:
            self._skip_until = until

    def reset(self) -> None:
        """Reset learning: lessons, reports, preferences and the frozen default. Sensor biases and
        the thermal fit stay (physics, refitted nightly anyway). Changes already seen stay seen."""
        self._lessons = []
        self._reports = []
        self._targets = {}
        self._prefs = None
        self._default = None
        self._last_new = None
        self._dirty = True

    # --- storage -------------------------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe state, including ``STORAGE_VERSION``."""
        default = None
        if self._default is not None:
            default = {d.value: [self._default.get(Slot(day_type=d, index=i)) for i in range(SLOTS_PER_DAY)]
                       for d in DayType}
        return {
            "version": self.STORAGE_VERSION,
            "room_id": self._room.room_id,
            "biases": {e: b.to_dict() for e, b in self._biases.items()},
            "fit": self._fit.to_dict() if self._fit else None,
            "preferences": self._prefs.to_dict() if self._prefs else None,
            "default": default,
            "lessons": [x.to_dict() for x in self._lessons],
            "reports": [r.to_dict() for r in self._reports],
            "report_targets": {k: [[t.isoformat(), v, w] for t, v, w in ts] for k, ts in self._targets.items()},
            "watermark": self._watermark.isoformat() if self._watermark else None,
            "skip_until": self._skip_until.isoformat() if self._skip_until else None,
            "suggestions": [[t.isoformat(), sp] for t, sp in self._suggestions],
            "last_state": self._last_state.to_dict() if self._last_state else None,
            **self._auto.to_dict(),  # hold, last_write, write_log, plan, hold_seen, low_weight (HH-33)
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, room: RoomConfig, hub: HubConfig) -> RoomEngine:
        """Restore from ``to_dict``. Older versions are migrated; a newer one is refused."""
        data = _migrate(dict(data))
        eng = cls(room, hub)
        eng._biases = {e: SensorBias.from_dict(b) for e, b in (data.get("biases") or {}).items()}
        eng._fit = ThermalFit.from_dict(data["fit"]) if data.get("fit") else None
        eng._prefs = Preferences.from_dict(data["preferences"]) if data.get("preferences") else None
        if data.get("default"):
            eng._default = {Slot(day_type=DayType(d), index=i): float(v)
                            for d, values in data["default"].items() for i, v in enumerate(values)
                            if v is not None}
        eng._lessons = [Lesson.from_dict(x) for x in data.get("lessons", ())]
        eng._reports = [ComfortReport.from_dict(r) for r in data.get("reports", ())]
        eng._targets = {k: [(datetime.fromisoformat(t), float(v), float(w)) for t, v, w in ts]
                        for k, ts in (data.get("report_targets") or {}).items()}
        eng._watermark = datetime.fromisoformat(data["watermark"]) if data.get("watermark") else None
        eng._skip_until = datetime.fromisoformat(data["skip_until"]) if data.get("skip_until") else None
        eng._suggestions = [(datetime.fromisoformat(t), float(sp)) for t, sp in data.get("suggestions", ())]
        eng._last_state = RoomState.from_dict(data["last_state"]) if data.get("last_state") else None
        eng._dirty = eng._prefs is None
        eng._auto = AutoState.from_dict(data)
        return eng


def _migrate(data: dict[str, Any]) -> dict[str, Any]:
    """Bring stored state up to ``STORAGE_VERSION`` (the hook for future versions)."""
    version = data.get("version", 1)
    if version > RoomEngine.STORAGE_VERSION:
        raise ValueError(f"engine state version {version} is newer than {RoomEngine.STORAGE_VERSION}")
    if version < 2:
        # HH-24: a version-1 frozen default could anchor on the room's own temperature instead of
        # the setpoint. Drop it and the preferences fitted on it; the next step remakes both.
        data |= {"default": None, "preferences": None}
    # Auto's hold, write log and plan (HH-33) are optional keys within version 2: absent, from_dict
    # starts them empty; v0.1.x ignores them. Bump the version only for a change older code can't read.
    data["version"] = RoomEngine.STORAGE_VERSION
    return data
