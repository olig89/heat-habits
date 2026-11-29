"""A room added to a hub that is already running (HH-19 regression)."""

from __future__ import annotations

from datetime import datetime, timedelta

from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.heat_habits.const import DOMAIN, SUBENTRY_ROOM

T0 = datetime(2026, 11, 23, 15, 10, tzinfo=dt_util.UTC)


async def test_room_added_to_a_loaded_hub_is_available(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to(T0 - timedelta(hours=2))
    other = MockConfigEntry(domain="test")
    other.add_to_hass(hass)
    area = ar.async_get(hass).async_create("Study").id
    device = dr.async_get(hass).async_get_or_create(config_entry_id=other.entry_id, identifiers={("test", "t")},
                                                    name="Study thermostat")
    dr.async_get(hass).async_update_device(device.id, area_id=area)
    climate = er.async_get(hass).async_get_or_create("climate", "test", "study", suggested_object_id="study",
                                                     device_id=device.id).entity_id
    hass.states.async_set(climate, "heat", {"temperature": 20.0, "current_temperature": 20.3, "hvac_action": "idle"})
    hass.states.async_set("sensor.test_outdoor", "1.0")
    freezer.move_to(T0)

    entry = MockConfigEntry(domain=DOMAIN, title="Heat Habits", data={"outdoor": "sensor.test_outdoor"},
                            options={"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5, "open_meteo": True})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_ROOM), context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {"area": area})
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {
        "climate": climate, "thermostat_sensor": "air", "facade": "s", "glass": "medium",
        "heating_type": "radiators", "room_type": "living"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED
    runtime = entry.runtime_data
    assert runtime.mode(area) == "suggest"

    hour = T0.replace(minute=0) + timedelta(hours=1)
    freezer.move_to(hour)
    async_fire_time_changed(hass, hour)
    await hass.async_block_till_done(wait_background_tasks=True)

    ids = [e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)]
    sensors = [i for i in ids if i.startswith("sensor.")]
    assert len(sensors) == 7
    for entity_id in ids:
        assert hass.states.get(entity_id).state != STATE_UNAVAILABLE, entity_id
    temperature = next(i for i in sensors if i.endswith("_temperature"))
    assert hass.states.get(temperature).state not in (STATE_UNKNOWN, STATE_UNAVAILABLE)
    select = next(i for i in ids if i.startswith("select."))
    assert hass.states.get(select).state == "suggest"


async def test_set_up_while_home_assistant_starts(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
    from homeassistant.core import CoreState
    from homeassistant.config_entries import ConfigSubentryData

    freezer.move_to(T0 - timedelta(hours=2))
    hass.states.async_set("climate.study", "heat", {"temperature": 20.0, "current_temperature": 20.3,
                                                   "hvac_action": "idle"})
    hass.states.async_set("sensor.test_outdoor", "1.0")
    freezer.move_to(T0)
    hass.set_state(CoreState.not_running)
    entry = MockConfigEntry(
        domain=DOMAIN, title="Heat Habits", data={"outdoor": "sensor.test_outdoor"},
        subentries_data=[ConfigSubentryData(data={"room_id": "study", "name": "Study", "climate": "climate.study"},
                                            subentry_type=SUBENTRY_ROOM, title="Study", unique_id="study")])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done(wait_background_tasks=True)
    ids = [e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)]
    print("IDS", ids, entry.runtime_data.states)
    for entity_id in ids:
        assert hass.states.get(entity_id).state != STATE_UNAVAILABLE, entity_id


async def test_entities_made_before_the_bootstrap_ends(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    import asyncio
    from unittest.mock import patch

    from homeassistant.config_entries import ConfigSubentryData

    from custom_components.heat_habits.runtime import HeatHabitsRuntime

    freezer.move_to(T0 - timedelta(hours=2))
    hass.states.async_set("climate.study", "heat", {"temperature": 20.0, "current_temperature": 20.3,
                                                   "hvac_action": "idle"})
    hass.states.async_set("sensor.test_outdoor", "1.0")
    freezer.move_to(T0)
    gate = asyncio.Event()
    real = HeatHabitsRuntime.async_read_recorder

    async def slow(self, now):
        await gate.wait()
        return await real(self, now)

    entry = MockConfigEntry(
        domain=DOMAIN, title="Heat Habits", data={"outdoor": "sensor.test_outdoor"},
        subentries_data=[ConfigSubentryData(data={"room_id": "study", "name": "Study", "climate": "climate.study"},
                                            subentry_type=SUBENTRY_ROOM, title="Study", unique_id="study")])
    entry.add_to_hass(hass)
    with patch.object(HeatHabitsRuntime, "async_read_recorder", slow):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        ids = [e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)]
        sensors = [i for i in ids if i.startswith("sensor.")]
        print("BEFORE", {i: hass.states.get(i).state for i in sensors})
        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)
    print("AFTER", {i: hass.states.get(i).state for i in sensors}, entry.runtime_data.states["study"] is not None)
    for entity_id in ids:
        assert hass.states.get(entity_id).state != STATE_UNAVAILABLE, entity_id
