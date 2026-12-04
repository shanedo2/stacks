#!/usr/bin/env python3
"""Do two versions of the app answer the same for the same cards?

  stacks_differential.py --old <git ref> [--data <a Stacks data folder>]

Copies the JSON, the accounts, the prices and the card index of a Stacks data folder (never the pictures) into two
scratch folders, starts the old code on one and this checkout on the other, asks both every list, value, card and
export view for everyone and for each person, and compares the answers byte for byte. Without --data it builds a
small made-up collection of the real shape (a full export with product ids, a push history without them, rows of
one stack at different prices, a stack filed by name). Prints counts and route shapes only: never a name, a card or
a number from the data. Nothing is written outside the scratch folder, which is removed at the end."""
import argparse, hashlib, json, os, shutil, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DRIVER = r'''
import hashlib, json, os, sys
code, root, out = sys.argv[1:4]
sys.path.insert(0, code)
os.environ["OVERLORD_DB"] = os.path.join(root, "overlord.db"); os.environ["OVERLORD_PRICES_LIVE"] = "0"
os.environ.pop("OVERLORD_SIFTER_DIR", None); os.environ.pop("OVERLORD_TAILNET_DOOR", None)
from starlette.testclient import TestClient
import app.main
from app import sifter as S, sifter_people as PP
admins = [p["login"] for p in PP.everyone(S.sifter_dir()) if p["admin"]]
if admins:
    S.resolve_login = lambda req: admins[0]
c = TestClient(app.main.app)
assert S.ensure_index(background=False) in ("ready", "missing"), "card index"
doc = c.get("/api/sifter/owners").json()
owners = doc.get("owners") if isinstance(doc, dict) else doc
owners = [o if isinstance(o, str) else o.get("owner") for o in owners]
assert owners and all(isinstance(o, str) for o in owners), "no owners to ask per-person views for"
res = {}
def get(label, path):
    r = c.get("/api/sifter" + path)
    res[label] = [r.status_code, hashlib.sha256(r.content).hexdigest(), len(r.content)]
    return r
from urllib.parse import quote
for n, o in enumerate([None] + owners):
    q, tag = ("&owner=" + quote(o), f"owner#{n}") if o else ("", "everyone")
    for sort in ("name", "set", "price", "value", "qty", "recent", "gain"):
        get(f"{tag} stacks sort={sort}", f"/stacks?limit=500&sort={sort}{q}")
        get(f"{tag} cards-grouped sort={sort}", f"/stacks?group=card&limit=60&sort={sort}{q}")
    total = c.get(f"/api/sifter/stacks?limit=1{q}").json().get("total", 0)
    for off in range(0, total, 500):
        r = get(f"{tag} stacks page@{off}", f"/stacks?limit=500&offset={off}{q}")
        if off == 0:
            for k, s in enumerate(r.json()["items"][:150]):
                get(f"{tag} stack#{k}", f"/stack?key={s['stack']}{q}")
                if not o:
                    d = S.price_detail(s["stack"])
                    res[f"drawer#{k}"] = [200, hashlib.sha256(json.dumps(d, sort_keys=True, default=str).encode()).hexdigest(), 0]
    for off in range(0, c.get(f"/api/sifter/stacks?group=card&limit=1{q}").json().get("total", 0), 60):
        get(f"{tag} cards-grouped page@{off}", f"/stacks?group=card&limit=60&offset={off}{q}")
    for kind in ("matched", "unidentified"):
        get(f"{tag} stacks kind={kind}", f"/stacks?limit=500&kind={kind}{q}")
    ctotal = c.get(f"/api/sifter/cards?limit=1{q}").json().get("total", 0)
    for off in range(0, ctotal, 500):
        get(f"{tag} rows page@{off}", f"/cards?limit=500&offset={off}{q}")
    for rng in ("scan", "7", "30", "90", "365", "all"):
        get(f"{tag} value range={rng}", f"/value?range={rng}{q}")
        for sort in ("value", "delta", "pct"):
            get(f"{tag} value-cards range={rng} sort={sort}", f"/value/cards?range={rng}&sort={sort}&limit=200{q}")
    get(f"{tag} csv", f"/export.csv?x=1{q}")
get("batches", "/batches"); get("owners", "/owners")
json.dump(res, open(out, "w"))
'''

