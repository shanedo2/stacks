"""Sifter prices: a small dated price store, filled from Scryfall.

One row per Scryfall card, finish and day in <sifter dir>/prices.sqlite. Three writers:
  seed_from_bulk  the bulk file already on disk is a dated price list, so history starts at its date
  refresh         today's prices for every card we hold, 75 ids per request, from api.scryfall.com
  one             today's price for a single card, when someone opens it
Scryfall republishes prices once a day, so "live" here means "today's", and the page says when it last checked.
Only Scryfall card ids and typed card names leave the box: never an owner, a photo or a quantity.
"""
from __future__ import annotations

from array import array
import bisect
import collections
import datetime as _dt
import gzip
import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Iterable

API = "https://api.scryfall.com"
UA = "mtg-overlord-sifter/0.2"
FINS = {"normal": "usd", "foil": "usd_foil", "etched": "usd_etched"}
SID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
STALE = 12 * 3600.0      # refresh the whole collection when the last full check is older than this
ONE_STALE = 6 * 3600.0   # a single opened card is re-asked no more often than this
GAP = 0.5                # between a person's lookups
BATCH_GAP = 2.0          # between the 75-card batches of the daily refresh: the first real run was told to slow down at
                         # about one a second, so the background job takes its time (~35 batches, a bit over a minute)
MAX_WAIT = 120.0         # the longest we will sit out a "slow down" (HTTP 429) before giving up the run
RETRY = 900.0            # after a failed refresh, wait this long before trying again by ourselves

_lock = threading.Lock()          # one writer at a time
_state_lock = threading.Lock()    # guards _state only: a page asking "is a refresh running?" never waits behind a write
_net = threading.Lock()           # one request to Scryfall at a time, GAP apart
_last_call = [0.0]
_state: dict[str, Any] = {"state": "idle", "error": None, "failed_at": 0.0, "done": 0, "of": 0}
_cache: dict[str, Any] = {"ver": None, "hist": {}}
_one_seen: dict[str, float] = {}
_cool = [0.0]                     # no interactive request before this time: Scryfall told us to slow down
_asked: collections.deque = collections.deque(maxlen=64)  # when the last uncached price checks went out
_one_asked: collections.deque = collections.deque(maxlen=64)  # and the last single-card lookups
_done: dict[str, Any] = {"day": None, "ids": set()}       # ids already asked today, so a cut-short run resumes
SEARCHES_PER_MIN = 20


class Busy(Exception):
    """Scryfall is being asked enough already; the caller should answer 'try again shortly' at once."""
_search_cache: dict[str, tuple[float, list]] = {}


def live() -> bool:
    return os.environ.get("OVERLORD_PRICES_LIVE", "1") != "0"


def today() -> str:
    return _dt.date.today().isoformat()


def db_path(root: str) -> str:
    return os.path.join(root, "prices.sqlite")


def _con(root: str) -> sqlite3.Connection:
    os.makedirs(root, exist_ok=True)
    con = sqlite3.connect(db_path(root), timeout=30)
    con.execute("CREATE TABLE IF NOT EXISTS price (sid TEXT, fin TEXT, day TEXT, usd REAL, PRIMARY KEY (sid, fin, day)) WITHOUT ROWID")
    con.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS seeded (sid TEXT, tag TEXT, PRIMARY KEY (sid, tag)) WITHOUT ROWID")
    return con


def version(root: str) -> Any:
    try:
        st = os.stat(db_path(root))
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def meta(root: str, k: str) -> str | None:
    if not os.path.exists(db_path(root)):
        return None
    try:
        con = _con(root)
        try:
            row = con.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:  # a damaged or locked price file must never take the card pages down
        return None
    return row[0] if row else None


