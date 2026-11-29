"""Leaky rooms (HH-34): a room that loses heat much faster than similar rooms.

Rooms are compared within one heating type, on lane B's ``thermal.loss_index`` (K/h the room
cools with the heating off at 15 K to outdoors). Only plannable fits count, a type needs at
least ``LEAK_MIN_PEERS`` of them, and a room is flagged at ``LEAK_RATIO`` × their median or
more. The runtime (lane C) calls ``leak_flags`` after each nightly refit and carries the flag
in the room's state.
"""

from __future__ import annotations

import statistics
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .thermal import loss_index, plannable
from .types import HeatingType, ThermalFit

LEAK_RATIO = 1.5
LEAK_MIN_PEERS = 3


@dataclass(frozen=True, slots=True, kw_only=True)
class LeakFlag:
    room_id: str
    ratio: float          # this room's loss_index / the median of plannable rooms of its heating type
    peers: int            # plannable rooms of that type compared (incl. this one)
    text: str

    def to_dict(self) -> dict[str, Any]:
        return {"room_id": self.room_id, "ratio": self.ratio, "peers": self.peers, "text": self.text}


def leak_flags(rooms: Mapping[str, tuple[HeatingType, ThermalFit | None]]) -> dict[str, LeakFlag]:
    """The rooms that lose heat at least LEAK_RATIO × faster than the median of their heating
    type's plannable rooms (with at least LEAK_MIN_PEERS of them). Rooms not flagged are absent."""
    by_type: dict[HeatingType, dict[str, float]] = {}
    for room_id, (heating_type, fit) in rooms.items():
        if fit is None or not plannable(fit):
            continue
        index = loss_index(fit)
        if index is not None and index > 0:
            by_type.setdefault(heating_type, {})[room_id] = index
    out: dict[str, LeakFlag] = {}
    for indexes in by_type.values():
        if len(indexes) < LEAK_MIN_PEERS:
            continue
        median = statistics.median(indexes.values())
        if median <= 0:
            continue
        for room_id, index in indexes.items():
            ratio = index / median
            if ratio >= LEAK_RATIO:
                out[room_id] = LeakFlag(
                    room_id=room_id, ratio=round(ratio, 2), peers=len(indexes),
                    text=f"loses heat about {ratio:.1f}× faster than similar rooms: check windows, doors and vents")
    return out
