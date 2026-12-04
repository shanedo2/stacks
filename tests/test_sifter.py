"""Sifter scan log: zip import (untrusted input), Scryfall join, mismatch flags, filters. All data is synthetic."""
import gzip
import hashlib
import io
import json
import os
import tempfile
import sys
import threading
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

JPEG = b"\xff\xd8\xff\xe0fake-jpeg-"


def make_zip(bid="270975", matched=None, unident=None, images=None, manifest_extra=None, batch=None, extra_files=None,
             tamper=None):
    matched = matched if matched is not None else [
        {"batchItemId": "1001", "sequenceId": 1, "name": "Lightning Bolt", "setName": "Magic 2011", "setAbbreviation": "M11",
         "cardNumber": "0149", "rarity": "Common", "printing": "Normal", "language": "English", "condition": "Near Mint",
         "confidence": "Good", "pricing": 1.5, "marketPrice": 1.25, "bin": "Bin1", "legacyId": 111, "matched": True},
        {"batchItemId": "1002", "sequenceId": 2, "name": "Sol Ring", "setName": "Commander Masters", "setAbbreviation": "CMM",
         "cardNumber": "400", "rarity": "Uncommon", "printing": "Foil", "language": "English", "condition": "Near Mint",
         "confidence": "Low", "pricing": 12.0, "bin": "Bin2", "legacyId": 222, "matched": True},
        {"batchItemId": "1003", "sequenceId": 3, "name": "Counterspell", "setName": "Zendikar Rising", "setAbbreviation": "ZNR",
         "cardNumber": "50", "rarity": "Rare", "printing": "Normal", "language": "English", "condition": "Near Mint",
         "confidence": "Good", "pricing": 0.5, "bin": "Bin1", "legacyId": 333, "matched": True},
    ]
    unident = unident if unident is not None else [
        {"batchItemId": "2001", "sequenceId": 4, "name": "", "setName": "", "bin": "Bin9", "printing": "Normal"},
    ]
    images = images if images is not None else {"1001": JPEG + b"a", "1002": JPEG + b"b", "2001": JPEG + b"c"}
    manifest = {"format": 1, "batchId": bid, "exportedAt": "2026-10-20T20:00:00Z",
                "counts": {"matched": len(matched), "unidentified": len(unident), "images": len(images)},
                "images": {k: {"sha256": hashlib.sha256(v).hexdigest(), "bytes": len(v)} for k, v in images.items()},
                "failures": [], **(manifest_extra or {})}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("manifest.json", json.dumps(manifest))
        z.writestr("batch.json", json.dumps(batch if batch is not None else {"id": int(bid) if bid.isdigit() else bid, "name": "MTG-20261019180913"}))
        z.writestr("matched.json", json.dumps({"items": matched}))
        z.writestr("unidentified.json", json.dumps({"items": unident}))
        for k, v in images.items():
            z.writestr(f"images/{k}.jpg", (tamper or {}).get(k, v))
        for n, v in (extra_files or {}).items():
            z.writestr(n, v)
    return buf.getvalue()


def scry_row(sid, name, set_, num, tcg=None, etched=None, faces=False):
    c = {"id": sid, "name": name, "set": set_, "collector_number": num, "rarity": "common", "finishes": ["nonfoil"],
         "scryfall_uri": f"https://scryfall.com/card/{set_}/{num}"}
    if tcg:
        c["tcgplayer_id"] = tcg
    if etched:
        c["tcgplayer_etched_id"] = etched
    uris = {"small": f"https://img/{sid}/small.jpg", "normal": f"https://img/{sid}/normal.jpg"}
    if faces:
        c["card_faces"] = [{"image_uris": uris}, {"image_uris": {}}]
    else:
        c["image_uris"] = uris
    return c


@pytest.fixture()
def env(monkeypatch):
    d = tempfile.mkdtemp()
    sd = os.path.join(d, "scry")
    os.makedirs(sd)
    rows = [
        scry_row("s1", "Lightning Bolt", "m11", "149", tcg=111),                 # matches despite 0149 padding + case
        scry_row("s2", "Sol Ring", "cmm", "398", tcg=222),                       # number disagrees with TCGplayer (400)
        scry_row("s3", "Counterspell // Backside", "znr", "50", etched=333, faces=True),  # etched id; front face name
    ]
    with gzip.open(os.path.join(sd, "default-cards-20261004.jsonl.gz"), "wt") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    monkeypatch.setenv("OVERLORD_DB", os.path.join(d, "t.db"))
    monkeypatch.setenv("OVERLORD_SCRYFALL", sd)
    monkeypatch.delenv("OVERLORD_SIFTER_DIR", raising=False)
    monkeypatch.delenv("OVERLORD_OWNER", raising=False)
    monkeypatch.setenv("OVERLORD_SIFTER_OPEN", "1")
    monkeypatch.setenv("OVERLORD_PRICES_LIVE", "0")  # no test talks to Scryfall
    import importlib
    import app.db, app.sifter_prices, app.sifter, app.main
    importlib.reload(app.db); importlib.reload(app.sifter_prices); importlib.reload(app.sifter); importlib.reload(app.main)

    def no_network(*a, **k):
        raise OSError("a test tried to reach the network")

    monkeypatch.setattr(app.sifter_prices.urllib.request, "urlopen", no_network)  # belt and braces: nothing leaves, ever
    return TestClient(app.main.app), d, app.sifter


def client_at(asgi, host):
    """A test client whose requests arrive from `host` (the stock TestClient's peer is the name "testclient")."""
    async def from_host(scope, receive, send):
        await asgi({**scope, "client": (host, 50000)} if scope["type"] == "http" else scope, receive, send)
    return TestClient(from_host)


def up(client, data):
    return client.post("/api/sifter/import", content=data, headers={"content-type": "application/zip"})


def ready(client):
    from app import sifter
    for _ in range(100):  # an import starts a background build; wait for it
        if sifter.ensure_index(background=False) == "ready":
            break
        time.sleep(0.05)
    st = client.get("/api/sifter/status").json()
    assert st["index"] == "ready", st


# ---- import ----------------------------------------------------------------

def test_import_roundtrip_and_replace(env):
    client, d, _ = env
    r = up(client, make_zip())
    assert r.status_code == 200, r.text
    j = r.json()
    assert (j["batchId"], j["matched"], j["unidentified"], j["images"], j["replaced"]) == ("270975", 3, 1, 3, False)
    assert j["items_without_image"] == 1  # 1003 has no scan
    assert os.path.isfile(os.path.join(d, "sifter", "270975", "images", "1001.jpg"))
    assert client.get("/api/sifter/img/270975/1001.jpg").content == JPEG + b"a"
    assert client.get("/api/sifter/img/270975/1003.jpg").status_code == 404

    # re-import of the same batch replaces rather than duplicates
    r = up(client, make_zip(matched=[], unident=[], images={}))
    assert r.status_code == 200 and r.json()["replaced"] is True
    bs = client.get("/api/sifter/batches").json()
    assert len(bs) == 1 and bs[0]["matched"] == 0
    assert not os.path.exists(os.path.join(d, "sifter", "270975", "images", "1001.jpg"))
    assert [n for n in os.listdir(os.path.join(d, "sifter")) if n.startswith((".tmp", ".old", ".upload"))] == []


def test_import_rejects_bad_zips(env):
    client, d, _ = env
    assert up(client, b"not a zip").status_code == 400
    # path traversal / unknown entry
    assert up(client, make_zip(extra_files={"../evil.txt": "x"})).status_code == 400
    assert up(client, make_zip(extra_files={"images/../../x.jpg": "x"})).status_code == 400
    assert up(client, make_zip(extra_files={"readme.txt": "x"})).status_code == 400
    # sha mismatch
    r = up(client, make_zip(tamper={"1001": JPEG + b"EVIL"}))
    assert r.status_code == 400 and "sha256" in r.text
    # image not in manifest
    r = up(client, make_zip(extra_files={"images/9999.jpg": JPEG}))
    assert r.status_code == 400 and "manifest" in r.text
    # batch id must be numeric, and agree with batch.json
    assert up(client, make_zip(bid="../etc")).status_code == 400
    assert up(client, make_zip(batch={"id": 1})).status_code == 400
    # nothing leaked into the data dir by failed imports
    root = os.path.join(d, "sifter")
    assert [n for n in os.listdir(root) if n != "scryfall-index.sqlite"] == []
    assert not os.path.exists(os.path.join(d, "evil.txt"))


def test_failed_reimport_keeps_old_data(env):
    client, _, _ = env
    assert up(client, make_zip()).status_code == 200
    assert up(client, make_zip(tamper={"1001": b"x"})).status_code == 400
    assert client.get("/api/sifter/batches").json()[0]["matched"] == 3


def test_manifest_count_mismatch_is_a_warning(env):
    client, _, _ = env
    r = up(client, make_zip(manifest_extra={"counts": {"matched": 99}}))
    assert r.status_code == 200 and "99 matched" in r.json()["warnings"][0]


# ---- join + flags ----------------------------------------------------------

def test_join_and_flags(env):
    client, _, _ = env
    up(client, make_zip())
    ready(client)
    items = {i["batchItemId"]: i for i in client.get("/api/sifter/cards?batch=270975").json()["items"]}
    # padded number and upper-case set code: no flag
    assert items["1001"]["flags"] == [] and items["1001"]["scryfall"]["scryfall_id"] == "s1"
    # collector number disagrees
    assert items["1002"]["flags"] == ["number"]
    # joined via tcgplayer_etched_id; front-face name accepted for a // card
    assert items["1003"]["scryfall"]["scryfall_id"] == "s3" and items["1003"]["flags"] == []
    assert items["2001"]["flags"] == [] and items["2001"]["scryfall"] is None
    full = client.get("/api/sifter/cards/270975/1002").json()
    assert full["scryfall"]["collector_number"] == "398" and full["name"] == "Sol Ring"


def test_flags_unit(env):
    _, _, s = env
    base = {"kind": "matched", "legacyId": 1, "name": "Aether Vial", "setAbbreviation": "DST", "cardNumber": "0001"}
    sf = {"name": "Aether Vial", "set_code": "dst", "collector_number": "1"}
    assert s.flags_for(base, sf) == []
    assert s.flags_for({**base, "cardNumber": "1/165"}, sf) == []
    assert s.flags_for({**base, "cardNumber": "12a"}, {**sf, "collector_number": "12A"}) == []
    assert s.flags_for({**base, "setAbbreviation": "MM2"}, sf) == ["set"]
    assert s.flags_for({**base, "cardNumber": "2"}, sf) == ["number"]
    assert s.flags_for({**base, "name": "Aether Vial (Foil)"}, sf) == []
    assert s.flags_for({**base, "name": "Mox Opal"}, sf) == ["name"]
    assert s.flags_for({**base, "name": "Dain Ironfoot"}, {**sf, "name": "D\u00e1in Ironfoot"}) == []
    assert s.flags_for({**base, "name": "Gloin the Mighty (Showcase)"}, {**sf, "name": "Gl\u00f3in the Mighty // Easy Pickings"}) == []
    assert s.flags_for(base, None) == ["no_scryfall"]
    assert s.flags_for({**base, "legacyId": None}, None) == []
    assert s.flags_for({**base, "kind": "unidentified"}, sf) == []


# ---- filters ---------------------------------------------------------------

def test_filters_and_facets(env):
    client, _, _ = env
    up(client, make_zip())
    up(client, make_zip(bid="270976", matched=[{"batchItemId": "3001", "sequenceId": 1, "name": "Island", "setName": "Magic 2011",
                                                 "setAbbreviation": "M11", "rarity": "Land", "printing": "Normal", "bin": "Bin1",
                                                 "confidence": "Good", "pricing": 0.1, "cardNumber": "1", "legacyId": 444}],
                        unident=[], images={}))
    ready(client)

    def q(**kw):
        qs = "&".join(f"{k}={v}" for k, v in kw.items())
        return client.get(f"/api/sifter/cards?{qs}").json()

    assert q()["total"] == 5
    assert q(batch="270975")["total"] == 4
    assert q(kind="unidentified")["total"] == 1
    assert q(kind="matched", printing="Foil")["total"] == 1
    assert q(rarity="Rare")["items"][0]["name"] == "Counterspell"
    assert q(setName="Magic%202011")["total"] == 2
    assert q(bin="Bin1")["total"] == 3
    assert q(confidence="Low")["items"][0]["name"] == "Sol Ring"
    assert q(min_price="1")["total"] == 2 and q(min_price="1", max_price="5")["total"] == 1
    assert q(flag="number")["total"] == 1 and q(flag="any")["flagged"] == 1
    assert q(q="bolt")["total"] == 1
    assert [i["name"] for i in q(batch="270975", kind="matched", sort="price")["items"]] == ["Sol Ring", "Lightning Bolt", "Counterspell"]
    assert q(limit=2)["total"] == 5 and len(q(limit=2)["items"]) == 2
    f = q(batch="270975")["facets"]
    assert "Bin2" in f["bin"] and "Foil" in f["printing"] and "Land" not in f["rarity"]


def test_index_is_cached_and_rebuilt_on_new_bulk(env):
    client, d, s = env
    ready(client)
    assert s.index_current()
    p = os.path.join(d, "scry", "default-cards-20261004.jsonl.gz")
    with gzip.open(p, "wt") as f:
        f.write(json.dumps(scry_row("s9", "Other", "xyz", "1", tcg=999)) + "\n")
    assert not s.index_current()
    s.ensure_index(background=False)
    assert s.lookup([999])[999]["scryfall_id"] == "s9"


def test_missing_scryfall_degrades(env, monkeypatch):
    client, d, _ = env
    empty = os.path.join(d, "none")
    os.makedirs(empty)
    monkeypatch.setenv("OVERLORD_SCRYFALL", empty)
    up(client, make_zip())
    r = client.get("/api/sifter/cards?batch=270975").json()
    assert r["index"] == "missing" and r["total"] == 4 and all(i["scryfall"] is None for i in r["items"])


def test_owner_gate(env, monkeypatch):
    client, _, _ = env
    import importlib
    import app.main
    monkeypatch.setenv("OVERLORD_OWNER", "shane@example.com")
    importlib.reload(app.main)
    H = {"tailscale-user-login": "shane@example.com"}
    c2 = TestClient(app.main.app)                                    # a peer that is not this machine
    assert c2.get("/api/sifter/batches").status_code == 403
    assert c2.get("/api/sifter/batches", headers=H).status_code == 403   # bug 4: a typed header used to open it
    far = client_at(app.main.app, "100.64.0.7")     # a tailnet device: its address is looked up
    seen = []
    monkeypatch.setattr(app.sifter, "_whois", lambda ip: seen.append(ip) or ("shane@example.com" if ip == "100.64.0.7" else None))
    assert far.get("/api/sifter/batches").status_code == 200 and seen == ["100.64.0.7"]
    monkeypatch.setattr(app.sifter, "_whois", lambda ip: "someone-else@example.com")
    assert far.get("/api/sifter/batches", headers=H).status_code == 403  # the owner's name in a header does not help
    near = client_at(app.main.app, "127.0.0.1")     # this machine: how `tailscale serve` hands it over
    assert near.get("/api/sifter/batches", headers=H).status_code == 200
    assert near.get("/api/sifter/batches").status_code == 403
    assert near.get("/api/me", headers=H).json()["owner"] is True and c2.get("/api/me", headers=H).json()["owner"] is False
    monkeypatch.delenv("OVERLORD_OWNER")                             # no owner set: open as before, and nothing is looked up
    importlib.reload(app.main)
    monkeypatch.setattr(app.sifter, "_whois", lambda ip: (_ for _ in ()).throw(AssertionError("looked up")))
    assert TestClient(app.main.app).get("/api/sifter/batches").status_code == 200
    assert TestClient(app.main.app).get("/api/me").json()["owner"] is True


def test_exporter_zip_and_page(env):
    client, _, _ = env
    r = client.get("/api/sifter/exporter.zip")
    assert r.status_code == 200
    names = zipfile.ZipFile(io.BytesIO(r.content)).namelist()
    assert "sifter-exporter/manifest.json" in names and "sifter-exporter/sifter-export.js" in names
    assert client.get("/sifter").status_code == 200


def test_node_built_zip_imports(env, tmp_path):
    """The exporter's own zip (built by sifter-core.js against a fake portal) must pass the importer."""
    import shutil
    import subprocess
    if not shutil.which("node"):
        pytest.skip("node not installed")
    out = tmp_path / "export.zip"
    pushed = tmp_path / "pushed.zip"
    root = os.path.join(os.path.dirname(__file__), "..")
    r = subprocess.run(["node", "--test", "tests/js/exporter.test.js"], cwd=root, capture_output=True, text=True,
                       env={**os.environ, "SIFTER_TEST_ZIP": str(out), "SIFTER_TEST_PUSHED_ZIP": str(pushed)})
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    client, _, _ = env
    res = up(client, out.read_bytes())
    assert res.status_code == 200, res.text
    assert (res.json()["batchId"], res.json()["matched"], res.json()["unidentified"], res.json()["images"]) == ("270975", 12, 3, 15)

    # push-history zip: imports as its own batch, but never overwrites a full export of the same batch id
    res = up(client, pushed.read_bytes())
    assert res.status_code == 200 and res.json()["source"] == "push-history" and res.json()["matched"] == 3, res.text
    assert [b["source"] for b in client.get("/api/sifter/batches").json() if b["batchId"] == "266001"] == ["push-history"]
    full = make_zip(bid="266001")
    assert up(client, full).json()["replaced"] is True  # a full export replaces the thin history copy
    again = up(client, pushed.read_bytes()).json()
    assert again["skipped"] is True and "full export" in again["warnings"][0]
    kept = [b for b in client.get("/api/sifter/batches").json() if b["batchId"] == "266001"][0]
    assert kept["source"] == "export" and kept["matched"] == 3


# ---- review findings (2026-10-20) -------------------------------------------

def test_gate_fails_closed_and_import_needs_zip_content_type(env, monkeypatch):
    client, _, _ = env
    assert client.post("/api/sifter/import", content=make_zip(), headers={"content-type": "text/plain"}).status_code == 415
    monkeypatch.delenv("OVERLORD_SIFTER_OPEN")
    assert client.get("/api/sifter/batches").status_code == 403
    assert up(client, make_zip()).status_code == 403
    assert client.get("/api/sifter/img/1/2.jpg").status_code == 403
    monkeypatch.setenv("OVERLORD_OWNER", "shane@example.com")
    import importlib, app.main
    importlib.reload(app.main)
    c2 = TestClient(app.main.app)
    assert c2.get("/api/sifter/batches").status_code == 403
    assert up(c2, make_zip()).status_code == 403
    h = {"tailscale-user-login": "shane@example.com"}
    assert c2.post("/api/sifter/import", content=make_zip(), headers={**h, "content-type": "application/zip"}).status_code == 403  # typed from elsewhere
    c3 = client_at(app.main.app, "127.0.0.1")                        # handed over by tailscale serve on this machine
    assert c3.post("/api/sifter/import", content=make_zip(), headers={**h, "content-type": "application/zip"}).status_code == 200
    assert c3.get("/api/sifter/img/270975/1001.jpg", headers=h).status_code == 200


def test_import_edge_inputs(env):
    client, _, _ = env
    assert up(client, make_zip(bid="123\n")).status_code == 400            # "$" used to let this through
    r = up(client, make_zip(extra_files={"manifest.json": "{}"}))          # duplicate entry
    assert r.status_code == 400 and "duplicate" in r.text
    assert up(client, b"PK\x03\x04" + b"\x00" * 40).status_code == 400    # corrupt zip is a 400, not a 500


def test_odd_values_do_not_break_queries(env):
    client, _, _ = env
    bad = [{"batchItemId": "1", "sequenceId": "x", "name": "A", "legacyId": "²", "pricing": float("nan")},
           {"batchItemId": "2", "sequenceId": 2, "name": "B", "legacyId": "9" * 40, "pricing": 0, "bin": 0},
           {"batchItemId": "3", "sequenceId": 3, "name": "C", "legacyId": 111, "pricing": 0.0}]
    assert up(client, make_zip(matched=bad, unident=[], images={})).status_code == 200
    ready(client)
    r = client.get("/api/sifter/cards")
    assert r.status_code == 200 and r.json()["total"] == 3
    by = {i["batchItemId"]: i for i in r.json()["items"]}
    assert by["1"]["price"] is None and by["2"]["price"] == 0 and by["3"]["price"] == 0.0
    assert by["3"]["scryfall"]["scryfall_id"] == "s1"
    assert client.get("/api/sifter/cards?min_price=0&max_price=0").json()["total"] == 2
    assert client.get("/api/sifter/cards?bin=0").json()["total"] == 1
    assert client.get("/api/sifter/cards?sort=seq").status_code == 200


