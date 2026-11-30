// Heat Habits sidebar panel. Plain web component: no build step, no dependencies.
// Live data comes from one websocket subscription (heat_habits/subscribe). Everyone can see the
// rooms, say how one feels (heat_habits/report) and set a room's mode (heat_habits/set_mode).
// The Settings tab is shown to admins only, and the websocket refuses its changes to anyone else:
// heat_habits/save_hub, room_defaults, save_room and remove_room write the same config entry and
// room subentries as Home Assistant's own screens.

// Must match manifest.json and const.py VERSION (a test checks). Compared with the running
// integration so a tab still holding old page code after an update says so.
const PANEL_VERSION = "0.2.2";

const MODE_LABEL = { off: "Off", suggest: "Suggest", auto: "Auto" };
const MODE_HELP = {
  off: "Learns nothing and shows nothing. Changes made while it's off are never learnt.",
  suggest: "Learns from your changes and suggests a setpoint. It never changes the thermostat.",
  auto: "Sets the thermostat itself, at most 0.5 K at a time, a few times a day. A change you make holds the room for at least 2 hours.",
};
// "Just right" stays an entity and a service value, but the page doesn't offer it (Oli, HH-26:
// nobody reports it).
const FEELINGS = [
  ["too_cold", "Too cold", "mdi:snowflake-thermometer"],
  ["too_warm", "Too warm", "mdi:sun-thermometer"],
];
const ROOM_TYPE_ICON = { bathroom: "mdi:shower", bedroom: "mdi:bed", living: "mdi:sofa" };
const FEELING_LABEL = { too_cold: "Too cold", just_right: "Just right", too_warm: "Too warm" };
const EFFECT_LABEL = { works: "Works", weak: "Weak", none: "No effect", unknown: "Not known yet" };
const EFFECT_HELP = {
  works: "The room's heating clearly warms it.",
  weak: "The heating warms the room, but only a little.",
  none: "The room warms the same with its heating on or off: check the valve.",
  unknown: "Not enough on/off contrast yet to tell. It needs a few days with the heating both on and off.",
};
const SUN_LABEL = { open_meteo: "Open-Meteo", lux: "the light sensor", weather: "the weather's cloud cover", none: "nothing (no sun counted)" };
const SOURCE_LABEL = { app: "in the app", wall: "at the thermostat", unknown: "from history", automation: "by an automation" };
const DIRECTIONS = [["n", "North"], ["ne", "North-east"], ["e", "East"], ["se", "South-east"], ["s", "South"], ["sw", "South-west"], ["w", "West"], ["nw", "North-west"]];
const GLASS = [["low", "Little"], ["medium", "Some"], ["high", "Lots (big windows, glass doors)"]];
const GLASS_SHORT = { low: "a little glass", medium: "some glass", high: "lots of glass" };
const HEATING_TYPE = [["screed_underfloor", "Underfloor in screed"], ["thin_underfloor", "Thin underfloor"], ["radiators", "Radiators"], ["air", "Warm air"]];
const ROOM_TYPE = [["living", "Living space"], ["bedroom", "Bedroom"], ["bathroom", "Bathroom"]];
const THERMOSTAT_SENSOR = [["air", "The air"], ["floor", "The floor (a floor probe)"]];
const AUTO_CONFIRM =
  "Let Heat Habits set this room's thermostat?\n\nIts suggestions haven't matched what you set often enough to switch on by themselves yet. " +
  "In Auto it changes the setpoint by at most 0.5 K at a time and at most 8 times a day, within your limits. " +
  "A change you make at the thermostat or in the app holds the room for at least 2 hours and is learnt from. " +
  "Switching back to Suggest leaves the thermostat where it is.";
const SKIP_TEXT = {
  paused: "Auto is paused", startup: "waiting a few minutes after a restart", stopped: "writes stopped after failures",
  unavailable: "the thermostat is unavailable", hvac_mode: "the thermostat isn't heating (its mode isn't heat)",
  no_setpoint: "the thermostat has no setpoint", changed: "the setpoint changed just before", too_big: "more than 0.5 K at once",
  limits: "outside the limits", step: "not on the thermostat's step", spacing: "one write per 15 minutes",
  daily_cap: "8 writes today", failed: "the last write didn't work",
};
const ERRORS = {
  auto_needs_confirmation: "Auto needs your confirmation for this room.",
  pause_while_needs_states: "Say which states pause Auto.",
  unauthorized: "Only an administrator can change this.",
  not_set_up: "Heat Habits isn't set up. Add it under Settings → Devices & services.",
  not_loaded: "Heat Habits isn't running. Check Settings → Devices & services.",
  unknown_room: "That room no longer exists. Reload the page.",
  unknown_area: "That area no longer exists.",
  room_off: "The room is off. Set its mode to Suggest first.",
  already_configured: "This area is already a room.",
  no_climate: "This area has no thermostat (climate entity). Add the thermostat to the area first.",
  no_temperature: "The room needs a temperature: tick a sensor, or use a thermostat that measures the air.",
  reference_not_source: "The reference sensor must be one of the ticked temperature sensors.",
  no_outdoor: "Pick an outdoor temperature sensor.",
  same_as_outdoor: "The flow temperature can't be the outdoor sensor.",
  max_not_above_min: "The highest setpoint must be above the lowest.",
  step_too_large: "The step is larger than the range between the limits.",
  out_of_range: "Setpoints must be between 5 and 35 °C, and the step between 0.1 and 1 K.",
  invalid_windows: "Each window wall needs a direction and an amount of glass, and each direction once.",
};
const ROOM_EMPTY = {
  climate: "", thermostat_sensor: "air", temperature_sources: [], reference_sensor: null, humidity: null, lux: null,
  covers: [], floor_probe: null, heating_state: null, occupancy: null, neighbours: [], windows: [],
  heating_type: "radiators", room_type: "living",
};

const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const num = (v, digits = 1) => (v == null ? "—" : Number(v).toFixed(digits));
const signed = (v, digits = 1) => (v == null ? "" : `${v > 0 ? "+" : v < 0 ? "−" : "±"}${Math.abs(v).toFixed(digits)}`);
const options = (list, value) => list.map(([k, v]) => `<option value="${esc(k)}" ${k === value ? "selected" : ""}>${esc(v)}</option>`).join("");

function loadPref(key, fallback) {
  try {
    const v = localStorage.getItem("heat-habits:" + key);
    return v === null ? fallback : JSON.parse(v);
  } catch (e) {
    return fallback;
  }
}
function savePref(key, value) {
  try {
    localStorage.setItem("heat-habits:" + key, JSON.stringify(value));
  } catch (e) {
    /* private window or storage blocked: the view just won't be remembered */
  }
}
function when(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  const t = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  return d.toDateString() === new Date().toDateString() ? t : `${d.toLocaleDateString([], { weekday: "short", day: "numeric", month: "short" })} ${t}`;
}
// ---- the day graph (inline SVG, theme colours only, so it follows light and dark) ----
const hhmm = (iso) => (iso ? new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "");
const G_COL = {
  room: "var(--primary-text-color)",
  feels: "var(--primary-color)",
  setpoint: "var(--state-climate-heat-color, #ff8100)",
  band: "var(--primary-color)",
  grid: "var(--divider-color)",
  text: "var(--secondary-text-color)",
};
const GRAPH_LEGEND = `<div class="legend">
  <span><i class="ln" style="border-color:${G_COL.room}"></i>Room temperature</span>
  <span><i class="ln" style="border-color:${G_COL.feels}"></i>Feels like</span>
  <span><i class="ln step" style="border-color:${G_COL.setpoint}"></i>Setpoint</span>
  <span><i class="ln dash" style="border-color:${G_COL.setpoint}"></i>Planned setpoint</span>
  <span><i class="ln dash" style="border-color:${G_COL.room}"></i>Expected temperature</span>
  <span><i class="bandsw"></i>Comfort band (target ± 0.5)</span>
</div>`;

