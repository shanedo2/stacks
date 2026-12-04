"""Real uvicorn on a unix socket with OVERLORD_TAILNET_DOOR=1, scratch data and made-up accounts.
Acts as a non-admin with add rights. Prints one PASS/FAIL line per check; nothing real is read."""
import io, json, os, socket, subprocess, sys, tempfile, time, zipfile, stat
ROOT = sys.argv[1]
sys.path.insert(0, ROOT); sys.path.insert(0, os.path.join(ROOT, "tests"))
import httpx
from test_sifter import make_zip, JPEG, _junk_zip
from app import sifter_people as PP

tmp = tempfile.mkdtemp(prefix="gp-")  # the system temp folder (TMPDIR), never the checkout
sdir = os.path.join(tmp, "sifter"); scry = os.path.join(tmp, "scry"); os.makedirs(scry)
# a small card index source: a guest's upload is checked against the index, so there must be one (design note 2, R2)
import gzip
from test_sifter import scry_row
with gzip.open(os.path.join(scry, "default-cards-20261004.jsonl.gz"), "wt") as _f:
    for _r in (scry_row("s1", "Lightning Bolt", "m11", "149", tcg=111), scry_row("s2", "Sol Ring", "cmm", "398", tcg=222),
               scry_row("s3", "Counterspell // Backside", "znr", "50", etched=333, faces=True)):
        _f.write(json.dumps(_r) + "\n")
PP.add(sdir, "boss@example.test", "Boss", admin=True)
PP.add(sdir, "guest@example.test", "Guest")
PP.add(sdir, "viewer@example.test", "Viewer", can_add=False)
env = {k: v for k, v in os.environ.items() if not k.startswith("OVERLORD_")}
env.update({"OVERLORD_TAILNET_DOOR": "1", "OVERLORD_SIFTER_DIR": sdir, "OVERLORD_DB": os.path.join(tmp, "t.db"),
            "OVERLORD_SCRYFALL": scry, "OVERLORD_PRICES_LIVE": "0", "PYTHONDONTWRITEBYTECODE": "1"})
sock = os.path.join(tmp, "s.sock")
log = open(os.path.join(tmp, "server.log"), "wb")
proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--uds", sock, "--no-proxy-headers", "--no-access-log",
                         "--log-level", "warning"], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
c = httpx.Client(transport=httpx.HTTPTransport(uds=sock), base_url="http://stacks.local", timeout=30)
G, B, V = ({"tailscale-user-login": x} for x in ("guest@example.test", "boss@example.test", "viewer@example.test"))
Z = {"content-type": "application/zip"}
fails = 0
def check(what, ok, extra=""):
    global fails
    fails += not ok
    print(("PASS" if ok else "FAIL"), what, extra)
def pages(h, tag):
    bad = [(p, r.status_code) for p in ("/stacks", "/api/sifter/me", "/api/sifter/batches", "/api/sifter/owners", "/api/sifter/stacks",
           "/api/sifter/value", "/api/sifter/value/cards", "/api/sifter/cards", "/api/sifter/export.csv", "/api/sifter/requests",
           "/static/sifter.js") for r in [c.get(p, headers=h)] if r.status_code != 200]
    check(f"all pages 200 {tag}", not bad, str(bad))
def up(h, data, q=None):
    return c.post("/api/sifter/import", content=data, headers={**h, **Z}, params=q or {})