def test_index_error_is_sticky_and_cleans_up(env):
    client, d, s = env
    p = os.path.join(d, "scry", "default-cards-20261004.jsonl.gz")
    with gzip.open(p, "wt") as f:
        f.write("{not json\n")
    assert s.ensure_index(background=False) == "error"
    assert s.ensure_index(background=False) == "error"       # sticky: no rebuild loop
    assert s._idx_state["error"]
    assert [n for n in os.listdir(os.path.join(d, "sifter")) if ".tmp" in n] == []
    with gzip.open(p, "wt") as f:                              # a new bulk file clears the error
        f.write(json.dumps(scry_row("s9", "Other", "xyz", "1", tcg=999)) + "\n")
    os.utime(p, (time.time() + 5, time.time() + 5))
    assert s.ensure_index(background=False) == "ready"


def test_aggregate_size_cap(env, monkeypatch):
    client, _, s = env
    monkeypatch.setattr(s, "MAX_TOTAL", 100)
    r = up(client, make_zip())
    assert r.status_code == 400 and "2 GB" in r.text


def test_totals_mismatch_warns(env):
    client, _, _ = env
    r = up(client, make_zip(manifest_extra={"totals": {"matched": 500, "unidentified": 1}}))
    assert any("pages were missed" in w for w in r.json()["warnings"])


def test_dropping_the_extension_zip_gets_a_helpful_error(env):
    client, _, _ = env
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("sifter-exporter/manifest.json", "{}")
        z.writestr("sifter-exporter/sifter-core.js", "x")
    r = up(client, buf.getvalue())
    assert r.status_code == 400 and "exporter extension" in r.text
    r = client.get("/api/sifter/exporter.zip")
    assert up(client, r.content).status_code == 400


def test_exporter_bundle_is_current_and_manifest_loads_only_it():
    import subprocess, sys
    root = os.path.join(os.path.dirname(__file__), "..")
    assert subprocess.run([sys.executable, "scripts/build_sifter_exporter.py", "--check"], cwd=root).returncode == 0, \
        "sifter-bundle.js is stale: run scripts/build_sifter_exporter.py"
    m = json.load(open(os.path.join(root, "sifter-exporter", "manifest.json")))
    assert m["content_scripts"][0]["js"] == ["sifter-bundle.js"] and m["content_scripts"][0]["world"] == "MAIN"


# ------------------------------------------------------- owners and stacks ---

def bolt(iid, seq, **kw):
    return {"batchItemId": iid, "sequenceId": seq, "name": "Lightning Bolt", "setName": "Magic 2011", "setAbbreviation": "M11",
            "cardNumber": "149", "rarity": "Common", "printing": "Normal", "language": "English", "condition": "Near Mint",
            "confidence": "Good", "pricing": 1.5, "bin": "Bin1", "legacyId": 111, "matched": True, **kw}


XS = {"x-sifter": "1"}


def up_as(client, data, owner):
    return client.post("/api/sifter/import", params={"owner": owner}, content=data, headers={"content-type": "application/zip"})


def two_people(c):
    # Shane: 3 normal Bolts + 1 foil Bolt (a different finish) + a different printing of Bolt (another product id)
    m1 = [bolt("1", 1), bolt("2", 2), bolt("3", 3), bolt("4", 4, printing="Foil", pricing=9.0),
          bolt("5", 5, setName="Magic 2010", setAbbreviation="M10", cardNumber="146", legacyId=999)]
    img = {k: JPEG + k.encode() for k in ("1", "2", "3", "4", "5")}
    assert up_as(c, make_zip(bid="100", matched=m1, unident=[], images=img), "Shane").status_code == 200
    # Ana: 2 normal Bolts, one unidentified scan
    m2 = [bolt("a1", 1), bolt("a2", 2)]
    r = up_as(c, make_zip(bid="200", matched=m2, unident=[{"batchItemId": "u1", "sequenceId": 3}],
                          images={"a1": JPEG + b"x", "u1": JPEG + b"y"}), "Ana")
    assert r.status_code == 200 and r.json()["owner"] == "Ana"


def test_stacks_merge_copies_but_keep_foil_and_printings_apart(env):
    c = env[0]; ready(c); two_people(c)
    r = c.get("/api/sifter/stacks").json()
    by = {(s["name"], s["setName"], s["printing"], s["kind"]): s for s in r["items"]}
    assert r["total"] == 4 and r["cards"] == 8                      # 3 Bolt products/finishes + 1 unidentified
    normal = by[("Lightning Bolt", "Magic 2011", "Normal", "matched")]
    assert normal["qty"] == 5 and normal["owners"] == {"Shane": 3, "Ana": 2} and normal["scans"] == 4
    assert normal["cover"] and normal["value"] == 7.5
    assert by[("Lightning Bolt", "Magic 2011", "Foil", "matched")]["owners"] == {"Shane": 1}
    assert by[("Lightning Bolt", "Magic 2010", "Normal", "matched")]["qty"] == 1
    assert r["owners"] == {"Shane": 5, "Ana": 3} and "Ana" in r["facets"]["owner"]
    # one person's view counts only their copies
    a = c.get("/api/sifter/stacks", params={"owner": "Ana", "kind": "matched"}).json()
    assert a["total"] == 1 and a["items"][0]["qty"] == 2 and a["items"][0]["owners"] == {"Ana": 2}
    # most copies first
    assert c.get("/api/sifter/stacks", params={"sort": "qty"}).json()["items"][0]["qty"] == 5
    # the stack opens to every scan, or to one person's
    d = c.get("/api/sifter/stack", params={"key": normal["stack"]}).json()
    assert d["total"] == 5 and {i["owner"] for i in d["items"]} == {"Shane", "Ana"}
    assert c.get("/api/sifter/stack", params={"key": normal["stack"], "owner": "Ana"}).json()["total"] == 2
    assert c.get("/api/sifter/stack", params={"key": "p1-normal"}).status_code == 404
    assert c.get("/api/sifter/stack", params={"key": "../x"}).status_code == 400
    # the scans view carries owner and stack too
    s = c.get("/api/sifter/cards", params={"owner": "Ana"}).json()
    assert s["total"] == 3 and all(i["owner"] == "Ana" and i["stack"] for i in s["items"])


def test_owner_rules(env):
    c = env[0]; ready(c); two_people(c)
    assert {b["batchId"]: b["owner"] for b in c.get("/api/sifter/batches").json()} == {"100": "Shane", "200": "Ana"}
    # the same batch cannot quietly change hands, in either case spelling
    r = up_as(c, make_zip(bid="100"), "Ana")
    assert r.status_code == 400 and "Shane" in r.json()["detail"]
    assert c.get("/api/sifter/stacks").json()["cards"] == 8          # nothing was replaced
    assert up_as(c, make_zip(bid="100"), "shane").json()["owner"] == "Shane"
    # no owner on a re-import keeps the owner; on a new batch it is the default
    assert up(c, make_zip(bid="200")).json()["owner"] == "Ana"
    assert up(c, make_zip(bid="300")).json()["owner"] == "Shane"
    for bad in ("<b>", "x" * 33, "../etc", "-lead"):
        assert up_as(c, make_zip(bid="400"), bad).status_code == 400
    # moving a batch on purpose
    assert c.post("/api/sifter/batches/300/owner", params={"owner": "Bo"}, headers=XS).json() == {"batchId": "300", "owner": "Bo"}
    assert "Bo" in [o["owner"] for o in c.get("/api/sifter/owners").json()["owners"]]
    assert c.get("/api/sifter/stacks", params={"owner": "Bo"}).json()["cards"] == 4
    assert c.post("/api/sifter/batches/999/owner", params={"owner": "Bo"}, headers=XS).status_code == 404
    assert c.post("/api/sifter/batches/300/owner", params={"owner": "<x>"}, headers=XS).status_code == 400
    assert c.post("/api/sifter/batches/300/owner", params={"owner": "Zed"}).status_code == 403   # no header: cross-site form
    # one person, however the name is typed
    assert up_as(c, make_zip(bid="700"), "ana").json()["owner"] == "Ana"
    assert c.post("/api/sifter/batches/300/owner", params={"owner": "ANA"}, headers=XS).json()["owner"] == "Ana"
    assert sorted(o["owner"] for o in c.get("/api/sifter/owners").json()["owners"]) == ["Ana", "Shane"]


def test_push_history_quantity_counts_and_joins_the_full_export_stack(env):
    c = env[0]; ready(c); two_people(c)
    hist = [{"batchItemId": "h1", "name": "Lightning Bolt", "setName": "Magic 2011", "cardNumber": "149", "printing": "Normal",
             "rarity": "Common", "condition": "Near Mint", "language": "English", "quantity": 4, "pricing": 1.5},
            {"batchItemId": "h2", "name": "Mystery Card", "setName": "Nowhere", "cardNumber": "7", "printing": "Foil", "quantity": 2},
            {"batchItemId": "h3", "name": "Mystery Card", "setName": "Nowhere", "cardNumber": "7", "printing": "Foil", "quantity": "junk"}]
    assert up_as(c, make_zip(bid="500", matched=hist, unident=[], images={}, manifest_extra={"kind": "push-history"}), "Shane").status_code == 200
    r = c.get("/api/sifter/stacks", params={"kind": "matched"}).json()
    by = {(s["name"], s["setName"], s["printing"]): s for s in r["items"]}
    bolt_ = by[("Lightning Bolt", "Magic 2011", "Normal")]
    assert bolt_["qty"] == 9 and bolt_["owners"] == {"Shane": 7, "Ana": 2} and bolt_["tcg"] == 111   # borrowed the product id
    m = by[("Mystery Card", "Nowhere", "Foil")]
    assert m["qty"] == 3 and m["tcg"] is None and m["stack"].startswith("n")
    assert c.get("/api/sifter/cards", params={"batch": "500"}).json()["cards"] == 7


def test_csv_is_one_line_per_stack_per_owner(env):
    import csv as _csv
    c = env[0]; ready(c); two_people(c)
    evil = [bolt("e1", 1, name="=HYPERLINK(1)", legacyId=4242, cardNumber="9")]
    assert up_as(c, make_zip(bid="600", matched=evil, unident=[], images={}), "Ana").status_code == 200
    r = c.get("/api/sifter/export.csv")
    assert r.headers["content-type"].startswith("text/csv") and "everyone" in r.headers["content-disposition"]
    rows = list(_csv.DictReader(io.StringIO(r.text)))
    got = {(x["Name"], x["Set Name"], x["Foil"], x["Owner"]): x for x in rows}
    assert got[("Lightning Bolt", "Magic 2011", "normal", "Shane")]["Quantity"] == "3"
    assert got[("Lightning Bolt", "Magic 2011", "normal", "Ana")]["Quantity"] == "2"
    assert got[("Lightning Bolt", "Magic 2011", "foil", "Shane")]["TCGplayer Id"] == "111"
    assert got[("Lightning Bolt", "Magic 2011", "normal", "Shane")]["Scryfall ID"]       # joined to the test bulk
    assert ("'=HYPERLINK(1)", "Magic 2011", "normal", "Ana") in got                       # never a live formula
    assert len(rows) == 5                                                                # no unidentified scans
    only = c.get("/api/sifter/export.csv", params={"owner": "Ana"})
    assert {x["Owner"] for x in _csv.DictReader(io.StringIO(only.text))} == {"Ana"} and "Ana" in only.headers["content-disposition"]


def test_manifest_from_exporter_1_1_imports(env):
    c = env[0]; ready(c)
    extra = {"exporter": "1.1.0", "device": {"label": "sifter", "serialNumber": "X"}, "job": {"jobId": 5, "sift": {}},
             "machine": {"firmwareVersion": "1"}, "warnings": [{"code": "device-error", "message": "m"}], "reconcile": {"ok": True}}
    r = up(c, make_zip(manifest_extra=extra))
    assert r.status_code == 200 and r.json()["matched"] == 3


def test_odd_rows_stack_safely(env):
    c = env[0]; ready(c)
    m = [bolt("x_1", 1, printing="P" * 200, legacyId=77), bolt("x_2", 2, name="", setName="", cardNumber="", legacyId=None),
         bolt("x_3", 3, name="", setName="", cardNumber="", legacyId=None)]
    assert up(c, make_zip(bid="800", matched=m, unident=[], images={})).status_code == 200
    r = c.get("/api/sifter/stacks").json()
    assert r["total"] == 3                                            # the two nameless rows did not merge
    for s in r["items"]:
        assert c.get("/api/sifter/stack", params={"key": s["stack"]}).status_code == 200
    # a stack opened under a batch filter lists only that batch
    two_people(c)
    key = [s for s in c.get("/api/sifter/stacks", params={"batch": "200", "kind": "matched"}).json()["items"]][0]["stack"]
    assert c.get("/api/sifter/stack", params={"key": key, "batch": "200"}).json()["total"] == 2
    assert c.get("/api/sifter/cards/200/zzz").status_code == 404 and c.get("/api/sifter/cards/999/a1").status_code == 404
    assert c.get("/api/sifter/cards/200/a1").json()["owner"] == "Ana"


# ------------------------------------------------ cards, compare, guest list ---

def _two_people(c):
    bolt = lambda i, **kw: {"batchItemId": str(i), "sequenceId": i, "name": "Lightning Bolt", "setName": "Magic 2011",
                            "setAbbreviation": "M11", "cardNumber": "149", "rarity": "Common", "printing": "Normal",
                            "pricing": 1.0, "legacyId": 111, "matched": True, **kw}
    ring = {"batchItemId": "30", "sequenceId": 9, "name": "Sol Ring", "setName": "Commander Masters", "cardNumber": "400",
            "printing": "Normal", "pricing": 2.0, "legacyId": 222, "matched": True}
    assert up_as(c, make_zip(bid="100", matched=[bolt(1), bolt(2, printing="Foil", legacyId=111, pricing=5.0),
                                                 bolt(3, setName="Magic 2010", setAbbreviation="M10", legacyId=112), ring],
                             unident=[], images={}), "Shane").status_code == 200
    assert up_as(c, make_zip(bid="200", matched=[bolt(11), bolt(12)], unident=[], images={}), "Ana").status_code == 200


def test_cards_roll_up_printings(env):
    c = env[0]
    _two_people(c)
    r = c.get("/api/sifter/stacks", params={"group": "card", "sort": "qty"}).json()
    assert r["group"] == "card" and r["total"] == 2 and r["cards"] == 6
    bolt = r["items"][0]
    assert bolt["name"] == "Lightning Bolt" and bolt["qty"] == 5 and bolt["owners"] == {"Shane": 3, "Ana": 2}
    assert bolt["nprint"] == 3 and bolt["low"] == 1.0 and bolt["price"] == 5.0 and bolt["value"] == 9.0
    assert sorted(p["printing"] for p in bolt["printings"]) == ["Foil", "Normal", "Normal"]  # foil and prints stay apart
    assert sum(p["qty"] for p in bolt["printings"]) == 5
    # the whole card's scans, and one person's
    assert c.get("/api/sifter/stack", params={"key": bolt["stack"]}).json()["total"] == 5
    assert c.get("/api/sifter/stack", params={"key": bolt["stack"], "owner": "Ana"}).json()["total"] == 2
    # people totals ignore the owner filter, so the page can always list everyone
    one = c.get("/api/sifter/stacks", params={"group": "card", "owner": "Ana"}).json()
    assert one["total"] == 1 and one["cards"] == 2
    assert {p["owner"]: (p["cards"], p["stacks"], p["value"]) for p in one["people"]} == {"Ana": (2, 1, 2.0), "Shane": (4, 2, 9.0)}


def test_shared_lack_and_set_sections(env):
    c = env[0]
    _two_people(c)
    names = lambda r: sorted({i["name"] for i in r["items"]})
    assert names(c.get("/api/sifter/stacks", params={"group": "card", "shared": "1"}).json()) == ["Lightning Bolt"]
    # by printing only the plain M11 Bolt is held by both
    sh = c.get("/api/sifter/stacks", params={"shared": "1"}).json()
    assert sh["total"] == 1 and sh["items"][0]["owners"] == {"Shane": 1, "Ana": 2}
    # what Shane has that Ana lacks: as cards only Sol Ring; as printings also the foil and the M10 Bolt
    assert names(c.get("/api/sifter/stacks", params={"group": "card", "owner": "Shane", "lack": "Ana"}).json()) == ["Sol Ring"]
    assert c.get("/api/sifter/stacks", params={"owner": "Shane", "lack": "Ana"}).json()["total"] == 3
    assert c.get("/api/sifter/stacks", params={"owner": "Ana", "lack": "Shane"}).json()["total"] == 0
    st = c.get("/api/sifter/stacks", params={"sort": "set"}).json()
    assert st["sets"]["Magic 2011"] == {"stacks": 2, "cards": 4, "value": 8.0} and "sets" not in sh


def _guest_list(d, sifter, monkeypatch, who):
    os.makedirs(os.path.join(d, "sifter"), exist_ok=True)
    with open(os.path.join(d, "sifter", "people.json"), "w") as f:
        json.dump({"admins": ["boss@example.test"], "people": {"boss@example.test": "Shane", "Ana@Example.test": "Ana"}}, f)
    monkeypatch.setattr(sifter, "resolve_login", lambda req: who["login"])


def test_guest_list(env, monkeypatch):
    env[2].ensure_index(background=False)  # a guest's upload waits for the card index (note 2, R2)
    c, d, sifter = env
    assert c.get("/api/sifter/me").json() == {"name": None, "admin": True, "canAdd": True, "accounts": False}  # no people.json: shared mode
    who = {"login": "boss@example.test"}
    _guest_list(d, sifter, monkeypatch, who)
    assert c.get("/api/sifter/me").json() == {"name": "Shane", "admin": True, "canAdd": True, "accounts": True}
    assert up_as(c, make_zip(bid="100"), "Shane").json()["owner"] == "Shane"
    assert up_as(c, make_zip(bid="300"), "Bo").json()["owner"] == "Bo"          # the admin may add cards for anyone

    who["login"] = "ana@example.test"                                           # a guest; login matching ignores case
    me = c.get("/api/sifter/me").json()
    assert me == {"name": "Ana", "admin": False, "canAdd": True, "accounts": True} and "example" not in json.dumps(me)
    assert up_as(c, make_zip(bid="200"), "Shane").json()["owner"] == "Ana"      # ?owner= from a guest is ignored
    assert up(c, make_zip(bid="201")).json()["owner"] == "Ana"
    assert up(c, make_zip(bid="100")).status_code == 400                        # cannot replace someone else's batch
    assert c.post("/api/sifter/batches/100/owner", params={"owner": "Ana"}, headers={"X-Sifter": "1"}).status_code == 403
    assert c.get("/api/sifter/exporter.zip").status_code == 403
    assert c.get("/api/sifter/stacks").status_code == 200                       # guests see everyone's cards
    assert c.get("/api/sifter/export.csv").status_code == 200

    for login in ("stranger@example.test", None, "tagged-devices"):
        who["login"] = login
        assert c.get("/api/sifter/me").status_code == 403
        assert c.get("/api/sifter/stacks").status_code == 403
        assert c.get("/api/sifter/img/100/1001.jpg").status_code == 403
        assert up(c, make_zip(bid="400")).status_code == 403
    who["login"] = "boss@example.test"
    with open(os.path.join(d, "sifter", "people.json"), "w") as f:
        f.write("{not json")                                                    # a broken file locks everyone out
    os.utime(os.path.join(d, "sifter", "people.json"), ns=(1, 1))
    assert c.get("/api/sifter/me").status_code == 403


def test_forged_header_is_ignored_off_loopback(env, monkeypatch):
    sifter = env[2]
    from starlette.requests import Request

    def req(host, login):
        return Request({"type": "http", "client": (host, 5555) if host else None,
                        "headers": [(b"tailscale-user-login", login.encode())] if login else []})

    asked = []
    monkeypatch.setattr(sifter, "_whois", lambda ip: asked.append(ip) or "real@example.test")
    assert sifter.resolve_login(req("100.64.0.9", "boss@example.test")) == "real@example.test" and asked == ["100.64.0.9"]
    assert sifter.resolve_login(req("127.0.0.1", "boss@example.test")) == "boss@example.test"   # via tailscale serve
    assert sifter.resolve_login(req("::1", None)) is None
    assert sifter.resolve_login(req("testclient", "boss@example.test")) is None
    assert sifter.resolve_login(req(None, "boss@example.test")) is None
    assert asked == ["100.64.0.9"]


