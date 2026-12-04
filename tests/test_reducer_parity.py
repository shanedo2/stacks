"""static/reducer.js must produce the same state as app/events.py for the same event log."""
import json, os, shutil, subprocess
import pytest
from app import events as ev

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS = os.path.join(ROOT, "static", "reducer.js")


def _e(i, t, p):
    return {"event_id": f"e{i}", "server_seq": i, "type": t, "payload": p}


LOG = [
    _e(1, "game_started", {"starting_life": 40, "seats": [
        {"seat": 0, "player_id": "a", "name": "Shane", "commander_name": "Meren"},
        {"seat": 1, "player_id": "b", "name": "Dave", "commander_name": "Krenko"},
        {"seat": 2, "player_id": "c", "name": "Kyle", "commander_name": None}]}),
    _e(2, "life_delta", {"target_seat": 1, "delta": -7, "source_seat": 0, "kind": "other"}),
    _e(3, "commander_damage", {"source_seat": 0, "target_seat": 2, "delta": 6}),
    _e(4, "commander_damage", {"source_seat": 0, "target_seat": 2, "delta": -10}),
    _e(5, "poison_delta", {"target_seat": 1, "delta": 3}),
    _e(6, "poison_delta", {"target_seat": 1, "delta": -5}),
    _e(7, "commander_cast", {"seat": 0}), _e(8, "commander_cast", {"seat": 0}), _e(9, "commander_cast", {"seat": 0}),
    _e(10, "commander_tax_reset", {"seat": 0}), _e(11, "commander_cast", {"seat": 0}),
    _e(12, "turn_pass", {"turn_number": 2, "active_seat": 1}),
    _e(13, "monarch", {"seat": 2}), _e(14, "initiative", {"seat": None}),
    _e(15, "storm_delta", {"delta": 4}), _e(16, "storm_delta", {"delta": -9}),
    _e(17, "elimination", {"seat": 1, "by_seat": 0, "cause": "commander"}),
    _e(18, "undo", {"target": "e2"}),
    _e(19, "note", {"text": "hi"}),
    _e(20, "game_end", {"winner_seat": 0}),
]


def test_python_reducer_sanity():
    st = ev.reduce(LOG)
    assert st["life"]["1"] == 40  # e2 undone
    assert st["cmd_damage"]["2"]["0"] == 0 and st["life"]["2"] == 44  # floor at 0, life not restored
    assert st["poison"]["1"] == 0 and st["storm"] == 0 and st["tax"]["0"] == 0 and st["casts"]["0"] == 1
    assert st["eliminated"]["1"]["turn"] == 2 and st["winner"] == 0


@pytest.mark.skipif(not shutil.which("node") or not os.path.exists(JS), reason="node or reducer.js missing")
def test_js_matches_python():
    script = f"""
      const m = await import('file://{JS}');
      const R = m.reduce ? m : (m.default || globalThis.Reducer);
      const log = JSON.parse(process.argv[1]);
      process.stdout.write(JSON.stringify(R.reduce(log)));
    """
    out = subprocess.run(["node", "--input-type=module", "-e", script, json.dumps(LOG)],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == json.loads(json.dumps(ev.reduce(LOG)))
