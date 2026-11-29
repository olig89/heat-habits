"""Hub, options and room (config subentry) flows."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
import voluptuous as vol
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant import config_entries
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.heat_habits.const import DOMAIN, SUBENTRY_ROOM
from custom_components.heat_habits.core.types import RoomConfig

HUB = {"outdoor": "sensor.outdoor_temperature"}


def _sensor(hass: HomeAssistant, object_id: str, *, name: str, device_class: str = "temperature",
            area: str | None = None, device_id: str | None = None, state: str = "21.0") -> str:
    ent_reg = er.async_get(hass)
    entry = ent_reg.async_get_or_create(
        "sensor", "test", object_id, suggested_object_id=object_id, device_id=device_id,
        original_device_class=device_class, original_name=name,
        capabilities={"state_class": "measurement"},
    )
    if area:
        ent_reg.async_update_entity(entry.entity_id, area_id=area)
    hass.states.async_set(entry.entity_id, state, {"device_class": device_class, "state_class": "measurement",
                                                   "friendly_name": name})
    return entry.entity_id


@pytest.fixture
def house(hass: HomeAssistant) -> dict[str, str]:
    """A made-up house: a bathroom with a thermostat and sensors, an office, a hall without one."""
    other = MockConfigEntry(domain="test")
    other.add_to_hass(hass)
    areas = ar.async_get(hass)
    bathroom = areas.async_create("Bathroom").id
    office = areas.async_create("Office").id
    hall = areas.async_create("Hall").id
    devices = dr.async_get(hass)
    thermo = devices.async_get_or_create(config_entry_id=other.entry_id, identifiers={("test", "thermo")},
                                         name="Bathroom thermostat")
    devices.async_update_device(thermo.id, area_id=bathroom)
    office_thermo = devices.async_get_or_create(config_entry_id=other.entry_id, identifiers={("test", "office")},
                                                name="Office thermostat")
    devices.async_update_device(office_thermo.id, area_id=office)
    ent_reg = er.async_get(hass)
    climate = ent_reg.async_get_or_create("climate", "test", "bath", suggested_object_id="bathroom",
                                          device_id=thermo.id).entity_id
    office_climate = ent_reg.async_get_or_create("climate", "test", "office", suggested_object_id="office",
                                                 device_id=office_thermo.id).entity_id
    hass.states.async_set(climate, "heat", {"current_temperature": 21.0, "temperature": 21.5})
    hass.states.async_set(office_climate, "heat", {"current_temperature": 20.0, "temperature": 20.0})
    return {
        "bathroom": bathroom, "office": office, "hall": hall,
        "climate": climate, "office_climate": office_climate,
        "air": _sensor(hass, "bathroom_air", name="Bathroom air", area=bathroom),
        "shelf": _sensor(hass, "bathroom_shelf", name="Shelf thermometer", area=bathroom),
        "on_thermostat": _sensor(hass, "bathroom_thermostat_temperature", name="Thermostat temperature",
                                 device_id=thermo.id),
        "floor": _sensor(hass, "bathroom_floor_temperature", name="Floor temperature", area=bathroom),
        "washer": _sensor(hass, "washer_temperature", name="Washer water temperature", area=bathroom),
        "humidity": _sensor(hass, "bathroom_humidity", name="Bathroom humidity", device_class="humidity",
                            area=bathroom, state="55"),
        "outdoor": _sensor(hass, "outdoor_temperature", name="Outdoor", area=bathroom, state="2.0"),
        "hall_sensor": _sensor(hass, "hall_temperature", name="Hall", area=hall),
    }


@pytest.fixture
def hub(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title="Heat Habits", data=dict(HUB),
                            options={"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5})
    entry.add_to_hass(hass)
    return entry


def _suggested(result: dict[str, Any], key: str) -> Any:
    for marker in result["data_schema"].schema:
        if marker == key:
            if (desc := getattr(marker, "description", None)) and "suggested_value" in desc:
                return desc["suggested_value"]
            default = marker.default
            return default() if callable(default) else default
    raise KeyError(key)


async def _start_room(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    return await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_ROOM), context={"source": config_entries.SOURCE_USER})


async def _add_room(hass: HomeAssistant, entry: MockConfigEntry, area: str, **room: Any) -> dict[str, Any]:
    result = await _start_room(hass, entry)
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {"area": area})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "room"
    form = {"climate": _suggested(result, "climate"), "thermostat_sensor": "air",
            "heating_type": "radiators", "room_type": "living"}
    form.update(room)
    return await hass.config_entries.subentries.async_configure(result["flow_id"], form)


# --- hub -------------------------------------------------------------------------------------


async def test_hub_flow_stores_sensors_and_default_limits(hass: HomeAssistant, house) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"outdoor": house["outdoor"], "flow_temperature": house["outdoor"]})
    assert result["errors"] == {"flow_temperature": "same_as_outdoor"}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"outdoor": house["outdoor"]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {"outdoor": house["outdoor"]}  # location and time zone come from HA at runtime
    assert result["options"] == {"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5, "open_meteo": True}


async def test_hub_reconfigure(hass: HomeAssistant, hub: MockConfigEntry) -> None:
    result = await hub.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"outdoor": "sensor.outdoor_temperature", "weather": "weather.home"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    assert dict(hub.data) == {"outdoor": "sensor.outdoor_temperature", "weather": "weather.home"}


async def test_options_limits(hass: HomeAssistant, hub: MockConfigEntry) -> None:
    result = await hass.config_entries.options.async_init(hub.entry_id)
    assert result["step_id"] == "init"
    assert _suggested(result, "open_meteo") is True  # on by default, also for hubs made before it existed

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"clamp_min": 22, "clamp_max": 20, "step": 0.5})
    assert result["errors"] == {"clamp_max": "max_not_above_min"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"clamp_min": 20, "clamp_max": 20.5, "step": 1.0})
    assert result["errors"] == {"step": "step_too_large"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"clamp_min": 17, "clamp_max": 24, "step": 0.1, "open_meteo": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(hub.options) == {"clamp_min": 17.0, "clamp_max": 24.0, "step": 0.1, "open_meteo": False,
                                 "pause_while_entity": None, "pause_while_states": []}


# --- rooms -----------------------------------------------------------------------------------


async def test_add_room_prefills_from_area(hass: HomeAssistant, hub: MockConfigEntry, house) -> None:
    result = await _start_room(hass, hub)
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {"area": house["bathroom"]})
    assert result["step_id"] == "room"
    assert result["description_placeholders"] == {"area": "Bathroom"}
    assert _suggested(result, "climate") == house["climate"]
    # Ticked: the room's own sensors. Not: the thermostat's device (repeats it), the washer, the
    # floor (offered as the floor probe), the hub's outdoor sensor, humidity, the hall's.
    assert sorted(_suggested(result, "temperature_sources")) == sorted([house["air"], house["shelf"]])
    assert _suggested(result, "floor_probe") == house["floor"]

    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {
        "climate": house["climate"], "thermostat_sensor": "air",
        "temperature_sources": [house["air"], house["shelf"]], "reference_sensor": house["air"],
        "humidity": house["humidity"], "floor_probe": house["floor"],
        "neighbours": [house["hall"], house["bathroom"]],
        "windows": [{"direction": "sw", "glass": "high"}, {"direction": "se", "glass": "low"}],
        "heating_type": "screed_underfloor", "room_type": "bathroom",
    })
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Bathroom"

    (subentry,) = hub.subentries.values()
    assert subentry.unique_id == house["bathroom"]
    assert subentry.subentry_type == SUBENTRY_ROOM
    assert "clamp_min" not in subentry.data  # limits come from the hub's options
    room = RoomConfig.from_dict({**subentry.data, **hub.options})
    assert room.room_id == house["bathroom"]
    assert room.name == "Bathroom"
    assert room.temperature_sources == (house["air"], house["shelf"])
    assert room.neighbours == (house["hall"],)  # its own area is dropped
    assert [(d.value, g.value) for d, g in room.windows] == [("sw", "high"), ("se", "low")]
    assert room.facade is None  # windows replaces the single facade
    assert room.heating_type.value == "screed_underfloor"
    assert room.room_type.value == "bathroom"
    assert room.clamp_max == 26.0


async def test_duplicate_area(hass: HomeAssistant, hub: MockConfigEntry, house) -> None:
    assert (await _add_room(hass, hub, house["bathroom"]))["type"] is FlowResultType.CREATE_ENTRY
    result = await _start_room(hass, hub)
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {"area": house["bathroom"]})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"area": "already_configured"}
    assert len(hub.subentries) == 1


async def test_area_without_climate(hass: HomeAssistant, hub: MockConfigEntry, house) -> None:
    result = await _start_room(hass, hub)
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {"area": house["hall"]})
    assert result["errors"] == {"area": "no_climate"}


async def test_room_needs_a_temperature(hass: HomeAssistant, hub: MockConfigEntry, house) -> None:
    # The office has only its thermostat. In floor mode that is not an air reading.
    result = await _add_room(hass, hub, house["office"], thermostat_sensor="floor")
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"temperature_sources": "no_temperature"}

    # A thermostat that is up but reports no temperature doesn't count either.
    hass.states.async_set(house["office_climate"], "heat", {"temperature": 20.0})
    result = await _add_room(hass, hub, house["office"])
    assert result["errors"] == {"temperature_sources": "no_temperature"}

    # Measuring the air, it is the room's one temperature.
    hass.states.async_set(house["office_climate"], "heat", {"current_temperature": 20.0})
    result = await _add_room(hass, hub, house["office"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["temperature_sources"] == []


async def test_reference_must_be_a_source(hass: HomeAssistant, hub: MockConfigEntry, house) -> None:
    result = await _add_room(hass, hub, house["bathroom"], temperature_sources=[house["air"]],
                             reference_sensor=house["shelf"])
    assert result["errors"] == {"reference_sensor": "reference_not_source"}


async def test_reconfigure_room(hass: HomeAssistant, hub: MockConfigEntry, house) -> None:
    await _add_room(hass, hub, house["bathroom"], temperature_sources=[house["air"]],
                    windows=[{"direction": "s", "glass": "medium"}])
    (subentry,) = hub.subentries.values()

    result = await hub.start_subentry_reconfigure_flow(hass, subentry.subentry_id)
    assert result["step_id"] == "reconfigure"
    assert _suggested(result, "windows") == [{"direction": "s", "glass": "medium"}]
    assert _suggested(result, "temperature_sources") == [house["air"]]

    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {
        "climate": house["climate"], "thermostat_sensor": "air",
        "temperature_sources": [house["air"], house["shelf"]],
        "windows": [{"direction": "e", "glass": "low"}, {"direction": "n", "glass": "high"}],
        "heating_type": "radiators", "room_type": "bedroom",
    })
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    subentry = hub.subentries[subentry.subentry_id]
    assert subentry.unique_id == house["bathroom"]
    room = RoomConfig.from_dict(subentry.data)
    assert room.temperature_sources == (house["air"], house["shelf"])
    assert [(d.value, g.value) for d, g in room.windows] == [("e", "low"), ("n", "high")]
    assert room.room_type.value == "bedroom"
    assert room.floor_probe is None  # cleared


async def test_room_changes_reload_the_entry(hass: HomeAssistant, hub: MockConfigEntry, house) -> None:
    assert await hass.config_entries.async_setup(hub.entry_id)
    await hass.async_block_till_done()

    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await _add_room(hass, hub, house["bathroom"])
        await hass.async_block_till_done()
        assert reload.call_count == 1
        (subentry,) = hub.subentries.values()

        hass.config_entries.async_remove_subentry(hub, subentry.subentry_id)
        await hass.async_block_till_done()
        assert reload.call_count == 2
        assert not hub.subentries

        result = await hass.config_entries.options.async_init(hub.entry_id)
        await hass.config_entries.options.async_configure(
            result["flow_id"], {"clamp_min": 17, "clamp_max": 24, "step": 0.5})
        await hass.async_block_till_done()
        assert reload.call_count == 3
    reload.assert_called_with(hub.entry_id)


async def test_window_rows_are_checked(hass: HomeAssistant, hub: MockConfigEntry, house) -> None:
    rows = [{"direction": "s", "glass": "high"}, {"direction": "s", "glass": "low"}]
    result = await _add_room(hass, hub, house["bathroom"], windows=rows)
    assert result["errors"] == {"windows": "invalid_windows"}  # one row per direction
    with pytest.raises(InvalidData):  # the selector itself refuses a direction that isn't one
        await _add_room(hass, hub, house["bathroom"], windows=[{"direction": "up", "glass": "high"}])


async def test_old_rooms_get_their_facade_as_a_window_wall(hass: HomeAssistant, house) -> None:
    """A room saved before HH-23 (one facade + glass) is migrated to one window wall."""
    entry = MockConfigEntry(
        domain=DOMAIN, title="Heat Habits", data=dict(HUB), version=1, minor_version=1,
        options={"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5, "open_meteo": False},
        subentries_data=[
            ConfigSubentryData(data={"room_id": "old", "name": "Old", "climate": house["climate"],
                                     "facade": 225.0, "glass": "high"},
                               subentry_type=SUBENTRY_ROOM, title="Old", unique_id="old"),
            ConfigSubentryData(data={"room_id": "plain", "name": "Plain", "climate": house["office_climate"]},
                               subentry_type=SUBENTRY_ROOM, title="Plain", unique_id="plain"),
        ])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.minor_version == 2
    old = next(s for s in entry.subentries.values() if s.unique_id == "old")
    assert old.data["windows"] == [["sw", "high"]] and old.data["facade"] is None
    room = RoomConfig.from_dict(old.data)
    assert [(d.value, g.value) for d, g in room.windows] == [("sw", "high")]
    plain = next(s for s in entry.subentries.values() if s.unique_id == "plain")
    assert "windows" not in plain.data  # nothing to move

    # The reconfigure form shows the wall.
    result = await entry.start_subentry_reconfigure_flow(hass, old.subentry_id)
    assert _suggested(result, "windows") == [{"direction": "sw", "glass": "high"}]


async def test_appliances_and_set_temperatures_are_not_pre_ticked(hass: HomeAssistant, hub: MockConfigEntry) -> None:
    """HH-25: a smart kettle's current and target temperatures, a coffee machine, and a set
    temperature are left unticked; the kitchen's own thermometer is ticked."""
    other = MockConfigEntry(domain="test")
    other.add_to_hass(hass)
    kitchen = ar.async_get(hass).async_create("Kitchen").id
    devices = dr.async_get(hass)

    def device(ident: str, **info) -> str:
        d = devices.async_get_or_create(config_entry_id=other.entry_id, identifiers={("test", ident)}, **info)
        devices.async_update_device(d.id, area_id=kitchen)
        return d.id

    thermo = device("thermo", name="Kitchen thermostat")
    climate = er.async_get(hass).async_get_or_create("climate", "test", "k", suggested_object_id="kitchen",
                                                     device_id=thermo).entity_id
    hass.states.async_set(climate, "heat", {"current_temperature": 20.0, "temperature": 20.0})
    kettle = device("kettle", name="Stagg EKG", manufacturer="Fellow", model="EKG Pro")
    brewer = device("brewer", name="Morning", model="SmartCoffeemaker 2")
    own = _sensor(hass, "kitchen_air", name="Kitchen air", area=kitchen)
    unwanted = [
        _sensor(hass, "stagg_ekg_current_temperature", name="Current temperature", device_id=kettle),
        _sensor(hass, "stagg_ekg_target_temperature", name="Target temperature", device_id=kettle),
        _sensor(hass, "morning_temperature", name="Temperature", device_id=brewer),
        _sensor(hass, "kitchen_setpoint", name="Kitchen setpoint", area=kitchen),
    ]
    result = await _start_room(hass, hub)
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {"area": kitchen})
    assert _suggested(result, "temperature_sources") == [own]
    for entity_id in unwanted:
        assert entity_id not in _suggested(result, "temperature_sources")


async def test_explicit_empty_windows_stay_empty(hass: HomeAssistant, house) -> None:
    """HH-25: only a room without a windows key (saved before HH-23) takes its facade as a wall."""
    entry = MockConfigEntry(
        domain=DOMAIN, title="Heat Habits", data=dict(HUB), version=1, minor_version=1,
        options={"clamp_min": 16.0, "clamp_max": 26.0, "step": 0.5, "open_meteo": False},
        subentries_data=[ConfigSubentryData(
            data={"room_id": "none", "name": "None", "climate": house["climate"], "windows": [],
                  "facade": 180.0, "glass": "high"},
            subentry_type=SUBENTRY_ROOM, title="None", unique_id="none")])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    (sub,) = entry.subentries.values()
    assert sub.data["windows"] == []
    result = await entry.start_subentry_reconfigure_flow(hass, sub.subentry_id)
    assert _suggested(result, "windows") in (None, [], vol.UNDEFINED)  # no rows shown