def test_review_fixes(env, monkeypatch):
    c, d, sifter = env
    _two_people(c)
    # the list download follows the same compare choices as the page
    rows = lambda **p: [l.split(",")[0] + "/" + l.split(",")[10] for l in c.get("/api/sifter/export.csv", params=p).text.strip().split("\r\n")[1:]]
    assert len(rows()) == 5
    assert rows(shared="1") == ["Lightning Bolt/Ana", "Lightning Bolt/Shane"]
    assert rows(owner="Shane", lack="Ana", group="card") == ["Sol Ring/Shane"]
    # the exporter is not reachable around the guarded route
    assert c.get("/static/sifter-exporter/manifest.json").status_code == 404
    assert c.get("/static/sifter-exporter/sifter-bundle.js").status_code == 404
    assert c.get("/api/sifter/exporter.zip").status_code == 200
    # a card key and a stack key reach different scans
    card = c.get("/api/sifter/stacks", params={"group": "card", "q": "bolt"}).json()["items"][0]
    one = card["printings"][0]["stack"]
    assert card["stack"][0] == "c" and one[0] == "p" and c.get("/api/sifter/stack", params={"key": one}).json()["total"] < 5
    # a guest list that is there but cannot be read locks everyone out; it never falls back to "everyone is admin"
    who = {"login": "boss@example.test"}
    _guest_list(d, sifter, monkeypatch, who)
    assert c.get("/api/sifter/me").status_code == 200 and c.get("/api/sifter/status").status_code == 200
    who["login"] = "ana@example.test"
    assert c.get("/api/sifter/status").status_code == 403                       # paths are the admin's business
    real = os.stat
    monkeypatch.setattr(sifter.os, "stat", lambda p, *a, **k: (_ for _ in ()).throw(PermissionError()) if str(p).endswith("people.json") else real(p, *a, **k))
    who["login"] = "boss@example.test"
    assert c.get("/api/sifter/me").status_code == 403
    monkeypatch.setattr(sifter.os, "stat", real)
    # taking someone off the list works on the next request
    with open(os.path.join(d, "sifter", "people.json"), "w") as f:
        json.dump({"admins": ["boss@example.test"], "people": {"boss@example.test": "Shane"}}, f)
    who["login"] = "ana@example.test"
    assert c.get("/api/sifter/me").status_code == 403


def test_whois_asks_once_and_forgets_failures_fast(env, monkeypatch):
    sifter = env[2]
    calls = []
    answer = {"v": None}
    monkeypatch.setattr(sifter, "_ask_tailscale", lambda ip: calls.append(ip) or answer["v"])
    sifter._whois_cache.clear()
    assert sifter._whois("100.64.0.7") is None and sifter._whois("100.64.0.7") is None and len(calls) == 1
    t = sifter._whois_cache["100.64.0.7"][0]
    sifter._whois_cache["100.64.0.7"] = (t - sifter.WHOIS_FAIL_TTL - 1, None)   # a failure is retried after seconds
    answer["v"] = "ana@example.test"
    assert sifter._whois("100.64.0.7") == "ana@example.test" and len(calls) == 2
    sifter._whois_cache["100.64.0.7"] = (t - sifter.WHOIS_FAIL_TTL - 1, "ana@example.test")
    assert sifter._whois("100.64.0.7") == "ana@example.test" and len(calls) == 2  # a good answer is kept for minutes


