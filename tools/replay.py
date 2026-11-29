"""Replay a saved snapshot through Heat Habits, hour by hour, without Home Assistant.

    python tools/replay.py SNAPSHOT [--report FEELING:FROM:TO ...] [--room ROOM_ID] [--out DIR]
                           [--warmup HOURS] [--refit-hour H] [--open-meteo [--refetch]] [--auto]

SNAPSHOT is a snapshot folder (``room.json`` plus one CSV per entity; format
in ``custom_components/heat_habits/core/api.md``). For each room the engine
bootstraps after ``--warmup`` hours (default 24), steps hourly to the end,
and refits every night at ``--refit-hour`` (default 03:00 local) on data up
to that moment only. Comfort reports (the snapshot's own and ``--report``)
apply at their end time, never earlier.

``--report`` is ``too_cold:FROM:TO`` (or ``just_right`` / ``too_warm``); FROM
and TO are ISO dates or times, in the hub's timezone unless they carry an
offset, e.g. ``too_cold:2026-11-20T00:00:2026-11-22T23:00``.

``--open-meteo`` adds Open-Meteo's hourly sunshine for the snapshot's
location and period (rounded to 2 decimals; the archive API for periods
older than 92 days), cached as ``open_meteo.json`` in the snapshot folder so
reruns don't refetch (``--refetch`` replaces it). Sun precedence per room:
lux sensor, Open-Meteo, weather entity's cloud cover, none. Weather data by
Open-Meteo.com (CC BY 4.0).

Writes ``replay.csv`` (one row per room and hour: air, blended, feels-like
and its parts, the suggestion and its reasons) and ``replay.md`` (what it
saw, what it would have suggested and when, and why) into ``--out``
(default: a ``<snapshot name>-replay`` folder beside the snapshot folder).

``--auto`` (HH-35) also replays Auto: it decides every 15 minutes, lays the writes it would have
made over the recorded thermostat (a person's or another automation's recorded change still
wins and holds), and writes ``auto.csv`` (each decision, the plan's setpoint, target and
predicted room temperature against the recorded one) and ``auto.md`` (the limits checked,
writes per day, every write with its reason, holds). Open loop: the recorded room answered
the real setpoints, so it proves calm and limits, not comfort.
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # load core by path; never put core/ itself on sys.path
    sys.path.insert(0, str(ROOT))

from custom_components.heat_habits.core.blend import reference  # noqa: E402
from custom_components.heat_habits.core.auto import WriteRecord  # noqa: E402
from custom_components.heat_habits.core.engine import RoomEngine  # noqa: E402
from custom_components.heat_habits.core.open_meteo import CREDIT, parse, url_for_period  # noqa: E402
from custom_components.heat_habits.core.series import HOUR, align, climate_series, value_at  # noqa: E402
from custom_components.heat_habits.core.slots import zone  # noqa: E402
from custom_components.heat_habits.core.snapshot import Snapshot, load_snapshot  # noqa: E402
from custom_components.heat_habits.core.types import (  # noqa: E402
    ChangeSource,
    ClimateRecord,
    ComfortReport,
    Feeling,
    RoomConfig,
    RoomState,
    SunInputs,
)

PARTS = ("glass", "floor", "room_type", "radiators", "sun", "humidity")
COLUMNS = ("room", "time", "setpoint", "thermostat", "air", "blended", "t_out", "feels_like", "correction",
           *PARTS, "preferred", "suggestion_raw", "suggestion", "confidence", "slot", "lessons",
           "sun_source", "heating_effect", "time_to_temperature_min", "agreement", "new_lessons", "explanation", "reasons")
MD_CHANGES_SHOWN = 80


def parse_time(text: str, tz) -> datetime:
    t = datetime.fromisoformat(text.strip())
    return t if t.tzinfo else t.replace(tzinfo=tz)


def parse_report(arg: str, room_id: str, tz) -> ComfortReport:
    """``FEELING:FROM:TO``; FROM/TO may contain colons, so every split point is tried."""
    feeling, _, rest = arg.partition(":")
    try:
        feel = Feeling(feeling.strip().lower())
    except ValueError:
        raise argparse.ArgumentTypeError(f"unknown feeling {feeling!r} (too_cold, just_right, too_warm)") from None
    for i, ch in enumerate(rest):
        if ch != ":":
            continue
        try:
            start, end = parse_time(rest[:i], tz), parse_time(rest[i + 1:], tz)
        except ValueError:
            continue
        if end <= start:
            raise argparse.ArgumentTypeError(f"report {arg!r} ends before it starts")
        return ComfortReport(room_id=room_id, feeling=feel, start=start, end=end, made_at=end)
    raise argparse.ArgumentTypeError(f"can't read report {arg!r}: expected FEELING:FROM:TO")


@dataclass
class RoomRun:
    room: RoomConfig
    engine: RoomEngine
    states: list[RoomState]
    rows: list[dict]


def _fmt(v, nd=2):
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:.{nd}f}"
    return str(v)


OPEN_METEO_FILE = "open_meteo.json"


def fetch_json(url: str) -> dict:
    """GET ``url`` as JSON (urllib; tests replace this)."""
    with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310 (an https Open-Meteo URL)
        return json.load(resp)


def open_meteo_sun(snap: Snapshot, folder: Path, *, refetch: bool = False) -> SunInputs:
    """Open-Meteo sunshine for the snapshot, from ``open_meteo.json`` in its folder, else fetched
    once and cached there."""
    cache = folder / OPEN_METEO_FILE
    if cache.exists() and not refetch:
        data = json.loads(cache.read_text(encoding="utf-8"))
    else:
        url = url_for_period(snap.hub.latitude, snap.hub.longitude, snap.start, snap.end,
                             today=datetime.now(UTC).date())
        data = fetch_json(url)
        cache.write_text(json.dumps(data) + "\n", encoding="utf-8", newline="\n")
    return parse(data)


def replay_room(snap: Snapshot, room: RoomConfig, reports: Sequence[ComfortReport], *,
                warmup: timedelta = timedelta(hours=24), refit_hour: int = 3,
                sun: SunInputs | None = None) -> RoomRun:
    """Step one room's engine hourly over the snapshot; nightly refits see data up to then only.
    ``sun``: hourly sunshine (Open-Meteo) for the hub, when the caller has it."""
    z = zone(snap.hub.tz)
    history = snap.room_history(room.room_id)
    if sun is not None:
        history = replace(history, sun=sun)
    engine = RoomEngine(room, snap.hub)
    for r in [*snap.reports, *reports]:
        if r.room_id == room.room_id:
            engine.add_report(r)
    ref = reference(room) or room.climate
    thermostat = climate_series(history.climate, "current_temperature", history.end)
    t = align(snap.start + warmup, HOUR)
    if t < snap.start + warmup:
        t += HOUR
    first = True
    states, rows = [], []
    while t < snap.end:
        if first or t.astimezone(z).hour == refit_hour:
            engine.nightly_refit(t, history)
            first = False
        s = engine.hourly_step(t, history)
        states.append(s)
        readings = {x.entity_id: x.reading for x in (s.blend.sources if s.blend else ())}
        setpoint = next((r.setpoint for r in reversed(history.climate) if r.time <= t), None)
        parts = {p.code: p.delta for p in (s.feels_like.parts if s.feels_like else ())}
        sg = s.suggestion
        rows.append({
            "room": room.room_id,
            "time": t.astimezone(z).isoformat(),
            "setpoint": _fmt(setpoint, 1),
            "thermostat": _fmt(value_at(thermostat, t)),
            "air": _fmt(readings.get(ref)),
            "blended": _fmt(s.blend.t_room if s.blend else None),
            "t_out": _fmt(s.conditions.t_out if s.conditions else None, 1),
            "feels_like": _fmt(s.feels_like.value if s.feels_like else None),
            "correction": _fmt(s.feels_like.correction if s.feels_like else None),
            **{p: _fmt(parts.get(p)) for p in PARTS},
            "preferred": _fmt(sg.preferred_feels_like if sg else None),
            "suggestion_raw": _fmt(sg.raw_setpoint if sg else None),
            "suggestion": _fmt(sg.setpoint if sg else None, 1),
            "confidence": _fmt(sg.confidence if sg else None),
            "slot": sg.slot.label if sg else "",
            "lessons": s.lesson_count,
            "sun_source": (s.conditions.sun_source or "") if s.conditions else "",
            "heating_effect": s.heating_effect.value,
            "time_to_temperature_min": _fmt(None if s.time_to_temperature is None
                                            else round(s.time_to_temperature.total_seconds() / 60)),
            "agreement": _fmt(s.agreement),
            "new_lessons": "; ".join(f"{x.time.astimezone(z):%a %H:%M} {x.old_setpoint}->{x.new_setpoint} "
                                     f"({x.source.value})" for x in s.new_lessons),
            "explanation": sg.explanation if sg else "",
            "reasons": " | ".join(r.text for r in (sg.reasons if sg else s.reasons)),
        })
        t += HOUR
    return RoomRun(room=room, engine=engine, states=states, rows=rows)


def _mean(values) -> float | None:
    vals = [v for v in values if v is not None]
    return statistics.fmean(vals) if vals else None


def write_markdown(path: Path, snap: Snapshot, runs: Sequence[RoomRun], folder: Path) -> None:
    z = zone(snap.hub.tz)
    out = [f"# Heat Habits replay: {folder.name}", "",
           f"Snapshot {snap.start.astimezone(z):%a %d %b %Y %H:%M} to {snap.end.astimezone(z):%a %d %b %Y %H:%M} "
           f"({snap.hub.tz}). Hourly steps after a warm-up; nightly refits on data up to that night only; "
           "reports apply at their end time.", ""]
    for run in runs:
        room, eng, states = run.room, run.engine, run.states
        out += [f"## {room.name} (`{room.room_id}`)", ""]
        if not states:
            out += ["No steps: the snapshot is shorter than the warm-up.", ""]
            continue
        out += ["### What it saw", "", "| Sensor | Steady bias | Sun bias | Against |", "|---|---|---|---|"]
        for e, b in eng.biases.items():
            out.append(f"| `{e}` | {b.steady:+.2f} K | {b.sun:.2f} K | {b.relative_to} |")
        sources: dict[str, int] = {}
        for row in run.rows:
            if row["sun_source"]:
                sources[row["sun_source"]] = sources.get(row["sun_source"], 0) + 1
        names = {"lux": "the lux sensor", "open_meteo": f"Open-Meteo ({CREDIT})",
                 "weather": "the weather entity's cloud cover", "none": "none (sun left out)"}
        out += ["", "Sun from: " + ", ".join(f"{names.get(k, k)}, {n} h" for k, n in sources.items())]
        fit = eng.fit
        out += ["", f"Heating effect: **{states[-1].heating_effect.value}**"
                    + (f" ({fit.reason})" if fit and fit.reason else ""), ""]
        out += ["| Day | Air | Blended | Outdoor | Feels-like | Correction | Suggestion (raw) | Suggestion |",
                "|---|---|---|---|---|---|---|---|"]
        days: dict = {}
        for s, row in zip(states, run.rows, strict=True):
            days.setdefault(s.time.astimezone(z).date(), []).append((s, row))
        for day, items in days.items():
            def col(name, items=items):
                return _mean(float(r[name]) for _, r in items if r[name] != "")
            cells = [col("air"), col("blended"), col("t_out"), col("feels_like"), col("correction"),
                     col("suggestion_raw"), col("suggestion")]
            out.append(f"| {day:%a %d %b} | " + " | ".join("" if c is None else f"{c:.2f}" for c in cells) + " |")
        out += ["", "### Lessons", ""]
        if eng.lessons:
            out += ["| When | Change | Source | Feels-like target |", "|---|---|---|---|"]
            for x in eng.lessons:
                flag = " (half weight: unknown origin)" if x.flagged else ""
                out.append(f"| {x.time.astimezone(z):%a %d %b %H:%M} | {x.old_setpoint} → {x.new_setpoint} | "
                           f"{x.source.value}{flag} | {x.feels_like_target:.2f} |")
        else:
            out.append("No manual changes learnt.")
        out += ["", "### Reports", ""]
        if eng.reports:
            for r in eng.reports:
                span = (f"{r.start.astimezone(z):%a %d %b %H:%M} to {r.end.astimezone(z):%a %d %b %H:%M}"
                        if r.start and r.end else "now")
                out.append(f"- {r.feeling.value}, {span}, applied from {r.made_at.astimezone(z):%a %d %b %H:%M}")
        else:
            out.append("None.")
        out += ["", "### What it would have suggested, and when", ""]
        changes, last = [], None
        for s in states:
            sg = s.suggestion
            if sg is None:
                continue
            if last is None or sg.setpoint != last:
                changes.append(f"- {s.time.astimezone(z):%a %d %b %H:%M}: {sg.explanation}")
                last = sg.setpoint
        out += changes[:MD_CHANGES_SHOWN]
        if len(changes) > MD_CHANGES_SHOWN:
            out.append(f"- … {len(changes) - MD_CHANGES_SHOWN} more changes in replay.csv")
        final = states[-1]
        out += ["", "### Last hour", ""]
        if final.suggestion:
            out.append(f"{final.time.astimezone(z):%a %d %b %H:%M}: {final.suggestion.explanation}.")
            out += [""] + [f"- {r.text}" for r in final.suggestion.reasons]
        out += [f"- {r.text}" for r in final.reasons]
        out.append("")
    path.write_text("\n".join(out), encoding="utf-8", newline="\n")


# --- Auto (HH-35) ------------------------------------------------------------------------------

AUTO_STEP = timedelta(minutes=15)
AUTO_COLUMNS = ("room", "time", "recorded_setpoint", "setpoint", "action", "written", "hold_until", "plan_setpoint",
                "plan_t_room", "plan_target", "blended", "next_change", "plan_default", "reasons")


def overlay(records: Sequence[ClimateRecord], writes: Sequence[WriteRecord]) -> tuple[ClimateRecord, ...]:
    """The recorded thermostat with Auto's would-be writes laid over it.

    After a write the setpoint reads the written value (the write itself shows up as a change
    made by an automation, which the engine recognises as its own echo) until the recording
    has a change of its own: a person's or another automation's, which wins. Open loop: the
    recorded room temperatures still answer the real setpoints, not these.
    """
    ws = sorted(writes, key=lambda w: w.time)
    out: list[ClimateRecord] = []
    virtual: float | None = None
    prev: float | None = None   # the last recorded setpoint
    last: ClimateRecord | None = None
    i = 0

    def add_write(w: WriteRecord) -> None:
        mode = (last.hvac_mode if last else None) or "heat"
        out.append(ClimateRecord(time=w.time, hvac_mode=mode, setpoint=w.value,
                                 current_temperature=last.current_temperature if last else None,
                                 hvac_action=last.hvac_action if last else None, source=ChangeSource.AUTOMATION))

    for r in records:
        while i < len(ws) and ws[i].time <= r.time:
            add_write(ws[i])
            virtual = ws[i].value
            i += 1
        if r.setpoint is not None:
            if prev is not None and abs(r.setpoint - prev) > 1e-6:
                virtual = None  # the recording's own change takes over
            prev = r.setpoint
        out.append(r if virtual is None or r.setpoint is None else replace(r, setpoint=virtual))
        last = r
    for w in ws[i:]:
        add_write(w)
    return tuple(sorted(out, key=lambda r: r.time))


@dataclass
class AutoRun:
    room: RoomConfig
    engine: RoomEngine
    rows: list[dict]
    writes: list[tuple[datetime, float, float, str, bool]]   # time, from, to, reason, weak slot
    holds: list[tuple[datetime, datetime, str, float]]       # since, until, why, setpoint


def replay_room_auto(snap: Snapshot, room: RoomConfig, reports: Sequence[ComfortReport], *,
                     warmup: timedelta = timedelta(hours=24), refit_hour: int = 3,
                     sun: SunInputs | None = None) -> AutoRun:
    """Auto over the snapshot: decide every 15 min (hourly steps and nightly refits as in the
    plain replay), writes laid over the recorded thermostat (``overlay``)."""
    z = zone(snap.hub.tz)
    base = snap.room_history(room.room_id)
    if sun is not None:
        base = replace(base, sun=sun)
    engine = RoomEngine(room, snap.hub)
    for r in [*snap.reports, *reports]:
        if r.room_id == room.room_id:
            engine.add_report(r)
    recorded = climate_series(base.climate, "setpoint", base.end)
    history, written = base, []
    t = align(snap.start + warmup, HOUR)
    if t < snap.start + warmup:
        t += HOUR
    first = True
    rows, writes, holds = [], [], []
    while t < snap.end:
        if t.minute == 0:
            if first or t.astimezone(z).hour == refit_hour:
                engine.nightly_refit(t, history)
                first = False
            engine.hourly_step(t, history)
        live = value_at(climate_series(history.climate, "setpoint", history.end), t)
        d = engine.decide(t, history, mode="auto")
        plan = engine.plan
        step = plan.step_at(t) if plan else None
        if d.action == "write":
            engine.record_write(t, d.setpoint)
            written.append(WriteRecord(time=t, value=d.setpoint))
            history = replace(base, climate=overlay(base.climate, written))
            writes.append((t, live, d.setpoint, d.reasons[-1].text if d.reasons else "", bool(step and step.weak)))
        if d.action == "hold" and engine.hold is not None:
            h = engine.hold
            if not holds or holds[-1][0] != h.since:
                holds.append((h.since, h.until, h.why, h.setpoint))
        state = engine.last_state
        nxt = plan.next_change(t) if plan else None
        rows.append({
            "room": room.room_id,
            "time": t.astimezone(z).isoformat(),
            "recorded_setpoint": _fmt(value_at(recorded, t), 1),
            "setpoint": _fmt(live, 1),
            "action": d.action,
            "written": _fmt(d.setpoint, 1) if d.action == "write" else "",
            "hold_until": d.hold_until.astimezone(z).isoformat() if d.hold_until else "",
            "plan_setpoint": _fmt(step.setpoint, 1) if step else "",
            "plan_t_room": _fmt(step.t_room) if step else "",
            "plan_target": _fmt(step.target) if step else "",
            "blended": _fmt(state.blend.t_room if state and state.blend else None),
            "next_change": f"{nxt[0].astimezone(z):%H:%M} {nxt[1]:.1f}" if nxt else "",
            "plan_default": "yes" if plan and plan.default else "",
            "reasons": " | ".join(r.text for r in d.reasons),
        })
        t += AUTO_STEP
    return AutoRun(room=room, engine=engine, rows=rows, writes=writes, holds=holds)


def auto_limits(run: AutoRun, tz) -> dict[str, object]:
    """The gate's checks: writes per day, step per write, spacing, clamps, holds kept, reasons."""
    z = zone(tz)
    per_day: dict = {}
    for t, _, _, _, _ in run.writes:
        per_day[t.astimezone(z).date()] = per_day.get(t.astimezone(z).date(), 0) + 1
    steps = [abs(b - a) for _, a, b, _, _ in run.writes if a is not None]
    gaps = [(b[0] - a[0]) for a, b in zip(run.writes, run.writes[1:], strict=False)]
    in_hold = sum(1 for t, *_ in run.writes for s, u, _, _ in run.holds if s <= t < u)
    room = run.room
    return {
        "writes": len(run.writes),
        "max_per_day": max(per_day.values(), default=0),
        "max_step": max(steps, default=0.0),
        "min_gap_min": min((g.total_seconds() / 60 for g in gaps), default=None),
        "outside_clamps": sum(1 for _, _, v, _, _ in run.writes if not room.clamp_min <= v <= room.clamp_max),
        "during_hold": in_hold,
        "unexplained": sum(1 for *_, why, _ in run.writes if not why),
        "weak": sum(1 for *_, weak in run.writes if weak),
        "per_day": per_day,
    }


