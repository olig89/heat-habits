# Heat Habits: design

Status: design, before any code (28 Nov 2026).

Heat Habits is a Home Assistant integration that learns what temperature each
room should be from the changes people make, learns how fast each room really
heats, and turns that into setpoints (or suggestions) that feel right and
arrive on time. It works alongside [Watt Window](https://github.com/olig89/watt-window):
Watt Window knows when energy is cheap, Heat Habits knows what each room needs.

## 1. Nest parity: what Nest sold, and what it means in HA

| Nest feature | What it did | In HA | Phase |
|---|---|---|---|
| Auto-Schedule (Gen 1–3), Smart Schedule (Gen 4) | Built a schedule from manual changes, mostly in week one; Gen 4 can *suggest* changes instead of applying them | Every setpoint change on the underlying `climate` that we didn't make is a lesson: room, weekday, time, conditions, old → new. Bootstrap from recorder history so there is no blank first week. Suggest mode first, like Gen 4 | MVP |
| Time-to-Temperature | "Reaching 22° in 40 min" | Per-room sensor from the learned heat-up model | MVP |
| True Radiant (radiant floors) | Start early so the room is warm on time; stop early to avoid overshoot | The core feature for screed underfloor: learned lag + heat-up rate → pre-heat start; learned coast → early stop | v0.2 |
| Early-On | Same for forced air | Same code, fast-system defaults | v0.2 |
| Auto-Away / Home-Away Assist | Motion + phones → Eco temperature | House presence (`person`, `zone.home`, or Away Assistant's mode) → eco setback. With screed, per-room "nobody here" setbacks don't pay: only multi-hour/day absence does. Pre-heat for the return time | v0.2 |
| Eco temperatures, Safety temperatures | Floors/ceilings when away; hard limits | Eco setback, frost floor, max clamp | v0.2 (clamps MVP) |
| Rush Hour Rewards | Pre-cool/heat around utility peaks | Not ours: Watt Window's advice. We publish comfort bands it can use (section 4) | v0.3 |
| Nest Leaf | Leaf when you pick an energy-saving temperature | `binary_sensor.<room>_leaf`: target at or below the room's own usual for this time, or a hold back accepted | later |
| Seasonal Savings | Small schedule nudges over ~3 weeks, early winter/summer | Opt-in: −0.1 K a week on chosen slots, undone a step if anyone turns it back up; reports what it saved | later |
| Energy History, Home Report | Daily run time, monthly email | Heating hours per room, "what I learnt this week" summary (notify or a panel). House kWh stays with Watt Window / Bill Balance | later |
| Sunblock | Ignore sun hitting the thermostat | Flag a sensor whose reading jumps faster than the model allows while the sun is on its façade and the valve is shut; use a second sensor or the model meanwhile | later |
| Furnace Heads-Up | Warn about system trouble | Repairs: room can't reach target, valve has no effect ("no authority"), sensor offline | later (authority as a sensor in MVP) |
| Airwave | AC fan runs after the compressor stops | Cooling only. Maps to fan coils (fan on after the cooling valve closes). Not for heating | later, cooling |
| Cool to Dry | AC to cut humidity | Cooling only | later, cooling |
| Heat Pump Balance | Limit costly aux heat | Partly ours: don't ask for steps so big the heat pump calls its electric backup. Rest is Watt Window's | later |

## 2. "Feels like": the comfort model

### What people feel

Indoors, at normal air speeds, people feel the **operative temperature**,
roughly the mean of air temperature and **mean radiant temperature** (MRT: the
average temperature of the surfaces around you). Wall thermostats measure air
only. The gap is why a room "feels colder than the number": cold glass on a
frosty day, a floor that is barely warm in mild weather, or sun on your back.

Inputs, ranked by how much they matter in a heated home:

| Input | Effect on feel | Practical source |
|---|---|---|
| Cold glazing (outdoor temp × glass area × U-value) | Inner glass surface ≈ t_in − U·0.13·(t_in − t_out). Triple glazing at −20 °C: ~4 K below air. In a glazed room ~0.4–0.8 K off operative | Outdoor temp (already in every setup) + one per-room setting: glass amount low/medium/high |
| Sun on people (solar gain) | Direct sun can add several K of MRT | Sun position (`sun.sun`) × room façade direction × cover position × cloud (weather entity) or a lux sensor near the window |
| Warm floor (underfloor heating) | Floor ≈ air + heat flux/10.8 W/m²K: +1 K in mild weather, +4–5 K at design cold. Raises MRT | Learned from the room's heating duty; a floor probe if one exists |
| Time of day, clothing, activity | Big, but different per person | Not modelled: the learned schedule slot absorbs it (bedtime, mornings, evenings) |
| Relative humidity | Small at 20–25 °C: ~0.1–0.15 K per 10 % RH | Room RH sensor if present; fixed coefficient. Dry air (< 30 %) reported as a note, not a temperature |
| Draught / wind | Room-specific; small in airtight houses with MVHR | Wind speed from the weather entity × a learned per-room weight |
| CO2 / occupancy | Not a comfort input. Says the room is in use | Occupancy for presence and for which lessons count |

### Comfort models compared

| Model | Needs | Fit for a home | Verdict |
|---|---|---|---|
| PMV/PPD (ISO 7730, ASHRAE 55) | Air temp, MRT, air speed, RH, metabolic rate, clothing | Four of six inputs are guesses. Its ±0.5 PMV band is about ±1.5–2 K, wider than what people tune by hand. With guessed inputs it is air temperature in disguise | Optional read-out later, not the controller |
| Adaptive comfort (EN 16798-1, ASHRAE 55) | Running-mean outdoor temp | Defined for buildings *not* being heated or mechanically cooled. Doesn't apply in a heating season | Not used for heating. Maybe an upper bound for summer/cooling |
| Apparent temperature, humidex, heat index | Outdoor temp, RH, wind | Outdoor heat/cold-stress indices. Heat index isn't even defined below ~27 °C | Not suitable indoors |
| **Estimated operative temperature + learned preference** | Air temp, outdoor temp, sun/covers, optional RH and wind | Uses sensors most homes have; the person's own changes calibrate it | **Chosen** |

**Chosen model.** `feels_like = t_air + ½·(MRT_est − t_air) + humidity term`,
where `MRT_est` comes from physics priors (glazing loss, floor warmth from
heating duty, sun on the façade). The integration learns each room's
**preferred feels-like** per time slot from manual changes, and turns it back
into an air setpoint for the real thermostat:
`setpoint = preferred_feels_like − (feels_like − t_air)`. The radiant
correction is clamped to ±1.5 K. MVP uses the priors as fixed; later the
weights (glass, sun, wind) are learned per room from the conditions around
each manual change, with strong priors so a few odd changes can't swing them.

Why: it explains "it's 23 but feels cold" in numbers people can check, it needs
no guesses about clothing, and it gets better from the same lessons that build
the schedule.

## 3. What it learns

1. **Preferred comfort per room and time slot.** 30-minute slots, weekday and
   weekend patterns found from the data (Nest clusters days; we start with
   Mon–Fri / Sat–Sun and split when lessons disagree). Recent lessons weigh
   more. A change undone within ~20 minutes is fiddling, not a lesson. Lessons
   from the HA app carry a `user_id`, so per-person preferences are possible
   later; wall buttons carry no identity.
2. **Each room's thermal response**, a small grey-box model fitted nightly from
   recorder history:
   `dT/dt = a·heating·(T_flow − T) − b·(T − T_out) + c·sun + d`, with a dead
   time. It gives heat-up rate (K/h) now, lag (screed: 1–4 h), coast after the
   valve shuts, and loss to outside. `heating` is the valve/actuator state or
   `hvac_action`; `T_flow` is the heat pump's flow temperature if known, so the
   model sees that a price boost heats faster.
3. **Control authority.** If a room warms the same with its valve open or
   shut, the valve isn't doing anything. The room is flagged; the integration
   still suggests, but won't promise times it can't keep.

## 4. What it controls, and how it works with Watt Window

**Output.** Two modes, chosen per room:
- **Suggest** (default, MVP): publishes a suggested setpoint with its reasons.
  Writes nothing, like Watt Window ("never switches anything itself").
- **Auto** (v0.2): a wrapper `climate.<room>_heat_habits` that owns the
  schedule and writes the underlying `climate` setpoint. The real thermostat
  keeps running the valve; we only move its setpoint. Unlocked per room once
  suggestions have matched what people set (target: ≥ 80 % of manual changes
  within 0.3 K over two weeks).

**Manual changes win.** In Auto, a change at the wall or in the app holds
until the next schedule slot (at least 2 h), and is learnt from.

**Watt Window cooperation** (v0.3), split by who owns what:
- Watt Window owns *when energy is cheap* (boost / normal / hold back).
- This integration owns *what each room needs*. It publishes per room a
  **comfort band** `[lowest acceptable, preferred, highest acceptable]`, a
  **needed by** time and a **latest start** for the next pre-heat.
- On **boost**, Auto rooms rise towards the top of their band so the slab
  banks heat (a room at setpoint shuts its valve and can't store anything).
- On **hold back**, setpoints stay; the band's lower edge is what a hold-back
  guard should end on, instead of hand-set margins.
- **Pre-heat** prefers the cheapest window between the earliest useful start
  and the latest start, using Watt Window's windows.

It reads the advice sensor; it never sets heat pump curves or flow
temperatures. Those stay with whatever automation the user runs today.

## 5. Shape

**Config flow.** Hub entry: outdoor temperature, weather entity (optional),
presence (person/zone/Away Assistant, optional), price advice sensor
(optional). Rooms as config subentries: underlying `climate`; temperature
sensor (default: the climate's own); optional humidity, lux, covers, floor
probe, heating-state entity; façade direction; glass amount; heating type
(screed underfloor / thin underfloor / radiators / air). Options: clamps, step
size, comfort band width.

**Entities per room** (one device per room):
- `sensor.<room>_suggested_setpoint`, attributes `reasons`, `slot`,
  `lessons`, `confidence`
- `sensor.<room>_feels_like`, attributes per correction (glass, sun, floor, RH)
- `sensor.<room>_time_to_temperature`, `sensor.<room>_heat_up_rate`
- `sensor.<room>_control_authority` (good / weak / none)
- `select.<room>_mode` (off / suggest / auto)
- `button.<room>_reset_learning`
- v0.2: `climate.<room>_heat_habits`; v0.3: band attributes; later:
  `binary_sensor.<room>_leaf`

**Learning store.** HA `Store` per entry, versioned with migrations: lessons
(ring buffer, a year), fitted model parameters with fit quality, the schedule.
Diagnostics download includes all of it, with entity IDs only.

**Explainability.** Every suggestion and write carries plain reasons, e.g.
"22.5: you set 22.5 on 6 of the last 8 Tuesdays at 07:00; −5 °C outside, the
big windows feel 0.4 K colder, so the wall thermostat gets 22.9." Writes go to
the logbook with the same text.

**Safe defaults.** Suggest mode; clamps 16–26 °C and a 12 °C frost floor;
setpoint steps of at most 0.5 K and one write per 15 min per room; no writes
while the underlying entity or its sensor is unavailable; turning a room off
puts back the last manual setpoint; Auto locked until the agreement target
is met.

## 6. MVP and later

- **v0.1 "Learns, touches nothing".** Hub + rooms, lessons from manual changes
  (with recorder bootstrap), thermal model and authority, feels-like with fixed
  priors, suggested setpoint with reasons, time-to-temperature, agreement
  score, diagnostics. Safe to run beside any live trial.
- **v0.2 "Takes the wheel".** Auto mode wrapper, manual-override holds,
  True Radiant pre-heat and early stop, house away/eco with return pre-heat.
- **v0.3 "Plays nice with prices".** Comfort bands, boost banking, pre-heat
  into cheap windows, Watt Window docs updated.
- **Later.** Learned feels-like weights, Sunblock, Leaf, Seasonal Savings,
  weekly report/panel, repairs, per-person preferences, cooling (fan coils,
  Airwave, Cool to Dry), PMV read-out.

## 7. Data needs and limits

- Needs a writable `climate` per room and its temperature. Everything else is
  optional and only sharpens the result.
- HA's recorder keeps 10 days by default: bootstrap gets what's there. Long-term
  statistics keep hourly temperatures but not setpoints.
- Heat-up learning needs heating on/off per room (valve or `hvac_action`).
  Without it, only the house-level response can be learnt.
- Lessons are sparse: a household makes a few changes a week. Slots borrow
  from neighbours and similar days until they have their own.

## 8. Decisions so far

1. Suggest first; per room, Auto (a wrapper `climate` that writes the real
   thermostat's setpoint) unlocks once suggestions match what people set.
   Manual changes always win.
2. Learn per room. Per-person preferences are a later option.
3. In a price boost, Heat Habits raises Auto rooms within their comfort band
   so the floor can bank heat. It never touches heat pump curves or flow
   temperatures.

## 9. Open questions

1. Away: read Away Assistant's mode directly, or only `person`/`zone.home`?
2. Band width: how far above preferred may a boost go (default +1.0 K)?
3. Rooms with no control authority: suggest-only, or group them as one zone?

## Sources

- Google Nest Help: [True Radiant](https://support.google.com/googlenest/answer/9250165),
  [Early-On](https://support.google.com/googlenest/answer/9246532),
  [Seasonal Savings](https://support.google.com/googlenest/answer/9244739),
  [How Nest thermostats learn](https://support.google.com/googlehome/answer/9247510),
  [Smart Schedule (4th gen)](https://support.google.com/googlehome/answer/15262051),
  [Features and settings](https://support.google.com/googlenest/topic/9361969)
- Standards: ISO 7730 (PMV/PPD), ISO 7726 (operative temperature),
  EN 16798-1 and ASHRAE 55 (adaptive comfort scope).
- Prior art in HA: [Versatile Thermostat](https://github.com/jmcollin78/versatile_thermostat)
  (TPI/auto-TPI regulation, presence, windows; no learnt schedule or pre-heat),
  [SAT](https://github.com/Alexwijn/SAT) (OpenTherm boilers).
