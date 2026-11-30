"""Constants shared by the Home Assistant layer. No Home Assistant imports here."""

DOMAIN = "heat_habits"
NAME = "Heat Habits"
VERSION = "0.2.2"  # must match manifest.json and the panel's PANEL_VERSION (a test checks)

# The sidebar page (HH-22).
PANEL_URL = "heat-habits"
PANEL_COMPONENT = "heat-habits-panel"
STATIC_URL = "/heat_habits_static"
SIGNAL_CHANGED = f"{DOMAIN}_changed"  # anything the page shows changed (a step, a mode, a reload)

# Hub entry data: HubConfig fields except latitude, longitude and tz (from hass.config).
CONF_OUTDOOR = "outdoor"
CONF_WEATHER = "weather"
CONF_FLOW_TEMPERATURE = "flow_temperature"
CONF_PRICE_ADVICE = "price_advice"
HUB_KEYS = (CONF_OUTDOOR, CONF_WEATHER, CONF_FLOW_TEMPERATURE, CONF_PRICE_ADVICE)

# Hub options, copied into every RoomConfig at runtime.
CONF_CLAMP_MIN = "clamp_min"
CONF_CLAMP_MAX = "clamp_max"
CONF_STEP = "step"
DEFAULT_CLAMP_MIN = 16.0
DEFAULT_CLAMP_MAX = 26.0
DEFAULT_STEP = 0.5
OPTION_KEYS = (CONF_CLAMP_MIN, CONF_CLAMP_MAX, CONF_STEP)  # copied into RoomConfig
# Auto (HH-37). Heat Habits' own writes carry this fixed parent context id (a valid ULID, so the
# recorder keeps it): the classifier reads them as an automation, never as a person.
AUTO_PARENT_ID = "01KB4HEA7HAB175AVT0WR1TE5S"
CONF_PAUSE_WHILE_ENTITY = "pause_while_entity"  # "Pause Auto while…": this entity…
CONF_PAUSE_WHILE_STATES = "pause_while_states"  # …is in one of these states
CONF_OPEN_METEO = "open_meteo"  # fetch sunshine from Open-Meteo (HH-18b); on unless turned off
DEFAULT_OPEN_METEO = True
LIMIT_LOWEST = 5.0    # the options flow accepts clamps within these
LIMIT_HIGHEST = 35.0

# Rooms are config subentries of this type; unique_id = area id = RoomConfig.room_id.
SUBENTRY_ROOM = "room"

# Room subentry data keys are RoomConfig field names.
CONF_ROOM_ID = "room_id"
CONF_NAME = "name"
CONF_AREA = "area"
CONF_CLIMATE = "climate"
CONF_THERMOSTAT_SENSOR = "thermostat_sensor"
CONF_TEMPERATURE_SOURCES = "temperature_sources"
CONF_REFERENCE_SENSOR = "reference_sensor"
CONF_HUMIDITY = "humidity"
CONF_LUX = "lux"
CONF_COVERS = "covers"
CONF_FLOOR_PROBE = "floor_probe"
CONF_HEATING_STATE = "heating_state"
CONF_OCCUPANCY = "occupancy"
CONF_NEIGHBOURS = "neighbours"
CONF_FACADE = "facade"
CONF_GLASS = "glass"
CONF_WINDOWS = "windows"  # [[direction, glass], ...] per window wall (HH-23)
CONF_HEATING_TYPE = "heating_type"
CONF_ROOM_TYPE = "room_type"

# Façade direction choices (the bearing the main glazing faces); "none" = no main glazing / not known.
FACADE_NONE = "none"
FACADES = {"n": 0.0, "ne": 45.0, "e": 90.0, "se": 135.0, "s": 180.0, "sw": 225.0, "w": 270.0, "nw": 315.0}

# A temperature sensor in a room's area is left unticked when it looks like an appliance's:
# by the integration that provides it, its device class, or a word in its or its device's name.
APPLIANCE_PLATFORMS = frozenset({
    "home_connect", "miele", "electrolux", "electrolux_status", "smartthinq_sensors", "lg_thinq",
    "bosch_shc_appliances", "aeg", "candy", "haier", "whirlpool", "ge_home", "nespresso",
    "tado_water_heater", "systemmonitor", "glances", "hassio", "unifi", "synology_dsm",
    "fellow", "fellow_stagg", "stagg_ekg", "smarter", "ikettle", "breville", "delonghi", "de_longhi",
    "philips_airfryer", "thermomix", "anova", "meater", "weber", "traeger",
})
# Words in a device's name, model or maker that mean an appliance (matched inside words too, so
# "SmartKettle" and "Coffeemaker" count). None of its temperatures is the room's (HH-25).
APPLIANCE_DEVICE_WORDS = (
    "kettle", "oven", "fridge", "refrigerator", "freezer", "dishwasher", "washer", "washing", "dryer",
    "coffee", "espresso", "cooker", "microwave", "airfryer", "air fryer", "stagg", "fellow", "thermomix",
    "sous vide", "grill", "smoker",
)
# A temperature someone sets, not one measured: never a room thermometer.
SETPOINT_WORDS = ("target", "setpoint", "set point", "set_point")
APPLIANCE_WORDS = (
    "oven", "fridge", "refrigerator", "freezer", "washer", "washing", "dryer", "dishwasher",
    "coffee", "kettle", "hob", "cooktop", "boiler", "water", "flow", "return", "cpu", "processor",
    "battery", "printer", "router", "server", "nas", "outdoor", "outside", "probe", "pipe", "tank",
    "chip", "board", "soc", "aquarium", "grill", "bbq", "sauna",
)
FLOOR_WORDS = ("floor", "screed")