try:
    for _ in range(150):
        try:
            c.get("/healthz"); break
        except Exception:
            time.sleep(0.2)
    check("boss adds a batch", up(B, make_zip(bid="100")).status_code == 200)
    check("guest /me is a non-admin who can add", c.get("/api/sifter/me", headers=G).json() == {"name": "Guest", "admin": False, "canAdd": True, "accounts": True})
    r = up(G, make_zip(bid="200"))  # straight after a start the card index may still be building: asked to wait, nothing stored
    check("guest upload before the card index is ready is 200 or a short 503", r.status_code in (200, 503) and len(r.content) < 300, f"{r.status_code}")
    for _ in range(150):
        if c.get("/api/sifter/status", headers=B).json().get("index") == "ready":
            break
        time.sleep(0.2)
    check("card index ready", c.get("/api/sifter/status", headers=B).json().get("index") == "ready")
    r = up(G, make_zip(bid="200")); check("guest good zip 200", r.status_code == 200, r.text[:120])
    r = up(G, make_zip(bid="201"), {"owner": "Boss"}); own = {b["batchId"]: b["owner"] for b in c.get("/api/sifter/batches", headers=G).json()}
    check("guest batch is filed under the guest, whatever the query says", r.status_code == 200 and own.get("201") == "Guest" and own.get("100") != "Guest", f"{r.status_code} {own}")
    check("guest cannot take boss's batch", up(G, make_zip(bid="100")).status_code == 400)
    check("viewer cannot add", up(V, make_zip(bid="300")).status_code == 403)
    check("no login: nobody", up({}, make_zip(bid="300")).status_code == 403)
    nan = make_zip(bid="202", matched=[{"batchItemId": "1", "name": "X", "bin": float("nan"), "confidence": float("inf"), "matched": True}],
                   unident=[], images={}, batch={"id": 202, "name": float("nan")})
    r = up(G, nan); check("NaN zip is taken and stored clean", r.status_code == 200 and "NaN" not in open(os.path.join(sdir, "202", "matched.json")).read(), r.text[:120])
    pages(G, "after NaN (guest)"); pages(B, "after NaN (boss)")
    r = up(G, _junk_zip("203", "matched")); check("junk-in-every-field zip does not 500", r.status_code in (200, 400), str(r.status_code))
    stored = json.load(open(os.path.join(sdir, "203", "matched.json")))["items"] if r.status_code == 200 else []
    check("junk stored without nested values", all(not isinstance(v, (list, dict)) for it in stored for v in it.values()), str(len(stored)))
    pages(G, "after junk (guest)"); pages(B, "after junk (boss)")
    check("leading-zero batch id refused", up(G, make_zip(bid="0200", batch={"id": "0200", "name": "x"})).status_code == 400)
    check("non-JPEG bytes refused", up(G, make_zip(bid="204", images={"1001": b"<html><script>alert(1)</script>"})).status_code == 400)
    buf = io.BytesIO(make_zip(bid="205")); zz = zipfile.ZipFile(buf, "a")
    zi = zipfile.ZipInfo("images/1003.jpg"); zi.external_attr = (stat.S_IFLNK | 0o777) << 16; zz.writestr(zi, "/etc/passwd"); zz.close()
    check("symlink entry refused", up(G, buf.getvalue()).status_code == 400)
    check("traversal name refused", up(G, make_zip(bid="206", extra_files={"../x.txt": "x"})).status_code == 400)
    many = [{"batchItemId": str(n), "name": "x"} for n in range(20001)]
    check("over 20,000 items refused", up(G, make_zip(bid="207", matched=many, unident=[], images={})).status_code == 400)
    big = [{"batchItemId": str(n), "name": "y" * 400, "pad": "z" * 500} for n in range(18000)]   # about 17 MB of matched.json
    r = up(G, make_zip(bid="208", matched=big, unident=[], images={})); check("matched.json over 16 MB refused", r.status_code == 400 and "too large" in r.text, r.text[:80])
    check("not a zip refused", up(G, b"hello").status_code == 400)
    check("wrong content type refused", c.post("/api/sifter/import", content=make_zip(bid="209"), headers={**G, "content-type": "text/plain"}).status_code == 415)
    check("game table and judge do not exist here", c.get("/api/games", headers=B).status_code == 404 and c.post("/api/judge", headers=B, json={}).status_code == 404
          and c.get("/static/app.js", headers=B).status_code == 404)
    check("guest cannot re-file, invite, or see status", c.post("/api/sifter/batches/100/owner", params={"owner": "Guest"}, headers={**G, "x-sifter": "1"}).status_code == 403
          and c.post("/api/sifter/invites", params={"name": "Z"}, headers={**G, "x-sifter": "1"}).status_code == 403 and c.get("/api/sifter/status", headers=G).status_code == 403)
    r = c.get("/api/sifter/img/200/1001.jpg", headers=G)
    check("picture served with nosniff and a locked-down policy", r.status_code == 200 and r.headers.get("x-content-type-options") == "nosniff" and "sandbox" in r.headers.get("content-security-policy", ""))
    check("only batches 100, 200, 201, 202 and maybe 203 exist; no leftovers",
          sorted(n for n in os.listdir(sdir) if n[0].isdigit()) in (["100", "200", "201", "202"], ["100", "200", "201", "202", "203"])
          and not [n for n in os.listdir(sdir) if n.startswith(".")], str(sorted(os.listdir(sdir))))
    check("nothing written outside the scratch Stacks folder", set(os.listdir(tmp)) <= {"s.sock", "scry", "server.log", "sifter", "t.db", "t.db-shm", "t.db-wal"}, str(sorted(os.listdir(tmp))))
    pages(G, "at the end (guest)"); pages(B, "at the end (boss)"); pages(V, "at the end (viewer)")
    check("server still up", proc.poll() is None)
finally:
    proc.terminate()
    try: proc.wait(10)
    except Exception: proc.kill()
    log.close()
    err = open(os.path.join(tmp, "server.log")).read()
    print("server log: tracebacks =", err.count("Traceback"), "| bytes =", len(err))
    if not fails:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)  # kept only when something failed, to look at
    print("RESULT:", "ALL PASS" if not fails else f"{fails} FAILED | scratch kept: {tmp}")