def test_whois_one_lookup_for_many_threads_and_spelling_reset(env, monkeypatch):
    import threading
    c, d, sifter = env
    calls = []

    def slow(ip):
        calls.append(ip)
        time.sleep(0.2)
        return "ana@example.test"

    monkeypatch.setattr(sifter, "_ask_tailscale", slow)
    sifter._whois_cache.clear()
    got = []
    ts = [threading.Thread(target=lambda: got.append(sifter._whois("100.64.0.8"))) for _ in range(12)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert got == ["ana@example.test"] * 12 and calls == ["100.64.0.8"]
    # the remembered spelling of a name is dropped when a batch is added or re-owned
    who = {"login": "ana@example.test"}
    _guest_list(d, sifter, monkeypatch, who)
    assert c.get("/api/sifter/me").json()["name"] == "Ana"
    who["login"] = "boss@example.test"
    assert up_as(c, make_zip(bid="500"), "ANA").json()["owner"] == "ANA"        # first cards for her, in capitals
    who["login"] = "ana@example.test"
    assert c.get("/api/sifter/me").json()["name"] == "ANA"                      # at once, not 30 seconds later


# ---- prices and value over time ---------------------------------------------

U1, U2, U3 = ("00000000-0000-4000-8000-00000000000%d" % n for n in (1, 2, 3))


def _priced(env, monkeypatch):
    """Two people; Scryfall ids that the price store accepts; bulk prices dated 2026-10-04."""
    c, d, sifter = env
    rows = [scry_row(U1, "Lightning Bolt", "m11", "149", tcg=111), scry_row(U2, "Sol Ring", "cmm", "400", tcg=222),
            scry_row(U3, "Counterspell", "znr", "50", tcg=333)]
    rows[0]["prices"] = {"usd": "1.00", "usd_foil": "5.00", "usd_etched": None}
    rows[1]["prices"] = {"usd": "2.00", "usd_foil": "10.00"}
    src = os.path.join(d, "scry", "default-cards-20261004090531.jsonl.gz")
    os.remove(os.path.join(d, "scry", "default-cards-20261004.jsonl.gz"))
    with gzip.open(src, "wt") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    assert up_as(c, make_zip(), "Ann").status_code == 200                    # Bolt 1.50, Sol Ring foil 12.00, Counterspell 0.50
    assert up_as(c, make_zip(bid="270976", matched=[bolt("1", 1), bolt("2", 2)], unident=[], images={}), "Bob").status_code == 200
    ready(c)
    return c, d, sifter, src


def test_prices_seed_refresh_and_reprice(env, monkeypatch):
    c, d, sifter, src = _priced(env, monkeypatch)
    P, root = sifter.P, sifter.sifter_dir()
    st = {s["name"]: s for s in c.get("/api/sifter/stacks").json()["items"]}
    assert st["Sol Ring"]["price"] == 12.0 and st["Sol Ring"]["was"] == 12.0          # nothing stored yet: scan price
    assert P.seed_from_bulk(root, src, sifter.held_sids()) == 4                        # 2 cards x normal + foil; U3 has no price
    assert P.seed_from_bulk(root, src, sifter.held_sids()) == 0                        # once per file
    st = {s["name"]: s for s in c.get("/api/sifter/stacks").json()["items"]}
    assert st["Sol Ring"]["price"] == 10.0 and st["Sol Ring"]["was"] == 12.0          # foil field for a foil scan
    assert st["Lightning Bolt"]["price"] == 1.0 and st["Lightning Bolt"]["qty"] == 3
    assert st["Counterspell"]["price"] == 0.5                                          # untracked: falls back to the scan price
    asked = []

    def fetch(ids):
        asked.append(list(ids))
        return {U1: {"usd": "1.40", "usd_foil": "6"}, U2: {"usd": "2", "usd_foil": "9.00"}, U3: {"usd": None}}

    monkeypatch.setattr(P, "today", lambda: "2026-11-12")
    res = P.refresh(root, sifter.held_sids(), fetch)
    assert res["ok"] and asked == [[U1, U2, U3]] and res["prices"] == 3              # Sol Ring normal did not move: not stored again
    assert P.refresh(root, sifter.held_sids(), fetch)["ids"] == 0 and len(asked) == 1  # already asked today
    v = c.get("/api/sifter/value?range=all").json()
    assert v["days"] == ["2026-10-04", "2026-11-12"]
    assert v["series"]["Ann"] == [11.5, 10.9] and v["series"]["Bob"] == [2.0, 2.8]     # Ann: bolt + foil ring + flat 0.50
    ann = next(p for p in v["people"] if p["owner"] == "Ann")
    assert ann["delta"] == -0.6 and ann["tracked"] == 2 and ann["untracked"] == 1 and ann["scanned"] == 14.0
    assert [m["name"] for m in v["up"]] == ["Lightning Bolt"] and v["up"][0]["delta"] == 1.2 and v["up"][0]["qty"] == 3
    assert [m["name"] for m in v["down"]] == ["Sol Ring"] and v["down"][0]["each"] == -1.0
    assert v["counts"] == {"up": 1, "down": 1, "all": 3} and v["top"][0]["name"] == "Sol Ring"
    vc = c.get("/api/sifter/value/cards?range=all&sort=pct").json()
    assert [(m["name"], m["then"], m["now"], m["pct"], m["delta"], m["value"]) for m in vc["items"]] == [
        ("Lightning Bolt", 1.0, 1.4, 40.0, 1.2, 4.2), ("Counterspell", 0.5, 0.5, 0.0, 0.0, 0.5), ("Sol Ring", 10.0, 9.0, -10.0, -1.0, 9.0)]
    assert vc["items"][0]["spark"] == [1.0, 1.4] and vc["items"][1]["spark"] == [] and "pk" not in vc["items"][0]
    assert [m["name"] for m in c.get("/api/sifter/value/cards?range=all&sort=name&dir=asc&q=ring").json()["items"]] == ["Sol Ring"]
    assert c.get("/api/sifter/value/cards?range=all&owner=Bob&limit=1&offset=5").json() == {"total": 1, "offset": 5, "items": [], "range": "all", "from": "2026-10-04"}
    bob = c.get("/api/sifter/value?range=all&owner=Bob").json()
    assert bob["up"][0]["qty"] == 2 and bob["down"] == []
    since = c.get("/api/sifter/value?range=scan").json()
    assert next(p for p in since["people"] if p["owner"] == "Ann")["delta"] == -3.1    # 10.90 now against 14.00 scanned
    # an import must not look like a gain: Bob's new copy is priced on every past day too
    assert up_as(c, make_zip(bid="270977", matched=[bolt("9", 1)], unident=[], images={}), "Bob").status_code == 200
    assert c.get("/api/sifter/value?range=all").json()["series"]["Bob"] == [3.0, 4.2]
    pd = c.get("/api/sifter/price?key=p111-normal").json()
    assert [h["usd"] for h in pd["history"]] == [1.0, 1.4] and pd["scanPrice"] == 1.5 and pd["scanDay"] == "2026-10-20" and pd["now"] == 1.4
    assert c.get("/api/sifter/price?key=p999-normal").status_code == 404
    assert "1.40" in c.get("/api/sifter/export.csv").text


def test_prices_failures_and_gates(env, monkeypatch):
    c, d, sifter, src = _priced(env, monkeypatch)
    P, root = sifter.P, sifter.sifter_dir()

    def boom(ids):
        raise OSError("no network")

    res = P.refresh(root, sifter.held_sids(), boom)
    assert not res["ok"] and P.meta(root, "last_refresh") is None                       # a failed run is not "checked today"
    assert os.path.exists(P.db_path(root))
    assert P.rows_from("not-an-id", {"usd": "1"}) == [] and P.rows_from(U1, {"usd": "-1", "usd_foil": "nan?"}) == []
    assert c.get("/api/sifter/lookup?q=bolt").status_code == 503                        # live lookups are off in tests
    assert c.post("/api/sifter/prices/refresh").status_code == 403                      # needs the header
    assert c.post("/api/sifter/prices/refresh", headers={"X-Sifter": "1"}).json()["state"] == "off"         # the switch wins
    monkeypatch.setenv("OVERLORD_PRICES_LIVE", "1")
    calls = []

    def find(q):
        calls.append(q)
        return [{"id": U1, "name": "Lightning Bolt", "set": "m11", "set_name": "Magic 2011", "collector_number": "149",
                 "prices": {"usd": "1.40", "usd_foil": None}, "image_uris": {"small": "https://x/s.jpg"}}]

    monkeypatch.setattr(P, "fetch_search", find)
    r = c.get("/api/sifter/lookup?q=%20Lightning%20%20Bolt ").json()
    assert calls == ["Lightning Bolt"] and r["items"][0]["prices"] == {"normal": 1.4}
    assert r["items"][0]["have"]["normal"] == {"Ann": 1, "Bob": 2}
    c.get("/api/sifter/lookup?q=lightning bolt")
    assert len(calls) == 1                                                              # cached


def test_prices_refresh_paths_with_a_fake_scryfall(env, monkeypatch):
    import urllib.error
    c, d, sifter, src = _priced(env, monkeypatch)
    P, root = sifter.P, sifter.sifter_dir()
    monkeypatch.setenv("OVERLORD_PRICES_LIVE", "1")
    monkeypatch.setattr(P, "today", lambda: "2026-11-12")
    calls, naps = [], []

    def slow_down(ids):
        calls.append(len(ids))
        if len(calls) == 1:
            raise urllib.error.HTTPError("u", 429, "slow down", {"Retry-After": "7"}, None)
        return {U1: {"usd": "3.00"}}

    res = P.refresh(root, sifter.held_sids(), slow_down, sleep=naps.append)
    assert res["ok"] and naps == [7.0] and calls == [3, 3]                              # waited as told, asked once more
    assert P.meta(root, "last_day") == "2026-11-12"
    assert P.ensure(root, sifter.held_sids, fetch=slow_down, background=False) == "fresh" and calls == [3, 3]
    P._done["ids"].clear()
    assert P.ensure(root, sifter.held_sids, force=True, fetch=lambda ids: {U1: {"usd": "3.50"}}, background=False) == "idle"
    assert {s["name"]: s for s in c.get("/api/sifter/stacks").json()["items"]}["Lightning Bolt"]["price"] == 3.5
    one = c.get("/api/sifter/stacks?group=card").json()["items"]
    assert next(x for x in one if x["name"] == "Lightning Bolt")["was"] == 1.5             # single-printing cards carry the scan price
    # a write that fails must not mark the cards as done for the day
    real = P.record
    monkeypatch.setattr(P, "record", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    P._done.update(day=None, ids=set())
    with pytest.raises(OSError):
        P.refresh(root, sifter.held_sids(), lambda ids: {U1: {"usd": "4.00"}})
    monkeypatch.setattr(P, "record", real)
    assert P.refresh(root, sifter.held_sids(), lambda ids: {U1: {"usd": "4.00"}})["ids"] == 3   # asked again, and stored
    assert {s["name"]: s for s in c.get("/api/sifter/stacks").json()["items"]}["Lightning Bolt"]["price"] == 4.0
    # one card on demand: not while the full check is recent, then once, then not again for hours
    assert P.one(root, U2, lambda sid: {"usd_foil": "20"}) is False
    monkeypatch.setattr(P, "ONE_STALE", -1.0)
    assert P.one(root, U2, lambda sid: (_ for _ in ()).throw(P.Busy("x"))) is False
    P._one_seen[U2] -= 61                                                               # a busy answer is retried after a minute
    assert P.one(root, U2, lambda sid: {"usd_foil": "20"}) is True
    assert P.one(root, "nope", lambda sid: {"usd": "1"}) is False
    # imported after the first seed: still gets its bulk-day price
    for _ in range(100):  # the page loads above started the seed in the background
        if not sifter._seed["running"]:
            break
        time.sleep(0.02)
    P.seed_from_bulk(root, src, {U1})
    P.seed_from_bulk(root, src, {U1, U2})
    assert {U1, U2} <= P.seeded_ids(root, os.path.basename(src)) and P.seed_from_bulk(root, src, {U1, U2}) == 0
    # a damaged price file falls back to scan prices instead of taking the pages down
    P._cache.update(ver=None, hist={})
    with open(P.db_path(root), "wb") as f:
        f.write(b"not a database at all" * 200)
    assert c.get("/api/sifter/stacks").status_code == 200 and c.get("/api/sifter/value").status_code == 200
    assert {s["name"]: s for s in c.get("/api/sifter/stacks").json()["items"]}["Lightning Bolt"]["price"] == 1.5


def test_price_checks_are_rate_limited_and_never_queue(env, monkeypatch):
    c, d, sifter, src = _priced(env, monkeypatch)
    P = sifter.P
    monkeypatch.setenv("OVERLORD_PRICES_LIVE", "1")
    monkeypatch.setattr(P, "fetch_search", lambda q: [])
    for n in range(P.SEARCHES_PER_MIN):
        assert c.get(f"/api/sifter/lookup?q=card{n}").status_code == 200
    assert c.get("/api/sifter/lookup?q=one-too-many").status_code == 429
    assert c.get("/api/sifter/lookup?q=card3").status_code == 200                      # cached answers still come back
    P._cool[0] = time.time() + 60
    with pytest.raises(P.Busy):
        P._call("/cards/search?q=x")                                                    # told to slow down: no request leaves
    P._cool[0] = 0
    assert P._net.acquire(timeout=1)
    try:
        t0 = time.time()
        with pytest.raises(P.Busy):
            P._call("/cards/search?q=x")                                                # someone else is asking: give up in ~2 s
        assert time.time() - t0 < 5
    finally:
        P._net.release()


# ------------------------------------------------- accounts and invitations ---

X = {"X-Sifter": "1"}


def test_accounts_and_invites(env, monkeypatch):
    c, d, sifter = env
    who = {"login": None}
    monkeypatch.setattr(sifter, "resolve_login", lambda req: who["login"])
    assert up_as(c, make_zip(bid="100"), "Bo").json()["owner"] == "Bo"          # shared mode: cards already here under a name
    assert c.post("/api/sifter/invites", headers=X).status_code == 400          # no invitations until accounts are on
    assert c.post("/api/sifter/people/on", params={"name": "Shane"}, headers=X).status_code == 400  # unknown caller: would lock them out
    who["login"] = "Boss@Example.test"
    assert c.post("/api/sifter/people/on", params={"name": "Shane"}).status_code == 403             # needs the header
    assert c.post("/api/sifter/people/on", params={"name": "Shane"}, headers=X).json()["admin"] is True
    assert c.post("/api/sifter/people/on", params={"name": "Shane"}, headers=X).status_code == 400  # only once
    assert c.get("/api/sifter/me").json() == {"name": "Shane", "admin": True, "canAdd": True, "accounts": True}

    who["login"] = "ana@example.test"                                           # signed in somewhere, not on the list
    assert c.get("/api/sifter/me").status_code == 403 and c.get("/api/sifter/stacks").status_code == 403
    assert c.get("/api/sifter/people").status_code == 403
    assert c.get("/api/sifter/join", headers={"X-Invite": "nope"}).status_code == 404

    who["login"] = "boss@example.test"
    tok = c.post("/api/sifter/invites", headers=X).json()["token"]
    named = c.post("/api/sifter/invites", params={"name": "Bo", "can_add": 0}, headers=X).json()["token"]
    dead = c.post("/api/sifter/invites", headers=X).json()["token"]
    doc = c.get("/api/sifter/people").json()
    assert doc["state"] == "on" and [p["name"] for p in doc["people"]] == ["Shane"] and len(doc["invites"]) == 3
    assert tok not in json.dumps(doc) and named not in json.dumps(doc)          # the list never shows a usable link
    gone = next(i["id"] for i in doc["invites"] if i["name"] is None and i["state"] == "open")
    assert c.post(f"/api/sifter/invites/{gone}/cancel", headers=X).json() == {"ok": True}
    assert c.post(f"/api/sifter/invites/{gone}/cancel", headers=X).status_code == 400
    cancelled, live = (dead, tok) if c.get("/api/sifter/join", headers={"X-Invite": dead}).status_code == 404 else (tok, dead)

    who["login"] = "ana@example.test"
    assert c.get("/api/sifter/join", headers={"X-Invite": cancelled}).status_code == 404
    assert c.post("/api/sifter/join", params={"name": "Ana"}, headers={**X, "X-Invite": cancelled}).status_code == 400
    assert c.get("/api/sifter/join", headers={"X-Invite": live}).json() == {"name": None, "login": "ana@example.test", "already": False}
    assert c.post("/api/sifter/join", params={"name": "Ana"}, headers={"X-Invite": live}).status_code == 403    # needs the header
    assert c.post("/api/sifter/join", params={"name": "shane"}, headers={**X, "X-Invite": live}).status_code == 400  # a name in use
    assert c.post("/api/sifter/join", params={"name": "Bo"}, headers={**X, "X-Invite": live}).status_code == 400     # someone's cards
    assert c.post("/api/sifter/join", headers={**X, "X-Invite": live}).status_code == 400                   # no name
    assert c.post("/api/sifter/join", params={"name": "Ana"}, headers={**X, "X-Invite": live}).json() == {"name": "Ana"}
    assert c.get("/api/sifter/me").json() == {"name": "Ana", "admin": False, "canAdd": True, "accounts": True}
    assert up_as(c, make_zip(bid="200"), "Shane").json()["owner"] == "Ana"      # a friend adds under their own name only
    for path in ("/api/sifter/people", ):
        assert c.get(path).status_code == 403
    assert c.post("/api/sifter/invites", headers=X).status_code == 403
    assert c.post("/api/sifter/people/remove", params={"login": "boss@example.test"}, headers=X).status_code == 403

    who["login"] = "eve@example.test"                                           # an invitation works once
    assert c.get("/api/sifter/join", headers={"X-Invite": live}).status_code == 404
    assert c.post("/api/sifter/join", params={"name": "Eve"}, headers={**X, "X-Invite": live}).status_code == 400
    who["login"] = None                                                         # nobody we can name cannot join
    assert c.post("/api/sifter/join", params={"name": "x"}, headers={**X, "X-Invite": named}).status_code == 400
    who["login"] = "bo@example.test"                                            # a named invitation: the name is fixed, view-only
    assert c.get("/api/sifter/join", headers={"X-Invite": named}).json()["name"] == "Bo"
    assert c.post("/api/sifter/join", params={"name": "Mallory"}, headers={**X, "X-Invite": named}).json() == {"name": "Bo"}
    assert c.get("/api/sifter/me").json() == {"name": "Bo", "admin": False, "canAdd": False, "accounts": True}
    assert up(c, make_zip(bid="300")).status_code == 403                        # may look, may not add
    assert c.get("/api/sifter/stacks").status_code == 200

    who["login"] = "boss@example.test"
    doc = c.get("/api/sifter/people").json()
    assert sorted(p["name"] for p in doc["people"]) == ["Ana", "Bo", "Shane"]
    assert sorted(i["state"] for i in doc["invites"]) == ["cancelled", "used", "used"]
    assert c.post("/api/sifter/people/remove", params={"login": "boss@example.test"}, headers=X).status_code == 400  # the last admin stays
    assert c.post("/api/sifter/people/admin", params={"login": "boss@example.test", "on": 0}, headers=X).status_code == 400  # nor step down alone
    assert c.post("/api/sifter/people/admin", params={"login": "bo@example.test", "on": 1}).status_code == 403  # needs the header
    assert c.post("/api/sifter/people/admin", params={"login": "bo@example.test"}, headers=X).status_code == 422  # must say which way
    assert c.post("/api/sifter/people/admin", params={"login": "nobody@example.test", "on": 1}, headers=X).status_code == 400
    assert c.post("/api/sifter/people/admin", params={"login": "bo@example.test", "on": 1}, headers=X).json() == {"ok": True}
    who["login"] = "bo@example.test"
    assert c.get("/api/sifter/me").json() == {"name": "Bo", "admin": True, "canAdd": True, "accounts": True}  # running it includes adding
    assert c.post("/api/sifter/people/admin", params={"login": "boss@example.test", "on": 0}, headers=X).json() == {"ok": True}
    who["login"] = "boss@example.test"
    assert c.get("/api/sifter/me").json()["admin"] is False and c.get("/api/sifter/people").status_code == 403
    who["login"] = "bo@example.test"
    assert c.post("/api/sifter/people/admin", params={"login": "boss@example.test", "on": 1}, headers=X).json() == {"ok": True}
    assert c.post("/api/sifter/people/admin", params={"login": "bo@example.test", "on": 0}, headers=X).json() == {"ok": True}
    who["login"] = "boss@example.test"
    assert c.post("/api/sifter/people/remove", params={"login": "ANA@example.test"}, headers=X).json() == {"ok": True}
    who["login"] = "ana@example.test"
    assert c.get("/api/sifter/me").status_code == 403                           # off the list, out at once
    who["login"] = "boss@example.test"
    assert c.get("/api/sifter/stacks", params={"owner": "Ana"}).json()["total"] > 0  # their cards stay


def test_invites_expire_and_broken_list(env, monkeypatch):
    c, d, sifter = env
    from app import sifter_people as PP
    root = os.path.join(d, "sifter")
    PP.add(root, "boss@example.test", "Shane", admin=True)
    old = PP.new_invite(root, "boss@example.test", None, days=-1)
    assert PP.peek(root, old) is None
    with pytest.raises(PP.Refused):
        PP.redeem(root, old, "x@example.test", "X", lambda n: False)
    tok = PP.new_invite(root, "boss@example.test", None)
    with pytest.raises(PP.Refused):
        PP.redeem(root, tok, "boss@example.test", "Again", lambda n: False)    # already in: the invitation is not spent
    assert PP.peek(root, tok) is not None
    for _ in range(49):
        PP.new_invite(root, "boss@example.test", None)
    with pytest.raises(PP.Refused):
        PP.new_invite(root, "boss@example.test", None)                          # a ceiling on open invitations
    monkeypatch.setattr(sifter, "resolve_login", lambda req: "boss@example.test")
    assert c.get("/api/sifter/me").status_code == 200
    with open(PP.db_path(root), "wb") as f:
        f.write(b"not a database at all" * 50)                                  # a broken list locks everyone out, never opens up
    assert PP.state(root) == "broken"
    assert c.get("/api/sifter/me").status_code == 403


# ---------------------------------------------------------- Cloudflare Access ---

def _prime(bits):
    import random
    rnd = random.Random(bits)  # the same test key every run
    while True:
        n = rnd.getrandbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if all(n % p for p in (3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37)) and all(pow(a, n - 1, n) == 1 for a in (2, 3, 5, 7)) and \
                all(_mr(n, a) for a in (2, 325, 9375, 28178, 450775, 9780504, 1795265022)):
            return n


def _mr(n, a):
    d, s = n - 1, 0
    while d % 2 == 0:
        d, s = d // 2, s + 1
    x = pow(a % n, d, n)
    if x in (0, 1, n - 1):
        return True
    for _ in range(s - 1):
        x = x * x % n
        if x == n - 1:
            return True
    return False


_KEY = {}


def _key():
    if not _KEY:
        p, q = _prime(1024), _prime(1025)
        _KEY.update(n=p * q, e=65537, d=pow(65537, -1, (p - 1) * (q - 1)))
    return _KEY


def _b64u(b):
    import base64
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _jwt(body, kid="k1", alg="RS256", key=None):
    import hashlib
    k = key or _key()
    klen = (k["n"].bit_length() + 7) // 8
    signed = _b64u(json.dumps({"alg": alg, "kid": kid, "typ": "JWT"}).encode()) + "." + _b64u(json.dumps(body).encode())
    em = b"\x00\x01" + b"\xff" * (klen - 19 - 32 - 3) + b"\x00" + bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(signed.encode()).digest()
    return signed + "." + _b64u(pow(int.from_bytes(em, "big"), k["d"], k["n"]).to_bytes(klen, "big"))


def _jwk(kid="k1"):
    k = _key()
    return {"kty": "RSA", "kid": kid, "n": _b64u(k["n"].to_bytes((k["n"].bit_length() + 7) // 8, "big")), "e": _b64u(k["e"].to_bytes(3, "big"))}


AUD = "a" * 64


def _claims(**over):
    return {"aud": [AUD], "iss": "https://team1.cloudflareaccess.com", "exp": time.time() + 600, "nbf": time.time() - 5, "email": "Ana@Example.test", **over}


def test_access_token_checks():
    from app import sifter_people as PP
    keys = [_jwk()]
    ok = lambda tok, **k: PP.verify_access(tok, "team1", AUD, k.pop("keys", keys), **k)
    good = _jwt(_claims())
    assert ok(good) == "ana@example.test"
    assert ok(good, now=time.time() + 601) is None                              # out of date
    assert ok(_jwt(_claims(nbf=time.time() + 3600))) is None                    # not yet good
    assert ok(_jwt(_claims(aud=["b" * 64]))) is None                            # meant for another site
    assert ok(_jwt(_claims(aud=AUD))) == "ana@example.test"                     # audience as a plain string
    assert ok(_jwt(_claims(iss="https://evil.cloudflareaccess.com"))) is None   # someone else's team
    assert ok(_jwt(_claims(email=None))) is None and ok(_jwt(_claims(exp="soon"))) is None
    assert ok(_jwt(_claims(), kid="other")) is None                             # a key we do not hold
    assert ok(good, keys=[]) is None
    h, p, s = good.split(".")
    assert ok(f"{h}.{_b64u(json.dumps(_claims(email='boss@example.test')).encode())}.{s}") is None   # body swapped under the signature
    assert ok(f"{h}.{p}.{_b64u(b'x' * 256)}") is None and ok(f"{h}.{p}.") is None and ok("junk") is None and ok("") is None
    none = _b64u(json.dumps({"alg": "none", "kid": "k1"}).encode()) + "." + p + "."
    assert ok(none) is None
    assert ok(_jwt(_claims(), alg="HS256")) is None                             # only RS256 is ever accepted
    wrong = dict(_jwk()); wrong["n"] = _b64u((_key()["n"] + 2).to_bytes(257, "big").lstrip(b"\x00"))
    assert ok(good, keys=[wrong]) is None                                       # signed by a different key


def _page_static():
    """Every /static file that static/sifter.html names (src= or href=)."""
    import re
    html = open(os.path.join(os.path.dirname(__file__), "..", "static", "sifter.html"), encoding="utf-8").read()
    return sorted(set(re.findall(r'(?:src|href)="(/static/[^"?#]+)', html)))


def _guest_static_checks(c, headers):
    refs = _page_static()
    assert "/static/sifter.js" in refs and "/static/sifter.css" in refs        # the scan itself found the page's files
    for f in refs:
        assert c.get(f, headers=headers).status_code == 200, f                 # everything the Stacks page loads is served
    for f in ("/static/app.js", "/static/reducer.js", "/static/index.html", "/static/sw.js", "/static/style.css"):
        assert c.get(f, headers=headers).status_code == 404, f                 # the game table's files are not


def test_home_copy_serves_all_static(env):
    c, d, sifter = env                                                         # no door set: the home copy
    assert sifter.PP.guest_door() is None
    for f in _page_static() + ["/static/app.js", "/static/reducer.js"]:
        assert c.get(f).status_code == 200, f


def test_access_door(env, monkeypatch):
    c, d, sifter = env
    from app import sifter_people as PP
    root = os.path.join(d, "sifter")
    monkeypatch.setenv("OVERLORD_CF_TEAM", "team1")
    monkeypatch.setenv("OVERLORD_CF_AUD", AUD)
    calls = []
    monkeypatch.setattr(PP, "fetch_certs", lambda team: calls.append(team) or [_jwk()])
    PP._certs.update(team=None, at=0.0, keys=[])
    tok = lambda **o: {"Cf-Access-Jwt-Assertion": _jwt(_claims(**o))}
    # the public door exists but accounts are off: nobody coming through it is handed the keys
    assert c.get("/api/sifter/me", headers=tok()).status_code == 403
    assert c.post("/api/sifter/people/on", params={"name": "Ana"}, headers={**tok(), **X}).status_code == 403
    PP.add(root, "boss@example.test", "Shane", admin=True)
    inv = PP.new_invite(root, "boss@example.test", None)
    assert c.get("/api/sifter/me", headers=tok(email="boss@example.test")).json()["name"] == "Shane"
    monkeypatch.setattr(sifter, "_whois", lambda ip: "boss@example.test")      # where a request comes from proves nothing on this copy
    r0 = c.get("/", follow_redirects=False)
    assert r0.status_code == 307 and r0.headers["location"] == "/stacks"       # the bare address lands on Stacks
    for path in ("/api/me", "/api/games", "/api/players"):                      # the public copy is Stacks and nothing else
        assert c.get(path, headers=tok(email="boss@example.test")).status_code == 404, path
    assert c.get("/stacks").status_code == 200 and c.get("/static/sifter.js").status_code == 200
    _guest_static_checks(c, tok(email="boss@example.test"))
    assert c.get("/api/sifter/me", headers=tok()).status_code == 403            # genuine, but not on the list
    assert c.get("/api/sifter/me").status_code == 403                           # no token at all
    assert c.get("/api/sifter/me", headers={"tailscale-user-login": "boss@example.test"}).status_code == 403  # a typed header is not proof
    assert c.get("/api/sifter/me", headers={"Cf-Access-Jwt-Assertion": "a.b.c"}).status_code == 403
    assert c.get("/api/sifter/me", headers=tok(email="boss@example.test", aud=["c" * 64])).status_code == 403
    assert c.post("/api/sifter/join", params={"name": "Ana"}, headers={**tok(), **X, "X-Invite": inv}).json() == {"name": "Ana"}
    assert c.get("/api/sifter/me", headers=tok()).json() == {"name": "Ana", "admin": False, "canAdd": True, "accounts": True}
    assert calls == ["team1"]                                                   # keys fetched once, then remembered
    c.get("/api/sifter/me", headers={"Cf-Access-Jwt-Assertion": _jwt(_claims(), kid="new")})
    assert len(calls) == 1                                                      # an unknown key id within the minute: no new fetch
    PP._certs["at"] -= 61
    c.get("/api/sifter/me", headers={"Cf-Access-Jwt-Assertion": _jwt(_claims(), kid="new")})
    c.get("/api/sifter/me", headers={"Cf-Access-Jwt-Assertion": _jwt(_claims(), kid="new")})
    assert len(calls) == 2                                                      # an unknown key id asks again, but not every time


def test_access_loopback_is_nobody(env, monkeypatch):
    c, d, sifter = env
    from app import sifter_people as PP

    class R:
        def __init__(self, host, headers):
            self.client, self.headers = type("C", (), {"host": host})(), headers

    assert sifter.resolve_login(R("127.0.0.1", {"tailscale-user-login": "a@example.test"})) == "a@example.test"
    monkeypatch.setenv("OVERLORD_CF_TEAM", "team1")
    monkeypatch.setenv("OVERLORD_CF_AUD", AUD)
    monkeypatch.setattr(PP, "fetch_certs", lambda team: [_jwk()])
    PP._certs.update(team=None, at=0.0, keys=[])
    assert sifter.resolve_login(R("127.0.0.1", {"tailscale-user-login": "a@example.test"})) is None
    assert sifter.resolve_login(R("127.0.0.1", {"cf-access-jwt-assertion": _jwt(_claims())})) == "ana@example.test"
    assert sifter.resolve_login(R("127.0.0.1", {"cf-access-jwt-assertion": "bad", "tailscale-user-login": "a@example.test"})) is None
    monkeypatch.setattr(sifter, "_whois", lambda ip: "a@example.test")
    for host in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "100.64.0.9", "100.64.0.10", "172.17.0.1", "testclient"):
        assert sifter.resolve_login(R(host, {})) is None, host                  # no whois either: only the token counts
        assert sifter.resolve_login(R(host, {"tailscale-user-login": "a@example.test"})) is None, host
        assert sifter.resolve_login(R(host, {"cf-access-jwt-assertion": _jwt(_claims())})) == "ana@example.test", host
        req = R(host, {}); req.state = type("S", (), {})()
        with pytest.raises(sifter.HTTPException):                               # accounts off on the public copy: closed, never shared
            sifter.person(req)


def test_accounts_with_an_owner_set(env, monkeypatch):
    """OVERLORD_OWNER (who may delete games) must not shut the guest list out of Stacks."""
    c, d, sifter = env
    import importlib
    import app.main
    from app import sifter_people as PP
    monkeypatch.setenv("OVERLORD_OWNER", "boss@example.test")
    monkeypatch.delenv("OVERLORD_SIFTER_OPEN")
    importlib.reload(app.main)
    c = TestClient(app.main.app)
    root, who = os.path.join(d, "sifter"), {"login": "ana@example.test"}
    monkeypatch.setattr(sifter, "resolve_login", lambda req: who["login"])
    assert c.get("/api/sifter/me").status_code == 403                           # accounts off: the owner alone, as before
    PP.found(root, "boss@example.test", "Shane")
    with pytest.raises(PP.Refused):
        PP.found(root, "eve@example.test", "Eve")                               # founding happens once
    inv = PP.new_invite(root, "boss@example.test", None)
    assert c.get("/api/sifter/me").status_code == 403                           # not on the list yet
    assert c.get("/api/sifter/join", headers={"X-Invite": inv}).json()["already"] is False
    assert c.post("/api/sifter/join", params={"name": "Ana"}, headers={**X, "X-Invite": inv}).json() == {"name": "Ana"}
    assert c.get("/api/sifter/me").json()["name"] == "Ana" and c.get("/api/sifter/stacks").status_code == 200
    who["login"] = "boss@example.test"
    assert c.get("/api/sifter/me").json()["admin"] is True


def test_stacks_page_and_old_address(env):
    c, d, sifter = env
    assert c.get("/stacks").status_code == 200 and "<title>Stacks" in c.get("/stacks").text
    r = c.get("/sifter?invite=abc", follow_redirects=False)  # an old bookmark
    assert r.status_code == 307 and r.headers["location"] == "/stacks?invite=abc"


@pytest.mark.parametrize("team,aud", [("team1.cloudflareaccess.com", AUD), ("team1", "A" * 64), ("team1", "short"), ("", AUD), ("team1", ""), ("", "")])
def test_mistyped_access_settings_fail_closed(env, monkeypatch, team, aud):
    c, d, sifter = env
    from app import sifter_people as PP
    monkeypatch.setenv("OVERLORD_CF_TEAM", team)
    monkeypatch.setenv("OVERLORD_CF_AUD", aud)
    monkeypatch.setenv("OVERLORD_PUBLIC", "1")                                  # with both settings missing, this alone keeps it shut
    asked = []
    monkeypatch.setattr(PP, "fetch_certs", lambda t: asked.append(t) or [_jwk()])  # if it ever did ask, the token below would verify
    PP._certs.update(team=None, at=0.0, keys=[])
    hdr = {"tailscale-user-login": "boss@example.test", "Cf-Access-Jwt-Assertion": _jwt(_claims())}
    for path in ("/api/games", "/api/me"):
        assert c.get(path, headers=hdr).status_code == 404, path              # still the public copy: Stacks only
    assert c.get("/api/sifter/me", headers=hdr).status_code == 403              # and nobody gets in, accounts off
    PP.add(os.path.join(d, "sifter"), "boss@example.test", "Shane", admin=True)
    PP.add(os.path.join(d, "sifter"), "ana@example.test", "Ana")
    assert c.get("/api/sifter/me", headers=hdr).status_code == 403              # nor with accounts on
    assert asked == []                                                          # a bad setting never goes looking for keys
    monkeypatch.setenv("OVERLORD_CF_TEAM", "team1"); monkeypatch.setenv("OVERLORD_CF_AUD", AUD)
    assert c.get("/api/sifter/me", headers=hdr).json()["name"] == "Ana"         # the same token, once the settings are right


def test_tailnet_door(env, monkeypatch):
    """The copy on the shared Tailscale machine: Stacks only, never "everyone shares it", and a login is believed
    only when it arrives the way `tailscale serve` delivers it (a unix socket: no peer address at all)."""
    c, d, sifter = env
    from starlette.requests import Request
    from app import sifter_people as PP
    root = os.path.join(d, "sifter")
    monkeypatch.setenv("OVERLORD_TAILNET_DOOR", "1")
    monkeypatch.delenv("OVERLORD_SIFTER_OPEN", raising=False)                   # the guest copy is never the open home copy
    T = lambda who: {"tailscale-user-login": who}

    def req(headers, client):
        return Request({"type": "http", "method": "GET", "path": "/", "client": client,
                        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]})

    assert PP.guest_door() == "tailscale"
    # who is asking: only the serve path (no peer address) is believed; TCP from anywhere, this machine included, is nobody
    monkeypatch.setattr(sifter, "_whois", lambda ip: "boss@example.test")      # must never be consulted on this copy
    assert sifter.resolve_login(req(T("russ@example.test"), None)) == "russ@example.test"
    assert sifter.resolve_login(req({}, None)) is None                          # serve wrote no login (a tagged device): nobody
    for client in (("127.0.0.1", 5), ("::1", 5), ("100.64.0.9", 5), ("testclient", 5)):
        assert sifter.resolve_login(req(T("boss@example.test"), client)) is None, client
    # accounts off: nobody coming through this door is handed the keys, and nobody can switch accounts on from here
    assert c.get("/api/sifter/me", headers=T("boss@example.test")).status_code == 403
    # From here on the login rule itself is swapped out ("as if through serve"): the checks below prove the Stacks-only
    # wall and the account rules, NOT the unix-socket rule. That rule is proved by the direct resolve_login checks above.
    monkeypatch.setattr(sifter, "resolve_login", lambda r: r.headers.get("tailscale-user-login") or None)
    assert c.get("/api/sifter/me", headers=T("boss@example.test")).status_code == 403
    assert c.post("/api/sifter/people/on", params={"name": "Ana"}, headers={**T("boss@example.test"), **X}).status_code == 403
    PP.add(root, "boss@example.test", "Shane", admin=True)
    inv = PP.new_invite(root, "boss@example.test", None)
    assert c.get("/api/sifter/me", headers=T("boss@example.test")).json()["name"] == "Shane"
    r0 = c.get("/", follow_redirects=False)
    assert r0.status_code == 307 and r0.headers["location"] == "/stacks"       # the bare address lands on Stacks
    for path in ("/api/me", "/api/games", "/api/players", "/api/judge"):        # Stacks and nothing else
        assert c.get(path, headers=T("boss@example.test")).status_code == 404, path
    assert c.post("/api/judge", json={"q": "x"}, headers=T("boss@example.test")).status_code == 404
    assert c.get("/stacks").status_code == 200 and c.get("/static/sifter.js").status_code == 200
    _guest_static_checks(c, T("boss@example.test"))
    assert c.get("/api/sifter/me", headers=T("russ@example.test")).status_code == 403   # signed in, not on the list
    assert c.get("/api/sifter/me").status_code == 403                           # no login at all
    assert c.post("/api/sifter/join", params={"name": "Russ"}, headers={**X, "X-Invite": inv}).status_code == 400  # an invite with no login is refused
    assert c.post("/api/sifter/join", params={"name": "Russ"}, headers={**T("russ@example.test"), **X, "X-Invite": inv}).json() == {"name": "Russ"}
    assert c.get("/api/sifter/me", headers=T("russ@example.test")).json() == {"name": "Russ", "admin": False, "canAdd": True, "accounts": True}
    assert c.post("/api/sifter/join", params={"name": "Eve"}, headers={**T("eve@example.test"), **X, "X-Invite": inv}).status_code == 400  # single use
    assert c.post("/api/sifter/invites", headers={**T("russ@example.test"), **X}).status_code == 403   # a guest cannot invite


def test_both_doors_is_no_door(env, monkeypatch):
    """Set up as the Cloudflare copy and the Tailscale copy at once: a mistake, so it is Stacks-only and lets nobody in."""
    c, d, sifter = env
    from starlette.requests import Request
    from app import sifter_people as PP
    PP.add(os.path.join(d, "sifter"), "boss@example.test", "Shane", admin=True)
    monkeypatch.setenv("OVERLORD_TAILNET_DOOR", "1")
    monkeypatch.setenv("OVERLORD_PUBLIC", "1")
    assert PP.guest_door() == "broken"
    r = Request({"type": "http", "method": "GET", "path": "/", "client": None, "headers": [(b"tailscale-user-login", b"boss@example.test")]})
    assert sifter.resolve_login(r) is None                                      # the proof: even the serve path is nobody
    assert c.get("/api/sifter/me", headers={"tailscale-user-login": "boss@example.test"}).status_code == 403  # (would be 403 anyway: the test client has a peer address)
    assert c.get("/api/games").status_code == 404
    monkeypatch.delenv("OVERLORD_PUBLIC"); monkeypatch.setenv("OVERLORD_TAILNET_DOOR", "yes")   # only the exact value 1 switches it on...
    assert PP.guest_door() is None


# ---- requests: ask someone else for a card they have -------------------------

BOLT = "p111-normal"   # the stack key of the normal M11 Lightning Bolt in two_people()


def _three_accounts(c, d, sifter, monkeypatch):
    """Shane (runs it) and Ana have cards; Russ has an account and no cards; Eve is signed in but not on the list."""
    from app import sifter_people as PP
    two_people(c)                                                               # shared mode still: cards go in under each name
    ready(c)
    root = os.path.join(d, "sifter")
    PP.add(root, "boss@example.test", "Shane", admin=True)
    PP.add(root, "ana@example.test", "Ana")
    PP.add(root, "russ@example.test", "Russ")
    who = {"login": None}
    monkeypatch.setattr(sifter, "resolve_login", lambda req: who["login"])
    seen = []                                                                   # every response body, to search for a login at the end

    def call(login, method, path, **kw):
        who["login"] = login
        r = c.request(method, "/api/sifter" + path, **kw)
        seen.append(r.text)
        return r

    return call, seen, root, PP


def test_requests_flow_both_ways(env, monkeypatch):
    c, d, sifter = env
    call, seen, root, PP = _three_accounts(c, d, sifter, monkeypatch)
    S, A, R = "boss@example.test", "ana@example.test", "russ@example.test"
    ask = lambda login, **body: call(login, "POST", "/requests", json=body, headers=X)

    doc = call(R, "GET", "/requests").json()
    assert doc == {"on": True, "mine": [], "forMe": [], "waiting": 0, "people": ["Ana", "Shane"]}
    # a friend asks the person who runs it; the name and set are taken from the shelf, not from the caller
    r = ask(R, stack=BOLT, owner="shane", qty=2, note="  for my\tburn deck\n ", name="Black Lotus", status="done")
    assert r.status_code == 200, r.text
    q = r.json()
    assert (q["from"], q["to"], q["qty"], q["status"], q["role"]) == ("Russ", "Shane", 2, "open", "asker")
    assert (q["name"], q["setName"], q["cardNumber"], q["printing"], q["note"]) == ("Lightning Bolt", "Magic 2011", "149", "Normal", "for my burn deck")
    rid = q["id"]
    # the person asked sees it, with a count for the badge; the asker sees its status
    doc = call(S, "GET", "/requests").json()
    assert doc["waiting"] == 1 and [x["id"] for x in doc["forMe"]] == [rid] and doc["forMe"][0]["role"] == "owner" and doc["mine"] == []
    assert call(S, "POST", f"/requests/{rid}/accepted", headers=X).json()["status"] == "accepted"
    doc = call(R, "GET", "/requests").json()
    assert doc["mine"][0]["status"] == "accepted" and doc["waiting"] == 0
    assert call(S, "GET", "/requests").json()["waiting"] == 0                   # answered: nothing left to badge
    assert call(S, "POST", f"/requests/{rid}/done", headers=X).json()["status"] == "done"
    assert call(R, "GET", "/requests").json()["mine"][0]["status"] == "done"
    for st in ("accepted", "declined", "done", "cancelled"):                    # finished is finished, for both ends
        assert call(S, "POST", f"/requests/{rid}/{st}", headers=X).status_code == 404
        assert call(R, "POST", f"/requests/{rid}/{st}", headers=X).status_code == 404

    # and the other ways round: the one who runs it asks a friend; a friend asks a friend
    r2 = ask(S, stack=BOLT, owner="Ana").json()
    assert (r2["from"], r2["to"], r2["qty"]) == ("Shane", "Ana", 1)
    assert call(A, "POST", f"/requests/{r2['id']}/declined", headers=X).json()["status"] == "declined"
    r3 = ask(R, stack=BOLT, owner="Ana", qty=1).json()
    assert (r3["from"], r3["to"]) == ("Russ", "Ana")
    assert call(R, "POST", f"/requests/{r3['id']}/cancelled", headers=X).json()["status"] == "cancelled"
    assert call(A, "POST", f"/requests/{r3['id']}/accepted", headers=X).status_code == 404   # cancelled before it was answered
    assert call(A, "GET", "/requests").json()["waiting"] == 0
    assert "@" not in "".join(seen)                                             # no login in anything that came back


def test_requests_are_tied_to_the_account(env, monkeypatch):
    c, d, sifter = env
    call, seen, root, PP = _three_accounts(c, d, sifter, monkeypatch)
    S, A, R, E = "boss@example.test", "ana@example.test", "russ@example.test", "eve@example.test"
    ask = lambda login, hdr=X, **body: call(login, "POST", "/requests", json=body, headers=hdr)

    # who is asking is the signed-in account, whatever the body claims
    q = ask(R, stack=BOLT, owner="Ana", **{"from": "Shane", "from_login": S, "requester": "Shane", "role": "owner"}).json()
    assert q["from"] == "Russ" and q["role"] == "asker"
    rid = q["id"]
    # nobody, and somebody not on the list, get nothing
    for login in (None, E):
        assert call(login, "GET", "/requests").status_code == 403
        assert ask(login, stack=BOLT, owner="Ana").status_code == 403
        assert call(login, "POST", f"/requests/{rid}/cancelled", headers=X).status_code == 403
    # every change needs the header a cross-site form cannot send
    assert ask(R, hdr={}, stack=BOLT, owner="Shane").status_code == 403
    assert call(R, "POST", f"/requests/{rid}/cancelled").status_code == 403
    # each end can make only its own moves: the asker cannot answer, the owner cannot cancel
    for st in ("accepted", "declined", "done"):
        assert call(R, "POST", f"/requests/{rid}/{st}", headers=X).status_code == 404
    assert call(A, "POST", f"/requests/{rid}/cancelled", headers=X).status_code == 404
    for st in ("open", "nonsense", "from_login"):
        assert call(A, "POST", f"/requests/{rid}/{st}", headers=X).status_code == 404
    # a third person, even the one who runs Stacks, cannot see it in their own lists or change it
    doc = call(S, "GET", "/requests").json()
    assert doc["mine"] == [] and doc["forMe"] == [] and doc["waiting"] == 0 and "all" not in doc
    for st in ("accepted", "declined", "done", "cancelled"):
        assert call(S, "POST", f"/requests/{rid}/{st}", headers=X).status_code == 404
    assert call(A, "GET", "/requests").json()["forMe"][0]["status"] == "open"   # none of that touched it
    # whoever runs Stacks may look at everyone's; a friend may not
    allr = call(S, "GET", "/requests", params={"all": 1}).json()["all"]
    assert [(x["id"], x["from"], x["to"], x["role"]) for x in allr] == [(rid, "Russ", "Ana", "other")]
    assert call(R, "GET", "/requests", params={"all": 1}).status_code == 403
    assert call(A, "GET", "/requests", params={"all": 1}).status_code == 403
    # a friend who is neither end: their own lists stay empty
    PP.add(root, "bo@example.test", "Bo")
    doc = call("bo@example.test", "GET", "/requests").json()
    assert doc["mine"] == [] and doc["forMe"] == [] and rid not in json.dumps(doc)
    assert call("bo@example.test", "POST", f"/requests/{rid}/cancelled", headers=X).status_code == 404

    # what can be asked for
    assert ask(R, stack=BOLT, owner="Ana").status_code == 400                   # already asked, still waiting
    assert ask(A, stack=BOLT, owner="Ana").status_code == 400                   # your own cards
    assert ask(S, stack=BOLT, owner="Russ").status_code == 400                  # Russ has none
    assert ask(S, stack=BOLT, owner="Nobody").status_code == 400                # no such account
    assert ask(S, stack=BOLT, owner="x" * 99).status_code == 400
    assert ask(R, stack=BOLT, owner="Shane", qty=4).status_code == 400          # Shane has 3 of that printing
    assert ask(R, stack=BOLT, owner="Shane", qty=0).status_code == 400
    assert ask(R, stack=BOLT, owner="Shane", qty=-1).status_code == 400
    assert ask(R, stack="p999999-normal", owner="Shane").status_code == 400     # nobody has that printing
    assert ask(R, stack="u200-u1", owner="Ana").status_code == 400              # an unidentified scan
    assert ask(R, stack="../people", owner="Ana").status_code == 400
    assert ask(R, owner="Ana").status_code == 422
    assert ask(R, stack=BOLT, owner="Shane", qty=3, note="n" * 500).json()["note"] == "n" * 200   # the note is cut short
    # cards filed under a name with no account cannot be asked for
    call(S, "POST", "/import", params={"owner": "Zed"}, content=make_zip(bid="300", matched=[bolt("z1", 1)], unident=[], images={}),
         headers={"content-type": "application/zip"})
    assert ask(R, stack=BOLT, owner="Zed").status_code == 400

    # a removed account takes its requests with it, asked and received; the name may be someone else's later
    assert call(S, "POST", "/people/remove", params={"login": R}, headers=X).json() == {"ok": True}
    assert call(A, "GET", "/requests").json()["forMe"] == []
    assert call(S, "GET", "/requests", params={"all": 1}).json()["all"] == []
    PP.add(root, "other@example.test", "Russ")
    assert call("other@example.test", "GET", "/requests").json()["mine"] == []
    assert "@" not in "".join(seen) and "example.test" not in "".join(seen)     # no login in anything that came back


def test_requests_limits_and_modes(env, monkeypatch):
    c, d, sifter = env
    from app import sifter_people as PP
    # shared mode (no accounts): the page is told requests are off, and nothing can be asked
    two_people(c)
    ready(c)
    assert c.get("/api/sifter/requests").json() == {"on": False, "mine": [], "forMe": [], "waiting": 0, "people": []}
    assert c.post("/api/sifter/requests", json={"stack": BOLT, "owner": "Ana"}, headers=X).status_code == 400
    assert c.post("/api/sifter/requests/" + "0" * 16 + "/cancelled", headers=X).status_code == 400
    root = os.path.join(d, "sifter")
    PP.add(root, "boss@example.test", "Shane", admin=True)
    PP.add(root, "ana@example.test", "Ana")
    card = {"stack": BOLT, "name": "Lightning Bolt", "setName": "Magic 2011", "cardNumber": "149", "printing": "Normal"}
    with pytest.raises(PP.Refused):
        PP.new_request(root, "ana@example.test", "ana@example.test", card, 1)                  # yourself
    with pytest.raises(PP.Refused):
        PP.new_request(root, "ana@example.test", "ghost@example.test", card, 1)                # no such account
    with pytest.raises(PP.Refused):
        PP.new_request(root, "", "boss@example.test", card, 1)
    monkeypatch.setattr(PP, "REQ_MAX_LIVE", 3)
    ids = [PP.new_request(root, "ANA@example.test", "boss@example.test", {**card, "stack": f"p{k}-normal"}, 1)["id"] for k in range(3)]
    with pytest.raises(PP.Refused):
        PP.new_request(root, "ana@example.test", "boss@example.test", {**card, "stack": "p9-normal"}, 1)   # too many waiting
    PP.move_request(root, ids[0], "ana@example.test", "cancelled")
    again = PP.new_request(root, "ana@example.test", "boss@example.test", {**card, "stack": "p0-normal"}, 1)  # room again, and a cancelled one can be re-asked
    assert again["id"] != ids[0] and len(again["id"]) == 16
    assert PP.clean_note("a\x00b‮  c\n\nd") == "a b c d"
    # old finished requests are dropped when a new one is made; live ones never are
    import sqlite3
    con = sqlite3.connect(PP.db_path(root))
    con.execute("UPDATE requests SET updated=0, created=0")
    con.commit(); con.close()
    PP.move_request(root, ids[1], "boss@example.test", "declined")
    con = sqlite3.connect(PP.db_path(root))
    con.execute("UPDATE requests SET updated=0")
    con.commit(); con.close()
    PP.move_request(root, ids[2], "ana@example.test", "cancelled")
    PP.new_request(root, "ana@example.test", "boss@example.test", {**card, "stack": "p7-normal"}, 1)
    left = {q["id"]: q["status"] for q in PP.requests_of(root, "boss@example.test")}
    assert ids[0] not in left and ids[1] not in left and left[again["id"]] == "open" and left[ids[2]] == "cancelled"
    # a hand-kept people.json takes the place of accounts: requests are off there
    _guest_list(d, sifter, monkeypatch, {"boss@example.test": "Shane"})
    monkeypatch.setattr(sifter, "resolve_login", lambda req: "boss@example.test")
    assert c.get("/api/sifter/requests").json()["on"] is False
    assert c.post("/api/sifter/requests", json={"stack": BOLT, "owner": "Ana"}, headers=X).status_code == 400


@pytest.mark.parametrize("door", ["tailscale", "cloudflare"])
def test_requests_on_the_guest_copies(env, monkeypatch, door):
    """The same routes on the two copies friends come in by: through the Stacks-only wall, still one account each."""
    c, d, sifter = env
    from app import sifter_people as PP
    two_people(c)
    ready(c)
    root = os.path.join(d, "sifter")
    PP.add(root, "boss@example.test", "Shane", admin=True)
    PP.add(root, "ana@example.test", "Ana")
    monkeypatch.delenv("OVERLORD_SIFTER_OPEN", raising=False)
    if door == "tailscale":
        monkeypatch.setenv("OVERLORD_TAILNET_DOOR", "1")
    else:
        monkeypatch.setenv("OVERLORD_CF_TEAM", "team1"); monkeypatch.setenv("OVERLORD_CF_AUD", AUD)
    assert PP.guest_door() == door
    T = lambda who: {"tailscale-user-login": who}
    # the real login rule first: over TCP (the test client) a typed login header is nobody on either copy
    assert c.get("/api/sifter/requests", headers=T("boss@example.test")).status_code == 403
    assert c.post("/api/sifter/requests", json={"stack": BOLT, "owner": "Ana"}, headers={**T("boss@example.test"), **X}).status_code == 403
    # then as if through the door (the door's own proof is tested in test_tailnet_door / test_access_door)
    monkeypatch.setattr(sifter, "resolve_login", lambda r: r.headers.get("tailscale-user-login") or None)
    assert c.get("/api/games").status_code == 404                               # the wall is up...
    r = c.post("/api/sifter/requests", json={"stack": BOLT, "owner": "Ana", "qty": 2}, headers={**T("boss@example.test"), **X})
    assert r.status_code == 200 and r.json()["to"] == "Ana"                     # ...and requests go through it
    rid = r.json()["id"]
    assert c.get("/api/sifter/requests", headers=T("ana@example.test")).json()["waiting"] == 1
    assert c.post(f"/api/sifter/requests/{rid}/accepted", headers={**T("ana@example.test"), **X}).json()["status"] == "accepted"
    assert c.get("/api/sifter/requests", headers=T("eve@example.test")).status_code == 403
    assert c.post(f"/api/sifter/requests/{rid}/done", headers={**T("eve@example.test"), **X}).status_code == 403
    assert "@" not in c.get("/api/sifter/requests", headers=T("boss@example.test")).text


# ---- the unix-socket login rule, proved against a real server (not a hand-built request) ----

def _serve(args, env, tmp_path, name):
    """Start `uvicorn app.main:app` as a child process with `args`; returns the Popen. Caller stops it by its PID."""
    import subprocess
    log = open(tmp_path / f"{name}.log", "wb")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with log:  # the child keeps its own copy of the handle
        return subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--log-level", "warning", "--no-access-log", *args],
                                cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT)


def _wait(probe, proc, what, secs=60):  # 20 s was too short once on a busy box (1 failure in 5 full runs, 2026-11-17)
    end = time.time() + secs
    while time.time() < end:
        assert proc.poll() is None, f"{what}: server exited early (code {proc.returncode})"
        try:
            return probe()
        except Exception:
            time.sleep(0.2)
    raise AssertionError(f"{what}: server did not come up in {secs}s")


def _stop(proc):
    """Stop by PID: SIGTERM, then SIGKILL if it lingers. Never a pattern kill."""
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except Exception:
        proc.kill()
        proc.wait(timeout=10)


def test_tailnet_door_real_server(tmp_path):
    """OVERLORD_TAILNET_DOOR=1 on a real uvicorn: a login header is believed over the unix socket (how `tailscale serve`
    delivers it) and ignored over loopback TCP. Scratch account list and database under tmp_path; nothing real is read."""
    import socket
    import httpx
    from app import sifter_people as PP
    login = "scratch-guest@example.test"
    sdir = str(tmp_path / "sifter")
    PP.add(sdir, login, "Scratch", admin=False)                       # the one listed scratch account
    scry = tmp_path / "scry"
    scry.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("OVERLORD_")}
    env.update({"OVERLORD_TAILNET_DOOR": "1", "OVERLORD_SIFTER_DIR": sdir, "OVERLORD_DB": str(tmp_path / "t.db"),
                "OVERLORD_SCRYFALL": str(scry), "OVERLORD_PRICES_LIVE": "0", "PYTHONDONTWRITEBYTECODE": "1"})
    sock = str(tmp_path / "stacks.sock")                               # short path: unix socket paths top out near 108 bytes
    assert len(sock) < 100, sock
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]                                      # an OS-chosen free loopback port
    hdr = {"tailscale-user-login": login}
    uds_proc = tcp_proc = None
    try:
        # one after the other: two servers starting at once on the same scratch database failed about 1 run in 6
        # (2026-11-17; the failing runs took no longer than passing ones, so it was not the wait)
        uds_proc = _serve(["--uds", sock], env, tmp_path, "uds")
        uds = httpx.Client(transport=httpx.HTTPTransport(uds=sock), base_url="http://stacks.local", timeout=20)
        _wait(lambda: uds.get("/stacks"), uds_proc, "uds")
        tcp_proc = _serve(["--host", "127.0.0.1", "--port", str(port)], env, tmp_path, "tcp")
        tcp = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=20)
        _wait(lambda: tcp.get("/stacks"), tcp_proc, "tcp")
        r = uds.get("/api/sifter/me", headers=hdr)                     # the serve path: believed
        assert r.status_code == 200 and r.json()["name"] == "Scratch", r.text
        assert uds.get("/api/sifter/me").status_code == 403            # no header: nobody
        assert uds.get("/api/sifter/me", headers={"tailscale-user-login": "other@example.test"}).status_code == 403  # not listed
        assert tcp.get("/api/sifter/me", headers=hdr).status_code == 403   # same header over TCP: not believed
    finally:
        _stop(uds_proc)
        _stop(tcp_proc)

