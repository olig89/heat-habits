<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/olig89/heat-habits/main/custom_components/heat_habits/brand/dark_logo.png">
    <img alt="Heat Habits" src="https://raw.githubusercontent.com/olig89/heat-habits/main/custom_components/heat_habits/brand/logo.png" height="72">
  </picture>
</p>

<p align="center">
  <a href="https://my.home-assistant.io/redirect/marketplace_repository/?owner=olig89&repository=heat-habits&category=integration"><img alt="Home Assistant Marketplace, custom repository" src="https://img.shields.io/badge/HA%20Marketplace-custom-41BDF5"></a>
  <a href="https://github.com/olig89/heat-habits/releases"><img alt="Latest release" src="https://img.shields.io/github/v/release/olig89/heat-habits?color=A2477E"></a>
  <img alt="Home Assistant 2026.9 or later" src="https://img.shields.io/badge/Home%20Assistant-2026.9%2B-18BCF2">
  <a href="https://github.com/olig89/heat-habits/actions/workflows/tests.yml"><img alt="Tests" src="https://github.com/olig89/heat-habits/actions/workflows/tests.yml/badge.svg"></a>
</p>

Learns how warm each room should feel from the changes you make, and suggests the setpoint that gets it there, with the reasons in plain words. It's built for slow heating like underfloor heating on screed, where a thermostat set by feel is always a few hours behind.

**It suggests until you say otherwise.** Every room starts in Suggest: it watches, learns and explains, and changes nothing. From version 0.2 a room can drive its own thermostat (**Auto**), planned ahead so a slow floor is warm on time. Auto is off until you turn it on, room by room.

## What it does

For each room you add:

- **Temperature:** one reading from every thermometer in the room. A sensor that always reads high (an air purifier, say) is corrected; one that sits in the sun stops counting while the sun is on it.
- **Feels like:** the room temperature corrected for what you feel but a thermometer doesn't: cold glass, a warm floor, sun through the windows. A room with big windows on a frosty day feels colder than its number.
- **Suggested setpoint:** what to set the thermostat to so the room feels the way you usually want it at this time of day. Its attributes explain why, for example: *"23.0: you set 22.5 around 07:00 on 6 of the last 8 Tuesdays with a change then; to feel like 22.5 while it's −5 °C outside: the windows feel 0.5 K colder, so the thermostat gets 23.0."*
- **Time to temperature** and **heat-up rate:** how long the room takes to warm, learned from its own history.
- **Heating effect:** whether turning the room's heating on actually warms it (works / weak / no effect / not known yet). Handy for finding a valve that does nothing.
- **Agreement:** how often the suggestion matched what you then set by hand.
- **Mode:** Off, Suggest or Auto (see below).
- **Too cold / Just right / Too warm** buttons, for when a room feels wrong but you don't want to touch the thermostat. A report counts like a change you made.
- **Reset learning.**

It learns from changes made at the wall or in the app; changes made by automations aren't lessons. At set-up it reads the history Home Assistant already has, so it doesn't start blank, and from then on it keeps 90 days of its own.

## Auto

In Auto, Heat Habits sets the room's thermostat itself:

- **It plans ahead.** Every hour, and whenever something changes, it plans the next 12 hours from what it has learnt: when to start warming so the room feels right on time (a screed floor takes hours), and when to ease off so it doesn't overshoot. The room page shows the plan.
- **It's calm.** At most half a degree per change, one change per 15 minutes and eight a day, always within your lowest and highest setpoint. It never invents a schedule: with nothing learnt, it leaves the thermostat alone.
- **You win.** Change the thermostat (at the wall or in any app) and Auto holds off for at least two hours and until its next planned change, and learns from you.
- **Other automations win too.** If an automation or another integration sets the thermostat, Auto leaves that room alone and doesn't learn from it.
- **Pause it.** The **Pause Auto** switch stops all writes. **Pause Auto while…** (under Configure) pauses it whenever an entity is in a state you choose, for example an away mode that isn't home. Rooms resume 15 minutes after it stops.

A room can go to Auto once its suggestions have matched what you set (80 % of at least 10 changes in 14 days), or straight away if you choose to on the room's page.

### Works with

