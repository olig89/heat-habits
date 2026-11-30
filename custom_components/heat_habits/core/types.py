"""Shared data types for every Heat Habits lane. FROZEN for v0.1 (HH-02).

Rules for changing this file (see ``core/api.md``):

- Never rename, remove or retype a field. Add a field only with a default,
  in the ticket that needs it, and say so in that PR.
- Types used by one module only live in that module, not here.
- Everything here is a frozen, keyword-only dataclass, so adding a defaulted
  field never breaks a caller.

Conventions:

- Times are timezone-aware ``datetime``s. A naive datetime is a bug.
- Temperatures are °C, differences are K, rates are per hour.
- Fractions (duty, cover open, cloud, sun on façade, weights) are 0..1.
- ``None`` means unknown or unavailable, never zero.
- Entity ids are Home Assistant ids (``sensor.x``); in snapshots they are the
  CSV file names without ``.csv``.

Every dataclass here has ``to_dict()`` (JSON-safe) and ``from_dict()``
(ignores unknown keys, missing keys take their defaults), which storage,
snapshots and diagnostics use.
"""

from __future__ import annotations

import dataclasses
import types as _pytypes
import typing
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum, StrEnum
from typing import Any, ClassVar, Self


# --- serialisation ---------------------------------------------------------------------------