def _usd(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if 0 <= f < 1e7 else None


def rows_from(sid: str, prices: Any) -> list[tuple[str, str, float]]:
    out = []
    if isinstance(prices, dict) and SID_RE.fullmatch(str(sid)):
        for fin, k in FINS.items():
            u = _usd(prices.get(k))
            if u is not None:
                out.append((sid, fin, u))
    return out


def record(root: str, day: str, rows: Iterable[tuple[str, str, float]], marks: dict[str, str] | None = None,
           seeded: tuple[str, Iterable[str]] | None = None) -> int:
    """Store a day's prices. A price equal to the one before it is not stored again: the gap reads as "unchanged",
    so a year of quiet cards costs one row each, not 365. Returns how many rows were written."""
    n = 0
    with _lock:
        con = _con(root)
        try:
            for s, f, u in rows:
                prev = con.execute("SELECT usd FROM price WHERE sid=? AND fin=? AND day<=? ORDER BY day DESC LIMIT 1", (s, f, day)).fetchone()
                if prev is None or abs(prev[0] - u) >= 0.005:
                    con.execute("INSERT OR REPLACE INTO price VALUES (?,?,?,?)", (s, f, day, u))
                    n += 1
            for k, v in (marks or {}).items():
                con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, v))
            if seeded:
                con.executemany("INSERT OR IGNORE INTO seeded VALUES (?,?)", [(sid, seeded[0]) for sid in seeded[1]])
            con.commit()
        finally:
            con.close()
    return n


DAY_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_days: dict[int, str] = {}


def day_of(n: int) -> str:
    """ISO day of an ordinal; one shared string per day, however many prices fall on it."""
    d = _days.get(n)
    if d is None:
        d = _days[n] = _dt.date.fromordinal(n).isoformat()
    return d


class Hist:
    """One key's price history, oldest first, read like a list of (ISO day, price) but held as two flat columns:
    12 bytes a point instead of a tuple, a float and a string each (design note 2, R6). Read-only: copy with list()
    before adding to it. `ords` and `usd` are there for loops that must not build a tuple per point."""
    __slots__ = ("ords", "usd")

    def __init__(self) -> None:
        self.ords, self.usd = array("I"), array("d")

    def add(self, day: str, usd: float) -> bool:
        """False, and nothing kept, for a row that is not a YYYY-MM-DD day and a finite number, or that would go
        back in time: the columns stay in day order, which every reader relies on."""
        if not isinstance(day, str) or not DAY_RE.fullmatch(day):
            return False
        try:
            n, u = _dt.date.fromisoformat(day).toordinal(), float(usd)
        except (TypeError, ValueError, OverflowError):
            return False
        if u != u or u in (float("inf"), float("-inf")) or (self.ords and n < self.ords[-1]):
            return False
        self.ords.append(n)
        self.usd.append(u)
        return True

    def __len__(self) -> int:
        return len(self.ords)

    def __getitem__(self, i: int) -> tuple[str, float]:
        return day_of(self.ords[i]), self.usd[i]

    def __iter__(self):
        return ((day_of(o), u) for o, u in zip(self.ords, self.usd))

    def at(self, day: str) -> float:
        """The price on a day: the last one stored on or before it, else the first ever seen."""
        j = bisect.bisect_right(self.ords, _dt.date.fromisoformat(day).toordinal())
        return self.usd[j - 1] if j else self.usd[0]


def history(root: str) -> dict[tuple[str, str], Hist]:
    """Every stored price, oldest first, per (card, finish). Cached until the file changes."""
    ver = version(root)
    if ver is None:
        return {}
    if _cache["ver"] == (root, ver):
        return _cache["hist"]
    hist: dict[tuple[str, str], Hist] = {}
    try:
        con = _con(root)
        try:
            for sid, fin, day, usd in con.execute("SELECT sid, fin, day, usd FROM price ORDER BY day"):
                h = hist.get((sid, fin))
                if h is None:
                    h = Hist()
                    if h.add(day, usd):
                        hist[(sid, fin)] = h  # a key is only ever in the dict with at least one point
                else:
                    h.add(day, usd)
        finally:
            con.close()
    except sqlite3.Error:
        return {}  # not cached: the next request tries again, and until then every card shows its scan price
    _cache.update(ver=(root, ver), hist=hist)
    return hist


# ------------------------------------------------------------- scryfall ---

