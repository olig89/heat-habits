"""Feels-like: air temperature corrected for cold glass, a warm floor, sun on people, humidity.

``feels_like = t_room + correction``, ``correction = clamp(½·(MRT − t_room), ±1.5 K) +
humidity term``. MRT is estimated from fixed physics priors (design §2):

- **Glass**: the inner glass surface sits ``GLASS_K·(t_room − t_out)`` below the
  air (≈ U·0.13, U ≈ 0.75 W/m²K), seen with a view factor by glass amount.
  High glass at −20 °C: ~0.7 K off feels-like (the design's 0.4–0.8 K).
- **Floor**: underfloor heating's surface sits ``duty_24h × FLOOR_FULL`` above
  the air (the **24 h** duty, never the last hour's, which would feed back
  from the setpoint); a floor probe or a floor-mode thermostat replaces the
  prior. The floor's view factor depends on the room type (a bathroom's floor
  counts more: bare feet).
- **Radiators**: a small hot surface, ``duty_24h × RADIATOR_FULL`` above air.
- **Sun through the glass** (role 1, sun on people): ``SUN_MRT_FULL ×
  sun_on_facade × cover_open × glass factor``; the part names where the sun
  came from (``conditions.sun_source``). With no source (no lux sensor,
  Open-Meteo data or weather entity) ``sun_on_facade`` is 0 and a
  ``sun_ignored`` note says so.
- **Humidity**: a fixed small coefficient, only with an RH sensor.
"""

from __future__ import annotations

from .sunlight import SOURCE_TEXT, compass_name, window_walls
from .types import Conditions, FeelsLike, GlassAmount, HeatingType, Reason, RoomConfig, RoomType

RADIANT_CLAMP = 1.5           # K, the radiant part of the correction
GLASS_K = 0.1                 # K glass surface below air per K indoor-outdoor difference
GLASS_VIEW = {GlassAmount.LOW: 0.10, GlassAmount.MEDIUM: 0.20, GlassAmount.HIGH: 0.35}
GLASS_VIEW_MAX = 0.5          # a room never sees more than half its surroundings as glass, however many walls
FLOOR_FULL = {                # K floor surface above air at duty 1 (design: +1 mild, +4-5 at design cold)
    HeatingType.SCREED_UNDERFLOOR: 6.0,
    HeatingType.THIN_UNDERFLOOR: 6.0,
    HeatingType.RADIATORS: 0.0,
    HeatingType.AIR: 0.0,
}
FLOOR_VIEW = {RoomType.LIVING: 0.25, RoomType.BEDROOM: 0.25, RoomType.BATHROOM: 0.40}
RADIATOR_FULL = 40.0          # K radiator surface above air at duty 1
RADIATOR_VIEW = 0.03
SUN_MRT_FULL = 3.0            # K of MRT at full sun on the façade, covers open, lots of glass
SUN_GLASS = {GlassAmount.LOW: 0.4, GlassAmount.MEDIUM: 0.7, GlassAmount.HIGH: 1.0}
SUN_GLASS_MAX = 1.0           # the sun term's combined walls × glass, capped (full sun through lots of glass)
HUMIDITY_REF = 40.0           # %RH with no humidity term
HUMIDITY_K = 0.012            # K per %RH (design: 0.1-0.15 K per 10 %)
HUMIDITY_CLAMP = 0.4
DRY_RH = 30.0
_FLOOR_TYPES = (HeatingType.SCREED_UNDERFLOOR, HeatingType.THIN_UNDERFLOOR)


def _warmer(d: float) -> str:
    return f"{abs(d):.1f} K {'warmer' if d >= 0 else 'colder'}"


