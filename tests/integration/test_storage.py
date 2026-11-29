"""The learning store: survives a restart, keeps 90 days of quarters, forgets removed rooms."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant

from custom_components.heat_habits.const import DOMAIN, SUBENTRY_ROOM
from custom_components.heat_habits.core.series import DAY, HOUR, climate_series, duty, mean, setpoint_changes
from custom_components.heat_habits.core.snapshot import (
    build_snapshot,
    hub_entities,
    load_snapshot,
    room_entities,
)
from custom_components.heat_habits.storage import (
    KEEP,
    STORAGE_MINOR_VERSION,
    STORAGE_VERSION,
    HabitsStore,
    storage_key,
)

FIXTURE = Path(__file__).parent.parent / "fixtures" / "snapshot_basic"


@pytest.fixture
def snap():
    return load_snapshot(FIXTURE)


def _entities(snap) -> list[str]:
    return [*hub_entities(snap.hub), *room_entities(snap.rooms[0]), *snap.areas["hall"]]


async def test_stored_history_reads_back_through_the_snapshot_parser(hass: HomeAssistant, snap) -> None:
    room = snap.rooms[0]
    store = HabitsStore(hass, "entry1")
    store.add_history(snap, through=snap.end, duty_entities={room.heating_state})
    rows = store.rows(_entities(snap))
    back = build_snapshot(snap.hub, snap.rooms, rows, areas=snap.areas, start=snap.start, end=snap.end)
    a, b = snap.room_history(room.room_id), back.room_history(room.room_id)

    def changes(h):
        return [(c.time, c.old, c.new, c.source) for c in setpoint_changes(h.climate)]

    assert changes(b) == changes(a)
    day = snap.start + DAY
    assert duty(b.series[room.heating_state], day, day + DAY) == pytest.approx(
        duty(a.series[room.heating_state], day, day + DAY), abs=0.002)
    hvac_a = climate_series(a.climate, "heating", snap.end)
    hvac_b = climate_series(b.climate, "heating", snap.end)
    assert duty(hvac_b, day, day + DAY) == pytest.approx(duty(hvac_a, day, day + DAY), abs=0.002)
    air = room.temperature_sources[0]
    for h in range(0, 24 * 6, 7):
        t = snap.start + h * HOUR
        assert mean(b.series[air], t, t + HOUR) == pytest.approx(mean(a.series[air], t, t + HOUR), abs=0.01)
    blind = room.covers[0]
    assert mean(b.attributes[blind]["current_position"], day, day + DAY) == pytest.approx(
        mean(a.attributes[blind]["current_position"], day, day + DAY), abs=0.5)
    assert mean(b.attributes[snap.hub.weather]["cloud_coverage"], day, day + DAY) == pytest.approx(
        mean(a.attributes[snap.hub.weather]["cloud_coverage"], day, day + DAY), abs=0.5)
    assert b.neighbours.keys() == a.neighbours.keys() == {"hall"}

    # Fresh recorder rows take over at `before`.
    early = store.rows([air], before=snap.start + HOUR)[air]
    assert [r["time"] for r in early] == [snap.start + i * timedelta(minutes=15) for i in range(4)]


async def test_store_survives_restart(hass: HomeAssistant, hass_storage: dict[str, Any], snap) -> None:
    store = HabitsStore(hass, "entry1")
    store.add_history(snap, through=snap.end, duty_entities={snap.rooms[0].heating_state})
    store.room("test_room")["engine"] = {"version": 1, "lessons": []}
    await store.async_save()
    saved = hass_storage[storage_key("entry1")]
    assert (saved["version"], saved["minor_version"]) == (STORAGE_VERSION, STORAGE_MINOR_VERSION)
    assert len(json.dumps(saved)) < 400_000  # a week of one room

    again = HabitsStore(hass, "entry1")
    await again.async_load()
    assert again.data.to_dict() == store.data.to_dict()
    assert again.data.saved_through == snap.end

    # Adding more continues from where it stopped, and nothing older than 90 days stays.
    later = snap.end + KEEP
    again.add_history(snap, through=later)
    assert again.data.saved_through == later
    assert min(q.start for q in again.data.quarters.values()) >= later - KEEP


async def test_older_minor_version_loads(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    hass_storage[storage_key("entry1")] = {
        "version": STORAGE_VERSION, "minor_version": 0, "key": storage_key("entry1"),
        "data": {"rooms": {"test_room": {"engine": {}}}},
    }
    store = HabitsStore(hass, "entry1")
    data = await store.async_load()
    assert data.rooms == {"test_room": {"engine": {}}}
    assert data.quarters == {} and data.saved_through is None


def _entry(*rooms: str) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN, title="Heat Habits", data={"outdoor": "sensor.test_outdoor_temperature"},
        subentries_data=[ConfigSubentryData(
            data={"room_id": r, "name": r, "climate": f"climate.{r}", "temperature_sources": [f"sensor.{r}_air"]},
            subentry_type=SUBENTRY_ROOM, title=r, unique_id=r) for r in rooms],
    )


async def test_removed_room_data_is_deleted(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    entry = _entry("kitchen")
    entry.add_to_hass(hass)
    q = {"start": "2026-11-16T00:00:00+00:00", "values": [20.0]}
    hass_storage[storage_key(entry.entry_id)] = {
        "version": STORAGE_VERSION, "minor_version": STORAGE_MINOR_VERSION, "key": storage_key(entry.entry_id),
        "data": {
            "rooms": {"kitchen": {"engine": {"x": 1}}, "study": {"engine": {"x": 2}}},
            "quarters": {"sensor.kitchen_air": q, "sensor.study_air": q, "sensor.test_outdoor_temperature": q},
            "climate": {},
        },
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    data = hass_storage[storage_key(entry.entry_id)]["data"]
    assert data["rooms"] == {"kitchen": {"engine": {"x": 1}}}
    assert set(data["quarters"]) == {"sensor.kitchen_air", "sensor.test_outdoor_temperature"}


async def test_removed_entry_deletes_its_store(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    entry = _entry("kitchen")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    store: HabitsStore = entry.runtime_data.store
    store.room("kitchen")["engine"] = {}
    await store.async_save()
    assert storage_key(entry.entry_id) in hass_storage

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert storage_key(entry.entry_id) not in hass_storage
