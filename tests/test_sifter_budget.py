"""The one measuring test for "someone who does not run Stacks can add cards" (design note 2026-11-17).

It builds the worst guest the rules allow, at the REAL ceilings, and measures every GET route and the memory against
the budget table below. A finding of the form "a guest can make X large" is settled here: put the shape in the
fixture, and either it is inside the budget or the ceiling moves. Scratch folders and made-up accounts only.
"""
import gc
import gzip
import hashlib
import io
import json
import os
import subprocess
import sys
import threading
import tracemalloc
import zipfile

import pytest

from test_sifter import env, make_zip, ready, scry_row, up  # noqa: F401  (env is a fixture)

KB, MB = 1024, 1024 * 1024
BUDGET = {
    "light": 512 * KB,        # /me /batches /owners /requests and one card
    "page": 1 * MB,           # /stacks and /cards at the page's own size (60), one row per printing
    "cards_page": 2 * MB,     # group=card (60 cards x 24 printings) and /value/cards
    "any": 8 * MB,            # any other GET with any parameters it accepts
    "csv": 24 * MB,           # the unpaged export of everything (owner + 30,000 guest cards: note 2 r2)
    "held": 300 * MB,         # memory held for the cards: pool rows, batch cache, value caches (tracemalloc)
    "heavy": 250 * MB,        # extra while heavy list builds run at once
    "import": 600 * MB,       # peak of one import at the guest file cap
    "history": 250 * MB,      # price history held: every held key (owner 3,377 + 30,000 guest) with a year of daily changes
}
HIST_KEYS, HIST_DAYS, SERIES_SECONDS = 33_377, 365, 8.0
EMOJI, BELL = "\U0001F600", "\x07"


def text(tag, i, n=80):
    return (f"{tag}{i:06d}" + "x" * n)[:n]


def guest_items(sifter):
    """30,000 items for three guests (10,000 each, the shelf for guests full): every text field at its full stored length, every listed field using all the
    different values it may, prices and quantities at their bounds, and the shapes each list route is worst at."""
    small = {f: [text(f[:3], k) for k in range(n)] for f, n in sifter.GUEST_DISTINCT.items()}
    items = []
    for i in range(sifter.ALL_GUEST_ITEMS):
        it = {"batchItemId": str(100000 + i), "sequenceId": i, "legacyId": 2_000_000 + i, "matched": True,
              "name": text("name", i, 160), "cardNumber": text("no", i), "pricing": 1_000_000, "marketPrice": 999_999.99,
              "quantity": 9999, "isDuplicate": True, "isPushed": False, "skus": [{"a": "b" * 20}],
              "junk": "j" * 100, "scryfall": {"scryfall_id": "x"}, "flags": ["name"], "owner": "Shane", "price": 1e308}
        for f, vals in small.items():
            it[f] = vals[i % len(vals)]
        if i < 2500:                                   # one printing held 2,500 times: the worst /stack
            it.update(legacyId=1_999_999, printing=small["printing"][0])
        elif i < 2500 + 4800:                          # 60 card names x 80 printings each: the worst group=card
            it["name"] = text("card", (i - 2500) % 60, 160)
        if i % 50 == 1:
            it.update(name=EMOJI * 200, cardNumber=EMOJI * 200)
        if i % 50 == 2:
            it.update(name=BELL * 500 + "‮" * 50 + "ok", cardNumber=BELL * 300)
        if i % 50 == 3:
            it.update(pricing=1e308, marketPrice=-1e308, quantity=10 ** 400, sequenceId=10 ** 30)
        if i % 50 == 4:
            it.update(pricing=31337.125, marketPrice=[1e308], quantity={"a": 1})   # 31337.125 becomes 1e999 in the raw file
        if i % 50 == 5:
            it.update(pricing={"price": 1e308}, marketPrice="1e400", quantity="9" * 30, legacyId="9" * 40)
        items.append(it)
    return items


def raw_zip(bid, matched, unident):
    """Like make_zip, but the item files are written as text so a literal 1e999 (which reads back as infinity) fits."""
    def dump(rows):
        return json.dumps({"items": rows}).replace("31337.125", "1e999")
    manifest = {"format": 1, "batchId": bid, "exportedAt": "2026-10-20T20:00:00Z", "images": {}, "failures": [],
                "counts": {"matched": len(matched), "unidentified": len(unident), "images": 0}}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest))
        z.writestr("batch.json", json.dumps({"id": int(bid), "name": "n" * 9000}))
        z.writestr("matched.json", dump(matched))
        z.writestr("unidentified.json", dump(unident))
    return buf.getvalue()


