"""The one place that reads recorder history. Everything else gets snapshot rows from here.

``get_significant_states`` with every state (``significant_changes_only=False``, so setpoint
changes that only touch an attribute are kept), with attributes, and with the state at the start
time. It runs in the recorder's own executor, as recorder reads must.

Recorded states carry no real context: history hands back a placeholder ``Context`` with a fresh
id and no user or parent, which would read as a change at the wall. So rows from here never get
a ``context`` column: every change found here is ``unknown`` source, which the engine counts at
half weight and flags (plan HH-06). Live changes get their context from the state-change event. ``tests/integration/test_recorder_adapter.py`` pins this contract against a real
(in-memory) recorder, so a recorder change shows up in CI rather than at runtime.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant, State

_LOGGER = logging.getLogger(__name__)

# Numeric attributes kept as snapshot columns (core/api.md): weather cloud, cover position.
ATTRIBUTE_COLUMNS = ("cloud_coverage", "current_position")


@dataclass(frozen=True, slots=True)
class Bootstrap:
    """What the recorder had: snapshot rows per entity, and the entities it had nothing for."""

    rows: Mapping[str, list[dict[str, Any]]] = field(default_factory=dict)
    missing: tuple[str, ...] = ()
    reason: str | None = None  # set when nothing could be read at all

    @property
    def found_nothing(self) -> bool:
        return not any(self.rows.values())


def state_to_row(entity_id: str, state: State) -> dict[str, Any]:
    """A recorded ``State`` as a snapshot row (core/api.md). Times are ``last_updated``, so an
    attribute-only change (a new setpoint) gets its own time."""
    row: dict[str, Any] = {"time": state.last_updated, "state": state.state}
    attrs = state.attributes
    if entity_id.startswith("climate."):  # recorded LazyStates have no ``domain``
        row.update({
            "hvac_mode": state.state,
            "setpoint": attrs.get("temperature"),
            "current_temperature": attrs.get("current_temperature"),
            "hvac_action": attrs.get("hvac_action"),
        })
    else:
        for name in ATTRIBUTE_COLUMNS:
            if name in attrs:
                row[name] = attrs[name]
    return row


def _read(hass: HomeAssistant, entity_ids: list[str], start: datetime, end: datetime | None) -> dict[str, list[Any]]:
    from homeassistant.components.recorder import history

    return history.get_significant_states(
        hass,
        start,
        end,
        entity_ids,
        include_start_time_state=True,
        significant_changes_only=False,
        minimal_response=False,
        no_attributes=False,
    )


async def async_read_rows(hass: HomeAssistant, entity_ids: Iterable[str], start: datetime,
                          end: datetime | None = None) -> Bootstrap:
    """Snapshot rows for ``entity_ids`` from ``start`` to ``end`` (default: now)."""
    ids = sorted(set(entity_ids))
    if "recorder" not in hass.config.components:
        return Bootstrap(missing=tuple(ids), reason="recorder_not_loaded")
    from homeassistant.components.recorder import get_instance

    try:
        states = await get_instance(hass).async_add_executor_job(_read, hass, ids, start, end)
    except Exception:  # a broken database must not stop the integration from loading
        _LOGGER.exception("Reading recorder history failed")
        return Bootstrap(missing=tuple(ids), reason="recorder_failed")
    rows = {e: [state_to_row(e, s) for s in states.get(e, ()) if isinstance(s, State)] for e in ids}
    missing = tuple(e for e in ids if not rows[e])
    if missing:
        _LOGGER.info("Bootstrap found no recorded history for %s (recorder off or excluding them?)",
                     ", ".join(missing))
    return Bootstrap(rows={e: r for e, r in rows.items() if r}, missing=missing,
                     reason="nothing_recorded" if len(missing) == len(ids) else None)