def _call(path: str, body: dict | None = None, timeout: float = 20.0, patient: bool = False) -> Any:
    """One polite request. The background refresh is patient and waits its turn; a person's click is not: if
    Scryfall is busy with us, or has told us to slow down, it gets Busy at once instead of tying up a worker."""
    if not patient and time.time() < _cool[0]:
        raise Busy("Scryfall asked us to slow down")
    if not _net.acquire(timeout=MAX_WAIT if patient else 2.0):
        raise Busy("another price request is in flight")
    try:
        wait = (BATCH_GAP if patient else GAP) - (time.monotonic() - _last_call[0])
        if wait > 0:
            time.sleep(wait)
        req = urllib.request.Request(API + path, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"User-Agent": UA, "Accept": "application/json", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read(32 * 1024 * 1024))
        except urllib.error.HTTPError as e:
            if e.code == 429:
                _cool[0] = time.time() + min(MAX_WAIT, _num((e.headers or {}).get("Retry-After")) or 60.0)
            raise
        finally:
            _last_call[0] = time.monotonic()
    finally:
        _net.release()


def fetch_many(sids: list[str]) -> dict[str, dict]:
    """{scryfall id: prices} for up to 75 ids."""
    doc = _call("/cards/collection", {"identifiers": [{"id": s} for s in sids]}, patient=True)
    return {c["id"]: c.get("prices") or {} for c in doc.get("data", []) if isinstance(c, dict) and c.get("id")}


def fetch_one(sid: str) -> dict:
    return (_call("/cards/" + sid, timeout=8.0) or {}).get("prices") or {}


def fetch_search(q: str) -> list[dict]:
    try:
        doc = _call("/cards/search?" + urllib.parse.urlencode({"q": q, "unique": "prints", "order": "released"}), timeout=8.0)
    except urllib.error.HTTPError as e:
        if e.code == 404:  # Scryfall answers "no cards found" with a 404
            return []
        raise
    return [c for c in doc.get("data", []) if isinstance(c, dict)]