# ---- bug fixes from the 2026-11-17 hunt (each test failed on 0556954 for the reason named) ----------------------

def test_bug1_nan_and_infinity_in_json_are_never_stored(env):
    client, d, _ = env
    bad_matched = [{"batchItemId": "1", "name": "X", "bin": float("nan"), "confidence": float("inf"), "matched": True}]
    r = up(client, make_zip(matched=bad_matched, unident=[], images={}, batch={"id": 270975, "name": float("nan")}))
    assert r.status_code == 200, r.text
    for n in ("batch.json", "matched.json"):
        txt = open(os.path.join(d, "sifter", "270975", n)).read()
        assert "NaN" not in txt and "Infinity" not in txt, n
    assert client.get("/api/sifter/batches").status_code == 200   # a NaN name used to make this a 500
    ready(client)
    assert client.get("/api/sifter/cards").status_code == 200     # and a NaN bin/confidence this
    assert client.get("/api/sifter/stacks").status_code == 200


def test_bug3_damaged_import_json_does_not_take_down_the_lists(env):
    client, d, _ = env
    assert up(client, make_zip(bid="111")).status_code == 200
    assert up(client, make_zip(bid="222")).status_code == 200
    p = os.path.join(d, "sifter", "111", "import.json")
    good = open(p).read()
    open(p, "w").write(good[: len(good) // 2])                    # truncated, as after a full disk
    # re-filing a batch whose import.json cannot be read must refuse, not write a stub over it
    r = client.post("/api/sifter/batches/111/owner", params={"owner": "Bo"}, headers=XS)
    assert r.status_code == 409, r.text
    assert open(p).read() == good[: len(good) // 2]
    # a stub or a non-object import.json (what the old code wrote / a hand edit) must not 500 the list
    for junk in ('{"owner": "Bo"}', "[]"):
        open(p, "w").write(junk)
        r = client.get("/api/sifter/batches")
        assert r.status_code == 200, (junk, r.text)
        assert {b["batchId"] for b in r.json()} >= {"222"}
        assert client.get("/api/sifter/owners").status_code == 200


def test_bug7_non_container_manifest_fields_import_without_a_500(env):
    client, d, _ = env
    for extra in ({"counts": 5}, {"totals": []}, {"failures": 3}, {"counts": [1], "totals": "x", "failures": {"a": 1}}):
        r = up(client, make_zip(manifest_extra=extra))
        assert r.status_code == 200, (extra, r.text)
        assert r.json()["matched"] == 3


def test_bug9_leading_zero_batch_id_cannot_mint_a_second_copy_under_another_owner(env):
    client, d, _ = env
    assert up_as(client, make_zip(bid="270975"), "Ana").status_code == 200
    r = up_as(client, make_zip(bid="0270975", batch={"id": "0270975", "name": "copy"}), "Bo")
    assert r.status_code == 400, r.text
    assert sorted(n for n in os.listdir(os.path.join(d, "sifter")) if n[0].isdigit()) == ["270975"]
    assert [b["owner"] for b in client.get("/api/sifter/batches").json()] == ["Ana"]


def test_bug12_ligature_names_do_not_get_a_false_name_flag(env):
    sifter = env[2]
    assert sifter._front("Æther Vial") == sifter._front("Aether Vial") == "aether vial"
    assert sifter._front("œuvre") == "oeuvre"
    item = {"kind": "matched", "name": "Aether Vial", "cardNumber": "1", "setAbbreviation": "x"}
    sf = {"name": "Æther Vial", "collector_number": "1", "set_code": "x"}
    assert sifter.flags_for(item, sf) == []
    assert sifter.flags_for({**item, "name": "Æther Vial"}, {**sf, "name": "Aether Vial"}) == []


def test_bug5_failed_final_rename_puts_the_old_batch_back(env, monkeypatch, tmp_path):
    client, d, sifter = env
    assert up(client, make_zip(bid="555")).status_code == 200
    final = os.path.join(d, "sifter", "555")
    assert client.get("/api/sifter/batches").json()[0]["matched"] == 3
    z = tmp_path / "again.zip"
    z.write_bytes(make_zip(bid="555", matched=[], unident=[], images={}))
    real = os.rename

    def flaky(src, dst, *a, **k):
        if os.path.basename(src).startswith(".tmp-"):
            raise OSError("disk went away")
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "rename", flaky)
    with pytest.raises(OSError):
        sifter.import_zip(str(z))
    monkeypatch.setattr(os, "rename", real)
    assert os.path.isfile(os.path.join(final, "import.json")), "the old batch vanished from the log"
    assert client.get("/api/sifter/batches").json()[0]["matched"] == 3
    assert [n for n in os.listdir(os.path.join(d, "sifter")) if n.startswith((".tmp", ".old"))] == [], "leftovers kept"


# ---- ceilings on what an upload, and a person, can hold (bug 2 of the 2026-11-17 hunt) ----------------------------

def _leftovers(d):
    return [n for n in os.listdir(os.path.join(d, "sifter")) if n.startswith(".")]


def test_bug2_json_byte_and_item_caps(env, monkeypatch):
    client, d, sifter = env
    os.makedirs(os.path.join(d, "sifter"), exist_ok=True)
    monkeypatch.setitem(sifter.JSON_CAPS, "matched.json", 200)       # the real cap is 16 MB; never build that here
    r = up(client, make_zip())
    assert r.status_code == 400 and "matched.json is too large" in r.text, r.text
    monkeypatch.setitem(sifter.JSON_CAPS, "matched.json", 16 * 1024 * 1024)
    monkeypatch.setitem(sifter.JSON_CAPS, "batch.json", 10)
    assert "batch.json is too large" in up(client, make_zip()).text
    monkeypatch.setitem(sifter.JSON_CAPS, "batch.json", 256 * 1024)
    monkeypatch.setattr(sifter, "MAX_ITEMS", 2)                        # the default zip lists 3 matched items
    r = up(client, make_zip())
    assert r.status_code == 400 and "more than 2 items" in r.text, r.text
    assert _leftovers(d) == [] and client.get("/api/sifter/batches").json() == []
    monkeypatch.setattr(sifter, "MAX_ITEMS", 20000)
    assert up(client, make_zip()).status_code == 200
    # every name the import reads has a cap, and none is above the old single cap
    assert set(sifter.JSON_CAPS) == set(sifter.JSON_NAMES) and max(sifter.JSON_CAPS.values()) <= sifter.MAX_JSON


def test_a_guest_has_ceilings_and_the_one_who_runs_it_does_not(env, monkeypatch):
    env[2].ensure_index(background=False)  # a guest's upload waits for the card index (note 2, R2)
    client, d, sifter = env
    from app import sifter_people as PP
    root = os.path.join(d, "sifter")
    os.makedirs(root, exist_ok=True)
    PP.add(root, "boss@example.test", "Shane", admin=True)
    PP.add(root, "ana@example.test", "Ana")
    who = {"login": "ana@example.test"}
    monkeypatch.setattr(sifter, "resolve_login", lambda req: who["login"])
    z = lambda bid: make_zip(bid=bid)                                  # 3 matched + 1 unidentified = 4 items each

    monkeypatch.setattr(sifter, "GUEST_BATCHES", 1)
    assert up(client, z("111")).status_code == 200
    r = up(client, z("222"))
    assert r.status_code == 413 and "batches" in r.text, r.text       # a second batch is one too many
    assert up(client, z("111")).status_code == 200                     # replacing her own batch is not "one more"
    monkeypatch.setattr(sifter, "GUEST_BATCHES", 10)
    monkeypatch.setattr(sifter, "GUEST_ITEMS", 5)
    r = up(client, z("222"))
    assert r.status_code == 413 and "cards" in r.text, r.text         # 4 held + 4 new > 5
    assert up(client, z("111")).status_code == 200                     # the replaced copy's 4 are not counted twice
    monkeypatch.setattr(sifter, "GUEST_ITEMS", 100_000)
    monkeypatch.setattr(sifter, "GUEST_BYTES", 1)
    r = up(client, z("222"))
    assert r.status_code == 413 and "space" in r.text, r.text         # refused before the body is taken
    monkeypatch.setattr(sifter, "GUEST_BYTES", 5 * 1024 ** 3)
    monkeypatch.setattr(sifter, "MIN_FREE", 1 << 62)                   # "the disk is nearly full"
    assert up(client, z("222")).status_code == 413
    assert sorted(n for n in os.listdir(root) if n[0].isdigit()) == ["111"] and _leftovers(d) == []
    assert sifter.usage_of("ANA")["batches"] == 1 and sifter.usage_of("ana")["items"] == 4   # names compare without case

    who["login"] = "boss@example.test"                                 # none of it binds the person who runs Stacks
    monkeypatch.setattr(sifter, "GUEST_BATCHES", 0)
    monkeypatch.setattr(sifter, "GUEST_ITEMS", 0)
    monkeypatch.setattr(sifter, "GUEST_BYTES", 0)
    assert up(client, z("333")).status_code == 200
    assert up_as(client, z("111"), "Shane").status_code == 400         # and still cannot take Ana's batch by re-importing it
    assert {b["batchId"]: b["owner"] for b in client.get("/api/sifter/batches").json()} == {"111": "Ana", "333": "Shane"}


def test_only_two_uploads_are_received_at_once(env, monkeypatch):
    env[2].ensure_index(background=False)  # a guest's upload waits for the card index (note 2, R2)
    client, d, sifter = env
    root, who = _guest(client, d, sifter, monkeypatch)                 # Ana, who does not run Stacks
    assert sifter._uploads.acquire(blocking=False) and sifter._uploads.acquire(blocking=False)
    try:
        r = up(client, make_zip())
        assert r.status_code == 429, r.text
        who["login"] = "boss@example.test"                             # the person who runs it never waits on a guest
        assert up(client, make_zip(bid="5")).status_code == 200
        who["login"] = "ana@example.test"
    finally:
        sifter._uploads.release(); sifter._uploads.release()
    assert up(client, make_zip()).status_code == 200                   # the slot is given back after each upload
    assert up(client, b"not a zip").status_code == 400
    assert up(client, make_zip()).status_code == 200


# ---- the start-up sweep of what a killed import leaves behind (bug 5, the rest) ------------------------------------

def test_sweep_leaves_fresh_work_and_everything_it_does_not_own(env, tmp_path):
    client, d, sifter = env
    assert up(client, make_zip(bid="5")).status_code == 200
    ready(client)                                                      # let the index build finish: it writes its own temp file here
    root = os.path.join(d, "sifter")
    two_days = time.time() - 2 * 86400
    # a batch folder last written two days ago and renamed aside just now: exactly what a swap in progress looks like
    os.mkdir(os.path.join(root, "6")); open(os.path.join(root, "6", "import.json"), "w").write("{}")
    os.utime(os.path.join(root, "6"), (two_days, two_days))
    os.rename(os.path.join(root, "6"), os.path.join(root, ".old-6-0123abcd"))
    os.makedirs(os.path.join(root, ".tmp-6-0123abcd", "images"))
    open(os.path.join(root, ".upload-0123abcd.zip"), "wb").write(b"x")
    outside = tmp_path / "outside"; outside.mkdir(); (outside / "keep.txt").write_text("k")
    os.symlink(outside / "keep.txt", os.path.join(root, ".upload-aaaaaaaa.zip"))     # a link is never followed or removed
    os.symlink(outside, os.path.join(root, ".tmp-7-aaaaaaaa"))
    os.symlink(outside, os.path.join(root, ".old-7-aaaaaaaa"))
    for n in (".old-6-XYZ", ".tmp-abc", ".oldfoo", ".upload-0123abcd.zip.bak"):        # near misses on the names
        os.mkdir(os.path.join(root, n))
    open(os.path.join(root, "notes.txt"), "w").write("mine")
    before = sorted(os.listdir(root))
    got = sifter.sweep_leftovers()                                                     # the default age: one hour
    assert got["removed"] == 0 and got["restored"] == 0 and got["errors"] == 0, got
    assert sorted(os.listdir(root)) == before
    got = sifter.sweep_leftovers(age=0)                                                # now everything of its own is old
    assert got == {"removed": 2, "restored": 1, "kept": 3, "errors": 0}, got         # .tmp + .upload gone, batch 6 back, 3 links kept
    left = sorted(os.listdir(root))
    assert "6" in left and ".old-6-0123abcd" not in left and ".tmp-6-0123abcd" not in left and ".upload-0123abcd.zip" not in left
    for n in (".upload-aaaaaaaa.zip", ".tmp-7-aaaaaaaa", ".old-7-aaaaaaaa", ".old-6-XYZ", ".tmp-abc", ".oldfoo",
              ".upload-0123abcd.zip.bak", "notes.txt", "5", "people.sqlite"):
        assert n in left or n == "people.sqlite", n
    assert (outside / "keep.txt").read_text() == "k"
    assert client.get("/api/sifter/batches").status_code == 200


def test_sweep_puts_back_the_only_copy_and_drops_spare_ones(env):
    client, d, sifter = env
    root = os.path.join(d, "sifter")
    assert up(client, make_zip(bid="8")).status_code == 200

    def old(bid, tag, imp=True):
        p = os.path.join(root, f".old-{bid}-{tag}")
        os.mkdir(p)
        if imp:
            open(os.path.join(p, "import.json"), "w").write(json.dumps({"tag": tag}))
        time.sleep(0.02)
        return p

    old("7", "00000001"); old("7", "00000002"); old("7", "00000003", imp=False)       # batch 7 is gone: newest with an import.json wins
    old("8", "00000001")                                                               # batch 8 is there: its old copy is spare
    old("9", "00000001", imp=False)                                                    # nothing to restore: left for a person
    got = sifter.sweep_leftovers(age=0)
    assert got == {"removed": 3, "restored": 1, "kept": 1, "errors": 0}, got
    assert json.load(open(os.path.join(root, "7", "import.json"))) == {"tag": "00000002"}
    assert sorted(n for n in os.listdir(root) if n.startswith(".old-")) == [".old-9-00000001"]
    assert json.load(open(os.path.join(root, "8", "import.json")))["batchId"] == "8"  # the live batch is untouched
    assert client.get("/api/sifter/batches").status_code == 200                        # a restored stub does not break the list
    assert sifter.sweep_leftovers(age=0) == {"removed": 0, "restored": 0, "kept": 1, "errors": 0}


# ---- an upload whose fields are the wrong kind of thing must not break a page for anyone ---------------------------

JUNK = [[], [1, [2]], {}, {"a": {"b": 1}}, 0, -1, 10 ** 30, 1.5, True, False, None, "", "x" * 20000, "  ", "<b>&\u0000퟿",
        ["a", {"b": None}], "1e999", "NaN", "0149", {"scryfall_id": "s1"}]
FIELDS = ("sequenceId", "name", "setName", "setAbbreviation", "cardNumber", "rarity", "printing", "language", "condition",
          "confidence", "pricing", "marketPrice", "bin", "legacyId", "matched", "quantity", "productId", "tcgplayerId",
          "skuId", "scryfall", "kind", "owner", "source", "qty", "price", "stack", "card", "flags", "batchId", "hasImage",
          "scanDay", "createdAt", "updatedAt", "id", "note", "pk", "priceDay", "scanPrice")


def _junk_zip(bid, kind):
    """One item per (junk value): every field of the item is that value. `kind` picks which list they go in."""
    items = [{**{f: v for f in FIELDS}, "batchItemId": str(9000 + n)} for n, v in enumerate(JUNK)]
    items += [{"batchItemId": str(9500 + n), FIELDS[n % len(FIELDS)]: v, "name": "Lightning Bolt", "legacyId": 111}
              for n, v in enumerate(JUNK * 2)]
    good = None if kind == "matched" else []
    return make_zip(bid=bid, matched=items if kind == "matched" else good, unident=items if kind != "matched" else [],
                    images={"9000": JPEG + b"z"}, batch={"id": int(bid), "name": JUNK[n_ % len(JUNK)] if (n_ := int(bid)) else None,
                                                         "externalId": [1], "notes": {"a": []}},
                    manifest_extra={"kind": ["x"], "exportedAt": {"a": 1}, "extra": JUNK})


def test_junk_in_every_field_breaks_no_page(env):
    client, d, sifter = env
    assert up(client, make_zip(bid="1")).status_code == 200            # someone else's ordinary batch
    n = 0
    for bid, kind in (("3", "matched"), ("4", "unidentified"), ("12", "matched"), ("13", "matched"), ("14", "unidentified")):
        r = up_as(client, _junk_zip(bid, kind), "Bo")
        assert r.status_code in (200, 400), (bid, r.status_code, r.text[:300])   # refused cleanly is fine; a 500 is not
        n += r.status_code == 200
    assert n >= 1, "every junk zip was refused, so nothing was proved"
    ready(client)
    paths = ["/batches", "/owners", "/me", "/stacks", "/value", "/value/cards", "/cards", "/requests", "/export.csv", "/people",
             "/stacks?owner=Bo", "/stacks?q=bolt", "/stacks?view=shared", "/stacks?view=lack&owner=Bo", "/cards?owner=Bo",
             "/cards?flag=name", "/cards?kind=unidentified", "/value?owner=Bo", "/value/cards?owner=Bo"]
    paths += [f"/stacks?sort={s}" for s in list(sifter.STACK_SORTS) + ["nope"]]
    paths += [f"/cards?sort={s}" for s in ("name", "price", "batch", "confidence", "nope")]
    for p in paths:
        r = client.get("/api/sifter" + p)
        assert r.status_code < 500, (p, r.status_code, r.text[:300])
    cards = client.get("/api/sifter/cards?owner=Bo&limit=500").json()
    rows = cards["items"] if isinstance(cards, dict) and "items" in cards else cards
    assert rows, "no junk rows came back, so the per-card pages were not exercised"
    for i in rows[:80]:
        r = client.get(f"/api/sifter/cards/{i['batchId']}/{i['batchItemId']}")
        assert r.status_code < 500, (i["batchItemId"], r.text[:300])
        if i.get("stack"):
            r = client.get("/api/sifter/stack", params={"key": i["stack"]})
            assert r.status_code < 500, (i["stack"], r.text[:300])
    one = client.get("/api/sifter/cards?owner=Shane").text                # and the other person's cards are as they were
    assert "Lightning Bolt" in one


def test_what_an_upload_stores_is_cleaned(env, monkeypatch):
    client, d, sifter = env
    it = {"batchItemId": "1", "name": 5, "setAbbreviation": ["x"], "bin": True, "rarity": "r" * 9000, "pricing": 1.5, "legacyId": 111,
          "skus": [{"a": 1}], "scryfall": "mine", "flags": "x", "owner": "Shane", "big": 10 ** 30, "k" * 65: 1, "note": None}
    loose, strict = sifter._clean_item(it, False), sifter._clean_item(it, True)
    assert loose == {"batchItemId": "1", "name": "5", "bin": None, "rarity": "r" * 500, "pricing": 1.5, "legacyId": 111,
                     "skus": [{"a": 1}], "big": None, "note": None}
    # from someone who does not run Stacks: the closed record, and nothing else
    assert strict == {"batchItemId": "1", "name": "5", "setAbbreviation": None, "bin": None, "rarity": "r" * 80, "pricing": 1.5, "legacyId": 111}
    assert sifter._clean_item({str(n): n for n in range(500)}, True) == {}
    assert len(sifter._clean_item({str(n): n for n in range(500)}, False)) == sifter.MAX_FIELDS

    # the same junk, sent by a guest account: stored without any nested value, and no page breaks for her or for Shane
    from app import sifter_people as PP
    root = os.path.join(d, "sifter")
    os.makedirs(root, exist_ok=True)
    assert up(client, make_zip(bid="1")).status_code == 200
    PP.add(root, "boss@example.test", "Shane", admin=True)
    PP.add(root, "ana@example.test", "Ana")
    who = {"login": "ana@example.test"}
    monkeypatch.setattr(sifter, "resolve_login", lambda req: who["login"])
    r = up(client, _junk_zip("3", "matched"))
    assert r.status_code == 200, r.text[:300]
    for it in json.load(open(os.path.join(root, "3", "matched.json")))["items"]:
        assert all(v is None or isinstance(v, (str, int, float, bool)) for v in it.values()), it
        assert not (set(it) & sifter.OWN_FIELDS)
    ready_as = lambda: [sifter.ensure_index(background=False) for _ in range(3)]
    ready_as()
    for login in ("ana@example.test", "boss@example.test"):
        who["login"] = login
        for p in ("/batches", "/owners", "/stacks", "/value", "/value/cards", "/cards", "/export.csv", "/requests",
                  "/stacks?view=shared", "/stacks?owner=Ana", "/cards?owner=Ana"):
            r = client.get("/api/sifter" + p)
            assert r.status_code == 200, (login, p, r.status_code, r.text[:300])


def test_bug10_names_in_any_alphabet_and_one_bad_name_is_one_person(env):
    client, d, sifter = env
    for good in ("José", "Zoë", "Łukasz", "José", "李", "O'Neil", "Ana-Lu 2"):
        assert sifter.clean_owner(good), good
    assert sifter.clean_owner("José") == "José"                       # typed with a combining accent: same person
    for bad in ("<b>", "a/b", "_x", "-x", " ", "x" * 33, "a‮b", "a\nb<", "a@b", "a;b", "=1+1", "a\u0000"):
        try:
            assert sifter.clean_owner(bad) is None, bad
        except sifter.BadImport:
            pass
    assert up_as(client, make_zip(bid="1"), "José").status_code == 200
    assert [b["owner"] for b in client.get("/api/sifter/batches").json()] == ["José"]
    assert client.get("/api/sifter/stacks", params={"owner": "josé"}).status_code == 200
    # the hand-kept list: one unusable name used to throw the whole file away and lock everybody out
    with open(os.path.join(d, "sifter", "people.json"), "w") as f:
        json.dump({"people": {"boss@example.test": "Shane", "eve@example.test": "<script>", "zoe@example.test": "Zoë"},
                   "admins": ["boss@example.test", "eve@example.test"]}, f)
    doc = sifter.load_people()
    assert doc["people"] == {"boss@example.test": "Shane", "zoe@example.test": "Zoë"} and doc["admins"] == {"boss@example.test"}


def test_bug8_asking_for_the_price_state_does_not_wait_behind_a_write(env, monkeypatch):
    client, d, sifter = env
    P = sifter.P
    os.makedirs(os.path.join(d, "sifter"), exist_ok=True)
    monkeypatch.setattr(P, "live", lambda: True)
    P._state.update(state="refreshing")
    got = []
    with P._lock:                                                      # a day's prices being written
        t = threading.Thread(target=lambda: got.append(P.ensure(os.path.join(d, "sifter"), lambda: [])), daemon=True)
        t.start(); t.join(5)
        assert got == ["refreshing"], "ensure() waited for the writer"
    P._state.update(state="idle")


def test_bug11_a_failed_price_seed_waits_before_it_runs_again(env, monkeypatch):
    client, d, sifter = env
    assert up(client, make_zip()).status_code == 200
    ready(client)
    P, runs = sifter.P, []

    def boom(root, src, sids):
        runs.append(1)
        raise OSError("price file is read-only")

    monkeypatch.setattr(P, "live", lambda: True)
    monkeypatch.setattr(P, "seed_from_bulk", boom)
    monkeypatch.setattr(P, "ensure", lambda *a, **k: "idle")
    sifter._seed["tick"] = True                                        # no hourly thread in a test

    def settle():
        for _ in range(200):
            if not sifter._seed["running"]:
                return
            time.sleep(0.01)
        raise AssertionError("seed thread did not finish")

    for _ in range(5):                                                 # five page loads
        sifter.ensure_prices(); settle()
    assert len(runs) == 1, runs                                        # was 5: a full re-read of the bulk file each time
    sifter._seed["failed_at"] = time.time() - P.RETRY - 1              # a quarter of an hour later it may try again
    sifter.ensure_prices(); settle()
    assert len(runs) == 2


# ---- review findings M1-M3 (2026-11-17): what a guest's batch leaves behind, and how an upload is received ---------

def _guest(client, d, sifter, monkeypatch):
    from app import sifter_people as PP
    root = os.path.join(d, "sifter")
    os.makedirs(root, exist_ok=True)
    PP.add(root, "boss@example.test", "Shane", admin=True)
    PP.add(root, "ana@example.test", "Ana")
    who = {"login": "ana@example.test"}
    monkeypatch.setattr(sifter, "resolve_login", lambda req: who["login"])
    return root, who


def test_a_guest_batch_stores_only_short_fixed_fields_and_its_own_size(env, monkeypatch):
    env[2].ensure_index(background=False)  # a guest's upload waits for the card index (note 2, R2)
    client, d, sifter = env
    root, who = _guest(client, d, sifter, monkeypatch)
    fat = {"junk": ["x" * 1000] * 300, "kind": "export", "counts": {"matched": 3, "deep": {"a": 1}, **{f"k{n}": n for n in range(100)}},
           "totals": ["not", "an", "object"], "exportedAt": "2026-10-20T20:00:00Z" + "z" * 5000}
    batch = {"id": 7, "name": "n" * 9000, "externalId": {"a": 1}, "notes": {"x": ["y"] * 500}, "sellerKey": "s" * 4000}
    assert up(client, make_zip(bid="7", manifest_extra=fat, batch=batch)).status_code == 200
    imp = json.load(open(os.path.join(root, "7", "import.json")))
    assert set(imp["manifest"]) <= set(sifter.MANIFEST_KEEP) and "totals" not in imp["manifest"]
    assert len(imp["manifest"]["counts"]) <= 16 and "deep" not in imp["manifest"]["counts"]
    assert "exportedAt" not in imp["manifest"] and imp["exportedAt"] is None   # a date followed by 5,000 letters is not a date
    b = json.load(open(os.path.join(root, "7", "batch.json")))
    assert b == {"id": 7, "name": "n" * 80}                                    # 80 bytes of printable text, whatever was sent
    assert os.path.getsize(os.path.join(root, "7", "import.json")) < 4096 and os.path.getsize(os.path.join(root, "7", "batch.json")) < 1024
    assert len(client.get("/api/sifter/batches").text) < 2048
    # the size is written down at import, so the ceilings never have to walk the pictures again
    assert imp["bytes"] > 0 and sifter.usage_of("Ana") == {"batches": 1, "items": 4, "bytes": imp["bytes"]}
    monkeypatch.setattr(sifter, "_tree_bytes", lambda p: (_ for _ in ()).throw(AssertionError("walked the folder")))
    assert sifter.usage_of("ana")["bytes"] == imp["bytes"]
    monkeypatch.undo()
    monkeypatch.setattr(sifter, "resolve_login", lambda req: "boss@example.test")
    assert up(client, make_zip(bid="8", manifest_extra={"junk": [1, 2]}, batch={"id": 8, "name": "mine", "notes": {"a": 1}})).status_code == 200
    assert json.load(open(os.path.join(root, "8", "import.json")))["manifest"]["junk"] == [1, 2]      # the owner's own export is kept whole
    assert json.load(open(os.path.join(root, "8", "batch.json")))["notes"] == {"a": 1}
    # a batch from before sizes were recorded is still measured
    imp8 = json.load(open(os.path.join(root, "8", "import.json"))); del imp8["bytes"]
    json.dump(imp8, open(os.path.join(root, "8", "import.json"), "w"))
    assert sifter.usage_of("Shane")["bytes"] > 0


def test_one_upload_per_guest_and_a_stalled_upload_gives_its_slot_back(env, monkeypatch):
    env[2].ensure_index(background=False)  # a guest's upload waits for the card index (note 2, R2)
    client, d, sifter = env
    root, who = _guest(client, d, sifter, monkeypatch)
    sifter._receiving.add("ana")                                       # her earlier upload is still coming in
    r = up(client, make_zip(bid="7"))
    assert r.status_code == 429 and "still coming in" in r.text, r.text
    who["login"] = "boss@example.test"
    assert up(client, make_zip(bid="8")).status_code == 200            # nobody else is held up by it
    sifter._receiving.discard("ana")
    who["login"] = "ana@example.test"
    monkeypatch.setattr(sifter, "UPLOAD_SECONDS", 0)                   # the body does not arrive in time
    r = up(client, make_zip(bid="7"))
    assert r.status_code == 408, r.text
    assert sifter._receiving == set() and _leftovers(d) == []          # her turn and the file are given back
    assert sifter._uploads.acquire(blocking=False) and sifter._uploads.acquire(blocking=False)   # and both slots are free
    sifter._uploads.release(); sifter._uploads.release()
    monkeypatch.setattr(sifter, "UPLOAD_SECONDS", 900.0)
    assert up(client, make_zip(bid="7")).status_code == 200
    monkeypatch.setattr(sifter, "GUEST_BYTES", 1)                      # refused for room: her turn is given back too
    assert up(client, make_zip(bid="9")).status_code == 413 and sifter._receiving == set()
    big = sifter._clean_item({"batchItemId": 10 ** 20, "sequenceId": 10 ** 20}, True)                # an id past 2**53 stays an id
    assert big == {"batchItemId": str(10 ** 20), "sequenceId": None} and sifter._item_id(big) == str(10 ** 20)


def test_a_row_borrows_a_product_id_only_from_its_own_persons_rows(env):
    """Design note 2, R1 (budget breaker F1): another person's card with the same name must not hand its product id
    to a push-history row, in either direction."""
    c = env[0]; ready(c)
    mine = [{"batchItemId": "h1", "name": "Mystery Card", "setName": "Nowhere", "cardNumber": "7", "printing": "Foil", "quantity": 2, "pricing": 4.0}]
    assert up_as(c, make_zip(bid="700", matched=mine, unident=[], images={}, manifest_extra={"kind": "push-history"}), "Shane").status_code == 200
    def shane():
        r = c.get("/api/sifter/stacks", params={"kind": "matched", "owner": "Shane"}).json()
        seen = sorted(set(r) - {"facets", "people"})  # the filter lists and the people totals hold everyone by design (note 2, exempt list)
        return json.dumps({k: r[k] for k in seen}, sort_keys=True)
    before = shane()
    theirs = [bolt("g1", 1, name="Mystery Card", setName="Nowhere", cardNumber="7", printing="Foil", legacyId=111, pricing=2000.0)]
    assert up_as(c, make_zip(bid="701", matched=theirs, unident=[], images={}), "Ana").status_code == 200
    assert shane() == before
    s = [x for x in c.get("/api/sifter/stacks", params={"kind": "matched", "owner": "Shane"}).json()["items"] if x["name"] == "Mystery Card"]
    assert len(s) == 1 and s[0]["tcg"] is None and s[0]["stack"].startswith("n") and s[0]["owners"] == {"Shane": 2}


def test_a_price_below_a_cent_is_no_price_from_a_guest_and_never_a_divisor(env, monkeypatch):
    """Design note 2, R4 (budget breaker F2): 1e-320 is inside 0..1,000,000 and still not a price."""
    from app import sifter
    for v, want in ((1e-320, 0.0), (5e-324, 0.0), (0.004, 0.0), (-0.0, 0.0), ("0.00001", 0.0), (0.005, 0.01), (1.239, 1.24), (2e6, None), (0, 0.0)):
        got = sifter._guest_item({"batchItemId": "1", "pricing": v, "marketPrice": v})
        assert got["pricing"] == want and got["marketPrice"] == want, (v, got)
        assert got["pricing"] is None or "-" not in json.dumps(got["pricing"])
    c = env[0]; ready(c)
    tiny = [bolt("t1", 1, name="Tiny", legacyId=4243, cardNumber="3", pricing=1e-320)]
    assert up_as(c, make_zip(bid="702", matched=tiny, unident=[], images={}), "Shane").status_code == 200  # stored as sent: the owner's upload
    for path in ("/api/sifter/value", "/api/sifter/value/cards"):
        r = c.get(path, params={"range": "scan"})
        assert r.status_code == 200 and "Infinity" not in r.text and "NaN" not in r.text, (path, r.status_code)


def test_the_one_who_runs_stacks_speaks_for_a_shared_stack(env, monkeypatch):
    """Design note 2, ranking rule (budget breaker F4): on a product both hold, a guest's name, set, price, flags and
    scan do not show; the guest adds quantity, a name in the owners and a scan count."""
    from app import sifter
    c = env[0]; ready(c)
    monkeypatch.setattr(sifter, "first_names", lambda: {"shane"})
    mine = [bolt("m1", 1, legacyId=111, pricing=1.5)]
    assert up_as(c, make_zip(bid="800", matched=mine, unident=[], images={}), "Shane").status_code == 200
    def stack(owner=None):
        r = c.get("/api/sifter/stacks", params={"kind": "matched", **({"owner": owner} if owner else {})}).json()
        return [x for x in r["items"] if x["tcg"] == 111][0]
    alone = stack()
    for bid, who in (("799", "Ana"), ("801", "Aaron"), ("802", "Zed")):  # batch before and after his; names before and after his
        theirs = [bolt("g1", 1, name="Not That Card", setName="Wrong Set", cardNumber="999", rarity="Mythic", legacyId=111, pricing=999999.0),
                  bolt("g2", 2, name="Not That Card", setName="Wrong Set", cardNumber="999", rarity="Mythic", legacyId=111, pricing=999999.0)]
        assert up_as(c, make_zip(bid=bid, matched=theirs, unident=[], images={"g1": JPEG + b"g"}), who).status_code == 200
    both = stack()
    for k in ("name", "setName", "cardNumber", "rarity", "price", "was", "flags", "cover", "first"):
        assert both[k] == alone[k], k
    assert both["qty"] == 7 and both["owners"] == {"Shane": 1, "Ana": 2, "Aaron": 2, "Zed": 2} and both["scans"] == alone["scans"] + 3
    assert both["value"] == 10.5  # 1 of his at his price + 6 of theirs at his price
    assert json.dumps(stack("Shane"), sort_keys=True) == json.dumps(alone, sort_keys=True)
    def card(owner=None):
        r = c.get("/api/sifter/stacks", params={"kind": "matched", "group": "card", **({"owner": owner} if owner else {})}).json()
        return [x for x in r["items"] if x["owners"].get("Shane")][0]
    one = card("Shane")
    other = [bolt("o1", 1, name=mine[0]["name"], setName="Other Printing", cardNumber="5", rarity="Mythic", legacyId=222, pricing=999999.0)]
    assert up_as(c, make_zip(bid="803", matched=other, unident=[], images={"o1": JPEG + b"o"}), "Ana").status_code == 200
    shared = card()
    for k in ("name", "setName", "cardNumber", "rarity", "price", "was", "low", "flags", "cover", "first"):
        assert shared.get(k) == one.get(k), k
    assert shared["nprint"] == 2 and shared["qty"] == 8 and json.dumps(card("Shane"), sort_keys=True) == json.dumps(one, sort_keys=True)
    d = sifter.price_detail(both["stack"])
    assert d["scanPrice"] == 1.5 and d["now"] == alone["price"]  # the drawer: his scan price, not the largest of anyone's
    monkeypatch.setattr(sifter, "first_names", lambda: set())  # nobody runs it: first by name, and still one speaker
    assert stack()["name"] == "Not That Card" and stack()["owners"]["Shane"] == 1


def test_a_guest_product_id_is_kept_only_when_the_card_index_knows_it(env, monkeypatch):
    """Design note 2, R2: a made-up id is dropped (the card files by name); with no index to check, the upload waits."""
    from app import sifter
    c, root = env[0], env[1]; ready(c)
    z = make_zip(bid="900", matched=[bolt("a", 1, legacyId=111), bolt("b", 2, legacyId=987654321, name="Made Up")], unident=[], images={})
    p = os.path.join(root, "g.zip"); open(p, "wb").write(z)
    res = sifter.import_zip(p, "Ana", True)
    assert any("1 cards named a product" in w for w in res["warnings"])
    got = {i["batchItemId"]: i.get("legacyId") for i in sifter.load_batch_items("900")}
    assert got == {"a": 111, "b": None}
    monkeypatch.setattr(sifter, "ensure_index", lambda background=True: "building")
    with pytest.raises(sifter.NotReady):
        sifter.import_zip(p, "Ana", True)
    open(p, "wb").write(make_zip(bid="901", matched=[bolt("a", 1, legacyId=987654321)], unident=[], images={}))
    assert sifter.import_zip(p, "Shane", False)["matched"] == 1  # the one who runs it is not held up, and keeps his id
    assert sifter.load_batch_items("901")[0]["legacyId"] == 987654321


def test_the_guest_ceilings_bind_all_guests_together(env, monkeypatch):
    """Design note 2, R5: the shelf for guests has one size however many people are invited."""
    env[2].ensure_index(background=False)
    client, d, sifter = env
    from app import sifter_people as PP
    root = os.path.join(d, "sifter")
    os.makedirs(root, exist_ok=True)
    PP.add(root, "boss@example.test", "Shane", admin=True)
    PP.add(root, "ana@example.test", "Ana"); PP.add(root, "bo@example.test", "Bo")
    who = {"login": "boss@example.test"}
    monkeypatch.setattr(sifter, "resolve_login", lambda req: who["login"])
    assert up(client, make_zip(bid="1")).status_code == 200            # the owner's 4 cards never count
    monkeypatch.setattr(sifter, "ALL_GUEST_ITEMS", 6)
    who["login"] = "ana@example.test"
    assert up(client, make_zip(bid="2")).status_code == 200            # 4 of 6
    who["login"] = "bo@example.test"
    r = up(client, make_zip(bid="3"))
    assert r.status_code == 413 and "shelf for guests" in r.text, r.text   # 4 + 4 > 6, though Bo holds nothing
    assert sifter.guest_items_held() == 4 and sorted(n for n in os.listdir(root) if n[0].isdigit()) == ["1", "2"]
    monkeypatch.setattr(sifter, "ALL_GUEST_ITEMS", 30_000)
    monkeypatch.setitem(sifter.GUEST_DISTINCT, "bin", 3)               # Shane's and Ana's batches use Bin1, Bin2, Bin9
    odd = [bolt("x1", 1, legacyId=111, bin="Bo's own bin")]
    r = up(client, make_zip(bid="3", matched=odd, unident=[], images={}))
    assert r.status_code == 413 and "between them" in r.text, r.text   # a 4th value across the guests, his first
    who["login"] = "boss@example.test"
    assert up(client, make_zip(bid="4", matched=odd, unident=[], images={})).status_code == 200


def test_nothing_a_guest_adds_moves_the_owners_own_numbers(env, monkeypatch):
    """Design note 2, R7. The owner's collection has the real shape (a full export with product ids and a push history
    without them). Guests then add the worst they can: his names under other products, other names under his
    products, a made-up product, tiny and huge prices, scans, in batches numbered before and after his and under
    names sorting before and after his; and prices for a guest's card move on days his do not. Every view of HIS
    cards answers the same, cache warm, and on the shared shelf his stacks keep his text and price.
    Exempt by design: the filter lists, the people totals and list, the shared day axis, owners and total quantity."""
    env[2].ensure_index(background=False)
    client, d, sifter = env
    from app import sifter_people as PP, sifter_prices as P
    root = os.path.join(d, "sifter"); os.makedirs(root, exist_ok=True)
    PP.add(root, "boss@example.test", "Shane", admin=True)
    for login, name in (("a@example.test", "Aaron"), ("z@example.test", "Zed")):
        PP.add(root, login, name)
    who = {"login": "boss@example.test"}
    monkeypatch.setattr(sifter, "resolve_login", lambda req: who["login"])
    assert up(client, make_zip(bid="500")).status_code == 200                      # ids 111, 222, 333 and one unidentified
    push = [{"batchItemId": "h1", "name": "Lightning Bolt", "setName": "Magic 2011", "cardNumber": "149", "printing": "Normal", "quantity": 4, "pricing": 1.5},
            {"batchItemId": "h2", "name": "Mystery Card", "setName": "Nowhere", "cardNumber": "7", "printing": "Foil", "quantity": 2, "pricing": 4.0},
            {"batchItemId": "h3", "name": "Sol Ring", "setName": "Commander Masters", "cardNumber": "400", "printing": "Foil", "quantity": 1}]
    assert up(client, make_zip(bid="501", matched=push, unident=[], images={}, manifest_extra={"kind": "push-history"})).status_code == 200
    today = P._dt.date.fromisoformat(P.today())
    day = lambda back: (today - P._dt.timedelta(days=back)).isoformat()
    P.record(root, day(20), [("s1", "normal", 1.0), ("s2", "foil", 10.0)])
    P.record(root, day(10), [("s1", "normal", 2.0)], marks={"last_day": day(10)})

    paths = ["/stacks?owner=Shane&limit=500", "/stacks?owner=Shane&group=card", "/stacks?owner=Shane&sort=value", "/cards?owner=Shane&limit=500",
             "/cards?batch=501", "/stack?key={bolt}&owner=Shane", "/value/cards?owner=Shane&range=scan&limit=200",
             "/value/cards?owner=Shane&range=30&limit=200", "/value/cards?owner=Shane&range=all&sort=pct&limit=200"]

    def his():
        who["login"] = "boss@example.test"
        st = client.get("/api/sifter/stacks?owner=Shane&limit=500").json()
        bolt_key = next(x["stack"] for x in st["items"] if x["tcg"] == 111)
        out = {}
        for p_ in paths:
            r = client.get("/api/sifter" + p_.replace("{bolt}", bolt_key))
            assert r.status_code == 200, (p_, r.status_code, r.text[:200])
            doc = r.json()
            for k in ("facets", "people", "owners"):
                doc.pop(k, None) if isinstance(doc, dict) else None
            out[p_] = doc
        out["csv"] = client.get("/api/sifter/export.csv?owner=Shane").text
        for rng in ("scan", "7", "30", "all"):
            v = client.get(f"/api/sifter/value?owner=Shane&range={rng}").json()
            mine = [x for x in v["people"] if x["owner"] == "Shane"]
            out["value " + rng] = {"series": dict(zip(v["days"], v["series"]["Shane"])), "me": mine,
                                   **{k: v[k] for k in ("up", "down", "moved", "top", "counts")}}
        out["drawer"] = {k: sifter.price_detail(k) for k in sorted(x["stack"] for x in st["items"])}
        shelf = {x["stack"]: x for x in client.get("/api/sifter/stacks?limit=500").json()["items"]}
        out["shelf"] = {k: {f: shelf[k][f] for f in ("name", "setName", "setAbbreviation", "cardNumber", "rarity", "printing", "price", "was",
                                                      "flags", "cover", "first", "scryfall", "tcg")} for k in sorted(x["stack"] for x in st["items"])}
        cards = {x["stack"]: x for x in client.get("/api/sifter/stacks?group=card&limit=60").json()["items"]}
        mine = client.get("/api/sifter/stacks?owner=Shane&group=card").json()["items"]
        out["shelf cards"] = {x["stack"]: {f: cards[x["stack"]].get(f) for f in ("name", "setName", "cardNumber", "rarity", "price", "was", "low",
                                                                                    "flags", "cover", "first")} for x in mine}
        return out

    before = his()
    assert before["value 30"]["series"] and len(before["shelf"]) >= 4
    worst = [bolt("g1", 1, name="Lightning Bolt", legacyId=222, pricing=999999.0),                    # his name, another real product
             bolt("g2", 2, name="Not A Bolt", setName="Wrong", cardNumber="1", rarity="Mythic", legacyId=111, pricing=1e-320),  # his product
             bolt("g3", 3, name="Not A Bolt", setName="Wrong", cardNumber="1", rarity="Mythic", legacyId=111, pricing=999999.0),
             bolt("g4", 4, name="Mystery Card", setName="Nowhere", cardNumber="7", printing="Foil", legacyId=987654, pricing=2000.0),  # made up
             bolt("g5", 5, name="Mystery Card", setName="Nowhere", cardNumber="7", printing="Foil", legacyId=333, pricing=0.004),
             bolt("g6", 6, name="Sol Ring", setName="Commander Masters", cardNumber="400", printing="Foil", legacyId=222, pricing=5e-324),
             bolt("g7", 7, name="Lightning Bolt (Borderless)", setName="Other", cardNumber="9", printing="Foil", legacyId=None, pricing=77777.0),
             bolt("g8", 8, name="Counterspell", setName="Zendikar Rising", cardNumber="50", legacyId=333, pricing=123456.0)]
    pics = {i["batchItemId"]: JPEG + i["batchItemId"].encode() for i in worst}
    for login, bid in (("a@example.test", "499"), ("z@example.test", "502"), ("a@example.test", "9999"), ("z@example.test", "3")):
        who["login"] = login
        r = up(client, make_zip(bid=bid, matched=worst, unident=[{"batchItemId": "u1", "name": "", "bin": "x"}], images=pics))
        assert r.status_code == 200, r.text[:300]
        assert his() == before, bid                                               # and again with the caches warm
    P.record(root, day(15), [("s3", "normal", 500.0), ("s2", "normal", 900.0)])   # guest-only keys, on a day his do not move
    P.record(root, day(0), [("s3", "normal", 900000.0), ("s2", "normal", 1.0)])   # and on a day later than any of his
    after = his()
    for k in before:
        if k.startswith("value "):                                                # the day axis is shared: his worth on his days is the test
            for dy, val in before[k]["series"].items():
                assert after[k]["series"][dy] == val, (k, dy)
            assert after[k]["series"][day(0)] == before[k]["series"][day(10)]     # nothing of his moved on the guests' days
            for f in ("me", "up", "down", "moved", "top", "counts"):
                assert after[k][f] == before[k][f], (k, f)
        else:
            assert after[k] == before[k], k
    who["login"] = "a@example.test"
    for p_ in ("/stacks?limit=500", "/stacks?group=card", "/value?range=scan", "/value/cards?range=scan&limit=200", "/value?range=all", "/export.csv"):
        r = client.get("/api/sifter" + p_)
        assert r.status_code == 200 and "Infinity" not in r.text and "NaN" not in r.text, (p_, r.status_code)


def test_value_views_of_the_shared_shelf_use_the_speakers_price_among_priced_rows(env, monkeypatch):
    """Plan-check nit 2: the value views see priced rows only, so when the owner's row of a shared stack has no price
    the first priced holder speaks there; and making someone the owner changes the answer at once (cache key)."""
    from app import sifter
    c = env[0]; ready(c)
    monkeypatch.setattr(sifter, "first_names", lambda: {"shane"})
    assert up_as(c, make_zip(bid="800", matched=[bolt("m1", 1, legacyId=111, pricing=None)], unident=[], images={}), "Shane").status_code == 200
    assert up_as(c, make_zip(bid="801", matched=[bolt("g1", 1, legacyId=111, pricing=7.0)], unident=[], images={}), "Zed").status_code == 200
    assert up_as(c, make_zip(bid="802", matched=[bolt("a1", 1, legacyId=111, pricing=3.0)], unident=[], images={}), "Ana").status_code == 200
    row = lambda: [m for m in c.get("/api/sifter/value/cards", params={"range": "scan", "limit": 200}).json()["items"]][0]
    assert row()["now"] == 3.0 and row()["qty"] == 2             # Ana before Zed by name; the unpriced card is not in a value view
    monkeypatch.setattr(sifter, "first_names", lambda: {"zed"})
    assert row()["now"] == 7.0                                   # not the answer cached a moment ago
    st = [x for x in c.get("/api/sifter/stacks", params={"kind": "matched"}).json()["items"] if x["tcg"] == 111][0]
    assert st["price"] == 7.0 and st["qty"] == 3 and st["value"] == 21.0   # the page: speaker's price for every holder's cards


def test_a_damaged_row_in_the_price_file_is_skipped_not_a_failed_page(env):
    """Review M1 on the history columns: a held key whose only rows are damaged has no history at all (never an empty
    one), and a row out of day order is left out so the columns stay sorted."""
    from app import sifter, sifter_prices as P
    c = env[0]; ready(c)
    assert up_as(c, make_zip(bid="500"), "Shane").status_code == 200
    root = sifter.sifter_dir()
    today = P._dt.date.fromisoformat(P.today())
    day = lambda back: (today - P._dt.timedelta(days=back)).isoformat()
    P.record(root, day(9), [("s2", "foil", 10.0)], marks={"last_day": day(1)})
    P.record(root, day(5), [("s2", "foil", 12.0)])
    con = P._con(root)
    con.executemany("INSERT OR REPLACE INTO price VALUES (?,?,?,?)", [
        ("s1", "normal", "not a day", 5.0), ("s1", "normal", day(3), "not a number"), ("s1", "normal", "2026-13-45", 1.0),
        ("s2", "foil", day(7).replace("-", ""), 999.0), ("s2", "foil", "zzzz", 999.0), ("s2", "foil", day(2), float("inf"))])
    con.commit(); con.close()
    hist = P.history(root)
    assert ("s1", "normal") not in hist and list(hist[("s2", "foil")]) == [(day(9), 10.0), (day(5), 12.0)]
    assert all(len(h) for h in hist.values())
    for path in ("/api/sifter/value", "/api/sifter/value?range=all", "/api/sifter/value/cards?range=all", "/api/sifter/stacks", "/api/sifter/value/cards?range=scan"):
        r = c.get(path)
        assert r.status_code == 200 and "Infinity" not in r.text, (path, r.status_code)
    assert sifter.price_detail(next(i["stack"] for i in sifter.pool() if i.get("tcg") == 222))["now"] == 12.0


def test_a_guest_batch_name_and_date_are_short_printable_and_never_break_the_batch_list(env, monkeypatch):
    """Second reader B1 and B2: a lone surrogate in batch.json's name or the manifest's exportedAt made /batches
    answer 500 for everyone; 500 control characters made each row about 6 KB. Also a file an older rule let in."""
    env[2].ensure_index(background=False)
    client, d, sifter = env
    from app import sifter_people as PP
    root = os.path.join(d, "sifter"); os.makedirs(root, exist_ok=True)
    PP.add(root, "boss@example.test", "Shane", admin=True)
    for n in range(3):
        PP.add(root, f"g{n}@example.test", f"Guest{n}")
    who = {"login": "g0@example.test"}
    monkeypatch.setattr(sifter, "resolve_login", lambda req: who["login"])
    one = [bolt("a", 1, legacyId=111)]
    r = up(client, make_zip(bid="10", matched=one, unident=[], images={}, batch={"name": "\ud800x", "externalId": "\udfff"},
                            manifest_extra={"exportedAt": "\udfff"}))
    assert r.status_code == 200 and r.json()["exportedAt"] is None, r.text[:200]
    r = up(client, make_zip(bid="11", matched=one, unident=[], images={}, batch={"name": "\x01" * 500 + "Fine name" + "N" * 500},
                            manifest_extra={"exportedAt": "\x01" * 500}))
    assert r.status_code == 200, r.text[:200]
    r = up(client, make_zip(bid="12", matched=one, unident=[], images={}, manifest_extra={"exportedAt": "2026-10-20T20:00:00.123+02:00"}))
    assert r.status_code == 200 and r.json()["exportedAt"] == "2026-10-20T20:00:00.123+02:00"
    r = up(client, make_zip(bid="12", matched=one, unident=[], images={}, manifest_extra={
        "exportedAt": "2026-10-20", "counts": {"matched": "\ud800\x01 nine", "unidentified": 0, "images": 0},
        "totals": {"matched": "\udfff", "\ud800key": "\ud800"}}))
    assert r.status_code == 200 and all(w.isprintable() for w in r.json()["warnings"]), r.text[:300]   # a count quoted in a warning
    for n in range(3):                                                 # 3 guests x 40 batches, the worst a name and a date can be
        who["login"] = f"g{n}@example.test"
        for b in range(13 if n == 0 else 0, 40):
            z = make_zip(bid=str(1000 * (n + 1) + b), matched=one, unident=[], images={}, batch={"name": "\x01" * 500 + "\U0001F600" * 500},
                         manifest_extra={"exportedAt": "\x07" * 500})
            assert up(client, z).status_code == 200
    with open(os.path.join(root, "10", "batch.json"), "w") as f:      # as an older rule would have stored it
        f.write('{"name": "\\ud800 old", "externalId": "\\udfff"}')
    imp = json.load(open(os.path.join(root, "10", "import.json")))
    with open(os.path.join(root, "10", "import.json"), "w") as f:
        f.write(json.dumps({**imp, "exportedAt": "PLACEHOLDER"}).replace("PLACEHOLDER", "\\udfff" + "\\u0001" * 300))
    for login in ("boss@example.test", "g1@example.test"):
        who["login"] = login
        r = client.get("/api/sifter/batches")
        assert r.status_code == 200 and len(r.content) <= 512 * 1024, (login, r.status_code, len(r.content))
        rows = r.json()
        assert len(rows) == 3 + 27 + 80 and max(len(json.dumps(x)) for x in rows) < 700
        by = {x["batchId"]: x for x in rows}
        assert by["11"]["name"].startswith("Fine name") and len(by["11"]["name"]) <= 80 and by["11"]["exportedAt"] is None
        assert by["10"]["name"] == "old" and by["10"]["exportedAt"] in (None, "")
        for path in ("/api/sifter/stacks", "/api/sifter/cards?batch=10", "/api/sifter/value", "/api/sifter/export.csv"):
            assert client.get(path).status_code == 200, path


def test_two_accounts_cannot_go_by_names_that_differ_only_in_case_in_any_alphabet(env):
    """Second reader M1: SQLite's lower() folds a-z only, so "Éric" and "éric" were two accounts and one owner label."""
    client, d, sifter = env
    from app import sifter_people as PP
    root = os.path.join(d, "sifter"); os.makedirs(root, exist_ok=True)
    PP.add(root, "boss@example.test", "Shane", admin=True)
    t1, t2, t3 = (PP.new_invite(root, "boss@example.test", None) for _ in range(3))
    assert PP.redeem(root, t1, "a@example.test", "Éric", lambda n: False)["name"] == "Éric"
    with pytest.raises(PP.Refused):
        PP.redeem(root, t2, "b@example.test", "éric", lambda n: False)
    with pytest.raises(PP.Refused):
        PP.redeem(root, t2, "b@example.test", "SHANE", lambda n: False)
    with pytest.raises(PP.Refused):
        PP.add(root, "c@example.test", "ÉRIC")
    assert PP.redeem(root, t2, "b@example.test", "Erik", lambda n: False)["name"] == "Erik"   # the refused tries did not spend it
    assert PP.login_for_name(root, "ÉRIC") == "a@example.test" and PP.login_for_name(root, "éric") == "a@example.test"
    assert PP.add(root, "a@example.test", "Éric")["name"] == "Éric"                          # the same account again is no clash


def test_an_error_reply_is_one_short_line_and_never_hands_the_request_back(env, monkeypatch):
    """Second reader, r2: a lone surrogate quoted in an error made the reply itself fail (500), and an error echoed
    its input at full size. Design note 3: one place writes every error reply."""
    import app.main
    env[2].ensure_index(background=False)
    _, d, sifter = env
    root, who = _guest(TestClient(app.main.app), d, sifter, monkeypatch)    # Ana, who does not run Stacks
    c = TestClient(app.main.app, raise_server_exceptions=False)
    r = up(c, make_zip(bid="7", batch={"id": "\ud800"}))
    assert r.status_code == 400 and "does not match" in r.json()["detail"] and len(r.content) < 300, (r.status_code, r.text[:200])
    r = up(c, make_zip(bid="7", batch={"id": "i" * 200_000}))
    assert r.status_code == 400 and len(r.content) < 300
    r = up(c, make_zip(bid="7", manifest_extra={"images": {"k" * 3_000_000: {}}}))
    assert r.status_code == 400 and len(r.content) < 300
    body = {"stack": "p111-normal", "owner": "Shane", "qty": "\ud800", "note": "n" * 60_000}
    r = c.post("/api/sifter/requests", content=json.dumps(body), headers={**XS, "content-type": "application/json"})
    assert r.status_code == 422 and isinstance(r.json()["detail"], str) and "qty" in r.json()["detail"] and len(r.content) < 300, r.text[:300]
    r = c.post("/api/sifter/requests", content=b'{"stack":"\xff\xfe"}', headers={**XS, "content-type": "application/json"})
    assert r.status_code in (400, 422) and len(r.content) < 300
    r = c.get("/api/sifter/stacks", params={"offset": "x" * 50_000})
    assert r.status_code == 422 and len(r.content) < 300 and "offset" in r.json()["detail"]
    r = c.get("/api/sifter/cards/7/" + "z" * 3000)
    assert r.status_code == 400 and r.json() == {"detail": "bad item id"}                    # an ordinary error reads as before
    assert c.get("/api/sifter/nope").status_code == 404 and c.head("/api/sifter/me").status_code == 405
    who["login"] = "nobody@example.test"
    assert c.get("/api/sifter/me").json() == {"detail": "this account is not on the Stacks guest list"}


def test_which_printing_speaks_for_the_owners_card_does_not_depend_on_a_guests_batch(env, monkeypatch):
    """Second reader, build 3: the owner holds two printings of a card; a guest uploads only the second, in a batch
    numbered above his. The card (group=card, everyone) must still show the owner's first printing's set, number,
    picture and first scan. Also: a last_day that is not a day, and a date in non-ASCII digits."""
    c, d, sifter = env
    from app import sifter_people as PP, sifter_prices as P
    root = os.path.join(d, "sifter"); os.makedirs(root, exist_ok=True)
    rows = [scry_row("s1", "Lightning Bolt", "m11", "149", tcg=111), scry_row("s2", "Sol Ring", "cmm", "398", tcg=222),
            scry_row("s4", "Lightning Bolt", "lea", "161", tcg=444), scry_row("s5", "Lightning Bolt", "2xm", "9", tcg=555)]
    with gzip.open(os.path.join(d, "scry", "default-cards-20261004.jsonl.gz"), "wt") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    PP.add(root, "boss@example.test", "Shane", admin=True)
    PP.add(root, "ana@example.test", "Ana"); PP.add(root, "aa@example.test", "Aaron")
    who = {"login": "boss@example.test"}
    monkeypatch.setattr(sifter, "resolve_login", lambda req: who["login"])
    ready(c)
    A = bolt("a1", 1, legacyId=111, pricing=1.5)
    B = bolt("b1", 2, legacyId=444, setName="Limited Edition Alpha", setAbbreviation="LEA", cardNumber="161", pricing=50.0)
    C = bolt("c1", 3, legacyId=555, setName="Double Masters", setAbbreviation="2XM", cardNumber="9", pricing=7.0)
    assert up(c, make_zip(bid="100", matched=[A, B], unident=[], images={"a1": JPEG + b"a", "b1": JPEG + b"b"})).status_code == 200
    assert up(c, make_zip(bid="50", matched=[C], unident=[], images={"c1": JPEG + b"c"})).status_code == 200

    def views():
        who["login"] = "boss@example.test"
        out = {}
        for sort in ("", "&sort=name", "&sort=value", "&sort=recent"):
            r = c.get("/api/sifter/stacks?kind=matched&group=card" + sort).json()
            card = [x for x in r["items"] if x["owners"].get("Shane")][0]
            out["card" + sort] = {k: card.get(k) for k in ("name", "setName", "setAbbreviation", "cardNumber", "rarity", "printing", "price", "was",
                                                            "low", "flags", "cover", "first", "tcg", "scryfall", "condition", "language", "stack")}
            st = c.get("/api/sifter/stacks?kind=matched&limit=500" + sort).json()["items"]
            out["stacks" + sort] = [(x["stack"], x["name"], x["setName"], x["price"], x["cover"], x["first"]) for x in st if x["owners"].get("Shane")]
        out["his"] = [c.get("/api/sifter/stacks?owner=Shane&group=card").json()["items"], c.get("/api/sifter/stacks?owner=Shane").json()["items"]]
        return out

    before = views()
    for login, bid, held in (("ana@example.test", "900", [B]), ("aa@example.test", "1", [C]), ("ana@example.test", "75", [B, C]),
                             ("aa@example.test", "901", [C, B, A])):
        who["login"] = login
        mine = [dict(x, batchItemId="g" + x["batchItemId"], pricing=1.0, setName="Wrong", cardNumber="0") for x in held]
        r = up(c, make_zip(bid=bid, matched=mine, unident=[], images={m["batchItemId"]: JPEG + b"g" for m in mine}))
        assert r.status_code == 200, r.text[:200]
        assert views() == before, (login, bid)

    con = P._con(root)                                                 # a price file whose "last checked" is not a day
    for bad in ("garbage", "2026-13-45", "2026-11-17T10:00:00", "٢٠٢٦-١٠-٢٠", ""):
        con.execute("INSERT OR REPLACE INTO meta VALUES ('last_day', ?)", (bad,)); con.commit()
        P.record(root, P.today(), [("s1", "normal", 2.0 + len(bad))])
        for path in ("/api/sifter/value", "/api/sifter/value?owner=Shane", "/api/sifter/value/cards?range=all", "/api/sifter/stacks"):
            assert c.get(path).status_code == 200, (bad, path)
    con.close()
    assert sifter._when("٢٠٢٦-١٠-٢٠") is None and sifter._when("2026-10-20T20:00:00.1234567Z") is not None
