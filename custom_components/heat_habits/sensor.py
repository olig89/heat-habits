"""Per room: temperature (blended), feels-like, suggested setpoint, time to temperature,
heat-up rate, heating effect, agreement."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .core.types import HeatingEffect, RoomConfig
from .entity import RoomEntity, add_room_entities
from .runtime import HeatHabitsRuntime

TOP_REASONS = 3


def _r(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    def make(runtime: HeatHabitsRuntime, room: RoomConfig):
        return [cls(runtime, room) for cls in (
            TemperatureSensor, FeelsLikeSensor, SuggestedSetpointSensor, TimeToTemperatureSensor,
            HeatUpRateSensor, HeatingEffectSensor, AgreementSensor)]

    add_room_entities(entry, async_add_entities, "sensor", make)


class _Temperature(RoomEntity, SensorEntity):
    _credits_sun = True  # blend (sun on a sensor), feels-like (sun on people), suggestion
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1


class TemperatureSensor(_Temperature):
    """The blended room temperature; each source with its bias and weight as attributes."""

    _unrecorded_attributes = frozenset({"sources"})

    def __init__(self, runtime: HeatHabitsRuntime, room: RoomConfig) -> None:
        super().__init__(runtime, room, "temperature")

    @property
    def native_value(self) -> float | None:
        s = self.room_state
        return _r(s.blend.t_room) if s and s.blend else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        s = self.room_state
        if not s or not s.blend:
            return None
        return {
            "sources": [{"entity_id": x.entity_id, "reading": x.reading, "bias": _r(x.bias),
                         "weight": _r(x.weight), "reason": x.reason} for x in s.blend.sources],
            "thermostat_sensor_bias": _r(s.blend.thermostat_sensor_bias),
        }


class FeelsLikeSensor(_Temperature):
    """What the room feels like: air corrected for cold glass, a warm floor, sun and humidity."""

    _unrecorded_attributes = frozenset({"parts"})

    def __init__(self, runtime: HeatHabitsRuntime, room: RoomConfig) -> None:
        super().__init__(runtime, room, "feels_like")

    @property
    def native_value(self) -> float | None:
        s = self.room_state
        return _r(s.feels_like.value) if s and s.feels_like else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        s = self.room_state
        if not s or not s.feels_like:
            return None
        f = s.feels_like
        return {"correction": _r(f.correction), "radiant_temperature": _r(f.mrt),
                "parts": [{"code": p.code, "text": p.text, "delta": _r(p.delta)} for p in f.parts]}


class SuggestedSetpointSensor(_Temperature):
    """The setpoint Heat Habits would give the thermostat now, and why."""

    _unrecorded_attributes = frozenset({"explanation", "reasons", "raw_setpoint"})

    def __init__(self, runtime: HeatHabitsRuntime, room: RoomConfig) -> None:
        super().__init__(runtime, room, "suggested_setpoint")

    @property
    def native_value(self) -> float | None:
        s = self.room_state
        return s.suggestion.setpoint if s and s.suggestion else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        s = self.room_state
        if not s or not s.suggestion:
            return None
        g = s.suggestion
        return {
            "explanation": g.explanation,
            "reasons": [r.text for r in g.reasons[:TOP_REASONS]],
            "slot": g.slot.label,
            "lessons": g.lesson_count,
            "confidence": _r(g.confidence),
            "preferred_feels_like": _r(g.preferred_feels_like),
            "raw_setpoint": _r(g.raw_setpoint),
        }


class TimeToTemperatureSensor(RoomEntity, SensorEntity):
    """How long, with the heating on, until the room reaches the suggested setpoint."""

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _credits_sun = True  # the heat-up model has a sun term

    def __init__(self, runtime: HeatHabitsRuntime, room: RoomConfig) -> None:
        super().__init__(runtime, room, "time_to_temperature")

    @property
    def native_value(self) -> int | None:
        s = self.room_state
        if not s or s.time_to_temperature is None:
            return None
        return round(s.time_to_temperature.total_seconds() / 60)


class HeatUpRateSensor(RoomEntity, SensorEntity):
    """K per hour the room gains with the heating fully on, now (negative: it can't keep up)."""

    _attr_native_unit_of_measurement = "K/h"
    _credits_sun = True
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 2

    def __init__(self, runtime: HeatHabitsRuntime, room: RoomConfig) -> None:
        super().__init__(runtime, room, "heat_up_rate")

    @property
    def native_value(self) -> float | None:
        s = self.room_state
        return _r(s.heat_up_rate) if s else None


class HeatingEffectSensor(RoomEntity, SensorEntity):
    """Whether the room's heating changes its temperature: works, weak, none, or unknown yet."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [e.value for e in HeatingEffect]

    def __init__(self, runtime: HeatHabitsRuntime, room: RoomConfig) -> None:
        super().__init__(runtime, room, "heating_effect")

    @property
    def native_value(self) -> str | None:
        s = self.room_state
        return s.heating_effect.value if s else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        fit = self.runtime.engines[self.room.room_id].fit
        if fit is None:
            return None
        leak = self.runtime.leaks.get(self.room.room_id)
        return {"reason": fit.reason, "days_used": _r(fit.days_used, 1), "r2": _r(fit.r2),
                "lag_minutes": round(fit.lag.total_seconds() / 60) if fit.lag is not None else None,
                "loses_heat_fast": leak["text"] if leak else None}


class AgreementSensor(RoomEntity, SensorEntity):
    """Share of manual changes in the last 14 days that matched the suggestion (n: how many)."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0

    def __init__(self, runtime: HeatHabitsRuntime, room: RoomConfig) -> None:
        super().__init__(runtime, room, "agreement")

    @property
    def native_value(self) -> float | None:
        s = self.room_state
        return None if not s or s.agreement is None else round(100 * s.agreement, 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        s = self.room_state
        return {"n": s.agreement_n} if s else None
