"""Event model and replay reducer. The single source of truth for game state.

static/reducer.js mirrors reduce(); tests/test_reducer_parity.py keeps them equal.
Events store deltas, never totals. Undo is a compensating event; replay skips both.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

EVENT_TYPES = {
    "game_started",     # payload: seats[{seat, player_id, name, commander_oracle_id?, commander_name?, partner_oracle_id?, partner_name?}], starting_life
    "life_delta",       # target_seat, delta, source_seat?, kind: life|commander|other|poison(not here)
    "poison_delta",     # target_seat, delta, source_seat?
    "commander_damage", # source_seat, target_seat, delta  (also reduces life)
    "commander_cast",   # seat  (tax += 2 after the first cast)
    "commander_tax_reset",  # seat
    "turn_pass",        # turn_number, active_seat
    "monarch",          # seat|null
    "initiative",       # seat|null
    "storm_delta",      # delta
    "elimination",      # seat, by_seat?, cause: damage|commander|poison|concede|other
    "game_end",         # winner_seat|null
    "note",             # text
    "undo",             # target: event_id
}


def initial_state() -> dict[str, Any]:
    return {
        "started": False,
        "starting_life": 40,
        "seats": [],          # ordered list of seat dicts (seat, player_id, name, commander_*)
        "life": {},           # seat -> int
        "poison": {},         # seat -> int
        "cmd_damage": {},     # target_seat -> {source_seat -> int}
        "tax": {},            # seat -> int (mana added to the commander's cost)
        "casts": {},          # seat -> int
        "eliminated": {},     # seat -> {by_seat, cause, turn}
        "turn": 0,
        "active_seat": None,
        "monarch": None,
        "initiative": None,
        "storm": 0,
        "winner": None,
        "ended": False,
    }


def _s(seat: Any) -> str:
    return str(seat)


def apply(state: dict[str, Any], ev: dict[str, Any]) -> dict[str, Any]:
    """Apply one event to state (mutates and returns state)."""
    t = ev["type"]
    p = ev.get("payload") or {}
    if t == "game_started":
        state["started"] = True
        state["starting_life"] = int(p.get("starting_life", 40))
        state["seats"] = deepcopy(p["seats"])
        for s in state["seats"]:
            k = _s(s["seat"])
            state["life"][k] = state["starting_life"]
            state["poison"][k] = 0
            state["cmd_damage"][k] = {}
            state["tax"][k] = 0
            state["casts"][k] = 0
        state["turn"] = 1
        state["active_seat"] = state["seats"][0]["seat"] if state["seats"] else None
    elif t == "life_delta":
        k = _s(p["target_seat"])
        state["life"][k] = state["life"].get(k, 0) + int(p["delta"])
    elif t == "poison_delta":
        k = _s(p["target_seat"])
        state["poison"][k] = max(0, state["poison"].get(k, 0) + int(p["delta"]))
    elif t == "commander_damage":
        tk, sk, d = _s(p["target_seat"]), _s(p["source_seat"]), int(p["delta"])
        state["cmd_damage"].setdefault(tk, {})
        state["cmd_damage"][tk][sk] = max(0, state["cmd_damage"][tk].get(sk, 0) + d)
        state["life"][tk] = state["life"].get(tk, 0) - d
    elif t == "commander_cast":
        k = _s(p["seat"])
        state["casts"][k] = state["casts"].get(k, 0) + 1
        state["tax"][k] = 2 * (state["casts"][k] - 1)
    elif t == "commander_tax_reset":
        k = _s(p["seat"])
        state["casts"][k] = 0
        state["tax"][k] = 0
    elif t == "turn_pass":
        state["turn"] = int(p["turn_number"])
        state["active_seat"] = p["active_seat"]
    elif t == "monarch":
        state["monarch"] = p.get("seat")
    elif t == "initiative":
        state["initiative"] = p.get("seat")
    elif t == "storm_delta":
        state["storm"] = max(0, state["storm"] + int(p["delta"]))
    elif t == "elimination":
        state["eliminated"][_s(p["seat"])] = {
            "by_seat": p.get("by_seat"), "cause": p.get("cause", "other"), "turn": state["turn"]}
    elif t == "game_end":
        state["ended"] = True
        state["winner"] = p.get("winner_seat")
    elif t in ("note", "undo"):
        pass
    else:
        raise ValueError(f"unknown event type {t}")
    return state


def reduce(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Replay events in server_seq order, skipping undone events and the undos themselves."""
    undone = {e["payload"]["target"] for e in events if e["type"] == "undo"}
    state = initial_state()
    for e in events:
        if e["type"] == "undo" or e["event_id"] in undone:
            continue
        apply(state, e)
    return state