def write_auto_markdown(path: Path, snap: Snapshot, runs: Sequence[AutoRun], folder: Path) -> None:
    z = zone(snap.hub.tz)
    out = [f"# Heat Habits Auto replay: {folder.name}", "",
           "What Auto would have written, deciding every 15 minutes. **Open loop:** the recorded rooms "
           "answered the real setpoints, so this proves the plan's calm and the limits, not comfort.", ""]
    for run in runs:
        lim = auto_limits(run, snap.hub.tz)
        gap = "" if lim["min_gap_min"] is None else f"{lim['min_gap_min']:.0f} min"
        out += [f"## {run.room.name} (`{run.room.room_id}`)", "", "### Limits", "",
                "| Check | Value | Limit |", "|---|---|---|",
                f"| Writes per day (most) | {lim['max_per_day']} | ≤ 8 |",
                f"| Largest write | {lim['max_step']:.1f} K | ≤ 0.5 K |",
                f"| Shortest gap between writes | {gap} | ≥ 15 min |",
                f"| Writes outside the clamps | {lim['outside_clamps']} | 0 |",
                f"| Writes during a hold | {lim['during_hold']} | 0 |",
                f"| Writes without a reason | {lim['unexplained']} | 0 |",
                f"| Writes on weak slots | {lim['weak']} | 0 |", ""]
        out += ["### Per day", "", "| Day | Writes |", "|---|---|"]
        out += [f"| {day:%a %d %b} | {n} |" for day, n in sorted(lim["per_day"].items())]
        if not lim["per_day"]:
            out.append("| (none) | 0 |")
        out += ["", "### Writes", ""]
        out += [f"- {t.astimezone(z):%a %d %b %H:%M}: {a:.1f} → {b:.1f}. {why}" for t, a, b, why, _ in run.writes] \
            or ["No writes."]
        out += ["", "### Holds", ""]
        out += [f"- {s.astimezone(z):%a %d %b %H:%M} to {u.astimezone(z):%a %H:%M}: "
                f"{'a person' if why == 'person' else 'another automation'} set {sp:.1f}"
                for s, u, why, sp in run.holds] or ["No holds."]
        out.append("")
    path.write_text("\n".join(out), encoding="utf-8", newline="\n")


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Replay a snapshot through Heat Habits (no Home Assistant).")
    ap.add_argument("snapshot", type=Path, help="snapshot folder (room.json + CSVs)")
    ap.add_argument("--report", action="append", default=[], metavar="FEELING:FROM:TO",
                    help="a comfort report, e.g. too_cold:2026-11-20T00:00:2026-11-22T23:00 (repeatable)")
    ap.add_argument("--room", help="replay only this room id")
    ap.add_argument("--out", type=Path, help="output folder (default: <snapshot>-replay beside it)")
    ap.add_argument("--warmup", type=float, default=24.0, help="hours of history before the first step")
    ap.add_argument("--refit-hour", type=int, default=3, help="local hour of the nightly refit")
    ap.add_argument("--open-meteo", action="store_true",
                    help="add Open-Meteo sunshine (cached as open_meteo.json in the snapshot folder)")
    ap.add_argument("--refetch", action="store_true", help="with --open-meteo: fetch again, replacing the cache")
    ap.add_argument("--auto", action="store_true",
                    help="also replay Auto: auto.csv and auto.md (what it would have written, holds, limits)")
    args = ap.parse_args(argv)

    snap = load_snapshot(args.snapshot)
    z = zone(snap.hub.tz)
    rooms = [snap.room(args.room)] if args.room else list(snap.rooms)
    folder = args.snapshot.resolve()
    out = args.out or folder.parent / f"{folder.name}-replay"
    out.mkdir(parents=True, exist_ok=True)
    sun = open_meteo_sun(snap, folder, refetch=args.refetch) if args.open_meteo else None
    runs = []
    for room in rooms:
        try:
            reports = [parse_report(a, room.room_id, z) for a in args.report]
        except argparse.ArgumentTypeError as err:
            ap.error(str(err))
        runs.append(replay_room(snap, room, reports, warmup=timedelta(hours=args.warmup),
                                refit_hour=args.refit_hour, sun=sun))
    with (out / "replay.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS, lineterminator="\n")
        w.writeheader()
        for run in runs:
            w.writerows(run.rows)
    write_markdown(out / "replay.md", snap, runs, args.snapshot)
    n = sum(len(r.rows) for r in runs)
    print(f"{n} hours over {len(runs)} room(s) -> {out / 'replay.csv'}, {out / 'replay.md'}")
    if args.auto:
        auto_runs = []
        for room in rooms:
            reports = [parse_report(a, room.room_id, z) for a in args.report]
            auto_runs.append(replay_room_auto(snap, room, reports, warmup=timedelta(hours=args.warmup),
                                              refit_hour=args.refit_hour, sun=sun))
        with (out / "auto.csv").open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=AUTO_COLUMNS, lineterminator="\n")
            w.writeheader()
            for run in auto_runs:
                w.writerows(run.rows)
        write_auto_markdown(out / "auto.md", snap, auto_runs, args.snapshot)
        writes = sum(len(r.writes) for r in auto_runs)
        print(f"Auto: {writes} writes over {len(auto_runs)} room(s) -> {out / 'auto.csv'}, {out / 'auto.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