BUILD = r'''
import io, json, os, sys
code, root, tests = sys.argv[1:4]
sys.path.insert(0, code); sys.path.insert(0, tests)
os.environ["OVERLORD_DB"] = os.path.join(root, "overlord.db"); os.environ["OVERLORD_PRICES_LIVE"] = "0"
import gzip
from test_sifter import make_zip, scry_row, bolt
sd = os.path.join(root, "scryfall"); os.makedirs(sd)
rows = [scry_row("s1", "Lightning Bolt", "m11", "149", tcg=111), scry_row("s2", "Sol Ring", "cmm", "398", tcg=222),
        scry_row("s3", "Counterspell // Backside", "znr", "50", etched=333, faces=True)]
rows += [scry_row(f"x{i}", f"Card {i}", "abc", str(i), tcg=5000 + i) for i in range(300)]
rows += [scry_row(f"y{i}", f"Card {i % 12}", f"o{i % 5}", str(900 + i), tcg=5100 + i) for i in range(0, 60, 2)]
with gzip.open(os.path.join(sd, "default-cards-20261004.jsonl.gz"), "wt") as f:
    for r in rows:
        f.write(json.dumps(r) + "\n")
from app import sifter as S, sifter_people as PP, sifter_prices as P
os.makedirs(S.sifter_dir(), exist_ok=True)
PP.add(S.sifter_dir(), "boss@example.test", "Shane", admin=True)
def imp(z, name):
    p = os.path.join(root, "z.zip"); open(p, "wb").write(z); S.import_zip(p, name, False); os.remove(p)
imp(make_zip(bid="500"), "Shane")
full = [bolt(f"f{i}", i, name=f"Card {i}", setName="Abc", cardNumber=str(i), legacyId=5000 + i, pricing=0.25 * (i % 9) + (0.1 if i % 4 == 0 else 0),
             printing="Foil" if i % 5 == 0 else "Normal") for i in range(300)]
full += [bolt(f"d{i}", 400 + i, name=f"Card {i}", setName="Abc", cardNumber=str(i), legacyId=5000 + i, pricing=3.0 + i) for i in range(0, 40, 3)]
imp(make_zip(bid="501", matched=full, unident=[{"batchItemId": "u1", "name": "", "bin": "B"}], images={"f1": b"\xff\xd8\xff\xe0" + b"0" * 64}), "Shane")
push = [{"batchItemId": f"h{i}", "name": f"Card {i}", "setName": "Abc", "cardNumber": str(i), "printing": "Normal", "quantity": 1 + i % 4,
         "pricing": 0.5 * (i % 7)} for i in range(0, 300, 2)]
push += [{"batchItemId": f"n{i}", "name": f"Unlisted {i}", "setName": "Nowhere", "cardNumber": str(i), "printing": "Foil", "quantity": 2,
          "pricing": 1.0 + i} for i in range(20)]
push += [{"batchItemId": f"m{i}", "name": f"Unlisted {i}", "setName": "Nowhere", "cardNumber": str(i), "printing": "Foil", "quantity": 1,
          "pricing": 9.0} for i in range(0, 20, 2)]
# several printings of one card name, in more than one batch, some with scans: what a card row shows depends on their order
multi = [bolt(f"p{i}", 600 + i, name=f"Card {i % 12}", setName=f"Other {i % 5}", cardNumber=str(900 + i), legacyId=5100 + i,
              pricing=2.0 + i % 6, printing="Foil" if i % 2 else "Normal") for i in range(60)]
imp(make_zip(bid="499", matched=multi[:30], unident=[], images={"p3": b"\xff\xd8\xff\xe0" + b"1" * 64}), "Shane")
imp(make_zip(bid="504", matched=multi[30:], unident=[], images={"p40": b"\xff\xd8\xff\xe0" + b"2" * 64}), "Shane")
imp(make_zip(bid="502", matched=push, unident=[], images={}, manifest_extra={"kind": "push-history"}), "Shane")
imp(make_zip(bid="503", matched=push[:60], unident=[], images={}, manifest_extra={"kind": "push-history"}), "Shane")
import datetime
t = datetime.date.fromisoformat(P.today())
for back in (40, 25, 12, 3):
    P.record(S.sifter_dir(), (t - datetime.timedelta(days=back)).isoformat(),
             [(f"x{i}", "foil" if i % 5 == 0 else "normal", 1.0 + (i * back) % 11) for i in range(0, 300, 3)], marks={"last_day": (t - datetime.timedelta(days=3)).isoformat()})
'''


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--old", required=True)
    ap.add_argument("--data")
    a = ap.parse_args()
    tmp = tempfile.mkdtemp(prefix="stacks-diff-")
    try:
        old = os.path.join(tmp, "old-code"); os.makedirs(old)
        tar = subprocess.run(["git", "-C", HERE, "archive", a.old, "app", "static"], check=True, capture_output=True).stdout
        subprocess.run(["tar", "-x", "-C", old], input=tar, check=True)
        seed = os.path.join(tmp, "seed"); os.makedirs(os.path.join(seed, "sifter"))
        if a.data:
            for name in os.listdir(a.data):
                src = os.path.join(a.data, name)
                if os.path.isdir(src) and name.isdigit():
                    os.makedirs(os.path.join(seed, "sifter", name))
                    for fn in os.listdir(src):
                        if fn.endswith(".json"):
                            shutil.copy2(os.path.join(src, fn), os.path.join(seed, "sifter", name, fn))
                elif os.path.isfile(src) and name.endswith((".sqlite", ".json")):
                    shutil.copy2(src, os.path.join(seed, "sifter", name))
            scry = os.path.join(os.path.dirname(os.path.abspath(a.data)), "scryfall")
            if os.path.isdir(scry):
                os.symlink(scry, os.path.join(seed, "scryfall"))  # read only: the index copy above is already current
        else:
            subprocess.run([sys.executable, "-c", BUILD, HERE, seed, os.path.join(HERE, "tests")], check=True, cwd=tmp)
        batches = sum(1 for n in os.listdir(os.path.join(seed, "sifter")) if n.isdigit())
        outs = {}
        for tag, code in (("old", old), ("new", HERE)):
            root = os.path.join(tmp, tag)
            shutil.copytree(seed, root, symlinks=True)
            outs[tag] = os.path.join(tmp, tag + ".json")
            subprocess.run([sys.executable, "-c", DRIVER, code, root, outs[tag]], check=True, cwd=tmp)
        o, n = json.load(open(outs["old"])), json.load(open(outs["new"]))
        def same(x, y):  # a 2xx view must be the same bytes; any other only the same status (error wording may change)
            return x is not None and y is not None and x[0] == y[0] and (not 200 <= x[0] < 300 or x[1] == y[1])
        diff = sorted(k for k in set(o) | set(n) if not same(o.get(k), n.get(k)))
        bad = sorted(k for k in n if n[k][0] != 200)
        print(f"batches {batches}; views asked {len(n)}; not 200: {len(bad)}; bytes compared {sum(v[2] for v in n.values())}; different: {len(diff)}")
        for k in diff[:40]:
            print("  DIFFERENT:", k, (o.get(k) or ["-"])[0], (n.get(k) or ["-"])[0])
        print("SAME" if not diff and not bad and n else "DIFFERENT")
        return 0 if not diff and not bad and n else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
