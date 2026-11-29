"""Thermal model and heating check (HH-05).

A grey-box model of one room, fitted on 15-minute rows::

    dT/dt = a·duty(t − lag)·(T_flow − T) − b·(T − T_out) + e·(T_nbr − T) + c·sun + d

per hour. Without a flow temperature the heating term is ``a·duty``; without
neighbours there is no ``e``. ``sun`` here is role 2 (sun heating the room's
air and slab), never the feels-like or sensor-bias roles.

How the fit works (pure Python, no dependencies):

- Each pair of consecutive rows ``i, i+1`` gives one sample: the derivative
  ``(T[i+1] − T[i]) / 15 min`` against inputs averaged over both rows. Row
  means are centred on their middles, so the pair's derivative and the pair's
  averaged inputs are centred on the same moment, and a duty taken ``k`` rows
  earlier is a dead time of exactly ``k × 15 min``. The room's own
  temperature in the regressors is ``T[i]``: the pair's mean would hold half
  of the step's own change, and with it the step's noise.
- Unmodelled heat (people, cooking, doors) lingers, so the residuals are
  autocorrelated and plain least squares underestimates the loss ``b``. A
  few Cochrane-Orcutt rounds (quasi-differencing by the residuals' lag-1
  correlation) take that out.
- A row with ``t_room``, ``duty`` or ``t_out`` unknown breaks the series:
  no derivative across it. Every sample needs the duty (and flow) known for
  the whole 4 h dead-time window behind it, so each candidate lag is scored on
  the same samples.
- The dead time is searched over 0–4 h. The regressors that don't depend on
  the lag are summed once; per lag only the heating column's sums are redone,
  so 90 days of rows fit in a fraction of a second.
- Ridge priors per heating type pull poorly determined parameters to sane
  values; ``a, b, e ≥ 0`` by an active set (a negative one is fixed at 0 and
  the rest refitted).
- The heating check reads the heating gain at full duty (K/h) against its
  uncertainty. Too little on/off contrast, too small a temperature range, too
  few days or too low an R² give ``unknown``, never ``none``.

R² is measured on 1-hour temperature changes (four 15-minute samples summed):
sensor rounding makes single 15-minute changes noisy, and over an hour that
noise is four times smaller against the signal.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from operator import mul

from .series import QUARTER
from .types import HeatingEffect, HeatingType, ThermalFit, ThermalRow

STEP_H = 0.25                 # hours per row
MAX_LAG_STEPS = 16            # dead time searched over 0..4 h
NOISE = 0.3                   # K/h: nominal noise of a 15-min derivative, scales the ridge priors

MIN_DAYS = 2.0                # usable days before any verdict
MIN_DAYS_RELIABLE = 3.0       # ... before rates and times are given
MIN_ON_HOURS = 4.0            # heating time on and off needed for contrast
MIN_OFF_HOURS = 4.0
MIN_DUTY_STD = 0.15
MIN_RANGE = 0.5               # K between the 5th and 95th percentile of room temperature
R2_MIN = 0.2                  # 1-h R² for any verdict
R2_RELIABLE = 0.4             # ... for rates and times
WORKS_SHARE = 0.4             # gain ≥ this × the type's typical gain: works
NONE_SHARE = 0.15             # gain confidently below this × typical gain: none
Z = 2.0                       # standard errors for "confidently"

_CONSTRAINED = ("a", "b", "e")
_EFFECTIVE = (HeatingEffect.WORKS, HeatingEffect.WEAK)


@dataclass(frozen=True, slots=True)
class _TypePrior:
    gain: float        # K/h at full duty, typical
    flow_delta: float  # K, typical T_flow − T while heating (turns gain into a per-K prior)
    b: float           # 1/h, typical loss to outdoors


# Typical values per heating type: ridge prior means, and the scale the heating check reads against.
TYPE_PRIORS: dict[HeatingType, _TypePrior] = {
    HeatingType.SCREED_UNDERFLOOR: _TypePrior(gain=0.5, flow_delta=12.0, b=0.02),
    HeatingType.THIN_UNDERFLOOR: _TypePrior(gain=0.8, flow_delta=15.0, b=0.03),
    HeatingType.RADIATORS: _TypePrior(gain=1.5, flow_delta=30.0, b=0.04),
    HeatingType.AIR: _TypePrior(gain=2.5, flow_delta=25.0, b=0.05),
}
# Prior standard deviations (a's is its own prior mean: ±100 %).
_PRIOR_SD = {"b": 0.05, "e": 0.1, "c": 1.0, "d": 0.5}


# --- fitting ---------------------------------------------------------------------------------


def fit_thermal(rows: Sequence[ThermalRow], *, heating_type: HeatingType, now: datetime,
                prior: ThermalFit | None = None) -> ThermalFit:
    """Fit dT/dt = a·duty·(T_flow - T) - b·(T - T_out) + e·(T_nbr - T) + c·sun + d on
    consecutive 15-min rows before now (a·duty when no row has t_flow; no e when no row has
    t_neighbour), dead time searched over 0-4 h, ridge priors per heating type, a, b, e >= 0.
    Rows with t_room or duty None break the series (no derivative across them).
    Too little on/off contrast or temperature range -> heating_effect UNKNOWN; works / weak /
    none only with enough contrast and R². reliable = good enough for rates and times.

    ``prior`` (last night's fit), when given, replaces the heating type's prior means.
    Flow and neighbour terms are used when at least half the rows with a room temperature
    carry them; samples lacking them are then skipped.
    """
    usable = sorted((r for r in rows if r.start + QUARTER <= now), key=lambda r: r.start)
    thermostat = _fit_thermostat(usable)  # HH-30: independent of the room model
    if not usable:
        return ThermalFit(fitted_at=now, heating_type=heating_type, reason="no history to learn from yet")
    t0 = usable[0].start
    grid: dict[int, ThermalRow] = {}
    for r in usable:
        grid[round((r.start - t0) / QUARTER)] = r
    n = max(grid) + 1
    T = [None] * n
    D = [None] * n
    O = [None] * n
    S = [0.0] * n
    F = [None] * n
    N = [None] * n
    for k, r in grid.items():
        T[k], D[k], O[k] = r.t_room, r.duty, r.t_out
        S[k] = r.sun or 0.0
        F[k], N[k] = r.t_flow, r.t_neighbour
    with_t = sum(1 for k in range(n) if T[k] is not None)
    uses_flow = with_t > 0 and 2 * sum(1 for k in range(n) if T[k] is not None and F[k] is not None) >= with_t
    uses_nbr = with_t > 0 and 2 * sum(1 for k in range(n) if T[k] is not None and N[k] is not None) >= with_t

    # Duty (and flow) must be known for the whole dead-time window behind a sample.
    window = MAX_LAG_STEPS + 2
    run = 0
    ok_window = [False] * n
    for k in range(n):
        known = D[k] is not None and (not uses_flow or F[k] is not None)
        run = run + 1 if known else 0
        ok_window[k] = run >= window
    D0 = [0.0 if d is None else max(0.0, min(1.0, d)) for d in D]
    D2 = [0.5 * (D0[k] + D0[k + 1]) for k in range(n - 1)]  # pair mean of duty, by first row
    DF2 = [0.5 * (D0[k] * (F[k] or 0.0) + D0[k + 1] * (F[k + 1] or 0.0)) for k in range(n - 1)]

    idx: list[int] = []
    ys: list[float] = []
    tm: list[float] = []
    cols: dict[str, list[float]] = {"b": [], "e": [], "c": [], "d": []}
    for i in range(MAX_LAG_STEPS, n - 1):
        j = i + 1
        if T[i] is None or T[j] is None or O[i] is None or O[j] is None or not ok_window[j]:
            continue
        if uses_nbr and (N[i] is None or N[j] is None):
            continue
        # The room's state is the row before the step, not the pair's mean: that mean holds
        # half of this step's own change, which would leak the step's noise into the regressors.
        t_now = T[i]
        idx.append(i)
        ys.append((T[j] - T[i]) / STEP_H)
        tm.append(t_now)
        cols["b"].append(0.5 * (O[i] + O[j]) - t_now)  # coefficient b: loss to outdoors
        if uses_nbr:
            cols["e"].append(0.5 * (N[i] + N[j]) - t_now)
        cols["c"].append(0.5 * (S[i] + S[j]))  # role 2: sun heating the room
        cols["d"].append(1.0)
    days = len(idx) * STEP_H / 24.0
    names = ["a", "b", *(["e"] if uses_nbr else []), "c", "d"]
    if len(idx) < 2 * len(names):
        return ThermalFit(fitted_at=now, days_used=round(days, 2), uses_flow=uses_flow,
                          heating_type=heating_type, **thermostat,
                          reason=_days_text(days, "too little unbroken history"))

    base = [n_ for n_ in names if n_ != "a"]
    bcols = [cols[n_] for n_ in base]
    theta0, lam = _priors(names, heating_type, uses_flow, prior)
    heating = [_heating_column(idx, tm, lag, D2, DF2, uses_flow) for lag in range(MAX_LAG_STEPS + 1)]

    # Unmodelled heat (people, cooking, doors) lingers, so residuals are autocorrelated, and a
    # room warmed by it is still warm in the next sample: plain least squares then
    # underestimates b. Cochrane-Orcutt: estimate the residuals' lag-1 correlation rho,
    # quasi-difference (x_k - rho·x_(k-1)) and refit, a few rounds.
    rho = 0.0
    lag, theta, G, sse, n_fit = _search(idx, ys, bcols, heating, theta0, lam, names, rho)
    for _ in range(3):
        resid = _residuals(ys, bcols, heating[lag], theta)
        new_rho = _lag1_correlation(idx, resid)
        if abs(new_rho - rho) < 0.02:
            break
        rho = new_rho
        lag, theta, G, sse, n_fit = _search(idx, ys, bcols, heating, theta0, lam, names, rho)
    h = heating[lag]
    p = dict(zip(names, theta))

    # Fit quality: R² of 1-hour changes (runs of four consecutive samples).
    pred = [ys[k] - r for k, r in enumerate(_residuals(ys, bcols, h, theta))]
    r2 = _hourly_r2(idx, ys, pred)

    # Contrast as the model sees it: the lagged duty over the samples.
    dl = [D2[i - lag] for i in idx]
    on_h = sum(dl) * STEP_H
    off_h = (len(dl) - sum(dl)) * STEP_H
    mean_dl = sum(dl) / len(dl)
    std_dl = math.sqrt(max(0.0, sum((v - mean_dl) ** 2 for v in dl) / len(dl)))
    srt = sorted(tm)
    t_range = srt[int(0.95 * (len(srt) - 1))] - srt[int(0.05 * (len(srt) - 1))]

    # Heating gain at full duty, K/h, with its standard error (posterior σ²·A⁻¹).
    scale = 1.0
    if uses_flow:
        on_weight = sum(dl)
        scale = sum(h) / on_weight if on_weight > 0 else 0.0  # duty-weighted mean of T_flow − T
    dof = max(1, n_fit - len(names))
    sigma2 = max(sse, 0.0) / dof
    A = [[G[r][c] + (lam[r] if r == c else 0.0) for c in range(len(names))] for r in range(len(names))]
    var_a = _solve(A, [1.0] + [0.0] * (len(names) - 1))[0] * sigma2
    gain = p["a"] * scale
    se_gain = math.sqrt(max(var_a, 0.0)) * abs(scale)
    typ = TYPE_PRIORS[heating_type].gain

    effect, why = _verdict(days=days, on_h=on_h, off_h=off_h, std_dl=std_dl, mean_dl=mean_dl,
                           t_range=t_range, r2=r2, gain=gain, se_gain=se_gain, typical=typ)
    # Typical conditions, for coast.
    mean = lambda xs: sum(xs) / len(xs)  # noqa: E731
    others = sum(p[n_] * mean(c) for n_, c in zip(base, bcols))
    net_on = gain + others
    effective = effect in _EFFECTIVE
    lag_td = timedelta(minutes=15 * lag) if effective else None
    coast = round(max(0.0, net_on) * lag * STEP_H, 2) if effective else None
    reliable = effect is not HeatingEffect.UNKNOWN and r2 is not None and r2 >= R2_RELIABLE \
        and days >= MIN_DAYS_RELIABLE
    if effective:
        why += f"; the room responds after {_duration(lag_td)}" if lag else "; the room responds within 15 min"
    if effect is not HeatingEffect.UNKNOWN and not reliable:
        why += "; not yet good enough for heat-up times"
    return ThermalFit(
        fitted_at=now,
        heating_effect=effect,
        reliable=reliable,
        days_used=round(days, 2),
        r2=None if r2 is None else round(r2, 3),
        a=p["a"], b=p["b"], c=p["c"], d=p["d"], e=p.get("e"),
        lag=lag_td,
        coast=coast,
        uses_flow=uses_flow,
        reason=why,
        heating_type=heating_type,
        **thermostat,
    )


def _heating_column(idx: list[int], tm: list[float], lag: int, D2: list[float], DF2: list[float],
                    uses_flow: bool) -> list[float]:
    if uses_flow:  # duty·(T_flow − T): flow and duty from the lagged rows, T now
        return [DF2[i - lag] - D2[i - lag] * t for i, t in zip(idx, tm)]
    return [D2[i - lag] for i in idx]


def _search(idx: list[int], ys: list[float], bcols: list[list[float]], heating: list[list[float]],
            theta0: list[float], lam: list[float], names: list[str], rho: float
            ) -> tuple[int, list[float], list[list[float]], float, int]:
    """Best dead time by penalised squared error: (lag, theta, XᵀX, SSE, samples used).

    With rho > 0 the samples are quasi-differenced against the one before (consecutive
    samples only). The lag-free columns' sums are formed once; per lag only the heating
    column's sums are redone.
    """
    if rho:
        pairs = [k for k in range(1, len(idx)) if idx[k] - idx[k - 1] == 1]
        qd = lambda xs: [xs[k] - rho * xs[k - 1] for k in pairs]  # noqa: E731
        ys = qd(ys)
        bcols = [qd(x) for x in bcols]
    else:
        qd = list
    g_base = [[sum(map(mul, x, z)) for z in bcols] for x in bcols]
    y_base = [sum(map(mul, x, ys)) for x in bcols]
    yy = sum(map(mul, ys, ys))
    best = None
    for lag, h in enumerate(heating):
        h = qd(h)
        hh = sum(map(mul, h, h))
        hx = [sum(map(mul, h, x)) for x in bcols]
        hy = sum(map(mul, h, ys))
        G = [[hh, *hx]] + [[hx[r], *g_base[r]] for r in range(len(bcols))]
        Xy = [hy, *y_base]
        theta = _ridge(G, Xy, theta0, lam, names)
        sse = yy - 2 * _dot(theta, Xy) + _quad(G, theta)
        objective = sse + sum(lm * (t - t0) ** 2 for lm, t, t0 in zip(lam, theta, theta0))
        if best is None or objective < best[0] - 1e-9:
            best = (objective, lag, theta, G, sse)
    _, lag, theta, G, sse = best
    return lag, theta, G, sse, len(ys)


def _residuals(ys: list[float], bcols: list[list[float]], h: list[float], theta: list[float]) -> list[float]:
    out = [y - theta[0] * hv for y, hv in zip(ys, h)]
    for t, col in zip(theta[1:], bcols):
        if t:
            out = [r - t * x for r, x in zip(out, col)]
    return out


def _lag1_correlation(idx: list[int], resid: list[float]) -> float:
    """Lag-1 autocorrelation of consecutive residuals, clipped to 0..0.9 (negative: sensor
    rounding, which quasi-differencing doesn't help)."""
    num = den = 0.0
    for k in range(1, len(idx)):
        if idx[k] - idx[k - 1] == 1:
            num += resid[k] * resid[k - 1]
            den += resid[k - 1] ** 2
    return max(0.0, min(0.9, num / den)) if den > 0 else 0.0


def _priors(names: list[str], heating_type: HeatingType, uses_flow: bool,
            prior: ThermalFit | None) -> tuple[list[float], list[float]]:
    tp = TYPE_PRIORS[heating_type]
    a0 = tp.gain / tp.flow_delta if uses_flow else tp.gain
    means = {"a": a0, "b": tp.b, "e": 0.0, "c": 0.0, "d": 0.0}
    if prior is not None:
        for name in ("b", "c", "d", "e"):
            if getattr(prior, name) is not None:
                means[name] = getattr(prior, name)
        if prior.a is not None and prior.uses_flow == uses_flow:
            means["a"] = prior.a
    sd = dict(_PRIOR_SD, a=a0)
    return [means[n] for n in names], [NOISE ** 2 / sd[n] ** 2 for n in names]


def _ridge(G: list[list[float]], Xy: list[float], theta0: list[float], lam: list[float],
           names: list[str]) -> list[float]:
    """Minimise |y − Xθ|² + Σ λ(θ − θ0)² with a, b, e ≥ 0 (active set: fix negatives at 0)."""
    m = len(names)
    free = list(range(m))
    while True:
        A = [[G[r][c] + (lam[r] if r == c else 0.0) for c in free] for r in free]
        rhs = [Xy[r] + lam[r] * theta0[r] for r in free]
        sol = _solve(A, rhs)
        theta = [0.0] * m
        for r, v in zip(free, sol):
            theta[r] = v
        neg = [r for r in free if names[r] in _CONSTRAINED and theta[r] < 0]
        if not neg:
            return theta
        free.remove(min(neg, key=lambda r: theta[r]))


def _solve(A: list[list[float]], b: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting (the ridge keeps A positive definite)."""
    n = len(b)
    M = [list(row) + [b[i]] for i, row in enumerate(A)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        M[col], M[piv] = M[piv], M[col]
        p = M[col][col]
        if abs(p) < 1e-15:
            raise ArithmeticError("singular system")
        for r in range(col + 1, n):
            f = M[r][col] / p
            if f:
                for c in range(col, n + 1):
                    M[r][c] -= f * M[col][c]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        x[r] = (M[r][n] - sum(M[r][c] * x[c] for c in range(r + 1, n))) / M[r][r]
    return x


def _dot(u: Sequence[float], v: Sequence[float]) -> float:
    return sum(map(mul, u, v))


def _quad(G: list[list[float]], t: list[float]) -> float:
    return sum(t[r] * _dot(G[r], t) for r in range(len(t)))


def _hourly_r2(idx: list[int], ys: list[float], pred: list[float]) -> float | None:
    obs: list[float] = []
    fit: list[float] = []
    k = 0
    while k + 3 < len(idx):
        if idx[k + 3] - idx[k] == 3:
            obs.append(sum(ys[k:k + 4]) * STEP_H)
            fit.append(sum(pred[k:k + 4]) * STEP_H)
            k += 4
        else:
            k += 1
    if len(obs) < 8:
        return None
    m = sum(obs) / len(obs)
    tot = sum((o - m) ** 2 for o in obs)
    if tot <= 0:
        return None
    return 1.0 - sum((o - f) ** 2 for o, f in zip(obs, fit)) / tot


def _verdict(*, days: float, on_h: float, off_h: float, std_dl: float, mean_dl: float, t_range: float,
             r2: float | None, gain: float, se_gain: float, typical: float) -> tuple[HeatingEffect, str]:
    unknown = HeatingEffect.UNKNOWN
    if days < MIN_DAYS:
        return unknown, _days_text(days, "too little history to tell")
    if on_h < MIN_ON_HOURS or off_h < MIN_OFF_HOURS or std_dl < MIN_DUTY_STD:
        return unknown, (f"too little on/off contrast in {days:.1f} days "
                         f"(heating on {100 * mean_dl:.0f}% of the time)")
    if t_range < MIN_RANGE:
        return unknown, f"the room temperature barely moved in {days:.1f} days ({t_range:.1f} K)"
    if r2 is None or r2 < R2_MIN:
        return unknown, f"the model explains too little of the room's changes (R² {r2 or 0:.2f})"
    upper, lower = gain + Z * se_gain, gain - Z * se_gain
    rate = f"{gain:.2f} K/h at full power"
    if upper < NONE_SHARE * typical:
        return HeatingEffect.NONE, f"the room warms the same with its heating on or off ({rate})"
    if lower <= 0:
        return unknown, f"can't yet tell whether the heating makes a difference ({rate} ± {Z * se_gain:.2f})"
    if gain >= WORKS_SHARE * typical:
        return HeatingEffect.WORKS, f"the heating warms the room {rate}"
    return HeatingEffect.WEAK, f"the heating warms the room only {rate}"


def _days_text(days: float, text: str) -> str:
    return f"{text} ({days:.1f} days usable)"


def _duration(td: timedelta) -> str:
    minutes = round(td.total_seconds() / 60)
    if minutes < 60:
        return f"{minutes} min"
    h, m = divmod(minutes, 60)
    return f"{h} h {m} min" if m else f"{h} h"


# --- using a fit -----------------------------------------------------------------------------


def _usable(fit: ThermalFit) -> bool:
    return fit.reliable and fit.heating_effect in _EFFECTIVE and fit.a is not None and fit.b is not None


def _rate(fit: ThermalFit, t: float, duty: float, t_out: float, sun: float,
          t_flow: float | None, t_nbr: float | None) -> float:
    heat = duty * ((t_flow - t) if fit.uses_flow else 1.0)
    rate = (fit.a or 0.0) * heat - (fit.b or 0.0) * (t - t_out) + (fit.c or 0.0) * sun + (fit.d or 0.0)
    if fit.e and t_nbr is not None:
        rate += fit.e * (t_nbr - t)
    return rate


def _inputs_known(fit: ThermalFit, t_out: float | None, t_flow: float | None, t_nbr: float | None) -> bool:
    return t_out is not None and (not fit.uses_flow or t_flow is not None) and (not fit.e or t_nbr is not None)


def heat_up_rate(fit: ThermalFit, row: ThermalRow) -> float | None:
    """K/h with the heating fully on at row's conditions; None unless fit.reliable and the
    effect is WORKS or WEAK."""
    if not _usable(fit) or row.t_room is None:
        return None
    if not _inputs_known(fit, row.t_out, row.t_flow, row.t_neighbour):
        return None
    return _rate(fit, row.t_room, 1.0, row.t_out, row.sun or 0.0, row.t_flow, row.t_neighbour)


def _last(rows: Sequence[ThermalRow], name: str) -> float | None:
    for r in reversed(rows):
        v = getattr(r, name)
        if v is not None:
            return v
    return None


def time_to_temperature(fit: ThermalFit, rows: Sequence[ThermalRow], *, target: float,
                        horizon: timedelta = timedelta(hours=12)) -> timedelta | None:
    """From the end of `rows` (recent rows, at least the lag long, ending now), heating fully on
    after the lag, other inputs held at the last row: time until T >= target. timedelta(0) if
    already there; None if unreliable, effect NONE/UNKNOWN, or not within horizon.

    Until the lag has passed the room gets the duty the rows already had (unknown duty: off),
    so a room whose heating just started arrives sooner. Steps of one minute.
    """
    if not _usable(fit) or not rows:
        return None
    rows = sorted(rows, key=lambda r: r.start)
    t = _last(rows, "t_room")
    if t is None:
        return None
    if t >= target:
        return timedelta(0)
    t_out, t_flow, t_nbr = _last(rows, "t_out"), _last(rows, "t_flow"), _last(rows, "t_neighbour")
    if not _inputs_known(fit, t_out, t_flow, t_nbr):
        return None
    sun = rows[-1].sun or 0.0
    end = rows[-1].start + QUARTER
    by_start = {r.start: r for r in rows}
    first = rows[0].start
    lag = fit.lag or timedelta(0)
    dt = 1 / 60
    for minute in range(int(horizon.total_seconds() // 60)):
        src = end + timedelta(minutes=minute) - lag
        duty, flow = 1.0, t_flow
        if src < end:  # still the heating already in the pipe
            r = by_start.get(first + QUARTER * math.floor((src - first) / QUARTER))
            duty = 0.0 if r is None or r.duty is None else max(0.0, min(1.0, r.duty))
            if r is not None and r.t_flow is not None:
                flow = r.t_flow
        t += dt * _rate(fit, t, duty, t_out, sun, flow, t_nbr)
        if t >= target:
            return timedelta(minutes=minute + 1)
    return None


def predict(fit: ThermalFit, rows: Sequence[ThermalRow], *, t_start: float) -> float | None:
    """T at the end of `rows`, starting from t_start at rows[0].start with the rows' own duty
    (blend's expected_temp). None if unreliable.

    Unknown inputs hold their last known value (duty before the first row: the first row's).
    Steps of five minutes.
    """
    if not fit.reliable or fit.a is None or fit.b is None or not rows:
        return None
    rows = sorted(rows, key=lambda r: r.start)
    first = rows[0].start
    end = rows[-1].start + QUARTER
    lag = fit.lag or timedelta(0)
    by_start = {r.start: r for r in rows}
    first_duty = next((r.duty for r in rows if r.duty is not None), 0.0)
    held = {"t_out": _first(rows, "t_out"), "t_flow": _first(rows, "t_flow"),
            "t_neighbour": _first(rows, "t_neighbour"), "duty": first_duty, "sun": 0.0}
    held_lag = {"duty": first_duty, "t_flow": held["t_flow"]}
    t = t_start
    step = timedelta(minutes=5)
    dt = step.total_seconds() / 3600
    now = first
    while now < end:
        r = by_start.get(first + QUARTER * math.floor((now - first) / QUARTER))
        if r is not None:
            for name in ("t_out", "t_flow", "t_neighbour"):
                if getattr(r, name) is not None:
                    held[name] = getattr(r, name)
            held["sun"] = r.sun or 0.0
        src = now - lag
        if src >= first:
            rl = by_start.get(first + QUARTER * math.floor((src - first) / QUARTER))
            if rl is not None:
                if rl.duty is not None:
                    held_lag["duty"] = rl.duty
                if rl.t_flow is not None:
                    held_lag["t_flow"] = rl.t_flow
        if not _inputs_known(fit, held["t_out"], held_lag["t_flow"], held["t_neighbour"]):
            return None
        duty = max(0.0, min(1.0, held_lag["duty"]))
        t += dt * _rate(fit, t, duty, held["t_out"], held["sun"], held_lag["t_flow"], held["t_neighbour"])
        now += step
    return t


def _first(rows: Sequence[ThermalRow], name: str) -> float | None:
    for r in rows:
        v = getattr(r, name)
        if v is not None:
            return v
    return None


# --- thermostat model and forward simulation (HH-30) ------------------------------------------
#
# The real thermostat as clamped proportional duty with a dead band:
#
#     duty = clip(k · (setpoint + band − T_thermostat), 0, 1)
#
# band: K above the setpoint where it stops heating; k: how fast its duty rises below that.
# The planner (HH-32) runs `simulate` for candidate setpoint paths: the room model and this
# thermostat model together, on 15-min steps, each step integrated exactly.

PLAN_MIN_R2 = 0.5
PLAN_MIN_DAYS = 7.0
DEFAULT_DUTY_K = 2.0          # 1/K: full duty half a kelvin below setpoint + band
DEFAULT_DUTY_BAND = 0.2       # K
MIN_THERMOSTAT_ROWS = 96      # a day of rows with setpoint, reading and duty
LOSS_REFERENCE = 15.0         # K between room and outdoors for loss_index
SIM_SUBSTEPS = 1              # thermostat decisions per step (3, every 5 min, fitted PWM rooms no better)

# The planner's lead times when a room isn't plannable (v0.2 plan, "Fit tiers").
DEFAULT_LEAD: Mapping[HeatingType, timedelta] = {
    HeatingType.SCREED_UNDERFLOOR: timedelta(hours=2),
    HeatingType.THIN_UNDERFLOOR: timedelta(hours=1),
    HeatingType.RADIATORS: timedelta(minutes=30),
    HeatingType.AIR: timedelta(minutes=15),
}
# Dead time of default_fit, per type.
DEFAULT_LAG: Mapping[HeatingType, timedelta] = {
    HeatingType.SCREED_UNDERFLOOR: timedelta(hours=2),
    HeatingType.THIN_UNDERFLOOR: timedelta(minutes=45),
    HeatingType.RADIATORS: timedelta(minutes=15),
    HeatingType.AIR: timedelta(0),
}

_K_GRID = tuple(0.25 * 100 ** (j / 30) for j in range(31))   # 0.25 .. 25 per K, geometric
_BAND_GRID = tuple(-1.0 + 0.05 * j for j in range(51))        # -1.0 .. +1.5 K


def _clip01(v: float) -> float:
    return 0.0 if v <= 0.0 else 1.0 if v >= 1.0 else v


def _fit_thermostat(rows: Sequence[ThermalRow]) -> dict[str, float | None]:
    """k and band from rows with setpoint, thermostat reading and duty; the reading's offset.

    Readings are binned by setpoint − reading (0.1 K) and the clipped line is fitted to the
    bins' mean duty by a grid over k and band, refined twice around the best. On ties the
    stiffer thermostat wins (a PI thermostat holding its setpoint looks like a large k).
    """
    offsets = sorted(r.t_thermostat - r.t_room for r in rows
                     if r.t_thermostat is not None and r.t_room is not None)
    out: dict[str, float | None] = {
        "thermostat_offset": round(offsets[len(offsets) // 2], 3) if len(offsets) >= MIN_THERMOSTAT_ROWS else None,
        "duty_k": None, "duty_band": None, "duty_r2": None}
    pts = [(r.setpoint - r.t_thermostat, _clip01(r.duty)) for r in rows
           if r.setpoint is not None and r.t_thermostat is not None and r.duty is not None]
    if len(pts) < MIN_THERMOSTAT_ROWS:
        return out
    bins: dict[int, list[float]] = {}
    for x, d in pts:
        acc = bins.setdefault(round(x * 10), [0.0, 0.0, 0])
        acc[0] += x
        acc[1] += d
        acc[2] += 1
    data = [(sx / n, sd / n, n) for sx, sd, n in bins.values()]

    def cost(k: float, band: float) -> float:
        return sum(n * (d - _clip01(k * (x + band))) ** 2 for x, d, n in data)

    best = min((cost(k, band), -k, band) for k in _K_GRID for band in _BAND_GRID)
    for step_k, step_b in ((100 ** (1 / 30), 0.05), (100 ** (1 / 120), 0.0125)):
        _, nk, band0 = best
        k0 = -nk
        best = min((cost(k0 * step_k ** (j / 2), band0 + step_b * i / 2), -k0 * step_k ** (j / 2),
                    band0 + step_b * i / 2) for j in range(-2, 3) for i in range(-2, 3))
    _, nk, band = best
    k = -nk
    mean_d = sum(d for _, d in pts) / len(pts)
    tot = sum((d - mean_d) ** 2 for _, d in pts)
    res = sum((d - _clip01(k * (x + band))) ** 2 for x, d in pts)
    out |= {"duty_k": round(k, 3), "duty_band": round(band, 3),
            "duty_r2": round(1 - res / tot, 3) if tot > 0 else None}
    return out


def thermostat_duty(fit: ThermalFit, setpoint: float, t_thermostat: float) -> float:
    """The thermostat model: clip(k·(setpoint + band − t_thermostat), 0, 1), with the
    default k/band when the fit has none."""
    k = fit.duty_k if fit.duty_k is not None else DEFAULT_DUTY_K
    band = fit.duty_band if fit.duty_band is not None else DEFAULT_DUTY_BAND
    return _clip01(k * (setpoint + band - t_thermostat))


def plannable(fit: ThermalFit) -> bool:
    """fit.reliable and fit.r2 >= PLAN_MIN_R2 and fit.days_used >= PLAN_MIN_DAYS (and not default)."""
    return (not fit.default and fit.reliable and fit.r2 is not None and fit.r2 >= PLAN_MIN_R2
            and fit.days_used >= PLAN_MIN_DAYS and fit.a is not None and fit.b is not None)


def _type_name(heating_type: HeatingType) -> str:
    return heating_type.value.replace("_", " ")


def default_fit(heating_type: HeatingType, *, now: datetime) -> ThermalFit:
    """Typical values for the heating type (gain, loss, lag; default thermostat model),
    default=True, reliable=False, heating_effect UNKNOWN, reason says they are typical."""
    tp = TYPE_PRIORS[heating_type]
    return ThermalFit(fitted_at=now, heating_type=heating_type, default=True,
                      a=tp.gain, b=tp.b, c=0.0, d=0.0, e=None, lag=DEFAULT_LAG[heating_type],
                      duty_k=DEFAULT_DUTY_K, duty_band=DEFAULT_DUTY_BAND, thermostat_offset=0.0,
                      reason=f"typical values for {_type_name(heating_type)} heating, not learnt")


def loss_index(fit: ThermalFit) -> float | None:
    """K/h the room cools with the heating off at 15 K between room and outdoors (no sun,
    neighbours at room temperature): 15·b − d. None unless plannable(fit).

    Not b alone: under thermostat control the fit splits a room's loss between b and the
    offset d, and their sum at typical conditions is what is well determined.
    """
    if not plannable(fit):
        return None
    return LOSS_REFERENCE * fit.b - (fit.d or 0.0)


@dataclass(frozen=True, slots=True, kw_only=True)
class SimInputs:
    """What the room sees over a simulation's horizon, besides the setpoints."""

    t_out: Sequence[float]              # °C per 15-min step from the start (forecast, bias-corrected by
                                        # the caller); shorter than the path: its last value holds
    sun: Sequence[float] = ()           # role 2 per step (0..1); missing steps 0
    t_flow: float | None = None         # held over the horizon; None: the last known in the start rows
    t_neighbour: float | None = None    # held; None: the last known in the start rows


@dataclass(frozen=True, slots=True, kw_only=True)
class Trajectory:
    """A simulated future, one value per 15-min step."""

    start: datetime                     # the first step's start (= end of the start rows, "now")
    t_room: tuple[float, ...]           # °C at the end of each step
    t_thermostat: tuple[float, ...]     # the thermostat's reading, mean over each step
    duty: tuple[float, ...]             # duty the thermostat commands in each step (reaches the room after the lag)
    default: bool = False               # type defaults were used (the fit isn't plannable)
    reason: str = ""

    def time(self, i: int) -> datetime:
        """End of step i."""
        return self.start + QUARTER * (i + 1)


def _start_temperature(rows: Sequence[ThermalRow]) -> float | None:
    """The room temperature now: the last row's mean is centred 7.5 min ago, so it is carried
    half a step on along the last two rows' slope (when they are consecutive and known)."""
    if not rows:
        return None
    last, prev = rows[-1], rows[-2] if len(rows) > 1 else None
    if last.t_room is None:
        return _last(rows, "t_room")
    if prev is not None and prev.t_room is not None and last.start - prev.start == QUARTER:
        return last.t_room + 0.5 * (last.t_room - prev.t_room)
    return last.t_room


def simulate(fit: ThermalFit, start: Sequence[ThermalRow], setpoint_path: Sequence[float],
             inputs: SimInputs) -> Trajectory | None:
    """Forward simulation on 15-min steps, one step per setpoint_path entry (48 = 12 h).
    `start` = recent rows ending now, at least the lag long: the room starts at the last
    known t_room (carried half a step on along the last two rows' slope), and for the first `lag` the room gets the duty those rows had (heat
    already on its way; a missing row's duty is the last known one, else 0). After that the
    thermostat model drives the heating from the simulated thermostat reading. Neighbours
    and flow temperature hold their current values (a limit of v0.2). Not plannable(fit) ->
    default_fit(fit.heating_type or RADIATORS) and Trajectory.default = True. None if the
    start rows have no room temperature.

    Each step's inputs hold over it, and the thermostat decides from its mean reading over
    the step; the step is solved exactly (the room model is linear in T with the duty held).
    With no dead time the duty acts in its own step, so it is solved together with it (in
    closed form without flow, by bisection with it).
    """
    rows = sorted(start, key=lambda r: r.start)
    t = _start_temperature(rows)
    if t is None:
        return None
    heating_type = fit.heating_type or HeatingType.RADIATORS
    use_default = not plannable(fit)
    model = default_fit(heating_type, now=fit.fitted_at) if use_default else fit
    notes: list[str] = []
    if use_default:
        notes.append(f"typical values for {_type_name(heating_type)} heating: "
                     "this room's own response isn't learnt well enough yet")
    if fit.duty_k is not None and fit.duty_band is not None:
        k, band = fit.duty_k, fit.duty_band
    else:
        k, band = DEFAULT_DUTY_K, DEFAULT_DUTY_BAND
        notes.append("typical thermostat response: the thermostat's own isn't learnt yet")
    offset = fit.thermostat_offset if fit.thermostat_offset is not None else 0.0
    a, b, c, d = model.a or 0.0, model.b or 0.0, model.c or 0.0, model.d or 0.0
    e = model.e or 0.0
    lag = round((model.lag or timedelta(0)) / QUARTER)
    end = rows[-1].start + QUARTER

    t_out = list(inputs.t_out)
    if not t_out:
        last_out = _last(rows, "t_out")
        if last_out is None:
            return None
        t_out = [last_out]
    sun = inputs.sun
    t_nbr = inputs.t_neighbour if inputs.t_neighbour is not None else _last(rows, "t_neighbour")
    if e and t_nbr is None:
        e = 0.0
        notes.append("no neighbour temperature: exchange with neighbours left out")
    t_nbr = t_nbr or 0.0
    uses_flow = model.uses_flow
    flow = inputs.t_flow if inputs.t_flow is not None else _last(rows, "t_flow")
    if uses_flow and flow is None:
        notes.append("no flow temperature: a typical one assumed")
    flow_delta = TYPE_PRIORS[heating_type].flow_delta

    # Heat already on its way: the duty of the `lag` rows before now, oldest first.
    by_start = {r.start: r for r in rows}
    earlier = [r.duty for r in rows if r.duty is not None and r.start < end - QUARTER * lag]
    hold = _clip01(earlier[-1]) if earlier else 0.0
    past: list[float] = []
    for j in range(lag, 0, -1):
        r = by_start.get(end - QUARTER * j)
        if r is not None and r.duty is not None:
            hold = _clip01(r.duty)
        past += [hold] * SIM_SUBSTEPS
    lag_sub = lag * SIM_SUBSTEPS

    dt = STEP_H / SIM_SUBSTEPS
    rest_b = b + e
    q0 = g0 = 0.0
    if rest_b > 1e-12:
        q0 = math.exp(-rest_b * dt)
        g0 = (1 - q0) / (rest_b * dt)
    n_out = len(t_out)
    n_sun = len(sun)
    sp_band = band - offset  # duty = clip(k·(sp + band − offset − T_mean))
    out_t: list[float] = []
    out_th: list[float] = []
    out_u: list[float] = []
    cmds: list[float] = []  # per sub-step
    beta = ((a / rest_b) * (1 - g0) if rest_b > 1e-12 else a * dt / 2) if not uses_flow else 0.0

    def step(t0: float, u: float, base: float) -> tuple[float, float]:
        """(T at the step's end, mean T over it) with duty u held."""
        if uses_flow:
            fl = flow if flow is not None else t0 + flow_delta
            A = base + a * u * fl
            B = rest_b + a * u
            if B <= 1e-12:
                return t0 + A * dt, t0 + A * dt / 2
            q = math.exp(-B * dt)
            tinf = A / B
            return tinf + (t0 - tinf) * q, tinf + (t0 - tinf) * (1 - q) / (B * dt)
        A = base + a * u
        if rest_b <= 1e-12:
            return t0 + A * dt, t0 + A * dt / 2
        tinf = A / rest_b
        return tinf + (t0 - tinf) * q0, tinf + (t0 - tinf) * g0

    for i, sp in enumerate(setpoint_path):
        base = b * t_out[i if i < n_out else n_out - 1] + e * t_nbr + (c * sun[i] if i < n_sun else 0.0) + d
        target = sp + sp_band
        t_sum = u_sum = 0.0
        for _ in range(SIM_SUBSTEPS):
            n_cmd = len(cmds)
            if lag_sub:
                u = past[n_cmd] if n_cmd < lag_sub else cmds[n_cmd - lag_sub]
                t1, tm = step(t, u, base)
                cmd = _clip01(k * (target - tm))
            elif not uses_flow:
                # Duty acts at once: T_mean is affine in u, so solve u = clip(k·(target − T_mean(u))).
                tm0 = step(t, 0.0, base)[1]
                cmd = _clip01(k * (target - tm0) / (1 + k * beta))
                t1, tm = step(t, cmd, base)
            else:
                lo, hi = 0.0, 1.0
                for _ in range(10):
                    mid = (lo + hi) / 2
                    if _clip01(k * (target - step(t, mid, base)[1])) > mid:
                        lo = mid
                    else:
                        hi = mid
                cmd = (lo + hi) / 2
                t1, tm = step(t, cmd, base)
            cmds.append(cmd)
            t_sum += tm
            u_sum += cmd
            t = t1
        out_t.append(t)
        out_th.append(t_sum / SIM_SUBSTEPS + offset)
        out_u.append(u_sum / SIM_SUBSTEPS)
    return Trajectory(start=end, t_room=tuple(out_t), t_thermostat=tuple(out_th), duty=tuple(out_u),
                      default=use_default, reason="; ".join(notes))
