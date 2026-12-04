import os, tempfile
import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    d = tempfile.mkdtemp()
    monkeypatch.setenv("OVERLORD_DB", os.path.join(d, "t.db"))
    import importlib, app.db, app.main
    importlib.reload(app.db); importlib.reload(app.main)
    return TestClient(app.main.app)


def ev(t, payload, cid="c1", seq=[0]):
    seq[0] += 1
    return {"event_id": f"e{seq[0]}", "client_id": cid, "client_seq": seq[0], "type": t, "payload": payload}


def test_game_flow(client):
    r = client.post("/api/games", json={"client_id": "c1", "seats": [{"name": "Shane", "commander_name": "Meren"}, {"name": "Dave"}]})
    assert r.status_code == 200, r.text
    gid = r.json()["game_id"]
    st = r.json()["state"]
    assert st["life"] == {"0": 40, "1": 40} and st["turn"] == 1 and st["active_seat"] == 0

    assert client.post(f"/api/games/{gid}/events", json=ev("life_delta", {"target_seat": 1, "delta": -7})).status_code == 200
    e = ev("commander_damage", {"source_seat": 0, "target_seat": 1, "delta": 5})
    assert client.post(f"/api/games/{gid}/events", json=e).status_code == 200
    # idempotent re-post
    assert client.post(f"/api/games/{gid}/events", json=e).status_code == 200
    st = client.get(f"/api/games/{gid}").json()["state"]
    assert st["life"]["1"] == 28 and st["cmd_damage"]["1"]["0"] == 5

    client.post(f"/api/games/{gid}/events", json=ev("commander_cast", {"seat": 0}))
    client.post(f"/api/games/{gid}/events", json=ev("commander_cast", {"seat": 0}))
    st = client.get(f"/api/games/{gid}").json()["state"]
    assert st["tax"]["0"] == 2

    # undo the commander damage
    client.post(f"/api/games/{gid}/events", json=ev("undo", {"target": e["event_id"]}))
    st = client.get(f"/api/games/{gid}").json()["state"]
    assert st["life"]["1"] == 33 and st["cmd_damage"]["1"] == {}

    # bad events rejected
    assert client.post(f"/api/games/{gid}/events", json=ev("bogus", {})).status_code == 400
    assert client.post(f"/api/games/{gid}/events", json=ev("life_delta", {"delta": 1})).status_code == 400

    client.post(f"/api/games/{gid}/events", json=ev("game_end", {"winner_seat": 0}))
    g = client.get("/api/games").json()[0]
    assert g["ended"] and g["winner"] == 0 and g["ended_at"] is not None


def test_players_dedupe(client):
    client.post("/api/games", json={"client_id": "c", "seats": [{"name": "shane"}]})
    client.post("/api/games", json={"client_id": "c", "seats": [{"name": "Shane "}]})
    assert len(client.get("/api/players").json()) == 1


def test_owner_delete(client, monkeypatch):
    import app.main
    monkeypatch.setattr(app.main, "OWNER", "shane@example.com")
    gid = client.post("/api/games", json={"client_id": "c", "seats": [{"name": "A"}]}).json()["game_id"]
    assert client.delete(f"/api/games/{gid}").status_code == 403
    h = {"Tailscale-User-Login": "shane@example.com"}
    assert client.delete(f"/api/games/{gid}", headers=h).status_code == 403   # the header alone, from another device, proves nothing

    async def from_here(scope, receive, send):                               # as tailscale serve on this machine hands it over
        await app.main.app({**scope, "client": ("127.0.0.1", 50000)} if scope["type"] == "http" else scope, receive, send)

    from fastapi.testclient import TestClient
    assert TestClient(from_here).delete(f"/api/games/{gid}", headers=h).status_code == 200
    assert client.get(f"/api/games/{gid}").status_code == 404


def test_events_after(client):
    gid = client.post("/api/games", json={"client_id": "c", "seats": [{"name": "A"}]}).json()["game_id"]
    client.post(f"/api/games/{gid}/events", json=ev("storm_delta", {"delta": 3}))
    import app.main
    rows = app.main.store.events(gid, after=1)
    assert len(rows) == 1 and rows[0]["type"] == "storm_delta"
    assert app.main._sse(rows[0]).startswith("id: 2\nevent: ev\n")
