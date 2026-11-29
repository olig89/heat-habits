# Heat Habits: design

Status: design, before any code (28 Nov 2026).

Heat Habits is a Home Assistant integration that learns what temperature each
room should be from the changes people make, works out which thermometer in
the room to believe, learns how fast each room really heats, and turns that
into setpoints (or suggestions) that feel right and arrive on time. It works
alongside [Watt Window](https://github.com/olig89/watt-window): Watt Window
knows when energy is cheap, Heat Habits knows what each room needs.

## 1. Features

| Feature | What it does | Phase |
|---|---|---|
| Learns your temperatures | Every change at the wall or in the app is a lesson: room, day, time, conditions, old → new. Reads past changes from HA history at set-up, so it doesn't start blank | MVP |
| Tell it how it feels | "Too cold / just right / too warm" for a room, now or for a past stretch ("the last few days"), without touching the setpoint. A complaint is a lesson too, weighed against the conditions in that stretch | MVP |
| What would it have done? | Replays recorded history through Heat Habits and shows, hour by hour, what it would have suggested or set, and why. Its first test, and how any change is checked before it goes live | MVP |
| Suggests, then sets | Suggest mode publishes a setpoint with its reasons. Auto, per room, writes the real thermostat once its suggestions match what people set | MVP / v0.2 |
| Trusts the right thermometer | Blends every temperature sensor in the room's area, learns each one's bias, and stops believing one that sits in direct sun (section 2) | MVP |
| Feels-like temperature | Corrects air temperature for cold glass, a warm floor and sun on people (section 2) | MVP |
| Time to temperature | "Reaching 22° in 40 min", from the room's learned heat-up | MVP |
| Valve check | Shows whether a room's heating actually changes its temperature | MVP |
| Warm on time | Starts early enough for a slow floor to reach the next temperature on time, and stops early so it doesn't overshoot | v0.2 |
| Away | When nobody is home (HA's own presence: `zone.home` empty), drops to an away temperature; heats back in time for a known return | v0.2 |
| Limits | Frost floor, lowest and highest setpoint, step size | MVP |
| Stores cheap heat | In a price boost, raises rooms (+1 K by default) so the floor banks heat; works with Watt Window (section 4) | v0.3 |
| Eco hint | Shows when a room's target is at or below its usual for that time, or a hold back is being accepted | later |
| Gentle savings | Opt-in: −0.1 K a week on chosen times; undoes a step if anyone turns it back up | later |
| Weekly summary | Heating hours per room, what it learnt this week | later |
| Problem alerts | Repairs: room can't reach target, heating has no effect, sensor offline or drifting | later |
| Cooling | Fan coils / AC, with fan run-on and drying | later |

## 2. Temperature: what to measure, and what people feel

### Which thermometer to believe

A wall thermostat is one sensor in one spot. It can sit in the sun, by a
door, or above a radiator. Heat Habits uses every temperature sensor in the
room's HA area:

- **Found automatically**: `sensor` entities in the area with
  `device_class: temperature`. Appliance readings (ovens, fridges, washers)
  are left out by name/device class; the user can untick any sensor.
- **Self-heating sensors** (air purifiers, humidifiers, some displays read
  1–3 K high all the time) show up as a steady bias against the others. A
  steady bias is learnt and subtracted, not thrown away.
- **Sun-struck sensors** show up as a bias that comes and goes with the sun
  on their wall: rising faster than the room can physically heat while the
  sun is on that façade and the heating is off. While that happens, the
  sensor's weight drops towards zero.
- **Room temperature** = weighted median of the corrected sensors, published
  as `sensor.<room>_temperature` with each source, its bias and its weight as
  attributes.
- **One-sensor rooms**: compared against the room's own heat-up model and
  open-plan neighbours (an area can name rooms it shares air with). If the
  only sensor is often sun-struck, Heat Habits says so and suggests adding one.
- **Telling the thermostat**: the real thermostat regulates on its own
  sensor, and Heat Habits can't change that. If that sensor reads 1.5 K high
  in the sun, Heat Habits (in Auto) raises the setpoint by the measured bias,
  limited to the clamp and the step rules. Sun also warms the room for real,
  so only the part that the other sensors don't see is corrected.

### What people feel

Indoors, at normal air speeds, people feel the **operative temperature**,
roughly the mean of air temperature and **mean radiant temperature** (MRT: the
average temperature of the surfaces around you). Air sensors miss the gap.
That gap is why a room "feels colder than the number": cold glass on a
frosty day, a floor that is barely warm in mild weather, or sun on your back.

| Input | Effect on feel | Practical source |
|---|---|---|
| Cold glazing | Inner glass surface ≈ t_in − U·0.13·(t_in − t_out). Triple glazing at −20 °C: ~4 K below air. In a glazed room ~0.4–0.8 K off what you feel | Outdoor temperature + one per-room setting: glass amount low/medium/high |
| Sun on people | Direct sun can add several K | Built in: hourly sunshine from [Open-Meteo](https://open-meteo.com) (direct and diffuse irradiance, cloud cover; free, no account, up to 92 past days) turned into sunshine on the façade × cover position. Overrides: a lux sensor near the window, else a weather entity's cloud cover. With none of them, sun is left out. Weather data by Open-Meteo.com (CC BY 4.0) |
| Warm floor | Floor ≈ air + heat flux/10.8 W/m²K: +1 K in mild weather, +4–5 K at design cold | Learned from the room's heating duty; a floor probe if one exists |
| Time of day, clothing, activity | Big, but different per person | Not modelled: the learned time slots absorb it (bedtime, mornings, evenings) |
| Relative humidity | Small at 20–25 °C: ~0.1–0.15 K per 10 % RH | Room RH sensor if present; fixed coefficient. Dry air (< 30 %) is a note, not a temperature |
| Draught / wind | Room-specific; small in airtight houses with MVHR | Wind speed from the weather entity × a learned per-room weight |
| CO2 / occupancy | Not a comfort input; says the room is in use | Which lessons count, and presence |

### Season, or just the sun?

No calendar input. Everything the season does is better measured directly:

- **Sun**: the sun's position is computed for every moment from the home's
  location and date (HA's `sun`, astral). That already holds day length, how
  high the sun gets, and which façades it reaches, so "November sun" and
  "April sun" need nothing more. How much of it gets through comes from
  Open-Meteo's hourly irradiance by default (a lux sensor or a weather
  entity's cloud cover override it).
- **Cold**: cold glass and heat loss follow outdoor temperature, not the
  date. A mild January and a cold October are handled correctly.
- **People adapt**: preferences drift a little with the weather (warmer
  clothes, used to the cold). The input for that is the **running mean of
  outdoor temperature** (last ~7 days, recent days weigh most), a learned
  term with a small limit. It follows a cold snap within days and works in
  any climate and either hemisphere.

The date only matters for routines (holidays, school terms), which the
schedule learns as day types, not as season.

### Comfort models compared

| Model | What it is | Fit for a home | Verdict |
|---|---|---|---|
| PMV/PPD (ISO 7730, ASHRAE 55) | Predicted Mean Vote: a formula for how a group of people would rate a space on a −3 (cold) to +3 (hot) scale, from air temperature, MRT, air speed, humidity, activity and clothing. PPD is the share predicted to be unhappy | Four of six inputs are guesses at home. Its "comfortable" band (±0.5) is about ±1.5–2 K, wider than what people tune by hand | Optional read-out later, not the controller |
| Adaptive comfort (EN 16798-1, ASHRAE 55) | Comfort temperature from the running-mean outdoor temperature | Defined for buildings that are *not* being heated or cooled | Not for heating; maybe a summer upper bound |
| Apparent temperature, humidex, heat index | Outdoor cold/heat-stress indices | Heat index isn't defined below ~27 °C | Not for indoors |
| **Estimated operative temperature + learned preference** | Air temperature corrected for surfaces and sun; the household's own changes set the target | Uses sensors most homes have | **Chosen** |

**Chosen model.** `feels_like = t_room + ½·(MRT_est − t_room) + humidity term`,
where `t_room` is the blended room temperature and `MRT_est` comes from
physics priors (glass loss, floor warmth from heating duty, sun on the
façade). Heat Habits learns each room's **preferred feels-like** per time slot
and turns it into a setpoint for the real thermostat:
`setpoint = preferred_feels_like − (feels_like − t_room) + thermostat_sensor_bias`.
Corrections are clamped (±1.5 K radiant, ±2 K sensor bias). MVP uses fixed
priors; later the weights (glass, sun, wind, outdoor running mean) are learned
per room, with strong priors so a few odd changes can't swing them.

## 3. What it learns

1. **Preferred comfort per room and time slot.** 30-minute slots; weekday and
   weekend patterns found from the data (start with Mon–Fri / Sat–Sun and
   split when lessons disagree). Recent lessons weigh more. A change undone
   within ~20 minutes is fiddling, not a lesson. Per room only; app changes
   carry a `user_id`, so per-person preferences stay possible later.
2. **Each sensor's bias** against the room consensus: steady, and with the sun.
3. **Each room's thermal response**, a small grey-box model fitted nightly
   from recorder history:
   `dT/dt = a·heating·(T_flow − T) − b·(T − T_out) + e·(T_neighbours − T) + c·sun + d`, with a dead
   time. It gives heat-up rate (K/h) now, lag (screed: 1–4 h), coast after the
   valve shuts, and loss to outside. `heating` is the valve/actuator state or
   `hvac_action`, read as a duty cycle over the last ~30–60 min, because many
   actuators pulse their valves (PWM) every few minutes. `T_flow` is the flow
   temperature if known, so the model sees that a price boost heats faster.
   Rooms open to halls or stairwells gain heat from their neighbours: the
   model has a term for the neighbours' temperature, so a room that never
   calls for heat can still be explained.
4. **Whether heating works.** If a room warms the same with its heating on or
   off, the valve isn't doing anything. The room is flagged; Heat Habits still
   suggests, but won't promise times it can't keep or switch the room to Auto.

## 4. What it controls, and how it works with Watt Window

**Output.** Per room:
- **Suggest** (default, MVP): publishes a suggested setpoint with its reasons.
  Writes nothing.
- **Auto** (v0.2): a wrapper `climate.<room>_heat_habits` that owns the
  schedule and writes the real thermostat's setpoint; the real thermostat keeps
  running the valve. Unlocks per room once suggestions have matched what
  people set (≥ 80 % of manual changes within 0.3 K over two weeks).

**Manual changes win.** In Auto, a change at the wall or in the app holds
until the next time slot (at least 2 h), and is learnt from.

**Watt Window** (v0.3). Watt Window owns *when energy is cheap*; Heat Habits
owns *what each room needs*. Per room it publishes a **comfort band**
`[lowest acceptable, preferred, highest acceptable]`, a **needed by** time and
a **latest start** for the next warm-up.
- **Boost**: Auto rooms whose heating works rise to preferred **+1.0 K**
  (a setting later), never above the band top or the clamp, and come back
  early enough that the floor's coast doesn't overshoot. A room at its
  setpoint shuts its valve and can't store anything, so this is what lets a
  boost bank heat.
- **Hold back**: setpoints stay; the band's lower edge is what a hold-back
  guard should end on, instead of hand-set margins.
- **Warm-up** prefers the cheapest window between the earliest useful start
  and the latest start.

Heat Habits reads the advice sensor; it never sets heat pump curves or flow
temperatures.

## 5. Shape

**Config flow.** Hub entry: outdoor temperature, weather entity (optional),
price advice sensor (optional). **Sunshine from Open-Meteo** is the default
sun source (hub option to turn it off: it sends the home's location rounded
to 2 decimals, about 1 km); per room a lux sensor near the window, then the
weather entity's cloud cover, override or stand in for it. Credit wherever
its data shows: "Weather data by Open-Meteo.com (CC BY 4.0)". Presence is HA's own: `zone.home`. Rooms as
config subentries: HA area; real `climate`; temperature sensors (pre-ticked
from the area); optional humidity, lux, covers, floor probe, heating-state
entity, open-plan neighbours; façade direction; glass amount; heating type
(screed underfloor / thin underfloor / radiators / air); room type (bathroom /
living / bedroom: how much the floor counts, how low the band may go).
Options: clamps, step
size, boost rise.

**Entities per room** (one device per room):
- `sensor.<room>_temperature` (blended; sources, biases, weights as attributes)
- `sensor.<room>_feels_like` (each correction as an attribute)
- `sensor.<room>_suggested_setpoint` (`reasons`, `slot`, `lessons`, `confidence`)
- `sensor.<room>_time_to_temperature`, `sensor.<room>_heat_up_rate`
- `sensor.<room>_heating_effect` (works / weak / none)
- `select.<room>_mode` (off / suggest / auto), `button.<room>_reset_learning`
- v0.2: `climate.<room>_heat_habits`; v0.3: band attributes;
  later: `binary_sensor.<room>_eco`

**Learning store.** HA `Store` per entry, versioned with migrations: lessons
(ring buffer, a year), sensor biases, fitted model parameters with fit
quality, the schedule. Diagnostics download includes all of it, with entity
IDs only.

**Explainability.** Every suggestion and write carries plain reasons, e.g.
"24.0: you set 22.5 around 07:00 on 6 of the last 8 Tuesdays; to feel like
22.5: the big windows feel 0.4 K colder and the wall sensor reads 1.2 K high in
this sun, so the thermostat gets 24.0." It leads with the setpoint and names
the feels-like target in words. Writes go to the logbook with the same text.

**Safe defaults.** Suggest mode; clamps 16–26 °C and a 12 °C frost floor;
steps of at most 0.5 K and one write per 15 min per room; no writes while the
real thermostat or the room temperature is unavailable; turning a room off
puts back the last manual setpoint; Auto locked until the agreement target
is met.

## 6. MVP and later

- **v0.1 "Learns, touches nothing".** Hub + rooms; blended room temperature
  with sensor biases; lessons from manual changes (with history bootstrap);
  thermal model and heating check; feels-like with fixed priors; suggested
  setpoint with reasons; time to temperature; agreement score; comfort
  reports ("too cold" etc., also for a past stretch); a replay that runs
  saved history through it; diagnostics. Safe to run beside anything.
- **Replay snapshots.** HA's recorder purges raw history after 10 days, and
  hourly statistics keep temperatures but not setpoints or valve pulses. A
  replay case is a saved snapshot of those entities (a small export tool, in
  the repo's test data with entity IDs made generic), so a case can be
  rerun after every change.
- **v0.2 "Takes the wheel".** Auto wrapper, manual-change holds, warm on time
  (early start and early stop), away from `zone.home` with warm-up for a known
  return.
- **v0.3 "Plays nice with prices".** Comfort bands, storing cheap heat,
  warm-ups into cheap windows; Watt Window docs updated.
- **Later.** Learned feels-like weights and outdoor running-mean term, eco
  hint, gentle savings, weekly summary, problem alerts, per-person
  preferences, cooling, PMV read-out.

## 7. Data needs and limits

- Needs a writable `climate` per room and one temperature. Everything else is
  optional and only sharpens the result.
- HA's recorder keeps 10 days by default: the bootstrap gets what's there.
  Long-term statistics keep hourly temperatures but not setpoints.
- Learning heat-up needs heating on/off per room (valve or `hvac_action`).
  Without it, only the house-level response can be learnt.
- Lessons are sparse: a household makes a few changes a week. Slots borrow
  from neighbours and similar days until they have their own.
- Sun-bias learning needs some sunny days; until then sensors are blended
  with their steady bias only.

## 8. Decisions so far

1. Suggest first; per room, Auto (a wrapper `climate` that writes the real
   thermostat's setpoint) unlocks once suggestions match what people set.
   Manual changes always win.
2. Learn per room. Per-person preferences are a later option.
3. In a price boost, Heat Habits raises Auto rooms by +1.0 K (a setting later)
   so the floor can bank heat. It never touches heat pump curves or flow
   temperatures.
4. Away comes from HA's own presence (`zone.home` empty).
5. Every temperature sensor in the room's area counts, with learnt biases.
6. No calendar season: sun position, outdoor temperature and its running mean
   cover what the season does.

## Sources

- Standards: ISO 7730 (PMV/PPD), ISO 7726 (operative temperature),
  EN 16798-1 and ASHRAE 55 (adaptive comfort scope).
- Prior art in HA: [Versatile Thermostat](https://github.com/jmcollin78/versatile_thermostat)
  (TPI/auto-TPI regulation, presence, windows; no learnt schedule or warm-up
  timing), [SAT](https://github.com/Alexwijn/SAT) (OpenTherm boilers).
