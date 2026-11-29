"""30-minute preference slots on the local wall clock.

A slot is keyed by local time, so a DST day simply has one slot twice (autumn)
or skips one (spring); nothing is shifted.
"""

from __future__ import annotations

from datetime import datetime, tzinfo
from zoneinfo import ZoneInfo

from .types import DayType, Slot

SLOTS_PER_DAY = 48


def zone(tz: str | tzinfo) -> tzinfo:
    """A tzinfo from an IANA name (``HubConfig.tz``) or a tzinfo."""
    return ZoneInfo(tz) if isinstance(tz, str) else tz


def day_type(t: datetime, tz: str | tzinfo) -> DayType:
    return DayType.WEEKEND if t.astimezone(zone(tz)).weekday() >= 5 else DayType.WEEKDAY


def slot_of(t: datetime, tz: str | tzinfo) -> Slot:
    """The slot an aware time falls in, on the local wall clock of ``tz``."""
    if t.tzinfo is None:
        raise ValueError("naive datetime")
    local = t.astimezone(zone(tz))
    return Slot(day_type=day_type(t, tz), index=local.hour * 2 + local.minute // 30)