- **[Away Assistant](https://github.com/olig89/away-assistant)** handles "we're away": point **Pause Auto while…** at its mode, and Heat Habits keeps out of its way while you're out and picks up again when you're back.
- **[Watt Window](https://github.com/olig89/watt-window)** finds the cheap hours. Choose its advice as **Price advice** and Auto never raises a setpoint during a hold back, nor lowers one during a boost, so it doesn't undo what your heat pump is doing. Planning around the coming cheap hours comes in a later version.

## What it never does

- Change a thermostat in a room that isn't in Auto.
- Touch your heat pump or boiler. It only ever sets room thermostats.
- Send anything anywhere, except your home's approximate location to Open-Meteo for sunshine, which you can turn off.

## What it needs

- A `climate` entity per room that you can set, and an outdoor temperature sensor.
- Everything else is optional and only sharpens it: more thermometers in the room, humidity, a light sensor by the window, blinds, a floor probe, the heating's on/off or valve state, an occupancy sensor, a weather entity, the heating flow temperature.

Sunshine comes from [Open-Meteo](https://open-meteo.com/) (free, no account), including the past weeks, so the sun's effect is learned from day one. Weather data by Open-Meteo.com, CC BY 4.0. You can turn it off under **Configure**; a light sensor by the window or a weather entity's cloud cover is then used instead.

## Install

1. [Open Heat Habits in your Home Assistant Marketplace](https://my.home-assistant.io/redirect/marketplace_repository/?owner=olig89&repository=heat-habits&category=integration). Before Home Assistant 2026.11, in HACS open the menu › **Custom repositories** and add `https://github.com/olig89/heat-habits` as an **Integration**.
2. Download **Heat Habits** and restart Home Assistant.
3. **Settings › Devices & services › Add integration › Heat Habits.** Pick your outdoor temperature sensor; the rest is optional.
4. On the Heat Habits entry, **Add room** and pick an area. Its thermostat and thermometers are filled in. Add a row for each wall with windows (the way it faces and how much glass it has; a corner room has two), then say the kind of heating and the room type.

Each room becomes a device, "*Area* Heat Habits", with the entities above, so their ids stay clear of the room's own sensors: `sensor.bathroom_heat_habits_temperature`, `sensor.bathroom_heat_habits_feels_like`, `sensor.bathroom_heat_habits_suggested_setpoint`, `select.bathroom_heat_habits_mode`, `button.bathroom_heat_habits_too_cold`, and so on.

## The Heat Habits page

Heat Habits adds a page to the sidebar.

- **Rooms** (everyone): grouped by floor, in the order you gave floors and areas under **Settings › Areas**, a short card per room with the area's icon, what it feels like and the suggested setpoint. An orange arrow up means the suggestion is warmer than the thermostat is set now, a blue arrow down cooler. Under it, "The room feels: **Too cold** / **Too warm**". Tap a room for the rest: why that setpoint, the parts of its feels-like, its thermometers with their biases and weights, its heating (time to temperature, heat-up rate, whether it works), how often the suggestion matched what you set, its mode, and the last lessons and reports with who and when ("Alex · Sun 19:20 · too cold"; a change at the wall reads "At the thermostat"). Administrators also get **Room settings** there, which opens that room's settings and comes back. Rooms in Auto show an **Auto** badge and their next planned change. Each room has a day graph: the last 24 hours (temperature, feels like, setpoint) and the plan for the next 12, with the comfort band shaded. A room that loses heat clearly faster than similar rooms gets a warning icon, and its page says by how much.
- **Settings** (administrators only): the house's sensors (outdoor, weather, flow temperature, price advice), sunshine from Open-Meteo on or off, the lowest and highest setpoint and the step; and adding, changing or removing rooms with every room setting. These are the same settings as on the Heat Habits entry under **Settings › Devices & services**: change them in either place.

## Telling it how a room feels

Press **Too cold**, **Just right** or **Too warm** on the room's device, or use the action, which can also cover a past stretch ("too cold for the last three days"):

```yaml
action: heat_habits.report_comfort
data:
  room: bathroom
  feeling: too_cold
  start: "2026-11-25 00:00:00"
  end: "2026-11-28 14:00:00"
```

`room` is the room's area. A report moves the room's target by at most half a degree, across the hours the room was in use.

## How it works

The design and the comfort model are in [docs/design.md](docs/design.md); the build plan is in [docs/v0.1-plan.md](docs/v0.1-plan.md).

## Development

- `custom_components/heat_habits/core/` is pure Python and never imports Home Assistant; the rest of `custom_components/heat_habits/` is the Home Assistant layer.
- Tests: `pip install -r requirements_core.txt` and `pytest tests/core` (no Home Assistant needed); `pip install -r requirements_test.txt` and `pytest tests/integration` for the Home Assistant layer.
- `tools/replay.py` runs Heat Habits over a saved history snapshot and writes what it would have suggested, hour by hour; `tools/export.py` saves such a snapshot from a Home Assistant.
- CI runs on pull requests once they are marked ready (drafts and pushes to `main` run nothing). Docs-only pull requests run no checks at all.

## More integrations

Part of a small family of Home Assistant integrations, built the same way and made to work together: see them all at [olivergill.com/home-assistant](https://olivergill.com/home-assistant/).