def feels_like(conditions: Conditions, room: RoomConfig) -> FeelsLike | None:
    """What the room feels like; None when ``conditions.t_room`` is None.

    Parts come back as ``Reason``s whose deltas (K of feels-like) add up to
    the correction.
    """
    t = conditions.t_room
    if t is None:
        return None
    parts: list[tuple[str, str, float]] = []  # (code, text, MRT delta)

    walls = window_walls(room)
    if walls and conditions.t_out is not None:  # summed over the window walls, bounded
        view_glass = min(sum(GLASS_VIEW[g] for _, g in walls), GLASS_VIEW_MAX)
        glass = -view_glass * GLASS_K * (t - conditions.t_out)
        parts.append(("glass", "the windows feel {}", glass))

    view = FLOOR_VIEW[RoomType.LIVING]
    extra_view = FLOOR_VIEW[room.room_type] - view
    excess: float | None = None
    if conditions.floor_temp is not None:
        excess = min(max(conditions.floor_temp - t, -5.0), 10.0)
        text = "the floor (measured) feels {}"
    elif room.heating_type in _FLOOR_TYPES and conditions.duty_24h is not None:
        excess = conditions.duty_24h * FLOOR_FULL[room.heating_type]
        text = "the warm floor feels {}" if excess > 0 else "the floor feels {}"
    if excess is not None:
        parts.append(("floor", text, view * excess))
        if extra_view:
            parts.append(("room_type", f"{room.room_type.value}: the floor counts more ({{}})",
                          extra_view * excess))
    if room.heating_type is HeatingType.RADIATORS and conditions.duty_24h is not None:
        parts.append(("radiators", "the radiators feel {}",
                      RADIATOR_VIEW * RADIATOR_FULL * conditions.duty_24h))

    # Role 1: sun on people through the glass.
    cover = 1.0 if conditions.cover_open is None else conditions.cover_open
    if not walls:  # no windows: no sun through glass
        per = []
    elif len(conditions.sun_walls) == len(walls):  # each wall's sun × its glass
        per = [s * SUN_GLASS[g] for s, (_, g) in zip(conditions.sun_walls, walls, strict=True)]
    else:  # one value for the room (a lux sensor): through its most glazed wall
        per = [conditions.sun_on_facade * max(SUN_GLASS[g] for _, g in walls)]
    through = min(sum(per), SUN_GLASS_MAX)
    sun = SUN_MRT_FULL * through * cover
    if sun > 0:
        where = SOURCE_TEXT.get(conditions.sun_source or "")
        sides = [compass_name(b) for (b, _), p in zip(walls, per, strict=False)
                 if b is not None and p >= 0.2 * sum(per)] if len(per) == len(walls) else []
        side = " and ".join(dict.fromkeys(sides))
        text = f"sun through the {side + ' ' if side else ''}windows feels {{}}" + (f" ({where})" if where else "")
        parts.append(("sun", text, sun))
    sun_unknown = (any(b is not None for b, _ in walls) and conditions.sun_source == "none"
                   and conditions.sun_elevation > 0)

    mrt_delta = sum(d for _, _, d in parts)
    radiant = 0.5 * mrt_delta
    scale = 1.0
    if abs(radiant) > RADIANT_CLAMP:
        scale = RADIANT_CLAMP / abs(radiant)
        radiant = RADIANT_CLAMP if radiant > 0 else -RADIANT_CLAMP

    reasons = [Reason(code=code, text=text.format(_warmer(0.5 * d * scale)), delta=round(0.5 * d * scale, 3))
               for code, text, d in parts]
    if scale < 1.0:
        reasons.append(Reason(code="clamp", text=f"radiant correction limited to {RADIANT_CLAMP} K"))
    if sun_unknown:
        reasons.append(Reason(code="sun_ignored",
                              text="sun is left out: no Open-Meteo data, weather entity or lux sensor"))

    humid = 0.0
    if conditions.humidity is not None:
        humid = min(max(HUMIDITY_K * (conditions.humidity - HUMIDITY_REF), -HUMIDITY_CLAMP), HUMIDITY_CLAMP)
        reasons.append(Reason(code="humidity", text=f"humidity {conditions.humidity:.0f} % feels {_warmer(humid)}",
                              delta=round(humid, 3)))
        if conditions.humidity < DRY_RH:
            reasons.append(Reason(code="dry", text=f"the air is dry ({conditions.humidity:.0f} %)"))

    correction = radiant + humid
    reasons.sort(key=lambda r: -abs(r.delta or 0.0))
    return FeelsLike(t_room=t, value=round(t + correction, 3), correction=round(correction, 3),
                     mrt=round(t + mrt_delta, 3), parts=tuple(reasons))