def _dump(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value.value if isinstance(value, Enum) else value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if dataclasses.is_dataclass(value):
        return value.to_dict()
    if isinstance(value, Mapping):
        return {str(k): _dump(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_dump(v) for v in value]
    raise TypeError(f"cannot serialise {type(value).__name__}")


def _load(tp: Any, value: Any) -> Any:
    if value is None:
        return None
    origin = typing.get_origin(tp)
    if origin in (typing.Union, _pytypes.UnionType):
        args = [a for a in typing.get_args(tp) if a is not type(None)]
        if len(args) == 1:
            return _load(args[0], value)
        for arg in args:  # first that fits
            try:
                return _load(arg, value)
            except (TypeError, ValueError, KeyError):
                continue
        raise ValueError(f"{value!r} fits none of {args}")
    if origin is tuple:
        args = typing.get_args(tp)
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(_load(args[0], v) for v in value)
        return tuple(_load(a, v) for a, v in zip(args, value, strict=True))
    if origin in (dict, Mapping, typing.Mapping) or tp in (dict, Mapping):
        args = typing.get_args(tp) or (str, Any)
        return {k: _load(args[1], v) for k, v in value.items()}
    if tp is Any:
        return value
    if isinstance(tp, type):
        if issubclass(tp, Enum):
            return tp(value)
        if tp is datetime:
            out = value if isinstance(value, datetime) else datetime.fromisoformat(value)
            if out.tzinfo is None:
                raise ValueError(f"naive datetime {value!r}")
            return out
        if tp is timedelta:
            return value if isinstance(value, timedelta) else timedelta(seconds=float(value))
        if tp is float:
            return float(value)
        if dataclasses.is_dataclass(tp):
            return tp.from_dict(value)
        return tp(value)
    raise TypeError(f"cannot load {tp!r}")


class _Serial:
    """``to_dict`` / ``from_dict`` for the dataclasses below."""

    __slots__ = ()
    _hints: ClassVar[dict[type, dict[str, Any]]] = {}

    def to_dict(self) -> dict[str, Any]:
        return {f.name: _dump(getattr(self, f.name)) for f in dataclasses.fields(self)}  # type: ignore[arg-type]

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        hints = _Serial._hints.get(cls)
        if hints is None:
            hints = _Serial._hints[cls] = typing.get_type_hints(cls)
        kwargs = {f.name: _load(hints[f.name], data[f.name])
                  for f in dataclasses.fields(cls) if f.init and f.name in data}  # type: ignore[arg-type]
        return cls(**kwargs)


def _frozen(cls):
    return dataclass(frozen=True, slots=True, kw_only=True)(cls)


# --- enums -----------------------------------------------------------------------------------


class ChangeSource(StrEnum):
    """Who made a state change (the snapshot ``context`` column)."""

    APP = "app"                # a person in the HA app or UI (has a user id): counts
    WALL = "wall"              # at the device itself (no user, no parent context): counts
    AUTOMATION = "automation"  # an automation or script (parent context): ignored
    UNKNOWN = "unknown"        # not known (old history, exports): half weight, flagged


class Feeling(StrEnum):
    TOO_COLD = "too_cold"
    JUST_RIGHT = "just_right"
    TOO_WARM = "too_warm"


class HeatingType(StrEnum):
    SCREED_UNDERFLOOR = "screed_underfloor"
    THIN_UNDERFLOOR = "thin_underfloor"
    RADIATORS = "radiators"
    AIR = "air"


class RoomType(StrEnum):
    LIVING = "living"
    BEDROOM = "bedroom"
    BATHROOM = "bathroom"  # the floor counts more in feels-like


class Compass(StrEnum):
    """The direction a window wall faces (HH-23). ``bearing`` in degrees from north."""

    N = "n"
    NE = "ne"
    E = "e"
    SE = "se"
    S = "s"
    SW = "sw"
    W = "w"
    NW = "nw"

    @property
    def bearing(self) -> float:
        return 45.0 * ("n", "ne", "e", "se", "s", "sw", "w", "nw").index(self.value)


class GlassAmount(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ThermostatSensor(StrEnum):
    """What the thermostat's own ``current_temperature`` measures."""

    AIR = "air"      # an air reading: always one of the room's temperature sources
    FLOOR = "floor"  # floor mode: used as the floor reading, never as an air source


class HeatingEffect(StrEnum):
    WORKS = "works"
    WEAK = "weak"
    NONE = "none"        # enough contrast, and heating makes no difference
    UNKNOWN = "unknown"  # not enough on/off contrast or temperature range to tell


class DayType(StrEnum):
    WEEKDAY = "weekday"  # Mon-Fri
    WEEKEND = "weekend"  # Sat-Sun


# --- series and history ----------------------------------------------------------------------


@_frozen
class Series(_Serial):
    """A step series: each value holds from its time until the next point.

    ``points`` are sorted by time, no two at the same time. A ``None`` value
    is a gap (unavailable/unknown). Before the first point the value is
    unknown; after the last point it holds until ``end`` (unknown after
    ``end``), or indefinitely when ``end`` is ``None``. On/off states are
    stored as 1.0/0.0. Functions over series are in ``core/series.py``.
    """

    points: tuple[tuple[datetime, float | None], ...] = ()
    end: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"points": [[t.isoformat(), v] for t, v in self.points],
                "end": self.end.isoformat() if self.end else None}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        pts = tuple((_load(datetime, t), None if v is None else float(v)) for t, v in data.get("points", ()))
        return cls(points=pts, end=_load(datetime, data.get("end")))


@_frozen
class ClimateRecord(_Serial):
    """One state of a room's ``climate`` entity, as recorded or exported."""

    time: datetime
    hvac_mode: str | None              # "heat", "off", ...; None = unavailable/unknown
    setpoint: float | None             # the ``temperature`` attribute
    current_temperature: float | None  # the thermostat's own reading
    hvac_action: str | None = None     # "heating", "idle", "off", ...
    source: ChangeSource = ChangeSource.UNKNOWN
    user_id: str | None = None


@_frozen
class SetpointChange(_Serial):
    """A setpoint change, after the restart filter (``series.setpoint_changes``)."""

    time: datetime
    old: float | None
    new: float
    source: ChangeSource
    user_id: str | None = None
    hvac_mode: str | None = None
    after_restart: bool = False  # first setpoint after an unavailable stretch differed from before it


@_frozen
class SunInputs(_Serial):
    """Hourly sunshine at the hub's location (HH-18), e.g. from Open-Meteo (``core/open_meteo.py``).

    Step series: each hour's value holds from the hour's start (Open-Meteo's
    radiation is the mean over the hour before its timestamp, so it is placed
    an hour earlier; cloud cover is centred on its timestamp). ``t_out`` (HH-31)
    is instantaneous at each point: read it with ``forecast.forecast_value``,
    which interpolates.
    """

    dni: Series = field(default_factory=Series)    # direct normal irradiance, W/m²
    dhi: Series = field(default_factory=Series)    # diffuse horizontal irradiance, W/m²
    cloud: Series = field(default_factory=Series)  # cloud cover 0..1
    source: str = "open_meteo"
    t_out: Series = field(default_factory=Series)  # outdoor air temperature, °C, at each point (HH-31)


@_frozen
class RoomHistory(_Serial):
    """Everything the engine reads for one room, as series up to ``end``.

    ``series`` holds each entity's state (numbers; on/off as 1/0) by entity id,
    including the hub's outdoor, weather and flow temperature entities.
    ``attributes[entity_id][name]`` holds numeric attributes (``cloud_coverage``
    of a weather entity, ``current_position`` of a cover). ``climate`` is the
    room's thermostat. ``neighbours`` maps each of ``RoomConfig.neighbours`` to
    a temperature series built by the caller (see ``core/api.md``). It may run
    past the engine's ``now`` (replay passes a whole snapshot): readers slice.
    """

    start: datetime
    end: datetime
    climate: tuple[ClimateRecord, ...] = ()
    series: Mapping[str, Series] = field(default_factory=dict)
    attributes: Mapping[str, Mapping[str, Series]] = field(default_factory=dict)
    neighbours: Mapping[str, Series] = field(default_factory=dict)
    sun: SunInputs | None = None  # hourly sunshine for the hub (HH-18); None = not fetched


# --- configuration ---------------------------------------------------------------------------


@_frozen
class HubConfig(_Serial):
    """The hub entry: one per Home Assistant."""

    latitude: float
    longitude: float
    tz: str                              # IANA name, e.g. "Europe/Berlin"
    outdoor: str                         # outdoor temperature entity (required)
    weather: str | None = None           # weather entity (cloud_coverage attribute)
    flow_temperature: str | None = None  # heating flow temperature sensor
    price_advice: str | None = None      # Watt Window advice sensor (unused until v0.3)


@_frozen
class RoomConfig(_Serial):
    """One room (a config subentry; ``room_id`` is its HA area id)."""

    room_id: str
    name: str
    climate: str
    thermostat_sensor: ThermostatSensor = ThermostatSensor.AIR
    temperature_sources: tuple[str, ...] = ()  # the room's other temperature sensors
    reference_sensor: str | None = None        # 2-source rooms anchor on it; default: first of temperature_sources
    humidity: str | None = None
    lux: str | None = None
    covers: tuple[str, ...] = ()
    floor_probe: str | None = None
    heating_state: str | None = None           # valve/actuator; None = the climate's hvac_action
    occupancy: str | None = None
    neighbours: tuple[str, ...] = ()           # area ids (or room ids) this room shares air with
    facade: float | None = None                # bearing the main glazing faces: 0 N, 90 E, 180 S, 270 W
    glass: GlassAmount = GlassAmount.MEDIUM
    # Window walls (HH-23), e.g. ((Compass.S, GlassAmount.HIGH), (Compass.W, GlassAmount.LOW)) for a corner
    # room. Empty: the single legacy wall (facade, glass).
    windows: tuple[tuple[Compass, GlassAmount], ...] = ()
    heating_type: HeatingType = HeatingType.RADIATORS
    room_type: RoomType = RoomType.LIVING
    clamp_min: float = 16.0                    # effective limits (hub options, copied in by the HA layer)
    clamp_max: float = 26.0
    step: float = 0.5                          # thermostat setpoint step


# --- moments, lessons, reports -----------------------------------------------------------


@_frozen
class Reason(_Serial):
    """One plain-English part of an explanation. Order is meaningful where a tuple of them is."""

    code: str                     # stable key, e.g. "glass", "floor", "sun", "humidity", "lessons"
    text: str                     # e.g. "the windows feel 0.4 K colder"
    delta: float | None = None    # K this part contributes, when it has a size


@_frozen
class Slot(_Serial):
    """A 30-minute preference slot on the local wall clock (``core/slots.py``)."""

    day_type: DayType
    index: int  # 0..47; 14 = 07:00-07:30

    @property
    def label(self) -> str:
        return f"{self.day_type.value} {self.index // 2:02d}:{30 * (self.index % 2):02d}"


@_frozen
class Conditions(_Serial):
    """The conditions in and around a room at one moment (built by ``core/conditions.py``)."""

    time: datetime
    t_room: float | None = None          # blended room temperature
    t_out: float | None = None
    sun_elevation: float = 0.0           # degrees
    sun_azimuth: float = 0.0             # degrees from north
    sun_on_facade: float = 0.0           # 0..1, already scaled by cloud; 0 without a façade
    cloud: float | None = None           # 0..1
    cover_open: float | None = None      # 0..1 mean open fraction; None = no covers
    humidity: float | None = None        # %RH
    lux: float | None = None
    duty_24h: float | None = None        # heating duty over the last 24 h
    floor_temp: float | None = None      # floor probe, or the thermostat in floor mode
    flow_temp: float | None = None
    neighbour_temp: float | None = None  # mean of the neighbours' temperatures
    occupied: bool | None = None
    sun_source: str | None = None        # what sun_on_facade came from: lux, open_meteo, weather, none (HH-18)
    sun_walls: tuple[float, ...] = ()    # sun on each window wall, in sunlight.window_walls order (HH-23)


@_frozen
class ComfortReport(_Serial):
    """"Too cold / just right / too warm", now or for a past stretch."""

    room_id: str
    feeling: Feeling
    made_at: datetime                # takes effect from here (replay: the stretch's end)
    start: datetime | None = None    # the stretch; both None = "now"
    end: datetime | None = None
    user_id: str | None = None


@_frozen
class Lesson(_Serial):
    """A manual setpoint change that counts, with what it teaches."""

    time: datetime
    room_id: str
    old_setpoint: float | None
    new_setpoint: float
    source: ChangeSource            # app, wall or unknown (never automation)
    feels_like_target: float        # the preferred feels-like this change teaches
    weight: float = 1.0             # 0.5 for unknown context
    flagged: bool = False           # unknown context
    held_until: datetime | None = None  # the next change the same day, if any
    user_id: str | None = None
    conditions: Conditions | None = None


# --- model outputs ---------------------------------------------------------------------------


@_frozen
class SensorBias(_Serial):
    """A temperature source's learnt bias (``blend.learn_biases``)."""

    entity_id: str
    steady: float = 0.0      # K: reading - room, all the time
    sun: float = 0.0         # K at full sun on the façade, beyond what the room really gains
    relative_to: str = "none"  # "consensus" (3+ sources), "reference" (2), "none" (1), "duplicate" (HH-45)
    samples: int = 0
    same_as: str | None = None   # "duplicate": the named sensor this one is the same physical sensor as (HH-45)


@_frozen
class SourceReading(_Serial):
    """One temperature source in a blend."""

    entity_id: str
    reading: float | None
    bias: float      # K subtracted from the reading (steady + sun part), clamped to ±2
    weight: float    # 0..1 after sun down-weighting; 0 when unavailable
    reason: str      # plain text, e.g. "reads 2.0 K high all the time"


@_frozen
class BlendResult(_Serial):
    t_room: float | None
    sources: tuple[SourceReading, ...] = ()
    thermostat_sensor_bias: float = 0.0  # thermostat reading - t_room (0 when unknown or floor mode)
    reasons: tuple[Reason, ...] = ()


@_frozen
class FeelsLike(_Serial):
    t_room: float
    value: float               # t_room + correction
    correction: float          # clamp(½·(mrt - t_room), ±1.5) + humidity term
    mrt: float                 # estimated mean radiant temperature
    parts: tuple[Reason, ...] = ()  # glass, floor, sun, room type, humidity; deltas in K of feels-like


@_frozen
class ThermalRow(_Serial):
    """One 15-minute row of the thermal fit's input (built by the engine)."""

    start: datetime
    t_room: float | None              # mean blended room temperature
    duty: float | None                # heating duty in the 15 min
    t_out: float | None
    sun: float = 0.0                  # sun on façade, cloud-scaled (role 2: heats air and slab)
    t_flow: float | None = None
    t_neighbour: float | None = None  # neighbours' temperature
    setpoint: float | None = None      # the thermostat's setpoint, time-weighted mean; None unless in heat (HH-30)
    t_thermostat: float | None = None  # the thermostat's own current_temperature, 15-min mean (HH-30)


@_frozen
class ThermalFit(_Serial):
    """``dT/dt = a·duty·(T_flow − T) − b·(T − T_out) + e·(T_nbr − T) + c·sun + d``, per hour."""

    fitted_at: datetime
    heating_effect: HeatingEffect = HeatingEffect.UNKNOWN
    reliable: bool = False          # good enough for heat-up rate and time to temperature
    days_used: float = 0.0
    r2: float | None = None
    a: float | None = None          # heating gain: K/h per unit duty (per K of T_flow − T when uses_flow)
    b: float | None = None          # loss to outdoors, 1/h
    c: float | None = None          # sun gain (role 2), K/h at full sun on the façade
    d: float | None = None          # offset, K/h
    e: float | None = None          # exchange with neighbours, 1/h; None without neighbours
    lag: timedelta | None = None    # dead time from duty to response, 0-4 h
    coast: float | None = None      # K the room keeps rising after the heating stops
    uses_flow: bool = False
    reason: str = ""                # plain text, e.g. "too little on/off contrast in 9 days"
    # Thermostat model (HH-30): duty = clip(duty_k · (setpoint + duty_band − T_thermostat), 0, 1).
    heating_type: HeatingType | None = None  # the type the fit was made for (defaults come from it)
    duty_k: float | None = None              # 1/K; None = not learnt
    duty_band: float | None = None           # K above the setpoint where the thermostat stops heating
    thermostat_offset: float | None = None   # median of t_thermostat − t_room, K
    duty_r2: float | None = None             # R² of the thermostat model on 15-min duty
    default: bool = False                    # typical values for the heating type, not learnt


@_frozen
class Suggestion(_Serial):
    """``setpoint = preferred_feels_like − correction + thermostat_sensor_bias``, clamped and rounded."""

    time: datetime
    setpoint: float                 # clamped and rounded to RoomConfig.step
    preferred_feels_like: float
    correction: float               # FeelsLike.correction
    thermostat_sensor_bias: float
    slot: Slot
    confidence: float = 0.0         # 0..1 for this slot
    lesson_count: int = 0           # lessons behind this slot
    reasons: tuple[Reason, ...] = ()  # ordered, most important first
    explanation: str = ""           # the one-line sentence
    raw_setpoint: float | None = None  # before clamping and rounding (HH-07: replay shows small moves)


@_frozen
class RoomState(_Serial):
    """What ``RoomEngine.hourly_step`` returns; HA entities and replay rows read this."""

    time: datetime
    room_id: str
    conditions: Conditions | None = None
    blend: BlendResult | None = None
    feels_like: FeelsLike | None = None
    suggestion: Suggestion | None = None
    heating_effect: HeatingEffect = HeatingEffect.UNKNOWN
    heat_up_rate: float | None = None             # K/h with the heating on, now
    time_to_temperature: timedelta | None = None  # to the suggested setpoint
    agreement: float | None = None                # 0..1; None until n >= 10 in 14 days
    agreement_n: int = 0
    lesson_count: int = 0
    new_lessons: tuple[Lesson, ...] = ()          # learnt in this step (for the logbook)
    reasons: tuple[Reason, ...] = ()              # room-level notes, e.g. "only sensor is often in sun"