function dayGraph(g, W) {
  if (!g || !g.start || !g.end || !g.now) return `<div class="meta">No graph yet.</div>`;
  const past = g.past || {};
  const H = W < 480 ? 190 : 230;
  const L = 34, R = 10, T = 10, B = 24;
  const t0 = Date.parse(g.start), t1 = Date.parse(g.end), now = Date.parse(g.now);
  const x = (iso) => L + ((Date.parse(iso) - t0) / (t1 - t0)) * (W - L - R);
  const steps = g.plan?.steps || [];
  const stepEnd = (i) => (i + 1 < steps.length ? steps[i + 1].time : new Date(Date.parse(steps[i].time) + 900000).toISOString());
  const vals = [];
  for (const k of ["t_room", "feels_like", "setpoint"]) for (const [, v] of past[k] || []) if (v != null) vals.push(v);
  for (const s of steps) {
    for (const v of [s.setpoint, s.t_room]) if (v != null) vals.push(v);
    if (s.target != null) vals.push(s.target - g.band, s.target + g.band);
  }
  if (!vals.length) return `<div class="meta">Nothing to draw yet.</div>`;
  let lo = Math.floor(Math.min(...vals) - 0.5), hi = Math.ceil(Math.max(...vals) + 0.5);
  if (hi - lo < 3) { const mid = (hi + lo) / 2; lo = Math.floor(mid - 1.5); hi = Math.ceil(mid + 1.5); }
  const y = (v) => T + ((hi - v) / (hi - lo)) * (H - T - B);
  const f = (n) => n.toFixed(1);
  // A line through points, broken at unknown values.
  const line = (pts) => {
    let d = "", pen = false;
    for (const [t, v] of pts) {
      if (v == null) { pen = false; continue; }
      d += `${pen ? "L" : "M"}${f(x(t))},${f(y(v))}`;
      pen = true;
    }
    return d;
  };
  // A step line: each value holds until the next point (the last one until `until`).
  const stepped = (pts, until) => {
    let d = "", pen = false;
    pts.forEach(([t, v], i) => {
      const next = i + 1 < pts.length ? pts[i + 1][0] : until;
      if (v == null) { pen = false; return; }
      d += `${pen ? "L" : "M"}${f(x(t))},${f(y(v))}L${f(x(next))},${f(y(v))}`;
      pen = true;
    });
    return d;
  };
  const nowIso = g.now;
  const parts = [];
  // Grid: whole degrees (every 2 when the range is wide), times every 6 h.
  const every = hi - lo > 8 ? 2 : 1;
  for (let v = Math.ceil(lo / every) * every; v <= hi; v += every) {
    parts.push(`<line x1="${L}" x2="${W - R}" y1="${f(y(v))}" y2="${f(y(v))}" stroke="${G_COL.grid}" stroke-width="1"/>`);
    parts.push(`<text x="${L - 5}" y="${f(y(v) + 4)}" text-anchor="end" font-size="11" fill="${G_COL.text}">${v}°</text>`);
  }
  const firstTick = new Date(t0);
  firstTick.setMinutes(0, 0, 0);
  firstTick.setHours(Math.ceil((firstTick.getHours() + (t0 > firstTick.getTime() ? 1 : 0)) / 6) * 6);
  for (let t = firstTick.getTime(); t <= t1; t += 6 * 3600000) {
    const xi = x(new Date(t).toISOString());
    if (xi < L + 12 || xi > W - R - 12) continue;
    parts.push(`<line x1="${f(xi)}" x2="${f(xi)}" y1="${T}" y2="${H - B}" stroke="${G_COL.grid}" stroke-width="1" stroke-dasharray="2 3"/>`);
    parts.push(`<text x="${f(xi)}" y="${H - 7}" text-anchor="middle" font-size="11" fill="${G_COL.text}">${hhmm(new Date(t).toISOString())}</text>`);
  }
  // Ahead: the comfort band and the target, the planned setpoints and the expected temperature.
  if (steps.length) {
    // One polygon per run of steps that have a target (a weak slot has none).
    let run = [];
    const flush = () => {
      if (run.length) {
        const top = run.map(([a, b, c]) => `${f(a)},${f(c)} ${f(b)},${f(c)}`).join(" ");
        const bottom = run.slice().reverse().map(([a, b, , d]) => `${f(b)},${f(d)} ${f(a)},${f(d)}`).join(" ");
        parts.push(`<polygon points="${top} ${bottom}" fill="${G_COL.band}" fill-opacity="0.14" stroke="none"/>`);
      }
      run = [];
    };
    steps.forEach((s, i) => {
      if (s.target == null) { flush(); return; }
      run.push([x(s.time), x(stepEnd(i)), y(s.target + g.band), y(s.target - g.band)]);
    });
    flush();
    const last = stepEnd(steps.length - 1);
    parts.push(`<path d="${stepped(steps.map((s) => [s.time, s.target]), last)}" fill="none" stroke="${G_COL.band}" stroke-width="1" stroke-opacity="0.6"/>`);
    parts.push(`<path d="${stepped(steps.map((s) => [s.time, s.setpoint]), last)}" fill="none" stroke="${G_COL.setpoint}" stroke-width="2" stroke-dasharray="5 4"/>`);
    parts.push(`<path d="${line(steps.map((s, i) => [stepEnd(i), s.t_room]))}" fill="none" stroke="${G_COL.room}" stroke-width="1.5" stroke-dasharray="4 3" opacity="0.8"/>`);
  }
  // The last day: setpoint, feels-like, room temperature.
  parts.push(`<path d="${stepped(past.setpoint || [], nowIso)}" fill="none" stroke="${G_COL.setpoint}" stroke-width="2"/>`);
  parts.push(`<path d="${line(past.feels_like || [])}" fill="none" stroke="${G_COL.feels}" stroke-width="2"/>`);
  parts.push(`<path d="${line(past.t_room || [])}" fill="none" stroke="${G_COL.room}" stroke-width="2"/>`);
  // Now.
  const xn = x(nowIso);
  parts.push(`<line x1="${f(xn)}" x2="${f(xn)}" y1="${T}" y2="${H - B}" stroke="${G_COL.text}" stroke-width="1.5"/>`);
  parts.push(`<text x="${f(xn + 4)}" y="${T + 10}" font-size="11" fill="${G_COL.text}">now</text>`);
  const label = `Room temperature, feels-like and setpoint over the last 24 hours, and the plan for the next 12 hours between ${lo} and ${hi} °C`;
  return `<svg class="daygraph" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(label)}">${parts.join("")}</svg>`;
}

// "Loses heat about 1.8× faster than similar rooms: check windows, doors and vents."
function leakText(leak) {
  const t = String(leak.text || "").trim();
  const s = t ? t[0].toUpperCase() + t.slice(1) : `Loses heat about ${Number(leak.ratio).toFixed(1)}× faster than similar rooms`;
  return /[.!]$/.test(s) ? s : `${s}.`;
}

// "Sun 19:20" within the last week, else "12 Nov 19:20".
function stamp(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  const t = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  const recent = Date.now() - d.getTime() < 6 * 86400000;
  return `${recent ? d.toLocaleDateString([], { weekday: "short" }) : d.toLocaleDateString([], { day: "numeric", month: "short" })} ${t}`;
}

// A floor's own icon, else Home Assistant's floor icon for its level.
function floorIcon(f) {
  if (f.icon) return f.icon;
  if (f.level == null) return "mdi:home-floor-0";
  if (f.level < 0) return f.level === -1 ? "mdi:home-floor-negative-1" : "mdi:home-floor-b";
  return f.level <= 3 ? `mdi:home-floor-${f.level}` : "mdi:home-floor-3";
}

// A room's window walls in words: "South (lots of glass), West (some glass)".
function windowsText(rows) {
  if (!rows?.length) return "no windows";
  const name = Object.fromEntries(DIRECTIONS);
  return rows.map((w) => `${name[w.direction] || w.direction} (${GLASS_SHORT[w.glass] || w.glass})`).join(", ");
}

// Which entities each picker offers: domains, and device classes (none = any).
const PICKERS = {
  outdoor: { label: "Outdoor temperature", domains: ["sensor"], classes: ["temperature"], help: "A sensor outside, out of the sun. Cold glass and heat loss follow it." },
  weather: { label: "Weather", domains: ["weather"], help: "Optional. Its cloud cover tells how much sun reaches the windows when Open-Meteo is off." },
  flow_temperature: { label: "Heating flow temperature", domains: ["sensor"], classes: ["temperature"], help: "Optional. The water temperature going to the floor or radiators: a warmer flow heats faster." },
  price_advice: { label: "Price advice (Watt Window)", domains: ["sensor"], help: "Optional. While it says hold back, Auto never raises a setpoint; while it says boost, never lowers one." },
  pause_while_entity: { label: "Pause Auto while", help: "Optional. While this entity is in one of the states below (an away mode that isn't home, an input_boolean that is on), Auto writes nothing anywhere. When it stops, rooms resume after 15 minutes." },
  temperature_sources: { label: "Temperature sensors", domains: ["sensor"], classes: ["temperature"], multi: true, help: "Every thermometer in the room counts; each one's bias is learnt. Sensors in the area are ticked, appliances left out." },
  reference_sensor: { label: "Reference sensor", domains: ["sensor"], classes: ["temperature"], help: "Optional. With two sensors, the one to trust. Empty: the first sensor above." },
  humidity: { label: "Humidity", domains: ["sensor"], classes: ["humidity"], help: "Optional. Humid air feels a little warmer." },
  lux: { label: "Light level", domains: ["sensor"], classes: ["illuminance"], help: "Optional. A light sensor near the window; it's used for sunshine before Open-Meteo." },
  covers: { label: "Blinds and curtains", domains: ["cover"], multi: true, help: "Optional. Closed blinds keep the sun off people." },
  floor_probe: { label: "Floor temperature", domains: ["sensor"], classes: ["temperature"], help: "Optional. A sensor in or on the floor." },
  heating_state: { label: "Heating on/off or valve", domains: ["binary_sensor", "sensor", "switch", "valve", "number", "input_boolean"], help: "Optional. The room's valve, actuator or relay. Empty: the thermostat's own heating/idle state." },
  occupancy: { label: "Occupancy", domains: ["binary_sensor", "input_boolean"], help: "Optional. Which hours count when you say a stretch felt too cold." },
};

class HeatHabitsPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._tab = loadPref("tab", "rooms");
    this._roomId = null; // room detail open
    this._detail = {}; // room id -> {data | loading | error}
    this._hubDraft = null; // settings: hub sources and limits being changed
    this._roomDraft = null; // settings: room being added or changed
    this._notice = null;
    this._error = null;
    this._data = null;
    this._busy = false;
    this._lastLive = 0;
    this.shadowRoot.addEventListener("click", (ev) => this._onClick(ev));
    this.shadowRoot.addEventListener("change", (ev) => this._onChange(ev));
    this.shadowRoot.addEventListener("input", (ev) => this._onInput(ev));
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    const mb = this.shadowRoot.querySelector("ha-menu-button");
    if (mb) mb.hass = hass;
    if (first) {
      this._subscribe();
      this._render();
      return;
    }
    // States change all the time: refresh names and readings, never while editing, at most every 5 s.
    if (this._editing()) return;
    const now = Date.now();
    if (now - this._lastLive > 5000) {
      this._lastLive = now;
      this._render();
    }
  }

  set narrow(v) {
    this._narrow = v;
    const mb = this.shadowRoot.querySelector("ha-menu-button");
    if (mb) mb.narrow = v;
  }

  connectedCallback() {
    if (this._hass && !this._unsub) this._subscribe();
    this._onResize = () => { if (this._roomId && !this._editing()) this._render(); };
    window.addEventListener("resize", this._onResize);
  }

  disconnectedCallback() {
    if (this._onResize) window.removeEventListener("resize", this._onResize);
    if (this._unsub) {
      this._unsub.then((u) => u()).catch(() => {});
      this._unsub = null;
    }
  }

  _subscribe() {
    if (this._unsub) return;
    this._unsub = this._hass.connection
      .subscribeMessage(
        (data) => {
          this._data = data;
          this._error = null;
          if (this._roomId && this._detail[this._roomId]?.data) this._loadDetail(this._roomId, true);
          if (!this._editing()) this._render();
        },
        { type: "heat_habits/subscribe" }
      )
      .catch((err) => {
        this._error = err.message || String(err);
        this._unsub = null;
        this._render();
      });
  }

  _editing() {
    return !!(this._hubDraft || this._roomDraft);
  }

  get _admin() {
    return !!this._hass?.user?.is_admin;
  }

  _name(e) {
    return this._hass.states[e]?.attributes?.friendly_name || e;
  }

  _areaName(id) {
    return this._hass.areas?.[id]?.name || id;
  }

  _areaOf(e) {
    const ent = this._hass.entities?.[e];
    if (!ent) return null;
    return ent.area_id || this._hass.devices?.[ent.device_id]?.area_id || null;
  }

  async _ws(msg, okText) {
    this._busy = true;
    try {
      const result = await this._hass.callWS(msg);
      if (okText) this._notice = { text: okText };
      return result;
    } catch (err) {
      this._notice = { text: ERRORS[err.code] || err.message || String(err), bad: true };
      return null;
    } finally {
      this._busy = false;
      this._render();
    }
  }

  // ---- rendering ----

  _render() {
    if (!this._hass) return;
    const d = this._data;
    const admin = this._admin;
    if (this._tab === "settings" && !admin) this._tab = "rooms";
    this.shadowRoot.innerHTML = `
      <style>${STYLES}</style>
      <div class="toolbar">
        <ha-menu-button></ha-menu-button>
        <div class="title">Heat Habits</div>
      </div>
      <div class="tabs">
        <button class="tab ${this._tab === "rooms" ? "on" : ""}" data-tab="rooms">Rooms</button>
        ${admin ? `<button class="tab ${this._tab === "settings" ? "on" : ""}" data-tab="settings">Settings</button>` : ""}
      </div>
      <div class="content">
        ${d && d.version && d.version !== PANEL_VERSION ? `<div class="card warn">Heat Habits was updated to ${esc(d.version)}, but this page is still the old version (${PANEL_VERSION}). <button class="btn small" data-action="reload">Reload the page</button></div>` : ""}
        ${this._error ? `<div class="card warn">Couldn't load Heat Habits: ${esc(this._error)}</div>` : ""}
        ${!d && !this._error ? `<div class="card">Loading…</div>` : ""}
        ${d && !d.set_up ? `<div class="card">Heat Habits isn't set up. Add it under Settings → Devices &amp; services.</div>` : ""}
        ${d && d.set_up && !d.loaded ? `<div class="card warn">Heat Habits is set up but not running. Check it under Settings → Devices &amp; services.</div>` : ""}
        ${this._notice ? `<div class="card notice ${this._notice.bad ? "warn" : ""}">${esc(this._notice.text)} <button class="btn tiny" data-action="dismiss">OK</button></div>` : ""}
        ${d?.set_up ? this._body(d) : ""}
      </div>`;
    const mb = this.shadowRoot.querySelector("ha-menu-button");
    if (mb) {
      mb.hass = this._hass;
      mb.narrow = this._narrow;
    }
    // The graph is drawn at the width its box had; redraw once if the box turned out different.
    const box = this.shadowRoot.querySelector(".graphbox");
    if (box && this._graphWidth && Math.abs(box.clientWidth - this._graphWidth) > 2 && !this._redrawn) {
      this._redrawn = true;
      setTimeout(() => this._render(), 0);
    } else {
      this._redrawn = false;
    }
  }

  _body(d) {
    if (this._tab === "settings") return this._settings(d);
    const room = this._roomId && d.rooms.find((r) => r.id === this._roomId);
    if (room) return this._roomDetail(d, room);
    this._roomId = null;
    return this._rooms(d);
  }

  _rooms(d) {
    if (!d.rooms.length) {
      return `<div class="card">No rooms yet. ${this._admin ? `Add one under <a href="#" data-tab="settings">Settings</a>, or on the Heat Habits entry under Settings → Devices &amp; services.` : "An administrator can add them."}</div>`;
    }
    const waiting = d.loaded && !d.bootstrapped ? `<div class="card notice">Reading the history Home Assistant kept, to learn from it… This takes a moment after a restart.</div>` : "";
    const grid = (rooms) => `<div class="grid">${rooms.map((r) => this._roomCard(r)).join("")}</div>`;
    // Grouped by floor, in Home Assistant's own order of floors and of areas (the server sends
    // both in registry order). One floor or none: no headings.
    const floors = (d.floors || []).filter((f) => d.rooms.some((r) => r.floor_id === f.floor_id));
    if (floors.length < 2) return `${waiting}${grid(d.rooms)}${this._credit(d)}`;
    const known = new Set(floors.map((f) => f.floor_id));
    const groups = floors.map((f) => ({ name: f.name, icon: floorIcon(f), rooms: d.rooms.filter((r) => r.floor_id === f.floor_id) }));
    const other = d.rooms.filter((r) => !known.has(r.floor_id));
    if (other.length) groups.push({ name: "Other", icon: "mdi:home-outline", rooms: other });
    return `${waiting}${groups.map((g) => `<h2 class="floor"><ha-icon icon="${esc(g.icon)}"></ha-icon> ${esc(g.name)}</h2>${grid(g.rooms)}`).join("")}
      ${this._credit(d)}`;
  }

  _credit(d) {
    const used = d.rooms.some((r) => r.state?.sun_source === "open_meteo");
    return used ? `<p class="explain credit">Sunshine: ${esc(d.sunshine.credit)}.</p>` : "";
  }

  _modeSelect(room) {
    if (!this._admin) return `<span class="pill mode-${esc(room.mode)}" title="${esc(MODE_HELP[room.mode] || "")}">${esc(MODE_LABEL[room.mode] || room.mode)}</span>`;
    return `<select class="pill mode-${esc(room.mode)}" data-action="mode" data-room="${esc(room.id)}" title="${esc(MODE_HELP[room.mode] || "")}" aria-label="Mode for ${esc(room.name)}">
      ${Object.entries(MODE_LABEL).map(([k, v]) => `<option value="${k}" ${k === room.mode ? "selected" : ""}>${v}</option>`).join("")}
    </select>`;
  }

  _feelButtons(room) {
    // The label and the pair of buttons wrap as two units: on a narrow card the label takes its
    // own line and both buttons the next, never a break inside a button.
    return `<div class="feelrow"><span class="feellabel">The room feels:</span><span class="feelbtns">${FEELINGS.map(([k, label, icon]) => `<button class="btn small feel feel-${k}" data-action="feel" data-feeling="${k}" data-room="${esc(room.id)}" ${this._busy ? "disabled" : ""}><ha-icon icon="${icon}"></ha-icon> ${label}</button>`).join("")}</span></div>`;
  }

  // The area's own icon (area registry), else one for the room type.
  _roomIcon(room) {
    return room.icon || this._hass.areas?.[room.id]?.icon || ROOM_TYPE_ICON[room.config?.room_type] || "mdi:home-thermometer-outline";
  }

  // Which way the suggestion would move the thermostat: compared with its setpoint now, both
  // rounded to the step. Warmer is orange, cooler blue, the same has no arrow.
  _direction(room, s) {
    const target = s?.suggestion?.setpoint;
    const now = Number(this._hass.states[room.config?.climate]?.attributes?.temperature);
    if (target == null || !Number.isFinite(now)) return { cls: "", arrow: "", label: "" };
    const step = Number(this._data?.options?.step) || 0.5;
    const diff = Math.round(target / step) - Math.round(now / step);
    if (diff === 0) return { cls: "", arrow: "", label: `the thermostat is already at ${num(now)} °C` };
    const up = diff > 0;
    const label = `${up ? "warmer" : "cooler"} than now, set ${num(target)} °C (the thermostat is at ${num(now)} °C)`;
    return {
      cls: up ? "warmer" : "cooler",
      label,
      arrow: `<ha-icon class="arrow" icon="${up ? "mdi:arrow-up" : "mdi:arrow-down"}" role="img" aria-label="${esc(label)}" title="${esc(label)}"></ha-icon>`,
    };
  }

  _figures(room, s) {
    const dir = this._direction(room, s);
    const g = s.suggestion;
    return `<div class="pair">
        <div><div class="label">Feels like</div><div class="big">${num(s.feels_like?.value)}<small> °C</small></div></div>
        <div class="sugg ${dir.cls}" ${dir.label ? `title="${esc(dir.label)}"` : ""}><div class="label">Suggested setpoint</div>
          <div class="big">${dir.arrow}${num(g?.setpoint)}<small> °C</small></div></div>
      </div>`;
  }

  _roomCard(room) {
    const s = room.state;
    const leak = room.leak ? `<ha-icon class="leakicon" icon="mdi:weather-windy" title="${esc(leakText(room.leak))}" aria-label="${esc(leakText(room.leak))}"></ha-icon>` : "";
    const head = `<div class="roomhead"><ha-icon class="areaicon" icon="${esc(this._roomIcon(room))}"></ha-icon><div class="roomname">${esc(room.name)}</div>${leak}${this._autoBadge(room)}</div>`;
    const open = `data-action="open" data-room="${esc(room.id)}" tabindex="0" role="button" aria-label="Open ${esc(room.name)}"`;
    if (room.mode === "off") return `<div class="card room off" ${open}>${head}<div class="meta">Off</div></div>`;
    if (!s) return `<div class="card room" ${open}>${head}<div class="meta">Waiting for its first step…</div></div>`;
    return `<div class="card room ${room.leak ? "leaky" : ""}" ${open}>
      ${head}
      ${this._figures(room, s)}
      ${room.mode !== "off" ? this._feelButtons(room) : ""}
    </div>`;
  }

  // "Auto" on the card, with what's holding it back if anything.
  _autoBadge(room) {
    if (room.mode !== "auto") return "";
    const a = room.auto || {};
    const paused = this._data?.pause?.paused;
    const hold = a.hold && new Date(a.hold.until) > new Date();
    const extra = a.stopped ? " · stopped" : paused ? " · paused" : hold ? " · holding" : "";
    const title = a.stopped ? "Auto stopped after writes failed: open the room to try again"
      : paused ? `Auto is paused${this._data?.pause?.reason ? `: ${this._data.pause.reason}` : ""}`
      : hold ? `Holding ${a.hold.why === "person" ? "a person's" : "another automation's"} change until ${hhmm(a.hold.until)}`
      : "Heat Habits sets this room's thermostat";
    return `<span class="badge auto ${a.stopped ? "bad" : paused || hold ? "quiet" : ""}" title="${esc(title)}"><ha-icon icon="mdi:thermostat-auto"></ha-icon>Auto${extra}</span>`;
  }

  // The plan's next change, or the hold in force, in one sentence.
  _nextLine(room) {
    const a = room.auto || {};
    if (room.mode === "auto" && a.hold && new Date(a.hold.until) > new Date()) {
      return `Holding ${a.hold.why === "person" ? "a change someone made" : "another automation's change"} (${num(a.hold.setpoint)} °C) until ${hhmm(a.hold.until)}, then follows the plan.`;
    }
    const n = room.next;
    if (!n) return room.mode === "auto" ? "No change planned in the next 12 hours." : "";
    const verb = room.mode === "auto" ? "sets" : "would set";
    return `Next: at ${hhmm(n.time)} it ${verb} ${num(n.setpoint)} °C${n.why ? ` (${esc(n.why)})` : ""}.`;
  }

  _roomDetail(d, room) {
    const s = room.state;
    const g = s?.suggestion;
    const f = s?.feels_like;
    const det = this._detail[room.id];
    const back = `<div class="detailhead"><button class="btn small" data-action="back" aria-label="Back to all rooms"><ha-icon icon="mdi:arrow-left"></ha-icon> All rooms</button></div>`;
    const settings = this._admin ? `<button class="btn small" data-action="room-settings" data-room="${esc(room.id)}"><ha-icon icon="mdi:cog-outline"></ha-icon> Room settings</button>` : "";
    const head = `<div class="roomhead"><ha-icon class="areaicon" icon="${esc(this._roomIcon(room))}"></ha-icon><div class="roomname big">${esc(room.name)}</div><span class="grow"></span>${this._modeSelect(room)}</div>
      ${settings ? `<div class="row roomtools">${settings}</div>` : ""}`;
    if (!s) return `${back}<div class="card">${head}<div class="meta">${room.mode === "off" ? "Off: learning nothing, showing nothing." : "Waiting for its first step…"}</div></div>`;
    const lessons = det?.data?.lessons || [];
    const reports = det?.data?.reports || [];
    const fit = det?.data?.fit;
    return `${back}
      ${room.auto?.stopped ? `<div class="card warn"><b>Auto stopped setting this thermostat</b> after three writes didn't work (${esc(room.auto.stopped_why || "")}).
        ${room.auto.retrying ? `<div class="meta">Trying again with the next write…</div>` : this._admin ? `<div class="row"><button class="btn small" data-action="retry" data-room="${esc(room.id)}">Try again</button></div>` : `<div class="meta">An administrator can try again from this page.</div>`}</div>` : ""}
      ${room.mode === "auto" && room.auto?.skip && !room.auto?.stopped ? `<div class="meta">Last write held back: ${esc(SKIP_TEXT[room.auto.skip.why] || room.auto.skip.why)}.</div>` : ""}
      <div class="card">${head}
        ${this._figures(room, s)}
        <div class="meta">Air ${num(s.temperature)} °C${this._direction(room, s).label ? ` · ${esc(this._direction(room, s).label)}` : ""} · updated ${esc(when(s.time))}</div>
        ${this._nextLine(room) ? `<div class="nextline"><ha-icon icon="mdi:clock-outline"></ha-icon> ${this._nextLine(room)}</div>` : ""}
        ${room.mode !== "off" ? this._feelButtons(room) : ""}
      </div>
      <div class="card graphcard">
        <h2 class="inline">The last day and the next 12 hours</h2>
        ${this._graphCard(room)}
      </div>
      <div class="twocol">
        <div class="card">
          <h2 class="inline">Why ${num(g?.setpoint)} °C</h2>
          ${g ? `<div class="explanation">${esc(g.explanation)}</div>
            <ul class="reasons">${g.reasons.map((r) => `<li>${esc(r)}</li>`).join("")}</ul>
            <div class="meta">Time slot: ${esc(g.slot)} · ${g.lessons} lesson${g.lessons === 1 ? "" : "s"} behind it · confidence ${num(100 * (g.confidence || 0), 0)} % · to feel like ${num(g.preferred_feels_like)} °C</div>` : `<div class="meta">No suggestion yet.</div>`}
          ${(s.notes || []).length ? `<div class="meta hint">${s.notes.map(esc).join("<br>")}</div>` : ""}
        </div>
        <div class="card">
          <h2 class="inline">Feels like ${num(f?.value)} °C</h2>
          ${f ? `<table class="plain">${f.parts.map((p) => `<tr><td>${esc(p.text)}</td><td class="num">${p.delta == null ? "" : `${signed(p.delta, 2)} K`}</td></tr>`).join("")}
            <tr><td><b>Correction to the air</b></td><td class="num"><b>${signed(f.correction, 2)} K</b></td></tr></table>
            <div class="meta">Sunshine from ${esc(SUN_LABEL[s.sun_source] || s.sun_source || "nothing")}.</div>` : `<div class="meta">No room temperature now.</div>`}
        </div>
        <div class="card">
          <h2 class="inline">Thermometers</h2>
          <table class="plain"><tr><th>Sensor</th><th class="num">Reads</th><th class="num">Bias</th><th class="num">Weight</th></tr>
          ${s.sources.map((x) => `<tr title="${esc(x.reason)}"><td>${esc(this._name(x.entity_id))}<div class="meta">${esc(x.reason)}</div></td><td class="num">${num(x.reading)}</td><td class="num">${signed(x.bias)}</td><td class="num">${num(100 * (x.weight || 0), 0)} %</td></tr>`).join("")}</table>
        </div>
        <div class="card ${room.leak ? "leaky" : ""}">
          <h2 class="inline">Heating</h2>
          ${room.leak ? `<div class="leakline"><ha-icon icon="mdi:weather-windy"></ha-icon> ${esc(leakText(room.leak))}</div>` : ""}
          <div><b>${esc(EFFECT_LABEL[s.heating_effect] || s.heating_effect)}</b>: ${esc(EFFECT_HELP[s.heating_effect] || "")}</div>
          ${fit ? `<div class="meta">${esc(fit.reason || "")}${fit.days_used != null ? ` · ${num(fit.days_used)} days used` : ""}${fit.lag_minutes != null ? ` · responds after ${fit.lag_minutes} min` : ""}${fit.r2 != null ? ` · fit R² ${num(fit.r2, 2)}` : ""}</div>` : ""}
          <div class="meta">Heat-up rate: ${s.heat_up_rate == null ? "not known yet" : `${signed(s.heat_up_rate, 2)} K/h with the heating on`} · Time to temperature: ${s.time_to_temperature == null ? "not known yet" : `${s.time_to_temperature} min`}</div>
          <div class="meta">Agreement: ${s.agreement == null ? `not yet (${s.agreement_n} of the 10 changes it needs in 14 days)` : `${num(s.agreement, 0)} % of ${s.agreement_n} changes`}</div>
        </div>
      </div>
      <div class="card">
        <h2 class="inline">What it learnt</h2>
        ${det?.loading ? `<div class="meta">Loading…</div>` : ""}
        ${det?.error ? `<div class="warntext">${esc(det.error)}</div>` : ""}
        ${det?.data ? (lessons.length ? `<ul class="activity">${lessons.map((x) => `<li>${this._entry(x.who, x.time, x.what || x.text)}</li>`).join("")}</ul>
          ${det.data.lesson_count > lessons.length ? `<div class="meta">The last ${lessons.length} of ${det.data.lesson_count}.</div>` : ""}` : `<div class="meta">No lessons yet. Every change at the thermostat or in the app is one.</div>`) : ""}
        <h3>Reports</h3>
        ${det?.data ? (reports.length ? `<ul class="activity">${reports.map((r) => `<li>${this._entry(r.who, r.made_at, r.what || r.text)}</li>`).join("")}</ul>` : `<div class="meta">None yet.</div>`) : ""}
      </div>
      ${s.sun_source === "open_meteo" ? `<p class="explain credit">Sunshine: ${esc(d.sunshine.credit)}.</p>` : ""}`;
  }

  // "Oli · Sun 19:20 · too cold"
  _entry(who, iso, what) {
    return `<b>${esc(who || "Someone")}</b> · <span class="t">${esc(stamp(iso))}</span> · ${esc(what)}`;
  }

  // Auto asks for a confirmation until the room's suggestions have matched what people set.
  async _setMode(roomId, mode) {
    try {
      await this._hass.callWS({ type: "heat_habits/set_mode", room_id: roomId, mode });
    } catch (err) {
      if (err.code === "auto_needs_confirmation" && confirm(AUTO_CONFIRM)) {
        await this._ws({ type: "heat_habits/set_mode", room_id: roomId, mode, confirm: true }, "Auto is on for this room.");
        return;
      }
      this._notice = err.code === "auto_needs_confirmation" ? null : { text: ERRORS[err.code] || err.message || String(err), bad: true };
    }
    this._render();
  }

  async _loadDetail(roomId, quiet) {
    if (!quiet) this._detail[roomId] = { loading: true };
    try {
      const [data, graph] = await Promise.all([
        this._hass.callWS({ type: "heat_habits/room_detail", room_id: roomId }),
        this._hass.callWS({ type: "heat_habits/day_graph", room_id: roomId }).catch(() => null),
      ]);
      this._detail[roomId] = { data, graph };
    } catch (err) {
      this._detail[roomId] = { error: ERRORS[err.code] || err.message || String(err) };
    }
    if (!this._editing()) this._render();
  }

  _graphCard(room) {
    const g = this._detail[room.id]?.graph;
    if (!g) return `<div class="meta">${this._detail[room.id]?.loading ? "Loading…" : "No graph yet."}</div>`;
    // Drawn at the card's real width, so its text stays readable at 360 px.
    const box = this.shadowRoot.querySelector(".graphbox");
    const width = Math.max(260, Math.min(1100, box?.clientWidth || (this.clientWidth || 700) - 64));
    this._graphWidth = width;
    return `<div class="graphbox">${dayGraph(g, width)}</div>${GRAPH_LEGEND}
      ${g.plan?.default ? `<div class="meta">The room's heating isn't learnt well enough yet to plan exactly: the plan starts the heating a usual lead time early.</div>` : ""}
      ${!g.plan ? `<div class="meta">No current plan to show ahead.</div>` : ""}`;
  }

  // ---- settings ----

  _settings(d) {
    if (this._hubDraft) return this._hubForm(d);
    if (this._roomDraft) return this._roomForm(d);
    const hub = d.hub;
    const o = d.options;
    const taken = new Set(d.rooms.map((r) => r.id));
    const free = Object.values(this._hass.areas || {}).filter((a) => !taken.has(a.area_id)).sort((a, b) => a.name.localeCompare(b.name));
    const pause = d.pause || {};
    return `
      <div class="card ${pause.paused ? "notice" : ""}"><div class="row spread"><div><b>Auto ${pause.paused ? "is paused" : "is on where a room is set to Auto"}</b>${pause.reason ? `<div class="meta">${esc(pause.reason)}</div>` : ""}</div>
        <button class="btn small" data-action="pause" data-on="${pause.on ? "0" : "1"}">${pause.on ? "Resume Auto" : "Pause Auto"}</button></div></div>
      <h2>Rooms</h2>
      <div class="card">
        ${d.rooms.length ? `<table class="plain">${d.rooms.map((r) => `<tr><td><b>${esc(r.name)}</b><div class="meta">${esc(this._name(r.config.climate))} · ${(r.config.temperature_sources || []).length} more thermometer${(r.config.temperature_sources || []).length === 1 ? "" : "s"} · ${esc(windowsText(r.config.windows))} · ${esc((HEATING_TYPE.find(([k]) => k === r.config.heating_type) || [, r.config.heating_type])[1])} · ${esc(MODE_LABEL[r.mode] || "")}</div></td>
          <td class="actions"><button class="btn tiny" data-action="edit-room" data-room="${esc(r.id)}">Change</button> <button class="btn tiny danger" data-action="remove-room" data-room="${esc(r.id)}">Remove</button></td></tr>`).join("")}</table>` : `<div class="meta">No rooms yet.</div>`}
        <div class="row">
          <label class="inline">Add the area <select data-action="pick-area"><option value="">Choose an area…</option>${free.map((a) => `<option value="${esc(a.area_id)}">${esc(a.name)}</option>`).join("")}</select></label>
        </div>
        <p class="explain">One room per area. Its thermostat and thermometers are found from the area.</p>
      </div>
      <h2>The house</h2>
      <div class="card settings-summary">
        <div>Outdoor temperature: <b>${esc(this._name(hub.outdoor))}</b></div>
        <div>Weather: ${hub.weather ? esc(this._name(hub.weather)) : "<span class='muted'>none</span>"}</div>
        <div>Heating flow temperature: ${hub.flow_temperature ? esc(this._name(hub.flow_temperature)) : "<span class='muted'>none</span>"}</div>
        <div>Price advice: ${hub.price_advice ? esc(this._name(hub.price_advice)) : "<span class='muted'>none</span>"}</div>
        <div>Suggestions between <b>${num(o.clamp_min)}</b> and <b>${num(o.clamp_max)} °C</b>, in steps of <b>${esc(o.step)} K</b></div>
        <div>Sunshine from Open-Meteo: <b>${o.open_meteo ? "on" : "off"}</b>${o.open_meteo ? this._sunState(d.sunshine) : ""}</div>
        <div>Pause Auto while: ${o.pause_while_entity ? `<b>${esc(this._name(o.pause_while_entity))}</b> is ${esc((o.pause_while_states || []).join(" or "))}` : "<span class='muted'>not set</span>"}</div>
        <div class="row"><button class="btn small" data-action="edit-hub">Change</button></div>
      </div>
      <p class="explain">Settings are only shown to administrators. Everyone who can open this page can see the rooms, say how one feels and set a room's mode. The same settings are on the Heat Habits entry under Settings → Devices &amp; services.</p>`;
  }

  _sunState(sun) {
    if (sun.error) return ` <span class="warntext">(couldn't reach it${sun.fetched_at ? `; data from ${esc(when(sun.fetched_at))} kept` : ""})</span>`;
    return sun.fetched_at ? ` <span class="muted">(last fetched ${esc(when(sun.fetched_at))})</span>` : "";
  }

  // An entity picker: chosen chips plus a search list (Room Routines' style).
  _picker(draft, key) {
    const spec = PICKERS[key];
    const value = draft[key];
    const chosen = spec.multi ? value || [] : value ? [value] : [];
    return `<fieldset class="picker"><legend>${esc(spec.label)}</legend>
      <span class="help">${esc(spec.help)}</span>
      <div class="chips">${chosen.map((e) => `<span class="chip sel">${esc(this._name(e))} <button class="x" data-pick-remove="${esc(key)}" data-entity="${esc(e)}" aria-label="Remove ${esc(this._name(e))}">×</button></span>`).join("") || `<span class="meta">None chosen</span>`}</div>
      ${spec.multi || !value ? `<input type="search" placeholder="Search…" value="${esc(draft.search[key] || "")}" data-pick-search="${esc(key)}">
      <div class="options" data-options="${esc(key)}">${this._pickerOptions(draft, key)}</div>` : ""}
    </fieldset>`;
  }

  _pickerOptions(draft, key) {
    const spec = PICKERS[key];
    const value = draft[key];
    const chosen = spec.multi ? value || [] : value ? [value] : [];
    const query = (draft.search[key] || "").toLowerCase();
    const area = draft.area_id;
    const inArea = (e) => area && this._areaOf(e) === area;
    const fits = (e) => {
      if (spec.domains && !spec.domains.includes(e.split(".")[0])) return false;
      if (!spec.classes) return true;
      return spec.classes.includes(this._hass.states[e]?.attributes?.device_class);
    };
    const matches = Object.keys(this._hass.states)
      .filter((e) => fits(e) && !chosen.includes(e))
      .filter((e) => (query ? (this._name(e) + " " + e).toLowerCase().includes(query) : !area || inArea(e)))
      .sort((a, b) => (inArea(b) ? 1 : 0) - (inArea(a) ? 1 : 0) || this._name(a).localeCompare(this._name(b)))
      .slice(0, 30);
    const empty = query ? "Nothing matches." : area ? "Nothing else in this area. Search to find more." : "Search to find one.";
    return matches.map((e) => `<button class="option" data-pick-add="${esc(key)}" data-entity="${esc(e)}">${esc(this._name(e))} <small>${esc(e)}${inArea(e) ? " · in this area" : ""}</small></button>`).join("") || `<span class="meta">${empty}</span>`;
  }

  _hubForm(d) {
    const h = this._hubDraft;
    const n = (key, label, unit, step) => `<label>${label}<span class="inputunit"><input type="number" step="${step}" value="${esc(h[key])}" data-hub-field="${key}"> ${unit}</span></label>`;
    return `
      <div class="detailhead"><button class="btn small" data-action="hub-cancel"><ha-icon icon="mdi:arrow-left"></ha-icon> Back</button></div>
      <div class="card form">
        <h2 class="inline">The house</h2>
        ${this._picker(h, "outdoor")}
        ${this._picker(h, "weather")}
        ${this._picker(h, "flow_temperature")}
        ${this._picker(h, "price_advice")}
        ${this._picker(h, "pause_while_entity")}
        ${h.pause_while_entity ? `<label>…is in one of these states <input type="text" value="${esc(h.pause_while_states)}" data-hub-field="pause_while_states" placeholder="away, vacation">
          <span class="help">Separate states with commas. Now: ${esc(this._hass.states[h.pause_while_entity]?.state ?? "unknown")}.</span></label>` : ""}
        <div class="twocol">
          ${n("clamp_min", "Lowest setpoint", "°C", 0.5)}
          ${n("clamp_max", "Highest setpoint", "°C", 0.5)}
          ${n("step", "Step", "K", 0.1)}
        </div>
        <span class="help">Suggestions stay within the limits and are rounded to the step, like the thermostat's own buttons.</span>
        <fieldset><legend>Sunshine</legend>
          <label class="inline"><input type="checkbox" data-hub-field="open_meteo" ${h.open_meteo ? "checked" : ""}> Use Open-Meteo for sunshine</label>
          <span class="help">How much sun reaches each room's windows, hour by hour. To get it, your home's approximate location (rounded to about 1 km) is sent to Open-Meteo about once an hour. Free, no account. Off: rooms use a light sensor or the weather's cloud cover instead. ${esc(d.sunshine.credit)}.</span>
        </fieldset>
        <div class="row">
          <button class="btn primary" data-action="hub-save" ${this._busy ? "disabled" : ""}>Save</button>
          <button class="btn" data-action="hub-cancel">Cancel</button>
        </div>
        <p class="explain">Saving restarts Heat Habits for a moment; nothing it learnt is lost.</p>
      </div>`;
  }

  _roomForm(d) {
    const r = this._roomDraft;
    const areas = Object.values(this._hass.areas || {}).filter((a) => a.area_id !== r.area_id).sort((a, b) => a.name.localeCompare(b.name));
    const climates = [...new Set([...(r.climates || []), r.climate].filter(Boolean))];
    const sel = (key, list, label, help) => `<label>${label}<select data-room-field="${key}">${options(list, r[key])}</select>${help ? `<span class="help">${esc(help)}</span>` : ""}</label>`;
    return `
      <div class="detailhead"><button class="btn small" data-action="room-cancel"><ha-icon icon="mdi:arrow-left"></ha-icon> Back</button></div>
      <div class="card form">
        <h2 class="inline">${r.new ? `Add ${esc(r.name)}` : `Change ${esc(r.name)}`}</h2>
        ${r.error ? `<div class="warntext">${esc(r.error)}</div>` : ""}
        <label>Thermostat <select data-room-field="climate">${climates.length ? "" : `<option value="">No thermostat in this area</option>`}${climates.map((c) => `<option value="${esc(c)}" ${c === r.climate ? "selected" : ""}>${esc(this._name(c))}</option>`).join("")}</select>
          <span class="help">The room's real thermostat. Heat Habits only reads it.</span></label>
        ${sel("thermostat_sensor", THERMOSTAT_SENSOR, "Thermostat measures", "The floor: the thermostat regulates on a floor probe, so its reading is not the air.")}
        ${this._picker(r, "temperature_sources")}
        ${this._picker(r, "reference_sensor")}
        <div class="twocol">
          <div>${this._picker(r, "humidity")}</div>
          <div>${this._picker(r, "lux")}</div>
          <div>${this._picker(r, "floor_probe")}</div>
          <div>${this._picker(r, "heating_state")}</div>
          <div>${this._picker(r, "occupancy")}</div>
          <div>${this._picker(r, "covers")}</div>
        </div>
        <fieldset><legend>Shares air with</legend>
          <span class="help">Optional. Open-plan areas or halls whose warmth reaches this room.</span>
          <div class="roomticks">${areas.map((a) => `<label class="inline"><input type="checkbox" data-neighbour="${esc(a.area_id)}" ${r.neighbours.includes(a.area_id) ? "checked" : ""}> ${esc(a.name)}</label>`).join("") || `<span class="meta">No other areas.</span>`}</div>
        </fieldset>
        <fieldset><legend>Windows</legend>
          <span class="help">One row per wall with windows: the way it faces and how much glass it has. A corner room has two. Lots of glass feels colder on a frosty day; sun through it feels warm.</span>
          ${r.windows.map((w, i) => `<div class="windowrow">
            <select data-window="${i}" data-field="direction" aria-label="Faces">${options(DIRECTIONS, w.direction)}</select>
            <select data-window="${i}" data-field="glass" aria-label="Glass">${options(GLASS, w.glass)}</select>
            <button class="btn tiny danger" data-action="remove-window" data-index="${i}" aria-label="Remove this wall">Remove</button>
          </div>`).join("") || `<div class="meta">No windows to speak of.</div>`}
          ${r.windows.length < DIRECTIONS.length ? `<div class="row"><button class="btn tiny" data-action="add-window">Add a wall with windows</button></div>` : ""}
        </fieldset>
        <div class="twocol">
          ${sel("heating_type", HEATING_TYPE, "Heating", "A screed floor is slow, radiators are quick.")}
          ${sel("room_type", ROOM_TYPE, "Room type", "In a bathroom the floor counts more.")}
        </div>
        <div class="row">
          <button class="btn primary" data-action="room-save" ${this._busy || !climates.length ? "disabled" : ""}>${r.new ? "Add the room" : "Save"}</button>
          <button class="btn" data-action="room-cancel">Cancel</button>
        </div>
        <p class="explain">Saving restarts Heat Habits for a moment; nothing it learnt is lost. ${r.new ? "A new room starts in Suggest and learns from the history Home Assistant kept." : ""}</p>
      </div>`;
  }

  _startHubDraft(d) {
    this._hubDraft = { ...d.hub, ...d.options, pause_while_states: (d.options.pause_while_states || []).join(", "), search: {} };
  }

  async _startRoomDraft(d, areaId) {
    const room = d.rooms.find((r) => r.id === areaId);
    if (room) {
      const c = room.config;
      this._roomDraft = {
        new: false, area_id: areaId, name: room.name, search: {}, climates: [c.climate],
        ...ROOM_EMPTY, ...JSON.parse(JSON.stringify(c)),
      };
      this._roomDraft.windows = (c.windows || []).map((w) => ({ ...w }));
      this._render();
      return;
    }
    const defaults = await this._ws({ type: "heat_habits/room_defaults", area_id: areaId });
    if (!defaults) return;
    if (defaults.taken) {
      this._notice = { text: ERRORS.already_configured, bad: true };
      this._render();
      return;
    }
    this._roomDraft = {
      ...ROOM_EMPTY, new: true, area_id: areaId, name: defaults.area_name || this._areaName(areaId), search: {},
      climates: defaults.climates, climate: defaults.climates[0] || "",
      temperature_sources: [...defaults.temperature_sources], floor_probe: defaults.floor_probe,
      error: defaults.climates.length ? null : ERRORS.no_climate,
    };
    this._render();
  }

  _roomPayload(r) {
    const out = {};
    for (const key of Object.keys(ROOM_EMPTY)) out[key] = r[key] ?? ROOM_EMPTY[key];
    out.windows = (r.windows || []).map((w) => [w.direction, w.glass]);
    return out;
  }

  // ---- events ----

  _onClick(ev) {
    const t = ev.target.closest("[data-tab],[data-action],[data-pick-add],[data-pick-remove]");
    if (!t) return;
    if (t.tagName === "SELECT" || t.tagName === "INPUT") return; // handled on change
    const d = this._data;
    if (t.dataset.tab) {
      ev.preventDefault();
      this._returnTo = null;
      this._roomDraft = this._tab === t.dataset.tab ? this._roomDraft : null;
      this._tab = t.dataset.tab;
      savePref("tab", this._tab);
      this._roomId = null;
      this._render();
      return;
    }
    const draft = this._roomDraft || this._hubDraft;
    if (t.dataset.pickAdd && draft) {
      const key = t.dataset.pickAdd;
      if (PICKERS[key].multi) draft[key] = [...(draft[key] || []), t.dataset.entity];
      else draft[key] = t.dataset.entity;
      draft.search[key] = "";
      this._render();
      return;
    }
    if (t.dataset.pickRemove && draft) {
      const key = t.dataset.pickRemove;
      if (PICKERS[key].multi) draft[key] = (draft[key] || []).filter((e) => e !== t.dataset.entity);
      else draft[key] = null;
      this._render();
      return;
    }
    const room = t.dataset.room;
    switch (t.dataset.action) {
      case "reload":
        location.reload();
        break;
      case "dismiss":
        this._notice = null;
        this._render();
        break;
      case "open":
        if (ev.target.closest("button, select")) return;
        this._roomId = room;
        this._loadDetail(room);
        this._render();
        break;
      case "back":
        this._roomId = null;
        this._render();
        break;
      case "feel": {
        ev.stopPropagation();
        const feeling = t.dataset.feeling;
        const name = d.rooms.find((r) => r.id === room)?.name || room;
        this._ws({ type: "heat_habits/report", room_id: room, feeling }, `Noted: ${name} feels ${FEELING_LABEL[feeling].toLowerCase()}. The suggestion takes it into account now.`).then(() => {
          if (this._roomId === room) this._loadDetail(room, true);
        });
        break;
      }
      case "edit-hub":
        this._startHubDraft(d);
        this._render();
        break;
      case "hub-cancel":
        this._hubDraft = null;
        this._render();
        break;
      case "hub-save": {
        const h = this._hubDraft;
        const msg = {
          type: "heat_habits/save_hub",
          hub: { outdoor: h.outdoor || "", weather: h.weather || null, flow_temperature: h.flow_temperature || null, price_advice: h.price_advice || null },
          options: {
            clamp_min: Number(h.clamp_min), clamp_max: Number(h.clamp_max), step: Number(h.step), open_meteo: !!h.open_meteo,
            pause_while_entity: h.pause_while_entity || null,
            pause_while_states: String(h.pause_while_states || "").split(",").map((x) => x.trim()).filter(Boolean),
          },
        };
        this._ws(msg, "Saved. Heat Habits restarts with the new settings.").then((ok) => {
          if (ok) { this._hubDraft = null; this._render(); }
        });
        break;
      }
      case "edit-room":
        this._startRoomDraft(d, room);
        break;
      case "remove-room": {
        const name = d.rooms.find((r) => r.id === room)?.name || room;
        if (!confirm(`Remove ${name}? What Heat Habits learnt about it is deleted.`)) return;
        this._ws({ type: "heat_habits/remove_room", room_id: room }, `${name} removed.`);
        break;
      }
      case "add-window": {
        const r = this._roomDraft;
        const used = new Set(r.windows.map((w) => w.direction));
        const next = DIRECTIONS.map(([k]) => k).find((k) => !used.has(k)) || "s";
        r.windows.push({ direction: next, glass: "medium" });
        this._render();
        break;
      }
      case "remove-window":
        this._roomDraft.windows.splice(Number(t.dataset.index), 1);
        this._render();
        break;
      case "pause":
        this._ws({ type: "heat_habits/set_pause", on: t.dataset.on === "1" }, t.dataset.on === "1" ? "Auto is paused: no thermostat is changed." : "Auto resumes.");
        break;
      case "retry":
        this._ws({ type: "heat_habits/retry_writes", room_id: room }, "Trying again with the next write.");
        break;
      case "room-settings":
        // Open this room's editor; Cancel or Save comes back here.
        this._returnTo = room;
        this._tab = "settings";
        this._startRoomDraft(d, room);
        break;
      case "room-cancel":
        this._roomDraft = null;
        this._backToRoom();
        this._render();
        break;
      case "room-save": {
        const r = this._roomDraft;
        this._ws({ type: "heat_habits/save_room", area_id: r.area_id, new: r.new, room: this._roomPayload(r) },
          r.new ? `${r.name} added. It learns from the history Home Assistant kept.` : `${r.name} saved.`).then((ok) => {
          if (ok) { this._roomDraft = null; this._backToRoom(); this._render(); }
        });
        break;
      }
    }
  }

  // After the room editor was opened from a room's detail: back to that detail.
  _backToRoom() {
    const room = this._returnTo;
    this._returnTo = null;
    if (!room) return;
    this._tab = "rooms";
    this._roomId = room;
    this._loadDetail(room, true);
  }

  _onChange(ev) {
    const t = ev.target;
    const d = this._data;
    if (t.dataset.action === "mode") {
      this._setMode(t.dataset.room, t.value);
      return;
    }
    if (t.dataset.action === "pick-area") {
      if (t.value) this._startRoomDraft(d, t.value);
      return;
    }
    if (t.dataset.hubField && this._hubDraft) {
      this._hubDraft[t.dataset.hubField] = t.type === "checkbox" ? t.checked : t.value;
      return;
    }
    if (t.dataset.roomField && this._roomDraft) {
      this._roomDraft[t.dataset.roomField] = t.value;
      return;
    }
    if (t.dataset.window !== undefined && this._roomDraft) {
      this._roomDraft.windows[Number(t.dataset.window)][t.dataset.field] = t.value;
      return;
    }
    if (t.dataset.neighbour && this._roomDraft) {
      const r = this._roomDraft;
      r.neighbours = t.checked ? [...new Set([...r.neighbours, t.dataset.neighbour])] : r.neighbours.filter((a) => a !== t.dataset.neighbour);
    }
  }

  _onInput(ev) {
    const t = ev.target;
    const key = t.dataset.pickSearch;
    const draft = this._roomDraft || this._hubDraft;
    if (!key || !draft) return;
    draft.search[key] = t.value;
    const box = this.shadowRoot.querySelector(`[data-options="${key}"]`);
    if (box) box.innerHTML = this._pickerOptions(draft, key);
  }
}