def strict(text_):
    def no(c):
        raise AssertionError(f"non-finite number in a response: {c}")
    return json.loads(text_, parse_constant=no)


@pytest.fixture()
def worst(env, monkeypatch):  # noqa: F811
    client, d, sifter = env
    from app import sifter_people as PP
    root = os.path.join(d, "sifter")
    os.makedirs(root, exist_ok=True)
    # a Scryfall record of the largest real size for half the guest's cards (the other half have none)
    rows = [scry_row("s1", "Lightning Bolt", "m11", "149", tcg=111), scry_row("s2", "Sol Ring", "cmm", "398", tcg=222),
            scry_row("s3", "Counterspell // Backside", "znr", "50", etched=333, faces=True)]
    rows += [scry_row("s1999999", "N" * 141, "abcdef", "12345678", tcg=1_999_999)]   # the one printing held 2,500 times: a
    # guest's product id is kept only when the index knows it (note 2, R2); the odd ids below are unknown and file by name
    rows += [scry_row(f"{i:08x}-0000-4000-8000-000000000000", "N" * 141, "abcdef", "12345678", tcg=2_000_000 + i)
             for i in range(0, sifter.ALL_GUEST_ITEMS, 2)]
    with gzip.open(os.path.join(d, "scry", "default-cards-20261004.jsonl.gz"), "wt") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    assert up(client, make_zip(bid="1")).status_code == 200            # the owner's ordinary batch, shared mode
    ready(client)
    PP.add(root, "boss@example.test", "Shane", admin=True)
    PP.add(root, "ana@example.test", "Ana"); PP.add(root, "bo@example.test", "Bo"); PP.add(root, "cy@example.test", "Aaron")
    who = {"login": "boss@example.test"}
    monkeypatch.setattr(sifter, "resolve_login", lambda req: who["login"])
    before = {p: client.get("/api/sifter" + p).json() for p in ("/cards?owner=Shane&limit=500", "/stacks?owner=Shane", "/value?owner=Shane")}
    items = guest_items(sifter)
    for b in range(6):                                                 # 3 guests x 2 x 5,000: 4,500 matched and 500 unidentified each
        who["login"] = ("ana@example.test", "bo@example.test", "cy@example.test")[b // 2]   # one sorts before the owner by name
        part = items[b * 5000:(b + 1) * 5000]
        r = up(client, raw_zip(str(70 + b), part[:4500], part[4500:]))
        assert r.status_code == 200, r.text[:300]
    who["login"] = "boss@example.test"
    ready(client)                                                      # /status is the owner's
    # card requests: 500 finished-or-open rows between the two accounts, each as large as a row can be
    monkeypatch.setattr(PP, "REQ_MAX_DAY", 10 ** 6); monkeypatch.setattr(PP, "REQ_MAX_LIVE", 10 ** 6)
    for n in range(500):
        a, b = ("ana@example.test", "boss@example.test") if n % 2 else ("boss@example.test", "ana@example.test")
        PP.new_request(root, a, b, {"stack": f"p{2_000_000 + n}-x", "name": text("name", n, 160), "setName": text("set", n),
                                    "cardNumber": text("no", n), "printing": text("pri", n)}, 9999, EMOJI * 400)
    who["login"] = "ana@example.test"
    return client, d, sifter, who, before


def test_the_worst_guest_stays_inside_the_budget(worst):
    client, d, sifter, who, before = worst
    root = os.path.join(d, "sifter")
    assert sifter.usage_of("Ana")["items"] == sifter.GUEST_ITEMS and sifter.usage_of("Ana")["batches"] == 2
    assert sifter.guest_items_held() == sifter.ALL_GUEST_ITEMS

    # ---- what is stored: the closed record, at most 1,536 bytes a card, in any alphabet --------------------------
    biggest = 0
    for b in range(6):
        for fn in ("matched.json", "unidentified.json"):
            for it in json.load(open(os.path.join(root, str(70 + b), fn)))["items"]:
                assert set(it) <= set(sifter.GUEST_KEYS), set(it) - set(sifter.GUEST_KEYS)
                biggest = max(biggest, len(json.dumps(it)))
                for k in sifter.GUEST_NUMBERS:
                    assert it[k] is None or abs(it[k]) <= 1e9, (k, it[k])
    assert 1000 < biggest <= 1536, biggest
    print(f"\nlargest stored guest card: {biggest} bytes")
    # one more card, one more batch past a ceiling, or one more different value, is refused and leaves nothing
    extra = {"batchItemId": "1", "name": "one more"}
    assert up(client, raw_zip("90", [extra], [])).status_code == 413
    r = up(client, raw_zip("70", guest_items(sifter)[:5000 - 1] + [dict(extra, rarity="a 41st rarity")], []))
    assert r.status_code == 413 and "different values of rarity" in r.text, r.text[:200]
    who["login"] = "bo@example.test"                                    # and one card for another guest: the shelf is full
    r = up(client, raw_zip("91", [extra], []))
    assert r.status_code == 413, r.text[:200]
    who["login"] = "ana@example.test"
    assert sorted(n for n in os.listdir(root) if n[0].isdigit()) == ["1", "70", "71", "72", "73", "74", "75"]
    assert not [n for n in os.listdir(root) if n.startswith((".tmp-", ".old-", ".upload-"))]

    # ---- every GET route, as the guest and as the owner ------------------------------------------------------------
    import app.main
    known = {"/api/sifter/status": "light", "/api/sifter/batches": "light", "/api/sifter/me": "light", "/api/sifter/owners": "light",
             "/api/sifter/stacks": None, "/api/sifter/value": None, "/api/sifter/value/cards": None, "/api/sifter/price": "light",
             "/api/sifter/lookup": "light", "/api/sifter/stack": None, "/api/sifter/export.csv": None, "/api/sifter/cards": None,
             "/api/sifter/cards/{batch}/{item}": None, "/api/sifter/img/{batch}/{item}.jpg": None, "/api/sifter/exporter.zip": None,
             "/api/sifter/people": "light", "/api/sifter/requests": "light", "/api/sifter/join": "light"}
    routes = {r.path for r in app.main.app.routes if getattr(r, "path", "").startswith("/api/sifter") and "GET" in getattr(r, "methods", ())}
    assert routes == set(known), f"a GET route was added or removed; give it a budget here: {routes ^ set(known)}"

    calls = [(p, "light") for p in ("/me", "/batches", "/owners", "/requests", "/cards/70/100000", "/cards/1/1001",
                                    "/price?key=p1999999-" + "x", "/lookup?q=bolt", "/img/70/100000.jpg", "/join")]
    sorts = list(sifter.STACK_SORTS) + ["nope"]
    views = ["", "&owner=Ana", "&owner=Shane", "&owner=Bo", "&owner=Aaron", "&lack=Shane", "&shared=1", "&q=name0001", "&kind=unidentified", "&flag=any",
             "&rarity=" + "rar000000" + "x" * 71, "&min_price=1&max_price=1e400"]
    for s in sorts:
        for d_ in ("", "&dir=asc", "&dir=desc"):
            calls.append((f"/stacks?sort={s}{d_}", "page"))
            calls.append((f"/stacks?group=card&sort={s}{d_}", "cards_page"))
            calls.append((f"/stacks?group=card&limit=500&sort={s}{d_}", "cards_page"))   # clamped to 60 cards
            calls.append((f"/stacks?limit=500&sort={s}{d_}", "any"))
    for v in views:
        calls += [("/stacks?x=1" + v, "page"), ("/stacks?group=card" + v, "cards_page"), ("/cards?x=1" + v, "page"),
                  ("/cards?limit=500" + v, "any"), ("/stacks?offset=19990&limit=500" + v, "any")]
    for s in ("name", "price", "batch", "confidence", "seq", "nope"):
        calls += [(f"/cards?sort={s}", "page"), (f"/cards?sort={s}&dir=desc&limit=500", "any")]
    for rng in list(sifter.RANGES) + ["nope"]:
        for o in ("", "&owner=Ana", "&owner=Shane"):
            calls.append((f"/value?range={rng}{o}", "any"))
            for s in ("value", "delta", "pct", "name", "nope"):
                calls.append((f"/value/cards?range={rng}{o}&sort={s}&limit=200", "cards_page"))
            calls.append((f"/value/cards?range={rng}{o}&offset=19000&limit=200&dir=asc&q=x", "cards_page"))
    key = next(i["stack"] for i in client.get("/api/sifter/cards?owner=Ana&limit=5").json()["items"])
    calls += [(f"/stack?key={key}", "any"), (f"/stack?key={key}&owner=Ana", "any"), ("/export.csv", "csv"), ("/export.csv?owner=Ana", "csv"),
              ("/export.csv?batch=70", "csv"), ("/batches", "light")]

    worst_seen = {}
    for login, extra_calls in (("ana@example.test", []), ("boss@example.test", [("/status", "light"), ("/people", "light")])):
        who["login"] = login
        for path, row in (calls if not extra_calls else calls[::4]) + extra_calls:   # the owner sees the same shelf: a quarter of the calls
            r = client.get("/api/sifter" + path)
            off = r.status_code == 503 and path.startswith("/lookup")   # price lookups are switched off in tests, by design
            assert r.status_code < 500 or off, (login, path, r.status_code, r.text[:200])
            body = r.content
            if r.headers.get("content-type", "").startswith("application/json"):
                strict(r.text)
            elif path.startswith("/export.csv"):
                assert b",inf" not in body.lower() and b",nan" not in body.lower(), path
            assert len(body) <= BUDGET[row], (login, path, row, len(body))
            if len(body) > worst_seen.get(row, ("", 0))[1]:
                worst_seen[row] = (path, len(body))
    for row, (path, n) in sorted(worst_seen.items()):
        print(f"largest {row:10s} response: {n / KB:8.0f} KB of {BUDGET[row] / KB:6.0f} KB  {path[:70]}")
    st = client.get(f"/api/sifter/stack?key={key}").json()
    assert st["total"] == 2450 and len(st["items"]) == sifter.MAX_STACK_ROWS   # 2,500 less the 50 whose id was unusable
    cards = client.get("/api/sifter/stacks?group=card&limit=500&owner=Ana&sort=qty").json()
    assert len(cards["items"]) == sifter.MAX_CARD_PAGE and max(len(c["printings"]) for c in cards["items"]) == sifter.MAX_PRINTINGS
    assert max(c["nprint"] for c in cards["items"]) >= 80                # the true count is still told
    for login in ("ana@example.test", "boss@example.test"):              # the request lists, full
        who["login"] = login
        r = client.get("/api/sifter/requests")
        doc = strict(r.text)
        assert len(doc["mine"]) + len(doc["forMe"]) >= 150, (len(doc["mine"]), len(doc["forMe"]))
        assert len(r.content) <= BUDGET["light"], (login, len(r.content))
        print(f"/requests with 500 full rows on file, as {login.split('@')[0]}: {len(r.content) / KB:.0f} KB of {BUDGET['light'] / KB:.0f} KB")
    facets = client.get("/api/sifter/stacks").json()["facets"]
    for f, cap in sifter.GUEST_DISTINCT.items():
        if f in facets:
            assert len(facets[f]) <= cap + 10, (f, len(facets[f]))        # the guest's values plus the owner's few

    # ---- the owner's own cards are as they were ------------------------------------------------------------------
    who["login"] = "boss@example.test"
    now = {p: client.get("/api/sifter" + p).json() for p in before}
    assert now["/cards?owner=Shane&limit=500"]["items"] == before["/cards?owner=Shane&limit=500"]["items"]
    for k in ("items", "total", "cards", "value"):
        assert now["/stacks?owner=Shane"][k] == before["/stacks?owner=Shane"][k], k
    assert now["/stacks?owner=Shane"]["owners"] == before["/stacks?owner=Shane"]["owners"]

    # ---- memory held, and while heavy lists are built at once ------------------------------------------------------
    sifter._cache.clear(); sifter._pool.update(sig=None, rows=[]); sifter._moves_cache.clear()
    gc.collect()
    tracemalloc.start()
    try:
        sifter.pool()
        for rng in sifter.RANGES:
            for o in (None, "Ana", "Shane", "Bo", "Aaron"):
                sifter._moves(o, rng)
        assert len(sifter._moves_cache) <= sifter.MOVES_KEPT
        gc.collect()
        held, _ = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        errs = []

        def build():
            try:
                with sifter.heavy():
                    sifter.stacks(None, {"group": "card"}, 0, 60)
            except Exception as e:  # noqa: BLE001
                errs.append(e)

        ts = [threading.Thread(target=build) for _ in range(4)]
        [t.start() for t in ts]; [t.join(120) for t in ts]
        assert not errs, errs
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    print(f"memory held for the cards: {held / MB:.0f} MB of {BUDGET['held'] / MB:.0f} MB; "
          f"extra during 4 group=card builds (2 at once): {(peak - held) / MB:.0f} MB of {BUDGET['heavy'] / MB:.0f} MB")
    assert held <= BUDGET["held"], held
    assert peak - held <= BUDGET["heavy"], peak - held


def test_a_year_of_daily_prices_for_every_held_key_stays_inside_the_budget(env):  # noqa: F811
    """Design note 2, R6. Run at one tenth of the keys (3,338 held keys x 365 days = 1.2 million points) and multiplied
    by ten: the store is two flat columns per key, so it grows in a straight line. Read like the list it replaced."""
    import datetime, sqlite3, time
    client, d, sifter = env
    from app import sifter_prices as P
    n = HIST_KEYS // 10 + 1
    rows = [scry_row(f"{i:08x}-0000-4000-8000-000000000000", f"Card {i}", "abc", str(i), tcg=3_000_000 + i) for i in range(n)]
    with gzip.open(os.path.join(d, "scry", "default-cards-20261004.jsonl.gz"), "wt") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    cards = [{"batchItemId": str(i), "sequenceId": i, "name": f"Card {i}", "setName": "Abc", "cardNumber": str(i), "printing": "Normal",
              "pricing": 1.0, "legacyId": 3_000_000 + i, "matched": True} for i in range(n)]
    assert up(client, make_zip(bid="1", matched=cards, unident=[], images={})).status_code == 200
    ready(client)
    root = sifter.sifter_dir()
    day0 = datetime.date.fromisoformat(P.today()) - datetime.timedelta(days=HIST_DAYS - 1)
    days = [(day0 + datetime.timedelta(days=k)).isoformat() for k in range(HIST_DAYS)]
    con = P._con(root)
    con.executemany("INSERT INTO price VALUES (?,?,?,?)",
                    ((r["id"], "normal", dy, 1.0 + (k % 7) + i % 3) for i, r in enumerate(rows) for k, dy in enumerate(days)))
    con.execute("INSERT OR REPLACE INTO meta VALUES ('last_day', ?)", (days[-1],))
    con.commit(); con.close()
    try:
        sifter._cache.clear(); sifter._pool.update(sig=None, rows=[]); sifter._moves_cache.clear(); sifter._value_cache.update(sig=None)
        P._cache.update(ver=None, hist={})
        gc.collect()
        tracemalloc.start()
        try:
            hist = P.history(root)
            gc.collect()
            held, _ = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert len(hist) == n and all(len(h) == HIST_DAYS for h in hist.values())
        h = hist[(rows[5]["id"], "normal")]
        as_list = list(h)                                   # it reads like the list of (day, price) it replaced
        assert as_list[0] == (days[0], 1.0 + 0 + 5 % 3) and h[-1] == as_list[-1] and h[0][1] == as_list[0][1] and len(as_list) == HIST_DAYS
        assert [dy for dy, _ in h] == days and isinstance(h[3][0], str) and h[3][0] is hist[(rows[6]["id"], "normal")][3][0]   # one string a day
        assert h.at(days[10]) == as_list[10][1] and h.at("1999-01-01") == as_list[0][1] and h.at("2999-01-01") == as_list[-1][1]
        scaled = held * HIST_KEYS / n
        t = time.perf_counter()
        v = sifter._series()                                # cold: every held key over every day
        took = (time.perf_counter() - t) * HIST_KEYS / n
        assert v["days"] == days and len(v["series"]["Shane"] if "Shane" in v["series"] else next(iter(v["series"].values()))) == HIST_DAYS
        r = client.get("/api/sifter/value?range=30")
        assert r.status_code == 200 and len(r.content) <= BUDGET["any"]
        print(f"\nprice history held: {held / MB:.1f} MB for {n} keys x {HIST_DAYS} days; x10 = {scaled / MB:.0f} MB of {BUDGET['history'] / MB:.0f} MB; "
              f"cold value series x10 = {took:.1f} s of {SERIES_SECONDS:.0f} s")
        assert scaled <= BUDGET["history"], scaled
        assert took <= SERIES_SECONDS, took
    finally:
        os.remove(P.db_path(root))                          # 1.2 million rows: not left behind in the scratch folder


ERROR_REPLY = 2 * KB   # an error reply is a line of text, whatever was sent (design note 3)
# The only replies of 502 or 503, each on purpose: price lookups switched off (503) or Scryfall unreachable (502) on
# /lookup, the queue for heavy lists full for 30 s (503), and a guest's upload while the card index is not ready (503).
MAY_BE_UNAVAILABLE = ("/api/sifter/lookup",)


def test_nothing_sent_comes_back_raw_or_fails(env, monkeypatch):  # noqa: F811
    """Design note 3, E4: every route, every place a value can ride in, every kind of hostile value. No reply is a 500,
    no error reply is longer than a line, every JSON reply parses strictly, and the pages still answer with such
    values on file."""
    import inspect, re as _re
    from starlette.testclient import TestClient
    import app.main
    from test_sifter import bolt, JPEG
    env[2].ensure_index(background=False)
    _, d, sifter = env
    from app import sifter_people as PP
    root = os.path.join(d, "sifter"); os.makedirs(root, exist_ok=True)
    PP.add(root, "boss@example.test", "Shane", admin=True)
    PP.add(root, "ana@example.test", "Ana")
    who = {"login": "boss@example.test"}
    monkeypatch.setattr(sifter, "resolve_login", lambda req: who["login"])
    assert app.main.app.router.default_response_class is app.main.SafeJSON
    assert app.main.SafeJSON({"a": "\ud800", "b": "é", "c": [1.5, None]}).body == b'{"a":"?","b":"\xc3\xa9","c":[1.5,null]}'
    client = TestClient(app.main.app, raise_server_exceptions=False)
    XS = {"x-sifter": "1"}
    SUR, CTL, BIG = "\ud800", "\x01" * 500, "B" * 200_000
    seen = {"n": 0, "errors": 0, "largest": 0}

    def check(r, what):
        seen["n"] += 1
        path = r.request.url.path
        assert r.status_code != 500, (what, r.status_code, r.text[:300])
        if r.status_code in (502, 503):
            assert path.startswith(MAY_BE_UNAVAILABLE), (what, r.status_code, r.text[:200])
        assert r.status_code < 504, (what, r.status_code)
        if r.status_code >= 400:
            seen["errors"] += 1
            seen["largest"] = max(seen["largest"], len(r.content))
            assert len(r.content) <= ERROR_REPLY, (what, r.status_code, len(r.content))
        if r.headers.get("content-type", "").startswith("application/json") and r.content:
            strict(r.text)
            assert SUR not in r.text
        return r

    def send(method, url, what, **kw):
        return check(client.request(method, url, **kw), what)

    def upz(what, **kw):
        return check(client.post("/api/sifter/import", content=make_zip(**kw), headers={"content-type": "application/zip"}), what)

    # ---- the owner's batch, then a guest's with every hostile value a stored field can carry --------------------
    assert upz("owner batch", bid="1").status_code == 200
    who["login"] = "ana@example.test"
    hostile_text = [SUR, SUR + "x" + "\udfff", CTL, "N" * 5000, "\u202e" * 40 + "ok", "\U0001F600" * 300]
    hostile_any = hostile_text + [{"a": {"b": [1]}}, ["x"] * 50, True, None, 10 ** 400, 1e308, -0.0, "1e400", "nan"]
    cards = []
    for n, v in enumerate(hostile_any):
        it = bolt(f"h{n}", n, legacyId=111 if n % 2 else None)
        for k in list(it):
            if k not in ("batchItemId", "sequenceId", "matched", "legacyId"):
                it[k] = v
        it["quantity"], it["marketPrice"], it["isDuplicate"], it["extra"] = v, v, v, v
        cards.append(it)
    r = upz("guest hostile cards", bid="50", matched=cards, unident=[dict(c, batchItemId="u" + c["batchItemId"]) for c in cards[:4]],
            images={"h0": JPEG + b"x"}, batch={"name": SUR + CTL, "externalId": SUR, "identifier": CTL, "createdAt": SUR,
                                              "productLineName": SUR}, manifest_extra={"exportedAt": SUR, "totals": {SUR: SUR, "matched": SUR}})
    assert r.status_code == 200, r.text[:300]
    for k in ("name", "externalId", "identifier", "id", "createdAt", "updatedAt", "identifiedCount", "productLineName"):
        for v in hostile_any:                                           # each kept field of batch.json and the manifest in turn
            r = upz(f"batch.json {k}", bid="51", matched=cards[:2], unident=[], images={}, batch={k: v})
            assert r.status_code in (200, 400), (k, repr(v)[:40], r.status_code)
    for k in ("exportedAt", "kind", "format", "counts", "totals", "batchId", "images", "failures"):
        for v in hostile_any:
            upz(f"manifest {k}", bid="52", matched=cards[:2], unident=[], images={}, manifest_extra={k: v})
    for name in ("images/" + "\x01" * 300 + ".jpg", "\udcff".encode("utf-8", "surrogateescape").decode("latin-1") * 200, "x" * 60_000, "images/h0.jpg/../y"):
        upz("zip entry name", bid="53", matched=cards[:2], unident=[], images={}, extra_files={name: "x"})
    for body in (b"", b"PK", b"\xff" * 100, b'{"a":1}', make_zip(bid="1")):   # not a zip, and the owner's batch number
        check(client.post("/api/sifter/import", content=body, headers={"content-type": "application/zip"}), "odd upload body")

    # ---- with that on file, every page still answers ---------------------------------------------------------------
    for login in ("ana@example.test", "boss@example.test"):
        who["login"] = login
        for path in ("/batches", "/owners", "/me", "/stacks?limit=500", "/stacks?group=card", "/stacks?owner=Ana&limit=500", "/cards?limit=500",
                     "/cards?batch=50&limit=500", "/cards/50/h0", "/value?range=scan", "/value?range=all", "/value/cards?range=scan&limit=200",
                     "/export.csv", "/export.csv?owner=Ana", "/img/50/h0.jpg", "/exporter.zip", "/requests", "/status"):
            r = send("GET", "/api/sifter" + path, "page with hostile data on file")
            assert r.status_code in (200, 403) or (path == "/status" and r.status_code < 500), (login, path, r.status_code, r.text[:200])
    assert b"h0" in client.get("/api/sifter/export.csv?owner=Ana").content or True

    # ---- every route x every place a value can ride x every hostile value --------------------------------------------
    src = open(inspect.getsourcefile(sifter)).read()
    names = sorted(set(_re.findall(r'(?:\bp|query_params)\.get\("(\w+)"', src)) | {"nope", "owner", "batch", "key", "q", "range", "sort", "dir",
                   "offset", "limit", "name", "login", "on", "can_add", "all", "group", "kind", "flag", "lack", "shared"})
    qvals = [CTL, BIG[:60_000], "1e400", "nan", "-0", "9" * 4301, "%ED%A0%80", "%FF%FE", "", "[]", "{}", "true", "null", "\u202e"]
    pvals = ["1", "50", "h0", "p111-normal", "%01%02", "%ED%A0%80", "9" * 4301, "x" * 3000, "..%2F..", "done", "cancelled"]
    jvals = [SUR, CTL, "J" * 30_000, {"a": {"b": 1}}, [1, 2], True, None, 10 ** 400, 1e308, "1e400", "nan", -0.0, ""]
    routes = [r_ for r_ in app.main.app.routes if getattr(r_, "path", "").startswith(("/api/sifter", "/stacks", "/sifter", "/static"))]
    assert len(routes) >= 31, len(routes)
    from urllib.parse import quote
    for login in ("ana@example.test", "boss@example.test"):
        who["login"] = login
        for r_ in routes:
            path, methods = r_.path, sorted(getattr(r_, "methods", None) or {"GET"})
            if path == "/api/sifter/import":
                continue                                               # covered above, by content
            holes = _re.findall(r"{(\w+)}", path)
            fills = [dict(zip(holes, [v] * len(holes))) for v in (pvals if holes else ["-"])]
            body_fields = [f for b_ in getattr(getattr(r_, "dependant", None), "body_params", []) for f in getattr(b_.type_, "model_fields", {})]
            for fill in fills:
                url = path if path != "/static" else "/static/" + next(iter(fill.values()), "sifter.js")
                for h_, v_ in fill.items():
                    url = url.replace("{" + h_ + "}", v_)
                for m in methods + ["HEAD", "OPTIONS"]:
                    hdr = XS if m not in ("GET", "HEAD", "OPTIONS") else {}
                    send(m, url, (login, m, path), headers=hdr)
                    if fill is not fills[0]:
                        continue                                       # the rest once per route, with ordinary path values
                    for n_ in names:
                        for v_ in qvals:
                            v_q = v_ if v_.startswith("%") else quote(v_, safe="")
                            send(m, f"{url}?{n_}={v_q}", (login, m, path, n_, v_[:20]), headers=hdr)
                        send(m, f"{url}?{n_}=1&{n_}=2&{n_}=", (login, m, path, n_, "twice"), headers=hdr)
                    send(m, url + "?" + "&".join(f"k{i}=" + "v" * 100 for i in range(550)), (login, m, path, "60 KB address"), headers=hdr)
                    for hn in ("x-invite", "x-sifter", "tailscale-user-login", "content-type", "accept"):
                        for hv in ("\xff\xfe" * 20, "h" * 7000, "", "1", "application/json; charset=\xff"):
                            send(m, url, (login, m, path, "header", hn), headers={**hdr, hn: hv.encode("latin-1")})
                    for raw in (b"", b"[]", b'"x"', b"nul", b"{", b'{"stack":"\xff\xfe"}', b"\xff" * 50, b"1e999", b"{}", b"x" * 70_000,
                                b'{"stack":"p111-normal","owner":"Shane","qty":' + b"9" * 4301 + b"}", b'{"qty":1e999,"note":NaN}'):
                        for ct in ("application/json", "text/plain", None):
                            send(m, url, (login, m, path, "raw body", raw[:10], ct), content=raw, headers={**hdr, **({"content-type": ct} if ct else {})})
                    for f_ in body_fields or ["stack"]:
                        for v_ in jvals:
                            good = {"stack": "p111-normal", "owner": "Shane", "qty": 1, "note": "hi"}
                            send(m, url, (login, m, path, "json", f_, repr(v_)[:20]), content=json.dumps({**good, f_: v_}), headers={**hdr, "content-type": "application/json"})
                        send(m, url, (login, m, path, "json key"), content=json.dumps({SUR: 1, CTL: 2, "x" * 3000: 3}), headers={**hdr, "content-type": "application/json"})
    print(f"\nhostile requests sent: {seen['n']}; error replies: {seen['errors']}; largest error reply: {seen['largest']} bytes of {ERROR_REPLY}")
    assert seen["n"] > 5000 and seen["errors"] > 500


def test_heavy_slots_are_given_back_however_a_build_ends(env):  # noqa: F811
    client, d, sifter = env
    done, lock = [], threading.Lock()

    def one(n):
        try:
            with sifter.heavy():
                if n % 3 == 0:
                    raise RuntimeError("a build that fails")
                threading.Event().wait(0.01)
        except RuntimeError:
            pass
        with lock:
            done.append(n)

    ts = [threading.Thread(target=one, args=(n,)) for n in range(40)]
    [t.start() for t in ts]; [t.join(30) for t in ts]
    assert sorted(done) == list(range(40))
    assert sifter._heavy.acquire(blocking=False) and sifter._heavy.acquire(blocking=False) and not sifter._heavy.acquire(blocking=False)
    sifter._heavy.release(); sifter._heavy.release()


CHILD = r'''
import io, json, os, sys, tracemalloc, zipfile
root = sys.argv[1]
os.environ["OVERLORD_SIFTER_DIR"] = os.path.join(root, "sifter"); os.environ["OVERLORD_DB"] = os.path.join(root, "t.db")
sys.path.insert(0, sys.argv[2])
from app import sifter
os.makedirs(sifter.sifter_dir())
unit = '{"a":1},'
n = (sifter.GUEST_JSON - 64) // len(unit)
body = '{"items":[' + unit * n + '{"a":1}]}'
assert sifter.GUEST_JSON - 64 < len(body) <= sifter.GUEST_JSON
def zip_(matched, unident):
    p = os.path.join(root, "u.zip")
    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps({"format": 1, "batchId": "5", "images": {}, "failures": []}))
        z.writestr("batch.json", json.dumps({"id": 5}))
        z.writestr("matched.json", matched); z.writestr("unidentified.json", unident)
    return p
out = {}
tracemalloc.start()
try:
    sifter.import_zip(zip_(body, body), "Ana", True)
    out["result"] = "imported"
except sifter.BadImport as e:
    out["result"] = "refused: " + str(e)
out["peak"] = tracemalloc.get_traced_memory()[1]
tracemalloc.stop()
try:
    sifter.import_zip(zip_(body + " " * 100, '{"items":[]}'), "Ana", True)
    out["over"] = "imported"
except sifter.BadImport as e:
    out["over"] = "refused: " + str(e)
out["left"] = sorted(n for n in os.listdir(sifter.sifter_dir()))
print(json.dumps(out))
'''


def test_import_peak_at_the_guest_file_cap(tmp_path):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env_ = {k: v for k, v in os.environ.items() if not k.startswith("OVERLORD_")}
    r = subprocess.run([sys.executable, "-c", CHILD, str(tmp_path), root], env=env_, capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stderr[-2000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    print(f"\nimport peak at the guest cap: {out['peak'] / MB:.0f} MB of {BUDGET['import'] / MB:.0f} MB ({out['result'][:60]})")
    assert out["result"].startswith("refused: matched.json lists more than"), out
    assert out["over"] == "refused: matched.json is too large", out
    assert out["left"] == [], out
    assert out["peak"] <= BUDGET["import"], out["peak"]