def refresh(root: str, sids: Iterable[str], fetch: Callable[[list[str]], dict[str, dict]] | None = None,
            sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Today's price for every id. Batches that fail are skipped; the run is only marked complete if none did."""
    fetch = fetch or fetch_many
    day, got, failed = today(), 0, 0
    if _done["day"] != (root, day):
        _done.update(day=(root, day), ids=set())
    ids = sorted({s for s in sids if SID_RE.fullmatch(str(s))} - _done["ids"])  # a cut-short run picks up where it stopped
    _state.update(done=0, of=len(ids))
    pending: list[tuple[str, str, float]] = []
    asked: list[str] = []
    for i in range(0, len(ids), 75):
        chunk = ids[i:i + 75]
        try:
            try:
                found = fetch(chunk)
            except urllib.error.HTTPError as e:
                if e.code != 429:
                    raise
                sleep(min(MAX_WAIT, _num((e.headers or {}).get("Retry-After")) or 30.0))  # told to slow down: wait, try once more
                found = fetch(chunk)
        except Exception as e:  # noqa: BLE001: network, HTTP 429/5xx, bad JSON; keep what we have and stop asking
            failed += 1
            _state["error"] = f"{type(e).__name__}: {e}"[:200]
            break
        pending += [r for sid in chunk for r in rows_from(sid, found.get(sid))]
        asked += chunk
        _state["done"] = min(len(ids), i + 75)
    ok = failed == 0
    # one write for the whole run: the pages recompute once, not once per batch
    got = record(root, day, pending, {"last_refresh": str(time.time()), "last_day": day} if ok else None)
    if _done["day"] == (root, day):
        _done["ids"].update(asked)  # only once their prices are safely stored: a failed write is asked again
    return {"ok": ok, "ids": len(ids), "prices": got, "failed_batches": failed}


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if 0 < f < 1e6 else None


def ensure(root: str, sids: Callable[[], Iterable[str]], force: bool = False,
           fetch: Callable[[list[str]], dict[str, dict]] | None = None, background: bool = True) -> str:
    """Start a refresh when the last full one is stale. Returns idle|refreshing|fresh|off|error."""
    if not live():
        return "off"
    last = float(meta(root, "last_refresh") or 0)  # read before the lock: a slow price file must not queue every page
    with _state_lock:
        if _state["state"] == "refreshing":
            return "refreshing"
        if force:
            _done.update(day=None, ids=set())  # "check now" really asks again
        if not force:
            if time.time() - last < STALE:
                return "fresh"
            if _state["state"] == "error" and time.time() - _state["failed_at"] < RETRY:
                return "error"
        _state.update(state="refreshing", error=None)

    def work():
        try:
            res = refresh(root, sids(), fetch)
            _state.update(state="idle" if res["ok"] else "error", failed_at=0.0 if res["ok"] else time.time())
        except Exception as e:  # noqa: BLE001
            _state.update(state="error", error=f"{type(e).__name__}: {e}"[:200], failed_at=time.time())

    if background:
        threading.Thread(target=work, daemon=True).start()
        return "refreshing"
    work()
    return _state["state"]


def one(root: str, sid: str, fetch: Callable[[str], dict] | None = None) -> bool:
    """Ask for one card's price now, unless we asked recently. True when new rows were stored."""
    if not live() or not SID_RE.fullmatch(str(sid)):
        return False
    now = time.time()
    if now - _one_seen.get(sid, 0) < ONE_STALE or now - float(meta(root, "last_refresh") or 0) < ONE_STALE:
        return False
    if len([t for t in _one_asked if now - t < 60]) >= SEARCHES_PER_MIN:
        return False
    _one_asked.append(now)
    if len(_one_seen) > 5000:
        _one_seen.clear()
    try:
        rows = rows_from(sid, (fetch or fetch_one)(sid))
        done = bool(rows and record(root, today(), rows))
        _one_seen[sid] = now
        return done
    except Exception:  # noqa: BLE001: busy, offline or a locked file; the stored price still shows
        _one_seen[sid] = now - ONE_STALE + 60  # try this card again in a minute, not in six hours
        return False


def seed_from_bulk(root: str, src: str, sids: Iterable[str]) -> int:
    """Prices from a Scryfall bulk file, dated by the stamp in its name. Once per card per file, so cards
    imported later still get their bulk-day price."""
    m = re.search(r"(\d{4})(\d{2})(\d{2})\d{6}", os.path.basename(src))
    tag = os.path.basename(src)
    if not m:
        return 0
    day, want = "-".join(m.groups()), set(sids) - seeded_ids(root, tag)
    if day > today() or not want:
        return 0
    rows: list[tuple[str, str, float]] = []
    with gzip.open(src, "rt") as fh:
        for line in fh:
            c = json.loads(line)
            if c.get("id") in want:
                rows += rows_from(c["id"], c.get("prices"))
    return record(root, day, rows, seeded=(tag, want))


def seeded_ids(root: str, tag: str) -> set[str]:
    if not os.path.exists(db_path(root)):
        return set()
    try:
        con = _con(root)
        try:
            return {r[0] for r in con.execute("SELECT sid FROM seeded WHERE tag=?", (tag,))}
        finally:
            con.close()
    except sqlite3.Error:
        return set()


def search(q: str, fetch: Callable[[str], list[dict]] | None = None) -> list[dict]:
    """Price check for any card, held or not: printings of the cards matching q, newest first. Cached 10 minutes."""
    q = re.sub(r"\s+", " ", q).strip()[:100]
    if not q or not live():
        return []
    hit = _search_cache.get(q.lower())
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    now = time.time()
    if len([t for t in _asked if now - t < 60]) >= SEARCHES_PER_MIN:
        raise Busy("too many price checks in the last minute")
    _asked.append(now)
    out = []
    for c in (fetch or fetch_search)(q)[:120]:
        uris = c.get("image_uris") or ((c.get("card_faces") or [{}])[0].get("image_uris")) or {}
        p = c.get("prices") or {}
        out.append({"scryfall_id": c.get("id"), "name": c.get("name"), "set": str(c.get("set") or "").upper(), "setName": c.get("set_name"),
                    "number": c.get("collector_number"), "rarity": c.get("rarity"), "released": c.get("released_at"),
                    "image_small": uris.get("small"), "uri": c.get("scryfall_uri"), "tcg": c.get("tcgplayer_id"),
                    "prices": {fin: _usd(p.get(k)) for fin, k in FINS.items() if _usd(p.get(k)) is not None}})
    if len(_search_cache) > 200:
        _search_cache.clear()
    _search_cache[q.lower()] = (time.time(), out)
    return out


def status(root: str) -> dict[str, Any]:
    last = float(meta(root, "last_refresh") or 0)
    return {"live": live(), "state": _state["state"], "error": _state["error"], "done": _state["done"], "of": _state["of"],
            "checkedAt": last or None, "lastDay": meta(root, "last_day")}