const STYLES = `
  :host { display:block; background: var(--primary-background-color); min-height:100vh; color: var(--primary-text-color); font-family: var(--paper-font-body1_-_font-family, Roboto, sans-serif); }
  .toolbar { display:flex; align-items:center; gap:12px; height:56px; padding:0 8px; background: var(--app-header-background-color, var(--primary-color)); color: var(--app-header-text-color, #fff); }
  .toolbar .title { font-size:20px; flex:1; }
  .tabs { display:flex; gap:4px; padding:8px 16px 0; border-bottom:1px solid var(--divider-color); background: var(--card-background-color); }
  .tab { font:inherit; font-size:14px; background:none; border:none; border-bottom:2px solid transparent; padding:8px 12px; cursor:pointer; color: var(--secondary-text-color); }
  .tab.on { color: var(--primary-color); border-bottom-color: var(--primary-color); }
  .content { padding:16px; max-width:1200px; margin:0 auto; }
  h2 { font-size:16px; font-weight:500; margin:20px 0 8px; }
  h2.inline { margin-top:0; }
  h3 { font-size:14px; font-weight:500; margin:16px 0 4px; }
  a { color: var(--primary-color); }
  .card { background: var(--card-background-color); border-radius: var(--ha-card-border-radius, 12px); box-shadow: var(--ha-card-box-shadow, none); border:1px solid var(--divider-color); padding:16px; margin-bottom:12px; }
  .card.warn { border-color: var(--error-color, #db4437); }
  .card.notice { border-color: var(--primary-color); display:flex; align-items:center; justify-content:space-between; gap:12px; }
  .grid { display:grid; grid-template-columns: repeat(auto-fill, minmax(min(280px, 100%), 1fr)); gap:12px; }
  .grid .card { margin:0; }
  .twocol { display:grid; grid-template-columns: repeat(auto-fill, minmax(min(320px, 100%), 1fr)); gap:0 12px; }
  .twocol > * { min-width:0; }
  .room[data-action="open"] { cursor:pointer; }
  .room[data-action="open"]:hover, .room[data-action="open"]:focus-visible { border-color: var(--primary-color); outline:none; }
  .room.off { opacity:.75; }
  h2.floor { display:flex; align-items:center; gap:8px; margin:20px 0 10px; color: var(--secondary-text-color); }
  h2.floor:first-of-type { margin-top:4px; }
  h2.floor ha-icon { --mdc-icon-size:20px; }
  .roomhead { display:flex; align-items:center; gap:10px; margin-bottom:10px; }
  .roomhead .grow { flex:1; }
  .areaicon { --mdc-icon-size:24px; color: var(--secondary-text-color); flex:none; }
  .pair { display:grid; grid-template-columns: repeat(2, minmax(0,1fr)); gap:8px; }
  .sugg.warmer .big, .sugg.warmer .arrow { color: var(--state-climate-heat-color, #ff8100); }
  .sugg.cooler .big, .sugg.cooler .arrow { color: var(--state-climate-cool-color, #2b9af9); }
  .arrow { --mdc-icon-size:26px; vertical-align:-3px; margin-right:2px; }
  .feellabel { font-size:13px; color: var(--secondary-text-color); margin-right:2px; }
  .roomname { font-size:18px; font-weight:500; }
  .roomname.big { font-size:22px; }
  .label { font-size:12px; color: var(--secondary-text-color); }
  .big { font-size:28px; font-weight:400; font-variant-numeric: tabular-nums; white-space:nowrap; }
  .big small { font-size:14px; color: var(--secondary-text-color); }
  .big.accent { color: var(--primary-color); }
  .explanation { font-size:14px; line-height:1.45; margin:6px 0; }
  .reasons { margin:6px 0; padding-left:20px; font-size:14px; line-height:1.45; }
  .meta { color: var(--secondary-text-color); font-size:13px; margin-top:4px; }
  .meta.hint { color: var(--warning-color, #ffa600); }
  .chips { display:flex; flex-wrap:wrap; gap:6px; margin-top:8px; }
  .chip { display:inline-flex; align-items:center; gap:4px; font-size:12.5px; padding:3px 9px; border-radius:12px; background: var(--secondary-background-color); max-width:100%; overflow-wrap:anywhere; }
  .chip ha-icon { --mdc-icon-size:16px; color: var(--secondary-text-color); }
  .chip.sel { font-size:13px; }
  .chip .x { font:inherit; background:none; border:none; cursor:pointer; color: var(--secondary-text-color); padding:0 2px; }
  .feelrow { display:flex; flex-wrap:wrap; align-items:center; gap:8px; margin-top:14px; }
  .feelbtns { display:inline-flex; flex-wrap:nowrap; gap:8px; }
  .btn.feel { white-space: nowrap; }
  .btn.feel-too_cold { border-color: var(--state-climate-cool-color, #2b9af9); color: var(--state-climate-cool-color, #2b9af9); }
  .btn.feel-too_warm { border-color: var(--state-climate-heat-color, #ff8100); color: var(--state-climate-heat-color, #ff8100); }
  .pill { font:inherit; font-size:12px; border-radius:12px; padding:3px 8px; border:1px solid var(--divider-color); background: var(--secondary-background-color); color: var(--primary-text-color); }
  .pill.mode-auto { background: color-mix(in srgb, var(--primary-color) 22%, var(--card-background-color)); border-color: var(--primary-color); }
  .row.spread { justify-content:space-between; margin-top:0; }
  .pill.mode-suggest { background: color-mix(in srgb, var(--success-color, #43a047) 20%, var(--card-background-color)); border-color: var(--success-color, #43a047); }
  .pill.mode-off { opacity:.7; }
  table { border-collapse:collapse; width:100%; font-size:14px; }
  th, td { text-align:left; padding:6px 8px; border-bottom:1px solid var(--divider-color); vertical-align:top; }
  th { font-weight:500; color: var(--secondary-text-color); white-space:nowrap; }
  td.num, th.num { text-align:right; font-variant-numeric: tabular-nums; white-space:nowrap; }
  td.actions { white-space:nowrap; text-align:right; }
  .activity { list-style:none; padding:0; margin:8px 0 0; font-size:13px; max-height:360px; overflow:auto; }
  .activity li { padding:4px 0; border-bottom:1px solid var(--divider-color); }
  .activity .t { font-variant-numeric: tabular-nums; color: var(--secondary-text-color); }
  .roomtools { margin-top:0; margin-bottom:8px; }
  .badge { display:inline-flex; align-items:center; gap:3px; font-size:12px; font-weight:500; padding:2px 8px; border-radius:10px; background: color-mix(in srgb, var(--primary-color) 18%, var(--card-background-color)); color: var(--primary-color); white-space:nowrap; margin-left:auto; }
  .badge ha-icon { --mdc-icon-size:15px; }
  .badge.quiet { background: var(--secondary-background-color); color: var(--secondary-text-color); }
  .badge.bad { background: color-mix(in srgb, var(--error-color, #db4437) 15%, var(--card-background-color)); color: var(--error-color, #db4437); }
  .card.leaky { border-color: var(--warning-color, #ffa600); }
  .leakicon { --mdc-icon-size:18px; color: var(--warning-color, #ffa600); flex:none; }
  .leakline { display:flex; gap:6px; align-items:flex-start; color: var(--warning-color, #ffa600); font-size:14px; margin-bottom:6px; }
  .leakline ha-icon { --mdc-icon-size:18px; flex:none; }
  .nextline { display:flex; gap:6px; align-items:flex-start; font-size:14px; margin-top:8px; }
  .nextline ha-icon { --mdc-icon-size:18px; color: var(--secondary-text-color); flex:none; }
  .graphbox { width:100%; overflow:hidden; }
  .daygraph { display:block; max-width:100%; height:auto; }
  .legend { display:flex; flex-wrap:wrap; gap:4px 14px; font-size:12px; color: var(--secondary-text-color); margin-top:6px; }
  .legend span { display:inline-flex; align-items:center; gap:5px; }
  .legend .ln { display:inline-block; width:18px; border-top:2px solid; }
  .legend .ln.dash { border-top-style:dashed; }
  .bandsw { display:inline-block; width:18px; height:10px; background: color-mix(in srgb, var(--primary-color) 14%, transparent); border:1px solid color-mix(in srgb, var(--primary-color) 40%, transparent); }
  .detailhead { margin-bottom:12px; }
  .explain { color: var(--secondary-text-color); font-size:13px; line-height:1.45; }
  .credit { margin-top:16px; }
  .warntext { color: var(--warning-color, #ffa600); }
  .muted { color: var(--secondary-text-color); }
  .settings-summary > div { margin:4px 0; font-size:14px; }
  label { display:flex; flex-direction:column; gap:4px; font-size:14px; margin-bottom:12px; }
  label.inline { flex-direction:row; align-items:center; gap:6px; margin:0 12px 6px 0; display:inline-flex; }
  .help { color: var(--secondary-text-color); font-size:12px; }
  input[type=text], input[type=number], input[type=search], select { font:inherit; font-size:14px; padding:8px; border-radius:6px; border:1px solid var(--divider-color); background: var(--card-background-color); color: var(--primary-text-color); }
  input[type=number] { width:110px; }
  .inputunit { display:flex; align-items:center; gap:6px; }
  /* min-width:0: a fieldset is min-content wide by default, so one long entity id would widen it past its grid cell. */
  fieldset { border:1px solid var(--divider-color); border-radius:8px; padding:8px 12px 12px; margin:0 0 12px; min-width:0; box-sizing:border-box; }
  legend { font-size:14px; padding:0 4px; }
  .picker input[type=search] { width:100%; box-sizing:border-box; margin-top:8px; }
  .options { display:flex; flex-direction:column; max-height:200px; overflow-y:auto; overflow-x:hidden; overscroll-behavior:contain; margin-top:6px; }
  .option { font:inherit; text-align:left; background:none; border:none; border-bottom:1px solid var(--divider-color); padding:6px 4px; cursor:pointer; color: var(--primary-text-color); flex:none; overflow-wrap:anywhere; }
  .option:hover, .option:focus-visible { background: var(--secondary-background-color); }
  .option small { color: var(--secondary-text-color); }
  .windowrow { display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin-top:8px; }
  .roomticks { display:flex; flex-wrap:wrap; gap:4px 12px; }
  .row { display:flex; gap:8px; align-items:center; margin-top:12px; flex-wrap:wrap; }
  .btn { font:inherit; font-size:14px; padding:8px 16px; border-radius:8px; border:1px solid var(--primary-color); background:none; color: var(--primary-color); cursor:pointer; display:inline-flex; align-items:center; gap:4px; }
  .btn:disabled { opacity:.5; cursor:wait; }
  .btn.small { padding:5px 12px; font-size:13px; }
  .btn.tiny { padding:2px 8px; font-size:12px; border-radius:6px; }
  .btn.primary { background: var(--primary-color); color: var(--text-primary-color, #fff); }
  .btn.danger { border-color: var(--error-color, #db4437); color: var(--error-color, #db4437); }
  .btn ha-icon { --mdc-icon-size:18px; }
  @media (max-width: 600px) {
    .content { padding:8px; }
    .big { font-size:22px; }
  }
`;

// A tab still open during an update can load the new file next to the old one.
if (!customElements.get("heat-habits-panel")) customElements.define("heat-habits-panel", HeatHabitsPanel);
