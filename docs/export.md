# Exporting a snapshot

Home Assistant's recorder keeps raw history for 10 days by default. To keep a
case for replay (`tools/replay.py`), export it while it is still there:
`tools/export.py` reads a room's history over the websocket API and writes a
snapshot folder in the format of
[`core/api.md`](../custom_components/heat_habits/core/api.md).

It needs Python 3.13 or newer and nothing else (no Home Assistant, no packages).

## 1. Connection: environment variables only

The URL and token are never arguments or files, so they stay out of shell
history and the repo. These are the names `hass-cli` uses.

```powershell
$env:HASS_SERVER = "http://homeassistant.local:8123"
$env:HASS_TOKEN = "<long-lived access token>"
```

Create the token under your profile in Home Assistant (Security → Long-lived
access tokens). It needs to read history and the logbook, nothing more; delete
it afterwards if you like.

## 2. A config file naming the room's entities

The same keys as a snapshot's `room.json`: `hub`, `rooms`, optional `areas`
(a neighbouring area's temperature sensors) and `reports`. Leave out the hub's
`latitude`, `longitude` and `tz`; they are read from Home Assistant.

```json
{
  "hub": {"outdoor": "sensor.outdoor_temperature", "weather": "weather.home"},
  "rooms": [{
    "room_id": "bathroom", "name": "Bathroom", "climate": "climate.bathroom",
    "temperature_sources": ["sensor.bathroom_temperature"],
    "heating_state": "binary_sensor.bathroom_valve",
    "neighbours": ["hall"], "heating_type": "screed_underfloor", "room_type": "bathroom"
  }],
  "areas": {"hall": ["sensor.hall_temperature"]},
  "reports": [{"room_id": "bathroom", "feeling": "too_cold",
               "made_at": "2026-11-28T20:00:00+01:00",
               "start": "2026-11-25T00:00:00+01:00", "end": "2026-11-28T20:00:00+01:00"}]
}
```

Room fields are `RoomConfig`'s
([`core/types.py`](../custom_components/heat_habits/core/types.py)).

## 3. Export

```powershell
python tools/export.py bathroom.json ../hh-snapshots/bathroom --days 10
```

Write snapshots **outside the repo** (here a sibling folder): they hold your
household's data. `--start` / `--end` (ISO 8601) pick an exact window instead
of `--days`. Progress goes to stderr. Then replay it:
`python tools/replay.py ../hh-snapshots/bathroom`.

## What is in it

- Every recorded state of each entity in the window (not only significant
  ones), plus the state at the start.
- Thermostats: HVAC mode, setpoint, current temperature, `hvac_action`, and
  who made each change (`context`). The logbook knows that for changes of
  HVAC mode: a user (`app`, with the user id), an automation or script
  (`automation`), or the device itself (`wall`). Home Assistant keeps no
  context for attribute-only changes, which includes a setpoint change in the
  same mode, so those read `unknown`. Heat Habits learns from them at half
  weight and flags them.
- `weather.*`: `cloud_coverage`; `cover.*`: `current_position`; everything
  else: its state.

## Sharing a snapshot or adding it to the repo: `--generic`

A snapshot holds entity ids, room names, user ids and your location. Before
sharing one, or committing it as test data, export with `--generic`:

```powershell
python tools/export.py bathroom.json ../hh-snapshots/case-cold-bathroom --generic
```

This renames entities by role (`climate.room_1`,
`sensor.room_1_temperature_1`, `sensor.outdoor_temperature`, ...), rooms and
areas (`room_1`, `area_1`), and users (`user_1`), and rounds the location to
whole degrees. The time zone stays, because preference slots are local time.
The readings and times themselves are unchanged, so still look before you
publish: a week of room temperatures can show when a home is empty.
