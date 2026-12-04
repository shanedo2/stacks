// Faithful port of app/events.py (initial_state, apply, reduce).
// Events store deltas, never totals. Undo is a compensating event; replay skips both.

export const EVENT_TYPES = new Set([
  "game_started", "life_delta", "poison_delta", "commander_damage", "commander_cast",
  "commander_tax_reset", "turn_pass", "monarch", "initiative", "storm_delta",
  "elimination", "game_end", "note", "undo",
]);

export function initialState() {
  return {
    started: false,
    starting_life: 40,
    seats: [],
    life: {},
    poison: {},
    cmd_damage: {},
    tax: {},
    casts: {},
    eliminated: {},
    turn: 0,
    active_seat: null,
    monarch: null,
    initiative: null,
    storm: 0,
    winner: null,
    ended: false,
  };
}

function S(seat) { return String(seat); }            // Python _s()
function I(x) { return Math.trunc(Number(x)); }      // Python int()
function has(p, k) { return Object.prototype.hasOwnProperty.call(p, k); }
function get(p, k, dflt) { return has(p, k) ? p[k] : dflt; }   // Python dict.get
function need(p, k) {                                            // Python p["k"]
  if (!has(p, k)) throw new Error(`KeyError: ${k}`);
  return p[k];
}

export function apply(state, ev) {
  const t = ev.type;
  const p = ev.payload || {};
  if (t === "game_started") {
    state.started = true;
    state.starting_life = I(get(p, "starting_life", 40));
    state.seats = JSON.parse(JSON.stringify(need(p, "seats")));
    for (const s of state.seats) {
      const k = S(s.seat);
      state.life[k] = state.starting_life;
      state.poison[k] = 0;
      state.cmd_damage[k] = {};
      state.tax[k] = 0;
      state.casts[k] = 0;
    }
    state.turn = 1;
    state.active_seat = state.seats.length ? state.seats[0].seat : null;
  } else if (t === "life_delta") {
    const k = S(need(p, "target_seat"));
    state.life[k] = get(state.life, k, 0) + I(need(p, "delta"));
  } else if (t === "poison_delta") {
    const k = S(need(p, "target_seat"));
    state.poison[k] = Math.max(0, get(state.poison, k, 0) + I(need(p, "delta")));
  } else if (t === "commander_damage") {
    const tk = S(need(p, "target_seat")), sk = S(need(p, "source_seat")), d = I(need(p, "delta"));
    if (!has(state.cmd_damage, tk)) state.cmd_damage[tk] = {};
    state.cmd_damage[tk][sk] = Math.max(0, get(state.cmd_damage[tk], sk, 0) + d);
    state.life[tk] = get(state.life, tk, 0) - d;
  } else if (t === "commander_cast") {
    const k = S(need(p, "seat"));
    state.casts[k] = get(state.casts, k, 0) + 1;
    state.tax[k] = 2 * (state.casts[k] - 1);
  } else if (t === "commander_tax_reset") {
    const k = S(need(p, "seat"));
    state.casts[k] = 0;
    state.tax[k] = 0;
  } else if (t === "turn_pass") {
    state.turn = I(need(p, "turn_number"));
    state.active_seat = need(p, "active_seat");
  } else if (t === "monarch") {
    state.monarch = get(p, "seat", null);
  } else if (t === "initiative") {
    state.initiative = get(p, "seat", null);
  } else if (t === "storm_delta") {
    state.storm = Math.max(0, state.storm + I(need(p, "delta")));
  } else if (t === "elimination") {
    state.eliminated[S(need(p, "seat"))] = {
      by_seat: get(p, "by_seat", null), cause: get(p, "cause", "other"), turn: state.turn,
    };
  } else if (t === "game_end") {
    state.ended = true;
    state.winner = get(p, "winner_seat", null);
  } else if (t === "note" || t === "undo") {
    // no-op
  } else {
    throw new Error(`unknown event type ${t}`);
  }
  return state;
}

export function reduce(events) {
  const undone = new Set();
  for (const e of events) if (e.type === "undo") undone.add((e.payload || {}).target);
  const state = initialState();
  for (const e of events) {
    if (e.type === "undo" || undone.has(e.event_id)) continue;
    apply(state, e);
  }
  return state;
}

const Reducer = { EVENT_TYPES, initialState, initial_state: initialState, apply, reduce };
if (typeof window !== "undefined") window.Reducer = Reducer;
export default Reducer;
