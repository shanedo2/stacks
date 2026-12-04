"""Roca Sifter scan log: import a per-batch export zip, join to Scryfall, serve a filterable photo grid.

Zip layout (written by sifter-exporter/): manifest.json, batch.json, matched.json,
unidentified.json, images/{batchItemId}.jpg. The zip is untrusted: only those names are read,
nothing is extracted by path, every image is checked against the manifest sha256.
Data lands in <sifter dir>/{batchId}/ and a re-import replaces the folder.
"""
from __future__ import annotations

import csv
import glob
import asyncio
import gzip
import hashlib
import io
import json
import os
import re
import ipaddress
import shutil
import stat
import subprocess
import sqlite3
import threading
import time
import unicodedata
import uuid
import zipfile
import zlib
import math
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from . import db as _db
from . import sifter_prices as P
from . import sifter_people as PP

HERE = os.path.dirname(os.path.abspath(__file__))
EXPORTER_DIR = os.path.join(HERE, "..", "sifter-exporter")  # not under static/: only the guarded route may hand it out

ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")      # always used with fullmatch: "$" would let a trailing newline through
BATCH_RE = re.compile(r"[0-9]{1,12}")
IMG_RE = re.compile(r"images/([A-Za-z0-9_-]{1,64})\.jpg")
JSON_NAMES = ("manifest.json", "batch.json", "matched.json", "unidentified.json", "listing-price-total.json")
MAX_BODY = 600 * 1024 * 1024
MAX_JSON = 64 * 1024 * 1024
MAX_IMAGE = 8 * 1024 * 1024
MAX_ENTRIES = 20000
MAX_TOTAL = 2 * 1024 ** 3  # sum of declared uncompressed sizes
# Byte caps per JSON file (checked on the declared size, before anything is read) and an item cap per list. The largest
# real batch on 2026-11-17 was 939 items in 2.4 MB; without these, 60 MB of "{}," parsed into gigabytes of dicts.
JSON_CAPS = {"manifest.json": 4 * 1024 * 1024, "batch.json": 256 * 1024, "matched.json": 16 * 1024 * 1024,
             "unidentified.json": 16 * 1024 * 1024, "listing-price-total.json": 64 * 1024}
MAX_ITEMS = 20000
# What one person who does not run Stacks may hold in total. Every stored item sits in memory (the pool), so the
# ceiling is on items and batches as well as on disk. One upload is checked before it is written, so the bytes
# ceiling can be passed by at most one upload (MAX_TOTAL).
GUEST_BATCHES = 40
GUEST_ITEMS = 10_000        # cards one person who does not run Stacks can keep here
ALL_GUEST_ITEMS = 30_000    # and all such people together: the budget is the owner + this many, however many are invited (note 2, R5)
GUEST_JSON = 8 * 1024 * 1024     # matched.json / unidentified.json from someone who does not run Stacks
# How many DIFFERENT values one such person's cards may hold in the fields the pages list in full (filters, set list)
GUEST_DISTINCT = {"rarity": 40, "printing": 40, "bin": 40, "confidence": 40, "language": 40, "condition": 40,
                  "setName": 1500, "setAbbreviation": 1500}
GUEST_BYTES = 5 * 1024 ** 3
MIN_FREE = 50 * 1024 ** 3
OWNER_RE = re.compile(r"[^\W_](?:[^\W_]|[ _.'-]){0,31}")  # letters and digits of any alphabet (José, Zoë), then also space . _ ' -


def default_owner() -> str:
    """Whose cards a batch is when its import.json names nobody (everything imported before owners existed)."""
    v = os.environ.get("OVERLORD_SIFTER_DEFAULT_OWNER", "Shane").strip()
    return v if OWNER_RE.fullmatch(v) else "Shane"


def clean_owner(v: Any) -> str | None:
    """A display name, trimmed; None when absent. Raises BadImport on anything else."""
    if v is None or str(v).strip() == "":
        return None
    v = unicodedata.normalize("NFC", " ".join(str(v).split()))  # one spelling for an accented letter, however it was typed
    if not OWNER_RE.fullmatch(v):
        raise BadImport("owner must be 1-32 letters, digits, spaces or . _ ' -")
    return v


def canon_owner(owner: str) -> str:
    """"ana" and "Ana" are one person: reuse the spelling already in the log."""
    for b in list_batches():
        if b["owner"].lower() == owner.lower():
            return b["owner"]
    return owner


def _owner_of(imp: Any) -> str:
    o = imp.get("owner") if isinstance(imp, dict) else None
    return o if isinstance(o, str) and OWNER_RE.fullmatch(o) else default_owner()


def sifter_dir() -> str:
    return os.environ.get("OVERLORD_SIFTER_DIR") or os.path.join(os.path.dirname(os.path.abspath(_db.DB_PATH)), "sifter")


def scryfall_dir() -> str | None:
    """OVERLORD_SCRYFALL, else data/scryfall, else the newest dated dir in the offline KB."""
    env = os.environ.get("OVERLORD_SCRYFALL")
    if env:
        return env if glob.glob(os.path.join(env, "default-cards*.jsonl.gz")) else None
    cands = [os.path.join(os.path.dirname(os.path.abspath(_db.DB_PATH)), "scryfall")]
    cands += sorted(glob.glob(os.path.expanduser("~/offline-kb/mtg/cards/scryfall/*")), reverse=True)
    for d in cands:
        if d and glob.glob(os.path.join(d, "default-cards*.jsonl.gz")):
            return d
    return None


class BadImport(ValueError):
    pass


class NotReady(BadImport):
    """Nothing wrong with the upload: the card index is not there to check it against yet. Try again shortly."""


class OverQuota(BadImport):
    """The upload is fine but the person is at one of their ceilings (answered 413, nothing is written)."""


def _int(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def _tree_bytes(path: str) -> int:
    total = 0
    try:
        with os.scandir(path) as it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        total += _tree_bytes(e.path)
                    else:  # whole 4 KB blocks, as the disk counts them: many tiny files are not "almost nothing"
                        total += -(-e.stat(follow_symlinks=False).st_size // 4096) * 4096
                except OSError:
                    continue
    except OSError:
        pass
    return total


def usage_of(name: str, skip: str | None = None) -> dict[str, int]:
    """What is filed under `name` today: batches, items (the counts each import.json recorded, which is what sits in
    memory) and bytes on disk. `skip` leaves one batch out: the one an import is about to replace."""
    root, out = sifter_dir(), {"batches": 0, "items": 0, "bytes": 0}
    for bid in (os.listdir(root) if os.path.isdir(root) else []):
        if not BATCH_RE.fullmatch(bid) or bid == skip:
            continue
        try:
            with open(os.path.join(root, bid, "import.json")) as f:
                imp = json.load(f)
        except (OSError, ValueError):
            imp = {}
        if _owner_of(imp).lower() != name.lower():
            continue
        out["batches"] += 1
        if isinstance(imp, dict):
            out["items"] += _int(imp.get("matched")) + _int(imp.get("unidentified"))
        rec = imp.get("bytes") if isinstance(imp, dict) else None  # recorded at import; older batches are walked
        out["bytes"] += rec if isinstance(rec, int) and not isinstance(rec, bool) and rec >= 0 else _tree_bytes(os.path.join(root, bid))
    return out


def _is_guest(owner: str, firsts: set[str] | None) -> bool:
    return firsts is not None and owner.lower() not in firsts


def guest_items_held(skip: str | None = None) -> int:
    """Cards filed under everyone who does not run Stacks, together (the counts each import.json recorded)."""
    root, firsts, n = sifter_dir(), first_names(), 0
    for bid in (os.listdir(root) if os.path.isdir(root) else []):
        if not BATCH_RE.fullmatch(bid) or bid == skip:
            continue
        try:
            with open(os.path.join(root, bid, "import.json")) as f:
                imp = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(imp, dict) and _is_guest(_owner_of(imp), firsts):
            n += _int(imp.get("matched")) + _int(imp.get("unidentified"))
    return n


def check_distinct(name: str, items: list[dict], skip: str | None = None) -> None:
    """Raise OverQuota when these items would take the guests' cards, all guests together, past GUEST_DISTINCT in any
    listed field. The filter lists and the set list are built from these values for every viewer, so the bound is on
    the shelf, not on each person (note 2, R5). With accounts off there are no guests: only `name`'s batches count."""
    firsts = first_names()
    seen: dict[str, set[str]] = {f: set() for f in GUEST_DISTINCT}

    def take(rows: list[dict]) -> None:
        for it in rows:
            for f, vals in seen.items():
                v = it.get(f)
                if v not in (None, ""):
                    vals.add(str(v))

    take(items)
    root = sifter_dir()
    for bid in (os.listdir(root) if os.path.isdir(root) else []):
        if not BATCH_RE.fullmatch(bid) or bid == skip:
            continue
        try:
            rows = load_batch_items(bid)
        except (HTTPException, OSError, ValueError, KeyError, TypeError):
            continue
        if rows and (rows[0]["owner"].lower() == name.lower() or _is_guest(rows[0]["owner"], firsts)):
            take(rows)
    for f, vals in seen.items():
        if len(vals) > GUEST_DISTINCT[f]:
            raise OverQuota(f"guests' cards can use {GUEST_DISTINCT[f]} different values of {f} between them; this batch would pass that")


def check_room(name: str, adding_items: int | None = None, skip: str | None = None, incoming: int = 0) -> None:
    """Raise OverQuota when `name` may not add more. Before the upload is read (`adding_items` None) only what is
    already over is refused; inside the import the new batch and its items are counted exactly."""
    root = sifter_dir()
    try:
        if shutil.disk_usage(root).free < MIN_FREE:
            raise OverQuota("the disk Stacks lives on is nearly full; ask the person who runs it")
    except OSError:
        pass
    u = usage_of(name, skip)
    if u["bytes"] + max(0, incoming) > GUEST_BYTES or u["bytes"] >= GUEST_BYTES:  # `incoming`: what this upload adds
        raise OverQuota("your cards would pass the space set aside for one person")
    if adding_items is None:
        return
    if u["batches"] + 1 > GUEST_BATCHES:
        raise OverQuota(f"one person can keep {GUEST_BATCHES} batches here; this would be one more")
    if u["items"] + adding_items > GUEST_ITEMS:
        raise OverQuota(f"one person can keep {GUEST_ITEMS} cards here; this batch would pass that")
    if guest_items_held(skip) + adding_items > ALL_GUEST_ITEMS:
        raise OverQuota(f"the shelf for guests holds {ALL_GUEST_ITEMS} cards and is full; ask the person who runs Stacks")


# ---------------------------------------------------------------- import ---

def _no_constant(c: str) -> Any:
    return None  # NaN/Infinity are not JSON; stored as-is they make every response that carries them fail, so they become null


def _read_json(zf: zipfile.ZipFile, name: str, limited: bool = False) -> Any:
    try:
        info = zf.getinfo(name)
    except KeyError:
        raise BadImport(f"zip is missing {name}")
    cap = min(MAX_JSON, JSON_CAPS.get(name, MAX_JSON))
    if limited and name in ("matched.json", "unidentified.json"):
        cap = min(cap, GUEST_JSON)
    if info.file_size > cap:
        raise BadImport(f"{name} is too large")
    try:
        return json.loads(zf.read(info), parse_constant=_no_constant)
    except (ValueError, RecursionError) as e:
        raise BadImport(f"{name} is not valid JSON: {type(e).__name__}")


def _items(doc: Any, name: str) -> list[dict]:
    items = doc.get("items") if isinstance(doc, dict) else None
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise BadImport(f"{name} needs an 'items' list of objects")
    if len(items) > MAX_ITEMS:
        raise BadImport(f"{name} lists more than {MAX_ITEMS} items")
    return items


# Fields the pages treat as text, and names the app fills in itself on every read (an upload may not pre-set them).
TEXT_FIELDS = frozenset(("name", "setName", "setAbbreviation", "cardNumber", "rarity", "printing", "language", "condition",
                         "confidence", "bin", "batchName", "productLineName", "releaseDate", "status", "sourceName"))
OWN_FIELDS = frozenset(("kind", "owner", "source", "qty", "price", "scanDay", "hasImage", "scryfall", "stack", "card", "flags",
                        "tcg", "scanPrice", "priceDay", "pk", "value", "owners", "scans"))
MAX_TEXT = 500
MAX_FIELDS = 120


GUEST_TEXT = ("name", "setName", "setAbbreviation", "cardNumber", "rarity", "printing", "language", "condition", "confidence", "bin")
GUEST_TEXT_BYTES = 80    # of the value as JSON writes it (escaped), so the bound holds in any alphabet
GUEST_NAME_BYTES = 160
GUEST_NUMBERS = ("quantity", "pricing", "marketPrice")
GUEST_FLAGS = ("isDuplicate", "isPushed")
GUEST_KEYS = ("batchItemId", "sequenceId", "legacyId") + GUEST_TEXT + GUEST_NUMBERS + GUEST_FLAGS


def _plain_text(v: Any, limit: int) -> str:
    """`v` as text a page can show: printable characters only, cut so its JSON-escaped form is at most `limit` bytes."""
    out, used = [], 0
    for ch in str(v):
        if not ch.isprintable():
            continue
        o = ord(ch)
        used += 12 if o > 0xFFFF else 6 if o > 0x7E else 2 if ch in '"\\' else 1
        if used > limit:
            break
        out.append(ch)
    return "".join(out).strip()


def q(v: Any) -> str:
    """A value from an upload as an error message may quote it: printable, and 40 bytes at most (design note 3, E3)."""
    return _plain_text(str(v)[:400], 40)


def _bounded(v: Any, top: float = 1e9) -> float | int | None:
    """A plain number within ±top, else None (an id is not a number: see _guest_item)."""
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        return None
    if isinstance(v, str):
        if len(v) > 40:
            return None
        try:
            v = float(v)
        except ValueError:
            return None
    try:
        ok = math.isfinite(v) and abs(v) <= top
    except OverflowError:
        ok = False
    return v if ok else None


def _guest_item(it: dict) -> dict:
    """The closed record stored for a card uploaded by someone who does not run Stacks: GUEST_KEYS and nothing else,
    each with a fixed kind and size, so one stored card is at most about 1.4 KB whatever was sent."""
    out: dict[str, Any] = {}
    v = it.get("batchItemId")
    if isinstance(v, (int, str)) and not isinstance(v, bool) and ID_RE.fullmatch(str(v)):
        out["batchItemId"] = str(v)
    if "sequenceId" in it:
        n = _bounded(it["sequenceId"])
        out["sequenceId"] = int(n) if n is not None and not isinstance(it["sequenceId"], str) and n == int(n) else None
    if "legacyId" in it:
        v = it["legacyId"]
        out["legacyId"] = v if _tcg_id(v) is not None and isinstance(v, (int, str)) and not isinstance(v, bool) else None
    for k in GUEST_TEXT:
        if k in it:
            v = it[k]
            t = _plain_text(v, GUEST_NAME_BYTES if k == "name" else GUEST_TEXT_BYTES) \
                if isinstance(v, (str, int, float)) and not isinstance(v, bool) else ""
            out[k] = t or None
    for k in GUEST_NUMBERS:
        if k in it:
            n = _bounded(it[k])
            if n is not None and k != "quantity":  # a price: whole cents, 0 or at least a cent, else it is not a price
                n = round(n, 2) + 0.0              # + 0.0 turns -0.0 into 0.0
                n = n if n == 0 or MIN_PRICE <= n <= MAX_PRICE else None
            out[k] = n
    for k in GUEST_FLAGS:
        if k in it:
            out[k] = it[k] if isinstance(it[k], bool) else None
    return out


def _clean_item(it: dict, strict: bool) -> dict:
    """One uploaded item as it will be stored: text fields are text (or null), text is cut at MAX_TEXT, numbers stay
    numbers, and the names the app computes for itself are dropped. With `strict` (an upload from someone who does
    not run Stacks) a nested value is dropped too; otherwise it is kept as sent, since no page reads one."""
    if strict:
        return _guest_item(it)
    out: dict[str, Any] = {}
    for k, v in it.items():
        if k in OWN_FIELDS or len(k) > 64 or len(out) >= MAX_FIELDS:
            continue
        if isinstance(v, float) and not (math.isfinite(v) and abs(v) <= 1e12):
            v = None  # "1e999" reads as infinity, and a sum of huge prices becomes one: neither is a number a page can send
        if isinstance(v, str):
            v = v[:MAX_TEXT]
        elif isinstance(v, (list, dict)):
            if strict or k in TEXT_FIELDS:
                continue
        elif k in TEXT_FIELDS and v is not None:
            v = None if isinstance(v, bool) else str(v)[:MAX_TEXT]
        elif isinstance(v, int) and not isinstance(v, bool) and abs(v) > 2 ** 53:
            # past what a page's script can hold exactly: an id is kept as text, anything else is dropped
            v = str(v) if k == "batchItemId" else None
        out[k] = v
    return out


def _scalar(v: Any) -> Any:
    if isinstance(v, str):
        return v[:MAX_TEXT]
    if isinstance(v, bool) or v is None or isinstance(v, float):
        return v
    if isinstance(v, int):
        return v if abs(v) <= 2 ** 53 else str(v)[:MAX_TEXT]
    return None


WHEN_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ][0-9:.]{0,18}(?:Z|[+-][0-9]{2}:?[0-9]{2})?)?")
WHEN_KEYS = ("exportedAt", "createdAt", "updatedAt")


def _shown(v: Any, limit: int = 80) -> Any:
    """A value from an uploaded batch.json or manifest as a page can show it: text is printable and at most `limit`
    bytes however it is written (a control character is six bytes in JSON, a lone surrogate cannot be sent at all)."""
    if isinstance(v, str):
        return _plain_text(v[:4096], limit) or None  # the unprintable ones are dropped first, then it is cut
    v = _scalar(v)
    return v if not isinstance(v, float) or math.isfinite(v) else None


def _when(v: Any) -> str | None:
    """A date, or a date and time, as text; anything else is no date."""
    return v if isinstance(v, str) and len(v) <= 40 and WHEN_RE.fullmatch(v) else None


def _keep(doc: Any, keys: tuple[str, ...], objects: tuple[str, ...] = ()) -> dict:
    """The named keys of an uploaded object from someone who does not run Stacks: short printable values only, and
    a date where a date belongs. A key named in `objects` (the manifest's counts and totals) may be a small object,
    and keeps up to 16 of its own plain entries."""
    out: dict[str, Any] = {}
    for k in keys:
        v = doc.get(k) if isinstance(doc, dict) else None
        if isinstance(v, dict) and k in objects:
            out[k] = {(_plain_text(a, 64) or "-"): _shown(b) for a, b in list(v.items())[:16] if not isinstance(b, (list, dict))}
        elif k in WHEN_KEYS:
            if _when(v) is not None:
                out[k] = v
        elif not isinstance(v, (list, dict)) and v is not None:
            out[k] = _shown(v)
    return out


BATCH_KEEP = ("id", "name", "externalId", "identifier", "createdAt", "updatedAt", "identifiedCount", "unidentifiedCount",
              "productLineName")
MANIFEST_KEEP = ("format", "batchId", "kind", "exportedAt", "counts", "totals")


def _item_id(it: dict) -> str | None:
    v = it.get("batchItemId")
    return str(v) if v is not None and ID_RE.fullmatch(str(v)) else None


def import_zip(path: str, owner: str | None = None, limited: bool = False) -> dict[str, Any]:
    """Validate the zip at `path` and replace data/sifter/{batchId}/. Returns a summary.

    `owner` is whose cards these are. Batch ids are TCGplayer-wide, so two people never share one: a re-import
    under a different owner is refused rather than silently handing one person's batch to another.
    `limited` holds the owner to the per-person ceilings (GUEST_*): set for everyone who does not run Stacks."""
    owner = clean_owner(owner)
    try:
        with _parse_lock:  # one zip is parsed at a time, so two uploads cannot stack their memory peaks
            return _import_zip(path, owner, limited)
    except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, RecursionError, EOFError) as e:
        raise BadImport(f"unreadable zip: {type(e).__name__}")
    finally:
        _forget_spellings()


def _import_zip(path: str, owner: str | None = None, limited: bool = False) -> dict[str, Any]:
    if not zipfile.is_zipfile(path):
        raise BadImport("not a zip file")
    with zipfile.ZipFile(path) as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ENTRIES:
            raise BadImport("too many entries")
        if sum(i.file_size for i in infos) > MAX_TOTAL:
            raise BadImport("zip expands to more than 2 GB")
        images: dict[str, zipfile.ZipInfo] = {}
        seen_names: set[str] = set()
        for i in infos:
            if i.filename in seen_names:
                raise BadImport(f"duplicate entry in zip: {q(i.filename)}")
            seen_names.add(i.filename)
            if i.flag_bits & 0x1:
                raise BadImport("encrypted entries are not accepted")
            n = i.filename
            if n.endswith("/"):
                continue
            if n in JSON_NAMES:
                continue
            m = IMG_RE.fullmatch(n)
            if not m:
                if n.startswith("sifter-exporter/"):
                    raise BadImport("that is the exporter extension, not a batch export. Install it in Chrome, run the "
                                    "export in the seller portal, then drop the file it saves (sifter-batch-<id>.zip)")
                raise BadImport(f"unexpected entry in zip: {q(n)}")
            if i.file_size > MAX_IMAGE:
                raise BadImport(f"image too large: {n}")
            if (i.external_attr >> 16) & 0o170000 == 0o120000:
                raise BadImport(f"unexpected entry in zip: {q(n)}")  # a symlink: never followed here, but not a picture either
            images[m.group(1)] = i
        manifest = _read_json(zf, "manifest.json")
        batch = _read_json(zf, "batch.json")
        matched = [_clean_item(i, limited) for i in _items(_read_json(zf, "matched.json", limited), "matched.json")]
        unident = [_clean_item(i, limited) for i in _items(_read_json(zf, "unidentified.json", limited), "unidentified.json")]
        unknown = 0
        if limited:
            # A guest does not get to choose a product id the server cannot check (design note 2, R2): an id is kept
            # only when the card index knows it; otherwise the card stacks by its name, like any card without one.
            claimed = {t for i in matched + unident if (t := _tcg_id(i.get("legacyId"))) is not None}
            if claimed:
                state = ensure_index()
                if state != "ready":
                    raise NotReady("the card index is still being built; try again in a minute" if state in ("building", "idle")
                                   else "the card index is not available; ask the person who runs Stacks")
                known = lookup(sorted(claimed))
                for i in matched + unident:
                    t = _tcg_id(i.get("legacyId"))
                    if t is not None and t not in known:
                        i["legacyId"] = None
                        unknown += 1

        bid = str(manifest.get("batchId", "")) if isinstance(manifest, dict) else ""
        if not BATCH_RE.fullmatch(bid) or bid != str(int(bid)):  # "0270975" would be a second folder for batch 270975
            raise BadImport("manifest.batchId must be a number without leading zeros")
        if isinstance(batch, dict):
            for k in ("id", "batchId"):
                if k in batch and str(batch[k]) != bid:
                    raise BadImport(f"batch.json {k}={q(batch[k])} does not match manifest batchId {bid}")
        mimgs = manifest.get("images")
        if not isinstance(mimgs, dict):
            raise BadImport("manifest.images missing")
        for iid, rec in mimgs.items():
            if not ID_RE.fullmatch(str(iid)) or not isinstance(rec, dict) or not re.fullmatch(r"[0-9a-f]{64}", str(rec.get("sha256", ""))):
                raise BadImport(f"manifest.images has a bad entry: {q(iid)}")
        extra = sorted(set(images) - set(mimgs))
        if extra:
            raise BadImport(f"image not listed in manifest: {extra[0]}")
        for it in matched + unident:
            if _item_id(it) is None:
                raise BadImport("an item has no usable batchItemId")

        root = sifter_dir()
        os.makedirs(root, exist_ok=True)
        tmp = os.path.join(root, f".tmp-{bid}-{uuid.uuid4().hex[:8]}")
        os.makedirs(os.path.join(tmp, "images"))
        try:
            if limited:  # kept and re-read on every page: from a guest only a short, fixed set of plain values is stored
                batch = _keep(batch, BATCH_KEEP)
            for name, doc in (("batch.json", batch), ("matched.json", {"items": matched}), ("unidentified.json", {"items": unident})):
                with open(os.path.join(tmp, name), "w") as f:
                    json.dump(doc, f)
            if "listing-price-total.json" in zf.namelist() and not limited:  # never read by a page: not kept from a guest
                with open(os.path.join(tmp, "listing-price-total.json"), "w") as f:
                    json.dump(_read_json(zf, "listing-price-total.json"), f)
            written = 0
            for iid, info in images.items():
                data = zf.read(info)
                if hashlib.sha256(data).hexdigest() != mimgs[iid]["sha256"]:
                    raise BadImport(f"sha256 mismatch for image {iid}")
                if not data.startswith(b"\xff\xd8\xff"):
                    # the sha256 comes from the uploader's own manifest, so it proves nothing about what the bytes are
                    raise BadImport(f"image {iid} is not a JPEG picture")
                with open(os.path.join(tmp, "images", f"{iid}.jpg"), "wb") as f:
                    f.write(data)
                written += 1
            known = {_item_id(i) for i in matched + unident}
            summary = {
                "batchId": bid,
                "matched": len(matched),
                "unidentified": len(unident),
                "images": written,
                "items_without_image": len(known - set(images)),
                "manifest_failures": len(manifest.get("failures")) if isinstance(manifest.get("failures"), list) else 0,
                "warnings": [],
                # shown on every page: from a guest a date or nothing; from the owner a plain value, cut short
                "exportedAt": _when(manifest.get("exportedAt")) if limited else _scalar(manifest.get("exportedAt")),
                "importedAt": time.time(),
            }
            if unknown:
                summary["warnings"].append(f"{unknown} cards named a product the card index does not know; they are filed by name")
            source = "push-history" if manifest.get("kind") == "push-history" else "export"
            summary["source"] = source
            counts = manifest.get("counts")
            counts = counts if isinstance(counts, dict) else {}
            for k, got in (("matched", len(matched)), ("unidentified", len(unident)), ("images", written)):
                if k in counts and counts[k] != got:
                    summary["warnings"].append(f"manifest says {_plain_text(str(counts[k])[:200], 40)} {k}, zip has {got}")
            totals = manifest.get("totals")
            totals = totals if isinstance(totals, dict) else {}
            for k, got in (("matched", len(matched)), ("unidentified", len(unident))):
                if isinstance(totals.get(k), int) and totals[k] != got:
                    summary["warnings"].append(f"portal reported {_plain_text(str(totals[k])[:200], 40)} {k} but the export holds {got}: pages were missed")
            with _import_lock:  # check-then-act on the final folder happens only under the lock
                final = os.path.join(root, bid)
                prev = os.path.join(final, "import.json")
                old_imp: Any = None
                if os.path.exists(prev):
                    try:
                        with open(prev) as f:
                            old_imp = json.load(f)
                    except (OSError, ValueError):
                        old_imp = {}
                    had = _owner_of(old_imp)
                    if owner is not None and owner.lower() != had.lower():
                        raise BadImport(f"batch {bid} is already in the log as {had}'s; change its owner there first "
                                        f"if it really is {owner}'s")
                    owner = had
                summary["owner"] = canon_owner(owner or default_owner())
                if limited:  # exact, and under the lock: a replaced copy of this same batch is not counted twice
                    check_room(summary["owner"], len(matched) + len(unident), skip=bid, incoming=_tree_bytes(tmp))
                    check_distinct(summary["owner"], matched + unident, skip=bid)
                if source == "push-history" and old_imp is not None:
                    old_source = old_imp.get("source", "export") if isinstance(old_imp, dict) else "export"
                    if old_source != "push-history":  # history rows are poorer than a full export: never overwrite one
                        shutil.rmtree(tmp, ignore_errors=True)
                        return {**summary, "skipped": True, "replaced": False,
                                "warnings": [f"batch {bid} already has a full export; push-history copy skipped"]}
                summary["replaced"] = os.path.isdir(final)
                kept = _keep(manifest, MANIFEST_KEEP, ("counts", "totals")) if limited else {k: v for k, v in manifest.items() if k != "images"}
                summary["bytes"] = _tree_bytes(tmp)  # what this batch takes on disk, so the ceilings need no walk later
                with open(os.path.join(tmp, "import.json"), "w") as f:
                    json.dump({**summary, "manifest": kept}, f)
                old = None
                if os.path.isdir(final):
                    old = os.path.join(root, f".old-{bid}-{uuid.uuid4().hex[:8]}")
                    os.rename(final, old)
                try:
                    os.rename(tmp, final)
                except BaseException:
                    if old and not os.path.exists(final):
                        os.rename(old, final)  # put the previous copy back: a failed swap must not drop the batch
                    raise
                if old:
                    shutil.rmtree(old, ignore_errors=True)
            _cache.pop(bid, None)
            return summary
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise


_TMP_RE = re.compile(r"\.tmp-([0-9]{1,12})-[0-9a-f]{8}")
_OLD_RE = re.compile(r"\.old-([0-9]{1,12})-[0-9a-f]{8}")
_UPLOAD_RE = re.compile(r"\.upload-[0-9a-f]{8}\.zip")
SWEEP_AGE = 3600.0


def sweep_leftovers(age: float | None = None) -> dict[str, int]:
    """Clear what a killed import left in the Stacks folder: `.upload-*.zip`, `.tmp-<batch>-*`, `.old-<batch>-*`.

    Run once at start-up. Only those exact names, only when older than `age` (an import that is running now, here or
    in the other copy that shares this folder, is far younger). Age is the inode change time, because renaming a
    folder keeps its old mtime. Nothing is followed through a symlink and a symlink is never removed. An `.old-`
    folder whose batch folder is gone is the only copy of that batch: the newest one holding an import.json is put
    back rather than removed. Returns counts; never raises."""
    age = SWEEP_AGE if age is None else age
    out = {"removed": 0, "restored": 0, "kept": 0, "errors": 0}
    root = sifter_dir()
    try:
        names = os.listdir(root)
    except OSError:
        return out
    now = time.time()
    olds: dict[str, list[tuple[float, str]]] = {}
    for n in names:
        p = os.path.join(root, n)
        try:
            if _UPLOAD_RE.fullmatch(n):
                st = os.lstat(p)
                if not stat.S_ISREG(st.st_mode) or now - max(st.st_ctime, st.st_mtime) < age:
                    out["kept"] += 1
                    continue
                os.unlink(p)
                out["removed"] += 1
            elif _TMP_RE.fullmatch(n):
                st = os.lstat(p)
                newest = max(st.st_ctime, st.st_mtime)
                try:
                    ist = os.lstat(os.path.join(p, "images"))
                    newest = max(newest, ist.st_ctime, ist.st_mtime)
                except OSError:
                    pass
                if not stat.S_ISDIR(st.st_mode) or now - newest < age:
                    out["kept"] += 1
                    continue
                shutil.rmtree(p)
                out["removed"] += 1
            else:
                m = _OLD_RE.fullmatch(n)
                if not m:
                    continue
                st = os.lstat(p)
                if not stat.S_ISDIR(st.st_mode) or now - st.st_ctime < age:
                    out["kept"] += 1
                    continue
                olds.setdefault(m.group(1), []).append((st.st_ctime, p))
        except OSError:
            out["errors"] += 1
    for bid, found in olds.items():
        try:
            with _import_lock:  # the same lock the swap in _import_zip holds
                final = os.path.join(root, bid)
                found.sort(reverse=True)
                gone = [p for _, p in found]
                if not os.path.lexists(final):
                    back = next((p for p in gone if os.path.isfile(os.path.join(p, "import.json"))), None)
                    if back is None:
                        out["kept"] += len(gone)  # no batch folder and nothing restorable: leave it for a person to look at
                        continue
                    os.rename(back, final)
                    out["restored"] += 1
                    gone.remove(back)
                for p in gone:
                    shutil.rmtree(p)
                    out["removed"] += 1
        except OSError:
            out["errors"] += 1
    if out["restored"]:
        _cache.clear()
    return out


_heavy = threading.BoundedSemaphore(2)  # list builds over the whole pool running at once (each is tens of MB while it runs)
HEAVY_WAIT = 30.0


class heavy:
    """`with heavy():` around a whole-pool list build. A third caller waits its turn; after HEAVY_WAIT it is told to
    try again (503) rather than pile up. The slot is given back however the block ends."""
    def __enter__(self) -> None:
        if not _heavy.acquire(timeout=HEAVY_WAIT):
            raise HTTPException(503, "Stacks is busy; try again in a moment")

    def __exit__(self, *exc: Any) -> None:
        _heavy.release()


_import_lock = threading.Lock()
_parse_lock = threading.Lock()            # held for a whole import_zip; never taken while holding _import_lock
_uploads = threading.BoundedSemaphore(2)  # zips being received at once (each is up to MAX_BODY on disk)
_receiving: set[str | None] = set()       # who (not the person who runs Stacks) has an upload coming in right now
UPLOAD_SECONDS = 900.0                    # how long one upload's body may take to arrive
_cache: dict[str, tuple[Any, list[dict]]] = {}


def set_owner(bid: str, owner: str) -> dict[str, Any]:
    """Move a whole batch to another person. Rewrites import.json atomically (its mtime drops the caches)."""
    owner = clean_owner(owner) or ""
    if not owner:
        raise BadImport("owner is required")
    p = os.path.join(batch_dir(bid), "import.json")
    with _import_lock:
        try:
            with open(p) as f:
                imp = json.load(f)
        except FileNotFoundError:
            raise HTTPException(404, "no such batch")
        except ValueError:
            imp = None
        if not isinstance(imp, dict):
            raise HTTPException(409, "import.json is unreadable; re-import the batch instead of re-filing it")
        owner = canon_owner(owner)
        imp["owner"] = owner
        tmp = p + f".tmp{uuid.uuid4().hex[:6]}"
        with open(tmp, "w") as f:
            json.dump(imp, f)
        os.replace(tmp, p)
    _cache.pop(bid, None)
    _forget_spellings()
    return {"batchId": bid, "owner": owner}


# ------------------------------------------------------------- scryfall ---

_idx_lock = threading.Lock()
_idx_state: dict[str, Any] = {"state": "idle", "error": None, "rows": 0, "failed_tag": None}


def _index_path() -> str:
    return os.path.join(sifter_dir(), "scryfall-index.sqlite")


def _small(c: dict) -> dict:
    uris = c.get("image_uris") or ((c.get("card_faces") or [{}])[0].get("image_uris")) or {}
    return {"small": uris.get("small"), "normal": uris.get("normal")}


def build_index(src_dir: str) -> int:
    """default-cards JSONL.gz -> sqlite keyed by tcgplayer_id (and tcgplayer_etched_id). Atomic replace."""
    files = sorted(glob.glob(os.path.join(src_dir, "default-cards*.jsonl.gz")))
    if not files:
        raise FileNotFoundError("no default-cards*.jsonl.gz in " + src_dir)
    src = files[-1]
    st = os.stat(src)
    os.makedirs(sifter_dir(), exist_ok=True)
    dst = _index_path()  # decided once: the build takes seconds, and where the index lives must not move under it
    tmp = dst + f".tmp{uuid.uuid4().hex[:6]}"
    con = sqlite3.connect(tmp)
    try:
        return _build_into(con, tmp, src, st, dst)
    except BaseException:
        con.close()
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def _build_into(con: sqlite3.Connection, tmp: str, src: str, st: os.stat_result, dst: str) -> int:
    con.execute("CREATE TABLE cards (tcg_id INTEGER, etched INTEGER, scryfall_id TEXT, name TEXT, set_code TEXT, "
                "collector_number TEXT, rarity TEXT, finishes TEXT, image_small TEXT, image_normal TEXT, uri TEXT, "
                "PRIMARY KEY (tcg_id, etched))")
    con.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
    n = 0
    with gzip.open(src, "rt") as fh:
        for line in fh:
            c = json.loads(line)
            img = _small(c)
            row = (c.get("id"), c.get("name"), c.get("set"), c.get("collector_number"), c.get("rarity"),
                   ",".join(c.get("finishes") or []), img["small"], img["normal"], c.get("scryfall_uri"))
            for key, etched in (("tcgplayer_id", 0), ("tcgplayer_etched_id", 1)):
                if c.get(key):
                    con.execute("INSERT OR IGNORE INTO cards VALUES (?,?,?,?,?,?,?,?,?,?,?)", (c[key], etched) + row)
                    n += 1
    con.execute("INSERT INTO meta VALUES ('source', ?)", (f"{os.path.basename(src)}|{st.st_size}|{int(st.st_mtime)}",))
    con.commit()
    con.close()
    os.replace(tmp, dst)
    return n


def _index_source_tag() -> str | None:
    d = scryfall_dir()
    if not d:
        return None
    src = sorted(glob.glob(os.path.join(d, "default-cards*.jsonl.gz")))[-1]
    st = os.stat(src)
    return f"{os.path.basename(src)}|{st.st_size}|{int(st.st_mtime)}"


def index_current() -> bool:
    p = _index_path()
    if not os.path.exists(p):
        return False
    try:
        con = sqlite3.connect(p)
        row = con.execute("SELECT v FROM meta WHERE k='source'").fetchone()
        con.close()
    except sqlite3.Error:
        return False
    return bool(row) and row[0] == _index_source_tag()


def ensure_index(background: bool = True) -> str:
    """Returns idle|building|ready|missing|error. Builds lazily so import of the app never scans 78 MB."""
    d = scryfall_dir()
    if not d:
        return "missing"
    with _idx_lock:
        if _idx_state["state"] == "building":
            return "building"
        if index_current():
            _idx_state.update(state="ready", error=None)
            return "ready"
        if _idx_state["state"] == "error" and _idx_state["failed_tag"] == _index_source_tag():
            return "error"  # sticky: do not re-parse 78 MB on every poll; a new bulk file clears it

        def work():
            try:
                _idx_state["rows"] = build_index(d)
                _idx_state.update(state="ready", error=None)
            except Exception as e:  # noqa: BLE001 — surface any failure in /status
                _idx_state.update(state="error", error=f"{type(e).__name__}: {e}", failed_tag=_index_source_tag())

        _idx_state.update(state="building", error=None)
        if background:
            threading.Thread(target=work, daemon=True).start()
            return "building"
    work()
    return _idx_state["state"]


def lookup(tcg_ids: list[int]) -> dict[int, dict]:
    if not tcg_ids or not os.path.exists(_index_path()):
        return {}
    con = sqlite3.connect(_index_path())
    con.row_factory = sqlite3.Row
    out: dict[int, dict] = {}
    ids = sorted(set(tcg_ids))
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        q = ",".join("?" * len(chunk))
        for r in con.execute(f"SELECT * FROM cards WHERE tcg_id IN ({q}) ORDER BY etched DESC", chunk):
            out[r["tcg_id"]] = dict(r)  # a non-etched row wins over an etched one sharing an id
    con.close()
    return out


# ----------------------------------------------------------------- flags ---

def norm_number(s: Any) -> str:
    s = str(s or "").strip().lower().split("/")[0].strip()
    m = re.match(r"^0*(\d+)(.*)$", s)
    return (m.group(1) + m.group(2)) if m else s


def norm_set(s: Any) -> str:
    return str(s or "").strip().lower()


def _front(name: Any) -> str:
    n = str(name or "").replace("\u00c6", "ae").replace("\u00e6", "ae").replace("\u0152", "oe").replace("\u0153", "oe")  # no NFKD split
    n = unicodedata.normalize("NFKD", n).encode("ascii", "ignore").decode().lower().split("//")[0]  # Dáin == Dain
    n = re.sub(r"\s*\((?:foil|etched|borderless|extended art|showcase|[^)]*)\)\s*$", "", n)
    return re.sub(r"[^a-z0-9]+", " ", n).strip()


def flags_for(item: dict, sf: dict | None) -> list[str]:
    """Display-only disagreement flags between TCGplayer's match and Scryfall's record for the same product id."""
    if item["kind"] != "matched":
        return []
    if not sf:
        return ["no_scryfall"] if item.get("legacyId") else []
    out = []
    if item.get("cardNumber") and norm_number(item["cardNumber"]) != norm_number(sf["collector_number"]):
        out.append("number")
    if item.get("setAbbreviation") and norm_set(item["setAbbreviation"]) != norm_set(sf["set_code"]):
        out.append("set")
    a, b = _front(item.get("name")), _front(sf["name"])
    if a and b and a != b and not a.startswith(b) and not b.startswith(a):
        out.append("name")
    return out


# ---------------------------------------------------------------- reading ---

def _num(v: Any) -> float | None:
    try:
        f = None if v is None or v == "" or isinstance(v, bool) else float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if f is not None and math.isfinite(f) and abs(f) <= 1e9 else None


def _tcg_id(v: Any) -> int | None:
    s = str(v if v is not None else "")
    if not (s.isascii() and s.isdigit()) or len(s) > 15:
        return None
    return int(s)


MAX_PRICE = 1_000_000.0  # dollars for one card; anything outside 0..this is not a price
MIN_PRICE = 0.01         # the smallest price that is not 0: nothing divides by less than a cent (design note 2, R4)


def _price(it: dict) -> float | None:
    for k in ("pricing", "marketPrice"):
        p = it.get(k)
        if isinstance(p, dict):
            p = p.get("price") or p.get("value")
        p = _num(p)
        if p is not None and 0 <= p <= MAX_PRICE:  # read on every load, so batches stored before this rule are bounded too
            return p
    return None  # a real price of 0 is returned above: only absent/garbage is None


def _qty(it: dict) -> int:
    """Push history is one row per card with a count; a full export is one row per physical scan."""
    q = _num(it.get("quantity"))
    return int(q) if q is not None and 1 <= q <= 9999 and q == int(q) else 1


def batch_dir(bid: str) -> str:
    if not BATCH_RE.fullmatch(bid):
        raise HTTPException(400, "bad batch id")
    return os.path.join(sifter_dir(), bid)


def load_batch_items(bid: str) -> list[dict]:
    d = batch_dir(bid)
    try:
        st = os.stat(os.path.join(d, "import.json"))
        mt = (st.st_mtime_ns, st.st_ino)  # every write is a rename, so the inode changes even within one clock tick
    except FileNotFoundError:
        raise HTTPException(404, "no such batch")
    hit = _cache.get(bid)
    if hit and hit[0] == mt:
        return hit[1]
    try:
        with open(os.path.join(d, "import.json")) as f:
            imp = json.load(f)
    except (OSError, ValueError):
        imp = {}
    owner, source = _owner_of(imp), (imp.get("source", "export") if isinstance(imp, dict) else "export")
    when = str((imp.get("exportedAt") or imp.get("importedAt") or "") if isinstance(imp, dict) else "")[:10]
    when = when if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", when) else None
    out = []
    guest = _is_guest(owner, first_names())  # a guest's price is whole cents and at least one, however it was stored (note 2, R4)
    for kind, fn in (("matched", "matched.json"), ("unidentified", "unidentified.json")):
        with open(os.path.join(d, fn)) as f:
            for it in json.load(f)["items"]:
                iid = str(it["batchItemId"])
                price = _price(it)
                if guest and price is not None:
                    price = round(price, 2) + 0.0
                    price = price if price == 0 or price >= MIN_PRICE else None
                out.append({**it, "kind": kind, "batchId": bid, "batchItemId": iid, "owner": owner, "source": source,
                            "qty": _qty(it) if source == "push-history" else 1, "price": price, "scanDay": when, "hasImage": os.path.exists(os.path.join(d, "images", iid + ".jpg"))})
    _cache[bid] = (mt, out)
    return out


def list_batches() -> list[dict]:
    root = sifter_dir()
    out = []
    for bid in sorted((n for n in os.listdir(root) if BATCH_RE.fullmatch(n)) if os.path.isdir(root) else [], key=int, reverse=True):
        try:
            imp = json.load(open(os.path.join(root, bid, "import.json")))
            batch = json.load(open(os.path.join(root, bid, "batch.json")))
        except (OSError, ValueError):
            continue
        if not isinstance(imp, dict):
            imp = {}  # a damaged import.json must not take every list down with it
        name = batch.get("name") or batch.get("externalId") if isinstance(batch, dict) else None
        # only ever text a page can send, and never a page of it: whatever an older rule let into the file
        name = (_plain_text(name, MAX_TEXT) or None) if isinstance(name, str) else None
        when = imp.get("exportedAt")
        when = (_plain_text(when, 64) or None) if isinstance(when, str) else when if isinstance(when, (int, float)) and not isinstance(when, bool) and math.isfinite(when) else None
        out.append({"batchId": bid, "name": name, "owner": _owner_of(imp), "matched": imp.get("matched", 0),
                    "unidentified": imp.get("unidentified", 0), "images": imp.get("images", 0),
                    "exportedAt": when, "importedAt": imp.get("importedAt", 0),
                    "manifest_failures": imp.get("manifest_failures", 0), "source": imp.get("source", "export")})
    return out


def _printing(i: dict) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(i.get("printing") or "normal").lower())[:24] or "normal"


def _namekey(i: dict) -> str:
    return "|".join((_front(i.get("name")), norm_set(i.get("setName")), norm_number(i.get("cardNumber")), _printing(i)))


def _whose(i: dict) -> str:
    return str(i.get("owner") or "").lower()


def enrich(items: list[dict], ids_by_name: dict[tuple[str, str], set[int]] | None = None) -> list[dict]:
    """Adds the Scryfall record, the mismatch flags and the stack key.

    A stack is one product in one finish: TCGplayer gives every printing its own product id, so different prints
    and foil vs normal never merge. Push-history rows carry no product id; they borrow one from a full-export row
    OF THE SAME PERSON with the same name, set, number and finish when exactly one product fits, else they stack by
    that name key. Never from another person's row: what one person uploads must not decide which product, price or
    flags another person's card gets (design note 2, R1). Unidentified scans never stack."""
    if ids_by_name is None:
        ids_by_name = name_index(items)
    tids = []
    for i in items:
        t = _tcg_id(i.get("legacyId"))
        if t is None and i["kind"] == "matched":
            cand = ids_by_name.get((_whose(i), _namekey(i))) or set()
            t = next(iter(cand)) if len(cand) == 1 else None
        tids.append(t)
    sf = lookup([t for t in tids if t is not None])
    out = []
    for i, t in zip(items, tids):
        s = sf.get(t) if t is not None else None
        if i["kind"] != "matched" or (t is None and not _front(i.get("name"))):  # nothing to stack a nameless row on
            key = f"u{i['batchId']}-{i['batchItemId']}"
        elif t is not None:
            key = f"p{t}-{_printing(i)}"
        else:
            key = "n" + hashlib.sha1(_namekey(i).encode()).hexdigest()[:20]
        front = _front(i.get("name"))
        card = "c" + hashlib.sha1(front.encode()).hexdigest()[:20] if key[0] != "u" and front else key
        out.append({**i, "tcg": t, "stack": key, "card": card, "scryfall": s, "flags": flags_for(i, s)})
    return out


def name_index(items: list[dict]) -> dict[tuple[str, str], set[int]]:
    """Per person: (owner, name key) -> the product ids that person's own full-export rows carry for it."""
    idx: dict[tuple[str, str], set[int]] = {}
    for i in items:
        t = _tcg_id(i.get("legacyId"))
        if t is not None and i["kind"] == "matched":
            idx.setdefault((_whose(i), _namekey(i)), set()).add(t)
    return idx


_pool_lock = threading.Lock()
_pool: dict[str, Any] = {"sig": None, "rows": []}


def _forget_spellings() -> None:
    cache = globals().get("_canon_cache")
    if cache is not None:
        cache.clear()  # an import or a re-owning can change which spelling of a name is in the log


def pool() -> list[dict]:
    """Every card in every batch, enriched. Cached until a batch is imported, re-owned or the index changes."""
    bids = [b["batchId"] for b in list_batches()]
    sig: list[Any] = [_idx_state["state"]]
    try:
        st = os.stat(_index_path())
        sig.append((st.st_mtime_ns, st.st_ino))
    except OSError:
        sig.append(None)
    sig.append(P.version(sifter_dir()))
    for b in bids:
        try:
            st = os.stat(os.path.join(sifter_dir(), b, "import.json"))
            sig.append((b, st.st_mtime_ns, st.st_ino))
        except OSError:
            sig.append((b, None))
    with _pool_lock:
        if _pool["sig"] == sig:
            return _pool["rows"]
        rows: list[dict] = []
        for b in bids:
            try:
                rows += load_batch_items(b)
            except HTTPException:
                continue  # removed between the listing and the read
        rows = reprice(enrich(rows))
        _pool.update(sig=sig, rows=rows)
        return rows


def _fin(i: dict) -> str:
    sc = i.get("scryfall")
    return "etched" if sc and sc.get("etched") else "normal" if _printing(i) == "normal" else "foil"


def reprice(rows: list[dict]) -> list[dict]:
    """The one place a card gets its price: the newest stored Scryfall price, else what the sorter saw at scan time.

    price = what it is worth now; scanPrice = what the sorter recorded; pk = its key in the price store."""
    hist = P.history(sifter_dir())
    for i in rows:
        i["scanPrice"], i["pk"], i["priceDay"] = i["price"], None, None
        sc = i.get("scryfall")
        if sc and sc.get("scryfall_id"):
            i["pk"] = (sc["scryfall_id"], _fin(i))
            h = hist.get(i["pk"])
            if h:
                i["priceDay"], i["price"] = h[-1]
    return rows


def held_sids() -> set[str]:
    return {i["pk"][0] for i in pool() if i["pk"]}


_seed: dict[str, Any] = {"src": None, "ids": frozenset(), "running": False, "tick": False, "failed_at": 0.0}
_seed_lock = threading.Lock()


def ensure_prices(force: bool = False) -> str:
    """Seed history from the bulk file once, then refresh from Scryfall when stale. Never blocks the request."""
    if not P.live():  # the switch wins over a forced refresh too
        return "off"
    if not index_current():
        return "waiting"
    root, d = sifter_dir(), scryfall_dir()
    src = sorted(glob.glob(os.path.join(d, "default-cards*.jsonl.gz")))[-1] if d else None
    held = frozenset(held_sids())
    with _seed_lock:
        start = (bool(src) and not _seed["running"] and not (_seed["src"] == src and held <= _seed["ids"])
                 and time.time() - _seed["failed_at"] >= P.RETRY)  # a seed that failed is not re-run on every page load
        if start:
            _seed["running"] = True
        tick, _seed["tick"] = not _seed["tick"], True
    if start:
        def work():
            try:
                P.seed_from_bulk(root, src, held)
                _seed.update(src=src, ids=held, failed_at=0.0)
            except Exception:  # noqa: BLE001: tried again after P.RETRY (it re-reads the whole bulk file each time)
                _seed["failed_at"] = time.time()
            finally:
                _seed["running"] = False

        threading.Thread(target=work, daemon=True).start()
    if tick:  # one quiet thread keeps the daily price point coming even when nobody opens the page
        def daily():
            while True:
                time.sleep(3600)
                try:
                    if P.live() and index_current():
                        P.ensure(sifter_dir(), held_sids)
                except Exception:  # noqa: BLE001
                    pass

        threading.Thread(target=daily, daemon=True).start()
    return P.ensure(root, held_sids, force=force)


def _slim(i: dict) -> dict:
    keys = ("kind", "batchId", "batchItemId", "sequenceId", "name", "setName", "setAbbreviation", "cardNumber", "rarity",
            "printing", "language", "condition", "confidence", "bin", "legacyId", "price", "hasImage", "flags", "isDuplicate", "isPushed",
            "owner", "qty", "stack", "card", "source", "scanPrice", "scanDay", "priceDay")
    s = {k: i.get(k) for k in keys}
    sc = i.get("scryfall")
    s["scryfall"] = {k: sc[k] for k in ("scryfall_id", "name", "set_code", "collector_number", "image_small")} if sc else None
    return s


MAX_PRINTINGS = 24   # printings listed inside one card of a group=card list
MAX_CARD_PAGE = 60   # cards in one group=card call (the page asks for 60)
MAX_STACK_ROWS = 1000
FACETS = ("owner", "setName", "rarity", "printing", "bin", "confidence", "language", "condition")


def _filtered(batch: str | None, p: dict[str, str]) -> tuple[list[dict], dict[str, list[str]]]:
    if batch:
        load_batch_items(batch)  # 404 for an unknown batch
    rows = [i for i in pool() if not batch or i["batchId"] == batch]
    facets = {f: sorted({str(i.get(f)) for i in rows if i.get(f) not in (None, "")}) for f in FACETS}

    kind = p.get("kind", "all")
    lo, hi = _num(p.get("min_price")), _num(p.get("max_price"))
    q = p.get("q", "").strip().lower()
    flag = p.get("flag", "")

    def keep(i: dict) -> bool:
        if kind in ("matched", "unidentified") and i["kind"] != kind:
            return False
        for f in FACETS:
            if p.get(f) and str(i.get(f) if i.get(f) is not None else "") != p[f]:
                return False
        if lo is not None and (i["price"] is None or i["price"] < lo):
            return False
        if hi is not None and (i["price"] is None or i["price"] > hi):
            return False
        if flag == "any" and not [f for f in i["flags"] if f != "no_scryfall"]:
            return False
        if flag in ("number", "set", "name", "no_scryfall") and flag not in i["flags"]:
            return False
        if q and q not in f"{i.get('name')} {i.get('setName')} {i.get('cardNumber')}".lower():
            return False
        return True

    return [i for i in rows if keep(i)], facets


def query(batch: str | None, p: dict[str, str], offset: int, limit: int) -> dict[str, Any]:
    rows, facets = _filtered(batch, p)
    rows = list(rows)
    sort = p.get("sort", "seq")
    keyf = {"seq": lambda i: (int(i["batchId"]), _num(i.get("sequenceId")) or 0),
            "price": lambda i: i["price"] if i["price"] is not None else -1,
            "name": lambda i: str(i.get("name") or "").lower()}.get(sort)
    if keyf:
        rows.sort(key=keyf, reverse=p.get("dir", "asc" if sort != "price" else "desc") == "desc")
    owners: dict[str, int] = {}
    for i in rows:
        owners[i["owner"]] = owners.get(i["owner"], 0) + i["qty"]
    return {"total": len(rows), "cards": sum(i["qty"] for i in rows), "owners": owners, "offset": offset,
            "items": [_slim(i) for i in rows[offset:offset + limit]],
            "facets": facets, "flagged": sum(1 for i in rows if [f for f in i["flags"] if f != "no_scryfall"])}


# ----------------------------------------------------------------- stacks ---

def first_names() -> set[str] | None:
    """Lower-cased names of the people who run Stacks: their rows speak first for a stack several people hold.
    None when accounts are off: then everyone runs it, nobody is a guest, and every row speaks as it always did."""
    try:
        doc = load_people()
        if doc is not None:
            return {str(doc["people"][a]).lower() for a in doc["admins"] if doc["people"].get(a)}
        if PP.state(sifter_dir()) == "off":
            return None
        return {str(p["name"]).lower() for p in PP.everyone(sifter_dir()) if p["admin"]}
    except Exception:
        return None  # unreadable for a moment: treat nobody as a guest, so the owner's rows are never read as a guest's


def _speaker_first(rows: list[dict]) -> list[tuple[dict, bool]]:
    """(row, speaks) in an order where, for every stack, the rows of ONE person come first: the one who runs Stacks,
    else the first by name. Only that person's rows give the stack its text, price, flags, cover and first scan;
    the others add quantity, their name and their scan count (design note 2, the ranking rule). With one person
    in a stack the order and the result are what they always were.

    The stacks themselves come out in the order of each one's first SPEAKING row, not of its first row: which of a
    person's stacks comes first decides what a card made of several printings shows, so that order must not depend
    on where another person's batch falls (second reader, build 3)."""
    groups: dict[str, list[tuple[int, dict]]] = {}
    for n, i in enumerate(rows):
        groups.setdefault(i["stack"], []).append((n, i))
    firsts: Any = False  # not asked yet
    placed: list[tuple[int, list[tuple[dict, bool]]]] = []
    for g in groups.values():
        who = {_whose(i) for _, i in g}
        if len(who) > 1 and firsts is False:
            firsts = first_names()
        if len(who) == 1 or firsts is None:
            placed.append((g[0][0], [(i, True) for _, i in g]))
            continue
        top = min(who, key=lambda o: (o not in firsts, o))
        at = next(n for n, i in g if _whose(i) == top)
        placed.append((at, [(i, True) for _, i in g if _whose(i) == top] + [(i, False) for _, i in g if _whose(i) != top]))
    placed.sort(key=lambda x: x[0])  # positions are distinct row numbers; with one holder each this is the old order
    return [pair for _, part in placed for pair in part]


def build_stacks(rows: list[dict]) -> list[dict]:
    """One entry per stack key, in first-seen order: total quantity, quantity per owner, a cover scan."""
    by: dict[str, dict] = {}
    rest: dict[str, int] = {}  # per stack: cards held by people other than the one whose rows speak for it
    for i, speaks in _speaker_first(rows):
        if not speaks:
            s = by[i["stack"]]
            s["qty"] += i["qty"]
            s["owners"][i["owner"]] = s["owners"].get(i["owner"], 0) + i["qty"]
            s["scans"] += 1 if i["hasImage"] else 0
            rest[i["stack"]] = rest.get(i["stack"], 0) + i["qty"]
            continue
        s = by.get(i["stack"])
        if s is None:
            sc = i.get("scryfall")
            s = by[i["stack"]] = {
                "stack": i["stack"], "card": i["card"], "kind": i["kind"], "name": i.get("name"), "setName": i.get("setName"),
                "setAbbreviation": i.get("setAbbreviation") or (sc["set_code"].upper() if sc else None),
                "cardNumber": i.get("cardNumber"), "rarity": i.get("rarity"), "printing": i.get("printing"),
                "condition": i.get("condition"), "language": i.get("language"), "tcg": i.get("tcg"),
                "price": None, "was": None, "valueWas": 0.0, "pk": i.get("pk"), "priceDay": i.get("priceDay"),
                "qty": 0, "scans": 0, "owners": {}, "cover": None,
                "first": {"batchId": i["batchId"], "batchItemId": i["batchItemId"]}, "flags": set(), "value": 0.0,
                "recent": (0, 0.0),
                "scryfall": {k: sc[k] for k in ("scryfall_id", "name", "set_code", "collector_number", "image_small")} if sc else None,
            }
        q = i["qty"]
        s["qty"] += q
        s["owners"][i["owner"]] = s["owners"].get(i["owner"], 0) + q
        if i["hasImage"]:
            s["scans"] += 1
            if s["cover"] is None:
                s["cover"] = {"batchId": i["batchId"], "batchItemId": i["batchItemId"]}
        if i["price"] is not None:
            s["price"] = i["price"] if s["price"] is None else max(s["price"], i["price"])
            s["value"] += i["price"] * q
            w = i["scanPrice"] if i["scanPrice"] is not None else i["price"]
            s["was"] = w if s["was"] is None else max(s["was"], w)
            s["valueWas"] += w * q
        s["flags"].update(f for f in i["flags"] if f != "no_scryfall")
        s["recent"] = max(s["recent"], (int(i["batchId"]), _num(i.get("sequenceId")) or 0.0))
    out = []
    for s in by.values():
        n = rest.get(s["stack"], 0)
        if n and s["price"] is not None:  # the others' cards are valued at the speaker's price, never at their own
            s["value"] += s["price"] * n
            s["valueWas"] += (s["was"] if s["was"] is not None else s["price"]) * n
        s["flags"] = sorted(s["flags"])
        s["value"], s["valueWas"] = round(s["value"], 2), round(s["valueWas"], 2)
        out.append(s)
    return out


STACK_SORTS: dict[str, tuple[Callable[[dict], Any], bool]] = {
    "name": (lambda s: (str(s["name"] or "~").lower(), str(s["setName"] or "").lower()), False),
    "set": (lambda s: (str(s["setName"] or "~").lower(), norm_number(s["cardNumber"]).zfill(8)), False),
    "price": (lambda s: s["price"] if s["price"] is not None else -1, True),
    "value": (lambda s: s["value"], True),
    "qty": (lambda s: s["qty"], True),
    "recent": (lambda s: s["recent"], True),
    "gain": (lambda s: s["value"] - s["valueWas"], True),
}


PRINT_KEYS = ("stack", "setName", "setAbbreviation", "cardNumber", "rarity", "printing", "price", "qty", "owners",
              "cover", "first", "value", "flags", "scans", "was", "valueWas")


def build_cards(st: list[dict]) -> list[dict]:
    """Stacks rolled up by card name: one entry per card, its printings and finishes nested inside."""
    by: dict[str, dict] = {}
    groups: dict[str, list[dict]] = {}
    for s in st:
        groups.setdefault(s["card"], []).append(s)
    firsts: Any = False  # not asked yet
    order: list[tuple[dict, bool]] = []
    for g in groups.values():
        who = {str(o).lower() for s in g for o in s["owners"]}
        if len(who) > 1 and firsts is False:
            firsts = first_names()
        if len(who) <= 1 or firsts is None:
            order.extend((s, True) for s in g)
            continue
        top = min(who, key=lambda o: (o not in firsts, o))  # the same one speaker rule as for a stack
        mine = [s for s in g if top in {str(o).lower() for o in s["owners"]}]
        order.extend((s, True) for s in mine)
        order.extend((s, False) for s in g if s not in mine)
    for s, speaks in order:
        c = by.get(s["card"])
        if not speaks:  # a printing only other people hold: it is listed and counted, and says nothing about the card
            c["qty"] += s["qty"]
            c["scans"] += s["scans"]
            c["value"] += s["value"]
            c["valueWas"] += s["valueWas"]
            for o, n in s["owners"].items():
                c["owners"][o] = c["owners"].get(o, 0) + n
            pr = {k: s[k] for k in PRINT_KEYS}
            pr["image_small"] = (s["scryfall"] or {}).get("image_small")
            c["printings"].append(pr)
            continue
        if c is None:
            name = (s["scryfall"] or {}).get("name") or re.sub(r"\s*\([^)]*\)\s*$", "", str(s["name"] or "")) or s["name"]
            c = by[s["card"]] = {**s, "name": name, "stack": s["card"], "qty": 0, "scans": 0, "owners": {}, "value": 0.0, "price": None,
                                 "valueWas": 0.0, "was": None, "low": None, "cover": None, "flags": set(), "recent": (0, 0.0), "printings": []}
        c["qty"] += s["qty"]
        c["scans"] += s["scans"]
        c["value"] += s["value"]
        c["valueWas"] += s["valueWas"]
        for o, n in s["owners"].items():
            c["owners"][o] = c["owners"].get(o, 0) + n
        if s["price"] is not None:
            c["price"] = s["price"] if c["price"] is None else max(c["price"], s["price"])
            c["was"] = s["was"] if c["was"] is None else max(c["was"], s["was"] if s["was"] is not None else c["was"])
            c["low"] = s["price"] if c["low"] is None else min(c["low"], s["price"])
        if c["cover"] is None:
            c["cover"] = s["cover"]
        c["flags"].update(s["flags"])
        c["recent"] = max(c["recent"], s["recent"])
        pr = {k: s[k] for k in PRINT_KEYS}
        pr["image_small"] = (s["scryfall"] or {}).get("image_small")
        c["printings"].append(pr)
    out = []
    for c in by.values():
        c["flags"] = sorted(c["flags"])
        c["value"], c["valueWas"] = round(c["value"], 2), round(c["valueWas"], 2)
        c["printings"].sort(key=lambda x: (str(x["setName"] or "~").lower(), norm_number(x["cardNumber"]).zfill(8), str(x["printing"])))
        c["nprint"] = len(c["printings"])
        c["printings"] = c["printings"][:MAX_PRINTINGS]  # nprint keeps the true count; the page says "Showing the first N"
        out.append(c)
    return out


def people_totals(rows: list[dict], key: str = "stack") -> list[dict]:
    """Per person: cards (copies), distinct stacks and value. Sorted by name."""
    by: dict[str, dict] = {}
    for i in rows:
        o = by.setdefault(i["owner"], {"owner": i["owner"], "cards": 0, "value": 0.0, "_k": set()})
        o["cards"] += i["qty"]
        o["_k"].add(i[key])
        if i["price"] is not None:
            o["value"] += i["price"] * i["qty"]
    return [{"owner": o["owner"], "cards": o["cards"], "stacks": len(o["_k"]), "value": round(o["value"], 2)}
            for o in sorted(by.values(), key=lambda o: o["owner"].lower())]


def holdings(batch: str | None, p: dict[str, str]) -> tuple[list[dict], list[dict], dict[str, list[str]], str]:
    """(rows after owner / lack / shared, rows for everyone, facets, the key they were compared on)."""
    key = "card" if p.get("group") == "card" else "stack"
    everyone, facets = _filtered(batch, {k: v for k, v in p.items() if k != "owner"})
    owner = p.get("owner")
    rows = [i for i in everyone if i["owner"] == owner] if owner else everyone
    if p.get("lack"):
        has = {i[key] for i in everyone if i["owner"] == p["lack"]}
        rows = [i for i in rows if i[key] not in has]
    if p.get("shared") == "1":
        who: dict[str, set[str]] = {}
        for i in everyone:
            who.setdefault(i[key], set()).add(i["owner"])
        rows = [i for i in rows if len(who[i[key]]) > 1]
    return rows, everyone, facets, key


def stacks(batch: str | None, p: dict[str, str], offset: int, limit: int) -> dict[str, Any]:
    """Filtered holdings as stacks (one per printing + finish) or, with group=card, one per card name.

    owner= narrows to one person. lack=<person> drops everything that person already has. shared=1 keeps
    only what two or more people have. The people totals ignore owner= so the page can always show everyone."""
    by_card = p.get("group") == "card"
    if by_card:
        limit = min(limit, MAX_CARD_PAGE)  # each card carries its printings, so a page of cards is a page of pages
    rows, everyone, facets, key = holdings(batch, p)
    people = people_totals(everyone, key)
    st = build_stacks(rows)
    if by_card:
        st = build_cards(st)
    sort = p.get("sort", "name")
    keyf, rev = STACK_SORTS.get(sort, STACK_SORTS["name"])
    if p.get("dir") in ("asc", "desc"):
        rev = p["dir"] == "desc"
    st.sort(key=keyf, reverse=rev)
    owners: dict[str, int] = {}
    for i in rows:
        owners[i["owner"]] = owners.get(i["owner"], 0) + i["qty"]
    res = {"total": len(st), "cards": sum(s["qty"] for s in st), "value": round(sum(s["value"] for s in st), 2),
           "owners": owners, "people": people, "offset": offset, "facets": facets, "group": key,
           "items": [{k: v for k, v in s.items() if k not in ("recent", "pk")} for s in st[offset:offset + limit]],
           "flagged": sum(1 for s in st if s["flags"])}
    if sort == "set" and not by_card:  # section headers: totals per set over the whole result, not just this page
        sets: dict[str, dict] = {}
        for s in st:
            g = sets.setdefault(str(s["setName"] or ""), {"stacks": 0, "cards": 0, "value": 0.0})
            g["stacks"] += 1
            g["cards"] += s["qty"]
            g["value"] = round(g["value"] + s["value"], 2)
        res["sets"] = sets
    return res


def stack_scans(key: str, owner: str | None, batch: str | None = None) -> list[dict]:
    field = "card" if key[:1] == "c" else "stack"
    return [_slim(i) for i in pool() if i[field] == key and (not owner or i["owner"] == owner)
            and (not batch or i["batchId"] == batch)]


# ------------------------------------------------------------------ value ---

RANGES = {"7": 7, "30": 30, "90": 90, "365": 365, "all": None, "scan": None}
_value_cache: dict[str, Any] = {"sig": None, "v": None}


def _at(h: list[tuple[str, float]], day: str) -> float:
    """The price on a day: the last one stored on or before it, else the first we ever saw (no invented jump)."""
    if isinstance(h, P.Hist):
        return h.at(day)
    cur = h[0][1]
    for d, u in h:
        if d > day:
            break
        cur = u
    return cur


def _series() -> dict[str, Any]:
    """Today's holdings priced on every stored day, per person. Repricing what is held now means an import or a
    re-owning never looks like a gain. Cached until the cards or the prices change."""
    pool()
    with _pool_lock:  # the rows and the signature they were built under, read together
        rows, sig = [i for i in _pool["rows"] if i["kind"] == "matched"], (repr(_pool["sig"]), P.version(sifter_dir()))
    if _value_cache["sig"] == sig:
        return _value_cache["v"]
    hist = P.history(sifter_dir())
    hold: dict[tuple[str, str], dict[str, int]] = {}
    flat: dict[str, float] = {}
    people: dict[str, dict] = {}
    for i in rows:
        o = people.setdefault(i["owner"], {"owner": i["owner"], "cards": 0, "scanned": 0.0, "tracked": 0, "untracked": 0, "unpriced": 0, "scanDay": None})
        o["cards"] += i["qty"]
        if i["scanDay"] and (o["scanDay"] is None or i["scanDay"] > o["scanDay"]):
            o["scanDay"] = i["scanDay"]  # the day their newest batch went through the sorter
        if i["price"] is None:
            o["unpriced"] += i["qty"]
            continue
        o["scanned"] += (i["scanPrice"] if i["scanPrice"] is not None else i["price"]) * i["qty"]
        if i["pk"] and i["pk"] in hist:
            o["tracked"] += i["qty"]
            own = hold.setdefault(i["pk"], {})
            own[i["owner"]] = own.get(i["owner"], 0) + i["qty"]
        else:
            o["untracked"] += i["qty"]
            flat[i["owner"]] = flat.get(i["owner"], 0.0) + i["price"] * i["qty"]
    ords = {o for k in hold for o in hist[k].ords}  # day numbers straight from the columns: no tuple or string per point
    last = P.meta(sifter_dir(), "last_day")
    try:  # a last_day that is not a day is no day: the damaged-file rule of Hist.add, for the one value beside the rows
        last_ord = P._dt.date.fromisoformat(last).toordinal() if isinstance(last, str) and P.DAY_RE.fullmatch(last) else None
    except ValueError:
        last_ord = None
    if last_ord and ords:
        ords.add(last_ord)  # unchanged prices are not stored again: the last check may have no row
    axis = sorted(ords)
    days = [P.day_of(o) for o in axis] or [P.today()]
    series = {o: [flat.get(o, 0.0)] * len(days) for o in people}
    for k, own in hold.items():
        ho, hu, j, cur, n = hist[k].ords, hist[k].usd, 0, hist[k].usd[0], len(hist[k])
        for di, d in enumerate(axis):
            while j < n and ho[j] <= d:
                cur = hu[j]
                j += 1
            for o, q in own.items():
                series[o][di] += cur * q
    mine: dict[str, set[int]] = {}
    for k, own in hold.items():
        for o in own:
            mine.setdefault(o, set()).update(hist[k].ords)
    if last_ord:
        for o in mine:
            mine[o].add(last_ord)
    # "own": the days on which one person's own cards have a stored price. A view of one person's cards samples
    # these, so the days another person's cards moved on add nothing to it (design note 2, M1).
    v = {"days": days, "series": {o: [round(x, 2) for x in s] for o, s in series.items()}, "people": people,
         "own": {o: [P.day_of(n) for n in sorted(ds)] for o, ds in mine.items()}}
    _value_cache.update(sig=sig, v=v)
    return v


def _ref(rng: str, days: list[str]) -> int:
    """Index of the day a range is measured from: the last stored day on or before its start."""
    n = RANGES[rng]
    start = (P._dt.date.fromisoformat(P.today()) - P._dt.timedelta(days=n)).isoformat() if n else days[0]
    return max([i for i, d in enumerate(days) if d <= start] or [0])


_moves_cache: dict[Any, list[dict]] = {}
MOVES_KEPT = 2
_moves_lock = threading.Lock()


def _moves(owner: str | None, rng: str) -> list[dict]:
    """Every priced printing someone holds, with its price at the start of the range and now. Cached per view."""
    v = _series()
    firsts = first_names()  # who speaks for a shared stack is part of the answer, so part of what it is cached under
    sig = (_value_cache["sig"], P.today(), owner, rng, None if firsts is None else tuple(sorted(firsts)))  # the day too: a range's start moves at midnight
    with _moves_lock:
        hit = _moves_cache.get(sig)
    if hit is not None:
        return hit
    days, hist = v["days"], P.history(sifter_dir())
    ref = _ref(rng, days)
    rows = [i for i in pool() if i["kind"] == "matched" and (not owner or i["owner"] == owner) and i["price"] is not None]
    out = []
    for s in build_stacks(rows):
        h = hist.get(s["pk"]) if s["pk"] else None
        then = s["was"] if rng == "scan" or not h else _at(h, days[ref])
        then = s["price"] if then is None else then
        each = round(s["price"] - then, 2)
        out.append({"stack": s["stack"], "name": s["name"], "setName": s["setName"], "setAbbreviation": s["setAbbreviation"],
                    "cardNumber": s["cardNumber"], "printing": s["printing"], "rarity": s["rarity"], "qty": s["qty"], "owners": s["owners"],
                    "cover": s["cover"], "scryfall": s["scryfall"], "then": then, "now": s["price"], "price": s["price"], "each": each,
                    "pct": round(each / then * 100, 1) if then >= MIN_PRICE else None, "delta": round(each * s["qty"], 2),
                    "value": round(s["price"] * s["qty"], 2), "pk": s["pk"]})
    with _moves_lock:
        if len(_moves_cache) >= MOVES_KEPT or any(k[:2] != sig[:2] for k in _moves_cache):
            _moves_cache.clear()  # each entry is every priced printing of a view: a few kept, not one per owner x range
        _moves_cache[sig] = out
    return out


def _pub(m: dict) -> dict:
    return {k: v for k, v in m.items() if k != "pk"}


def value_report(owner: str | None, rng: str) -> dict[str, Any]:
    """Worth now, worth at the start of the range, and what moved, for everyone or one person."""
    rng = rng if rng in RANGES else "30"
    v = _series()
    days = v["days"]
    ref = _ref(rng, days)
    people = []
    for o in sorted(v["people"].values(), key=lambda o: o["owner"].lower()):
        s = v["series"][o["owner"]]
        then = o["scanned"] if rng == "scan" else s[ref]
        people.append({**o, "scanned": round(o["scanned"], 2), "now": s[-1], "then": round(then, 2), "delta": round(s[-1] - then, 2)})
    allm = _moves(owner, rng)
    moves = sorted((m for m in allm if abs(m["each"]) >= 0.005), key=lambda m: m["delta"])
    top = sorted(allm, key=lambda m: m["now"], reverse=True)[:5]
    return {"range": rng, "from": None if rng == "scan" else days[ref], "to": days[-1], "days": days, "series": v["series"],
            "people": people, "up": [_pub(m) for m in reversed(moves[-12:]) if m["delta"] > 0],
            "down": [_pub(m) for m in moves[:12] if m["delta"] < 0], "moved": len(moves), "top": [_pub(m) for m in top],
            "counts": {"up": sum(1 for m in moves if m["each"] > 0), "down": sum(1 for m in moves if m["each"] < 0), "all": len(allm)},
            "prices": P.status(sifter_dir())}


VALUE_SORTS: dict[str, Callable[[dict], Any]] = {
    "name": lambda m: str(m["name"] or "~").lower(), "qty": lambda m: m["qty"], "now": lambda m: m["now"], "each": lambda m: m["each"],
    "pct": lambda m: m["pct"] if m["pct"] is not None else 0.0, "delta": lambda m: m["delta"], "value": lambda m: m["value"],
}


def value_cards(owner: str | None, rng: str, sort: str, desc: bool, q: str, offset: int, limit: int) -> dict[str, Any]:
    """The collection as a price list: every printing with its price now, its change over the range and a small
    trend line. Sorted and searched over everything; trend lines are worked out only for the rows sent."""
    rng = rng if rng in RANGES else "30"
    rows = _moves(owner, rng)
    q = q.strip().lower()
    if q:
        rows = [m for m in rows if q in f"{m['name']} {m['setName']} {m['setAbbreviation']} {m['cardNumber']}".lower()]
    rows = sorted(rows, key=lambda m: str(m["name"] or "~").lower())
    rows.sort(key=VALUE_SORTS.get(sort, VALUE_SORTS["value"]), reverse=desc)
    v = _series()
    days, hist = (v["own"].get(owner) or v["days"]) if owner else v["days"], P.history(sifter_dir())
    span = days[_ref(rng, days):] if rng != "scan" else days
    pick = span if len(span) <= 24 else [span[round(k * (len(span) - 1) / 23)] for k in range(24)]
    page = []
    for m in rows[offset:offset + limit]:
        h = hist.get(m["pk"]) if m["pk"] else None
        page.append({**_pub(m), "spark": [_at(h, d) for d in pick] if h and len(pick) > 1 else []})
    return {"total": len(rows), "offset": offset, "items": page, "range": rng, "from": None if rng == "scan" else span[0]}


def price_detail(key: str) -> dict[str, Any] | None:
    def speakers() -> list[dict]:  # only the rows of the one person who speaks for this stack (see _speaker_first)
        return [r for r, speaks in _speaker_first([i for i in pool() if i["stack"] == key]) if speaks]
    rows = speakers()
    if not rows:
        return None
    i = rows[0]
    if i["pk"] and P.one(sifter_dir(), i["pk"][0]):
        rows = speakers()  # the pool was rebuilt with the new price
        i = rows[0]
    h = list(P.history(sifter_dir()).get(i["pk"], [])) if i["pk"] else []
    last = P.meta(sifter_dir(), "last_day")
    if h and last and last > h[-1][0]:
        h.append((last, h[-1][1]))  # checked since, and it had not moved
    scans = [r["scanPrice"] for r in rows if r["scanPrice"] is not None]
    return {"stack": key, "now": i["price"], "priceDay": i["priceDay"], "tracked": bool(h), "history": [{"day": d, "usd": u} for d, u in h],
            "scanPrice": max(scans) if scans else None, "scanDay": min((r["scanDay"] for r in rows if r["scanDay"]), default=None),
            "tcg": i["tcg"], "uri": (i["scryfall"] or {}).get("uri"), "finish": _fin(i)}


def price_check(q: str) -> list[dict]:
    """Any card's price from Scryfall, with how many of each printing we already have."""
    have: dict[str, dict[str, dict[str, int]]] = {}
    for i in pool():
        if i["pk"]:
            f = have.setdefault(i["pk"][0], {}).setdefault(i["pk"][1], {})
            f[i["owner"]] = f.get(i["owner"], 0) + i["qty"]
    out = [{**c, "have": have.get(c["scryfall_id"], {})} for c in P.search(q)]
    return sorted(out, key=lambda c: not c["have"])  # printings we hold first; otherwise Scryfall's order (newest first)


CSV_COLS = ("Name", "Set Code", "Set Name", "Collector Number", "Foil", "Rarity", "Quantity", "Scryfall ID",
            "Condition", "Language", "Owner", "TCGplayer Id", "Price")


def _cell(v: Any) -> str:
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s  # a spreadsheet must not run a card name


def export_csv(batch: str | None, p: dict[str, str]) -> str:
    """One line per identified stack per owner. ManaBox-style columns plus Owner, TCGplayer Id and Price."""
    rows = holdings(batch, {**p, "kind": "matched"})[0]  # the same owner / lack / shared choices as the page
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(CSV_COLS)
    st = build_stacks(rows)
    st.sort(key=STACK_SORTS["name"][0])
    for s in st:
        sc = s["scryfall"] or {}
        for owner in sorted(s["owners"], key=str.lower):
            w.writerow([_cell(v) for v in (
                s["name"], (sc.get("set_code") or s["setAbbreviation"] or "").upper(), s["setName"],
                sc.get("collector_number") or s["cardNumber"], "foil" if _printing(s) != "normal" else "normal",
                s["rarity"], s["owners"][owner], sc.get("scryfall_id"), s["condition"], s["language"], owner,
                s["tcg"], "" if s["price"] is None else f"{s['price']:.2f}")])
    return buf.getvalue()


# ----------------------------------------------------------------- people ---
# Who is looking. With no people.json the log is one shared view, as before. With one, every request must come
# from a Tailscale login listed in it, and that login's display name is the only name it may add cards under.
#   <sifter dir>/people.json: {"admins": ["login"], "people": {"login": "Display name"}}
# Logins are e-mail addresses: they stay in that file and never go into a response, a CSV or a log line.

WHOIS_TTL = 300.0
WHOIS_FAIL_TTL = 10.0
_whois_lock = threading.Lock()
_whois_busy: dict[str, threading.Lock] = {}
CANON_TTL = 30.0
_canon_cache: dict[str, tuple[float, str]] = {}
_whois_cache: dict[str, tuple[float, str | None]] = {}
_people_cache: dict[str, Any] = {"sig": None, "doc": None}


def people_path() -> str:
    return os.path.join(sifter_dir(), "people.json")


def load_people() -> dict | None:
    """None when there is no people.json (shared mode). A file that cannot be used locks everyone out."""
    locked: dict = {"admins": set(), "people": {}}
    try:
        st = os.stat(people_path())
    except FileNotFoundError:
        return None
    except OSError:
        return locked  # there, but unreadable: that must not turn into "everyone is the admin"
    sig = (st.st_mtime_ns, st.st_ino, st.st_size)
    if _people_cache["sig"] == sig:
        return _people_cache["doc"]
    doc: dict = {"admins": set(), "people": {}}
    try:
        with open(people_path()) as f:
            raw = json.load(f)
        for login, name in (raw.get("people") or {}).items():
            try:
                name = clean_owner(name)
            except BadImport:
                continue  # one name that cannot be used leaves that one person out, not everybody
            if isinstance(login, str) and login.strip() and name:
                doc["people"][login.strip().lower()] = name
        doc["admins"] = {str(a).strip().lower() for a in (raw.get("admins") or [])} & set(doc["people"])
    except (OSError, ValueError, AttributeError, TypeError, BadImport):
        doc = {"admins": set(), "people": {}}  # unreadable: nobody is known, so nobody gets in
    _people_cache.update(sig=sig, doc=doc)
    return doc


def _whois(ip: str) -> str | None:
    """Tailscale login for a tailnet address, asked of the local tailscaled. None for anything it does not know."""
    def cached() -> tuple[bool, str | None]:
        hit = _whois_cache.get(ip)
        if hit and time.monotonic() - hit[0] < (WHOIS_TTL if hit[1] else WHOIS_FAIL_TTL):
            return True, hit[1]
        return False, None

    ok, login = cached()
    if ok:
        return login
    with _whois_lock:
        mine = _whois_busy.setdefault(ip, threading.Lock())
    with mine:  # a page of 60 thumbnails from a new address asks tailscaled once, not 60 times
        ok, login = cached()
        if ok:
            return login
        login = _ask_tailscale(ip)
        if len(_whois_cache) > 512:
            _whois_cache.clear()
        _whois_cache[ip] = (time.monotonic(), login)
    return login  # _whois_busy keeps one small lock per address seen; a tailnet has few


def _ask_tailscale(ip: str) -> str | None:
    login = None
    try:
        out = subprocess.run(["tailscale", "whois", "--json", ip], capture_output=True, timeout=5, check=True).stdout
        login = (json.loads(out).get("UserProfile") or {}).get("LoginName") or None
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        login = None
    return login


def resolve_login(req: Request) -> str | None:
    """Which account is calling, or None. Two doors, each with its own proof.

    Cloudflare Access (when set up): the request carries a token signed by Cloudflare. A request that brings one
    is judged by that token alone, and once Access is set up a request from this machine with no good token is
    nobody: the tunnel arrives from this machine, and a plain header there could have been typed by anyone the
    tunnel let through.

    Tailscale: the tailscale-user-login header is believed only when the connection itself comes from this
    machine (how `tailscale serve` delivers a request) and Access is not set up. On a direct tailnet connection
    the header is ignored and the peer address is looked up instead.

    The shared Tailscale machine (OVERLORD_TAILNET_DOOR=1): the header is believed only on a unix-socket
    connection, which is how that machine's `tailscale serve` reaches this copy. Nothing is looked up."""
    door = PP.guest_door()
    if door == "broken":
        return None  # set up as both doors at once: a mistake, and it lets nobody in
    if door == "cloudflare":
        # the public copy: the signed token is the only proof there is. The tunnel reaches us from this very
        # machine, so neither a header nor the address a request came from says anything about who sent it.
        return PP.access_login(req.headers.get("cf-access-jwt-assertion"))
    if door == "tailscale":
        # the shared Tailscale machine: `tailscale serve` hands requests over on a unix socket and writes the
        # visitor's login itself (dropping any copy the visitor sent). Only that path is believed: a request
        # that arrives over TCP on this copy did not come through serve, so it is nobody.
        return (req.headers.get("tailscale-user-login") or None) if req.client is None else None
    host = req.client.host if req.client else ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    if ip.is_loopback:
        return req.headers.get("tailscale-user-login") or None
    return _whois(str(ip))


def person(req: Request) -> dict:
    """{"name", "admin", "canAdd", "accounts"} for this request; 403 when accounts are on and the caller has none.

    Accounts live in people.sqlite (invitations add to it). An older hand-written people.json, where present,
    is still obeyed as it always was and takes the place of the accounts list."""
    doc, st, admin, can_add = load_people(), "on", False, True
    if doc is None:
        st = PP.state(sifter_dir())
        if st == "off":
            if PP.guest_door():
                # a copy friends come in by never runs as "everyone shares it": until accounts are on, nobody is handed the keys
                raise HTTPException(403, "Stacks is not open to guests yet")
            return {"name": None, "admin": True, "canAdd": True, "accounts": False}
    login = (resolve_login(req) or "").strip().lower()
    if doc is not None:
        name, admin = doc["people"].get(login), login in doc["admins"]
    else:
        p = PP.get(sifter_dir(), login) if st == "on" and login else None
        name, admin, can_add = (p["name"], p["admin"], p["canAdd"]) if p else (None, False, False)
    if not name:
        raise HTTPException(403, "this account is not on the Stacks guest list")
    hit = _canon_cache.get(name)
    if not hit or time.monotonic() - hit[0] > CANON_TTL:  # the spelling already in the log, re-read now and then
        hit = _canon_cache[name] = (time.monotonic(), canon_owner(name))
    return {"name": hit[1], "admin": admin, "canAdd": can_add, "accounts": True}


# --------------------------------------------------------------- requests ---

class RequestIn(BaseModel):
    """What someone asking for a card sends. Who is asking is not in here: that is the signed-in account."""
    stack: str
    owner: str
    qty: int = 1
    note: str = ""


def held(key: str, owner: str) -> tuple[int, dict | None]:
    """How many copies of one printing a person has, and one of the rows (for its name and set)."""
    rows = [i for i in pool() if i["stack"] == key and i["owner"].lower() == owner.lower()]
    return sum(i["qty"] for i in rows), (rows[0] if rows else None)


# ----------------------------------------------------------------- router ---

def make_router(allow: Callable[[Request], bool]) -> APIRouter:
    try:  # once per start: clear what a killed import left behind (counts only in the log, never a name)
        swept = sweep_leftovers()
        if any(swept.values()):
            print(f"stacks: start-up sweep {swept}", flush=True)
    except Exception:  # noqa: BLE001: tidying must never stop the app from starting
        pass

    def gate(req: Request):
        # fail closed: the scan log holds personal photos, and an unset owner means "anyone on the tailnet"
        if PP.guest_door() or load_people() is not None or PP.state(sifter_dir()) != "off":
            return  # there is a guest list: who gets in is decided per account (person, or an invitation), not by one owner login
        if not os.environ.get("OVERLORD_OWNER") and os.environ.get("OVERLORD_SIFTER_OPEN") != "1":
            raise HTTPException(403, "scan log is closed: set OVERLORD_OWNER (or OVERLORD_SIFTER_OPEN=1 for local dev)")
        if not allow(req):
            raise HTTPException(403, "scan log is owner-only")

    def guard(req: Request):
        gate(req)
        req.state.person = person(req)

    def changing(req: Request):
        if req.headers.get("x-sifter") != "1":  # a plain cross-site form cannot set a header: no drive-by changes
            raise HTTPException(403, "send the X-Sifter: 1 header")

    def admin(req: Request):
        if not req.state.person["admin"]:
            raise HTTPException(403, "only the person who runs Stacks can do that")

    r = APIRouter(prefix="/api/sifter", dependencies=[Depends(guard)])

    @r.get("/status")
    def status(req: Request):
        admin(req)
        return {"scryfall_dir": scryfall_dir(), "index": ensure_index(), "error": _idx_state["error"],
                "sifter_dir": sifter_dir(), "batches": len(list_batches())}

    @r.post("/import")
    async def import_(req: Request):
        if not req.state.person["canAdd"]:
            raise HTTPException(403, "adding cards is switched off for your account")
        if (req.headers.get("content-type") or "").split(";")[0].strip().lower() != "application/zip":
            raise HTTPException(415, "send the zip as application/zip")
        me = req.state.person
        root = sifter_dir()
        os.makedirs(root, exist_ok=True)
        who = None if me["admin"] else str(me["name"]).lower()
        if who is not None:
            if who in _receiving:  # one upload at a time each, so one person cannot hold both slots
                raise HTTPException(429, "your last upload is still coming in; wait for it to finish")
            _receiving.add(who)
        took = False
        tmp = os.path.join(root, f".upload-{uuid.uuid4().hex[:8]}.zip")
        size = 0
        try:
            if who is not None:
                try:  # before a byte of the body is taken, and off the event loop: it reads every batch's import.json
                    cl = req.headers.get("content-length") or ""
                    await run_in_threadpool(check_room, me["name"], None, None, int(cl) if cl.isascii() and cl.isdigit() and len(cl) < 13 else 0)
                except OverQuota as e:
                    raise HTTPException(413, str(e))
            took = who is not None and _uploads.acquire(blocking=False)  # the person who runs Stacks never waits on a guest
            if who is not None and not took:
                raise HTTPException(429, "two uploads are already running; try again in a minute")
            try:
                async with asyncio.timeout(UPLOAD_SECONDS):  # a stalled or drip-fed body gives its slot back
                    with open(tmp, "wb") as f:
                        async for chunk in req.stream():
                            size += len(chunk)
                            if size > MAX_BODY:
                                raise HTTPException(413, "zip too large")
                            await run_in_threadpool(f.write, chunk)
            except TimeoutError:
                raise HTTPException(408, "the upload took too long")
            try:
                # a guest adds cards under their own name, whatever the query says
                owner = req.query_params.get("owner") if me["admin"] else me["name"]
                res = await run_in_threadpool(import_zip, tmp, owner, not me["admin"])
            except NotReady as e:
                raise HTTPException(503, str(e))
            except OverQuota as e:
                raise HTTPException(413, str(e))
            except BadImport as e:
                raise HTTPException(400, str(e))
        finally:
            if took:
                _uploads.release()
            _receiving.discard(who)
            if os.path.exists(tmp):
                os.remove(tmp)
        ensure_index()
        return res

    @r.get("/batches")
    def batches():
        return list_batches()

    @r.post("/batches/{batch}/owner")
    def batch_owner(req: Request, batch: str, owner: str):
        admin(req)
        if req.headers.get("x-sifter") != "1":  # a plain cross-site form cannot set a header: no drive-by re-owning
            raise HTTPException(403, "send the X-Sifter: 1 header")
        try:
            return set_owner(batch, owner)
        except BadImport as e:
            raise HTTPException(400, str(e))

    @r.get("/me")
    def me_(req: Request):
        return req.state.person

    @r.get("/owners")
    def owners():
        out: dict[str, dict] = {}
        for b in list_batches():
            o = out.setdefault(b["owner"], {"owner": b["owner"], "batches": 0})
            o["batches"] += 1
        return {"default": default_owner(), "owners": sorted(out.values(), key=lambda o: o["owner"].lower())}

    @r.get("/stacks")
    def stacks_(req: Request, batch: str | None = None, offset: int = 0, limit: int = 60):
        if batch and not BATCH_RE.fullmatch(batch):
            raise HTTPException(400, "bad batch id")
        ensure_index()
        ensure_prices()
        with heavy():
            res = stacks(batch, dict(req.query_params), max(0, offset), max(1, min(limit, 500)))
        res["index"] = _idx_state["state"] if scryfall_dir() else "missing"
        return res

    @r.get("/value")
    def value_(owner: str | None = None, range: str = "30"):
        ensure_index()
        state = ensure_prices()
        with heavy():
            res = value_report(owner, range)
        res["prices"]["state"] = "refreshing" if state == "refreshing" else res["prices"]["state"]
        return res

    @r.get("/value/cards")
    def value_cards_(owner: str | None = None, range: str = "30", sort: str = "value", dir: str = "desc", q: str = "",
                     offset: int = 0, limit: int = 50):
        ensure_index()
        with heavy():
            return value_cards(owner, range, sort, dir != "asc", q[:100], max(0, offset), max(1, min(limit, 200)))

    @r.get("/price")
    def price_(key: str):
        if not re.fullmatch(r"[A-Za-z0-9_-]{2,120}", key):
            raise HTTPException(400, "bad stack key")
        res = price_detail(key)
        if res is None:
            raise HTTPException(404)
        return res

    @r.get("/lookup")
    def lookup_(q: str = ""):
        if not P.live():
            raise HTTPException(503, "price lookups are switched off on this copy")
        try:
            return {"q": q.strip()[:100], "items": price_check(q)}
        except P.Busy as e:
            raise HTTPException(429, f"Price checks are busy ({e}). Try again in a minute.")
        except Exception as e:  # noqa: BLE001: Scryfall down, rate limited, or no network
            raise HTTPException(502, f"Scryfall did not answer ({type(e).__name__})")

    @r.post("/prices/refresh")
    def refresh_(req: Request):
        admin(req)
        if req.headers.get("x-sifter") != "1":
            raise HTTPException(403, "send the X-Sifter: 1 header")
        return {"state": ensure_prices(force=True)}

    @r.get("/stack")
    def stack(key: str, owner: str | None = None, batch: str | None = None):
        if not re.fullmatch(r"[A-Za-z0-9_-]{2,120}", key) or (batch and not BATCH_RE.fullmatch(batch)):
            raise HTTPException(400, "bad stack key")
        ensure_index()
        with heavy():
            rows = stack_scans(key, owner, batch)
        if not rows:
            raise HTTPException(404)
        return {"stack": key, "items": rows[:MAX_STACK_ROWS], "total": len(rows)}

    @r.get("/export.csv")
    def export(req: Request, batch: str | None = None):
        if batch and not BATCH_RE.fullmatch(batch):
            raise HTTPException(400, "bad batch id")
        ensure_index()
        who = re.sub(r"[^A-Za-z0-9_-]+", "-", req.query_params.get("owner", "")).strip("-") or "everyone"
        with heavy():
            body = export_csv(batch, dict(req.query_params))
        # bytes, so a character that cannot be sent becomes "?" in one cell instead of failing the whole export
        return Response(body.encode("utf-8", "replace"), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="stacks-{who}.csv"'})

    @r.get("/cards")
    def cards(req: Request, batch: str | None = None, offset: int = 0, limit: int = 60):
        if batch and not BATCH_RE.fullmatch(batch):
            raise HTTPException(400, "bad batch id")
        ensure_index()
        with heavy():
            res = query(batch, dict(req.query_params), max(0, offset), max(1, min(limit, 500)))
        res["index"] = _idx_state["state"] if scryfall_dir() else "missing"
        return res

    @r.get("/cards/{batch}/{item}")
    def card(batch: str, item: str):
        if not ID_RE.fullmatch(item):
            raise HTTPException(400, "bad item id")
        ensure_index()
        load_batch_items(batch)  # 404 for an unknown batch
        for i in pool():
            if i["batchId"] == batch and i["batchItemId"] == item:
                return i
        raise HTTPException(404)

    @r.get("/img/{batch}/{item}.jpg")
    def img(batch: str, item: str):
        if not BATCH_RE.fullmatch(batch) or not ID_RE.fullmatch(item):
            raise HTTPException(400)
        p = os.path.join(sifter_dir(), batch, "images", item + ".jpg")
        if not os.path.isfile(p):
            raise HTTPException(404)
        return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff",
                                                                 "Content-Security-Policy": "default-src 'none'; sandbox"})  # an uploaded file is only ever a picture

    @r.get("/exporter.zip")
    def exporter(req: Request):
        admin(req)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for name in sorted(os.listdir(EXPORTER_DIR)):
                p = os.path.join(EXPORTER_DIR, name)
                if os.path.isfile(p):
                    z.write(p, f"sifter-exporter/{name}")
        return Response(buf.getvalue(), media_type="application/zip",
                        headers={"Content-Disposition": 'attachment; filename="sifter-exporter.zip"'})

    # ---- accounts and invitations (people who run Stacks only) ----
    def refuse(e: PP.Refused):
        return HTTPException(400, str(e))

    @r.get("/people")
    def people_(req: Request):
        admin(req)
        root, held = sifter_dir(), {}
        for b in list_batches():
            held[b["owner"].lower()] = held.get(b["owner"].lower(), 0) + b["matched"] + b["unidentified"]
        return {"state": "file" if load_people() is not None else PP.state(root), "you": (resolve_login(req) or None),
                "people": [{**p, "scans": held.get(p["name"].lower(), 0)} for p in PP.everyone(root)], "invites": PP.invites(root),
                "owners": sorted({b["owner"] for b in list_batches()}, key=str.lower), "door": "cloudflare" if PP.access_config() else "tailscale"}  # what kind of account a login is: an email either way

    @r.post("/people/on")
    def people_on(req: Request, name: str = ""):
        """Turn accounts on: from now on only listed accounts get in, starting with the caller, who runs it."""
        admin(req); changing(req)
        root = sifter_dir()
        if load_people() is not None or PP.state(root) != "off":
            raise HTTPException(400, "accounts are already on")
        login = resolve_login(req)
        if not login:
            raise HTTPException(400, "we cannot tell which account you are signed in with, so turning accounts on would lock you out")
        try:
            return PP.found(root, login, clean_owner(name) or default_owner())
        except (PP.Refused, BadImport) as e:
            raise HTTPException(400, str(e))

    @r.post("/invites")
    def invite_(req: Request, name: str = "", can_add: int = 1):
        admin(req); changing(req)
        if load_people() is not None or PP.state(sifter_dir()) != "on":
            raise HTTPException(400, "turn accounts on first")
        try:
            return {"token": PP.new_invite(sifter_dir(), resolve_login(req) or "", clean_owner(name) if name.strip() else None, bool(can_add))}
        except (PP.Refused, BadImport) as e:
            raise HTTPException(400, str(e))

    @r.post("/invites/{short}/cancel")
    def invite_cancel(req: Request, short: str):
        admin(req); changing(req)
        try:
            PP.revoke_invite(sifter_dir(), short)
        except PP.Refused as e:
            raise refuse(e)
        return {"ok": True}

    @r.post("/people/admin")
    def people_admin(req: Request, login: str, on: int):
        admin(req); changing(req)
        if load_people() is not None:
            raise HTTPException(400, "the guest list here is kept by hand")
        try:
            PP.set_admin(sifter_dir(), login, bool(on))
        except PP.Refused as e:
            raise refuse(e)
        return {"ok": True}

    @r.post("/people/remove")
    def people_remove(req: Request, login: str):
        admin(req); changing(req)
        try:
            PP.remove(sifter_dir(), login)
        except PP.Refused as e:
            raise refuse(e)
        return {"ok": True}

    # ---- requests: ask someone else for a card they have ----
    def account(req: Request) -> str:
        """The caller's own login, for keying a request. It never leaves this module's calls into people.sqlite."""
        if load_people() is not None or PP.state(sifter_dir()) != "on":
            raise HTTPException(400, "requests need accounts: turn accounts on first")
        p = PP.get(sifter_dir(), resolve_login(req) or "")
        if not p:
            raise HTTPException(403, "this account is not on the Stacks guest list")
        return p["login"]

    @r.get("/requests")
    def requests_(req: Request, all: int = 0):
        """mine: what I asked for. forMe: what was asked of me. waiting: how many of those still need my answer.
        people: who can be asked. With all=1, whoever runs Stacks also gets everyone's (to look, not to answer)."""
        if all:
            admin(req)
        if load_people() is not None or PP.state(sifter_dir()) != "on":
            return {"on": False, "mine": [], "forMe": [], "waiting": 0, "people": []}
        me, root = account(req), sifter_dir()
        rows = PP.requests_of(root, me)
        res = {"on": True, "mine": [q for q in rows if q["role"] == "asker"], "forMe": [q for q in rows if q["role"] == "owner"],
               "waiting": sum(1 for q in rows if q["role"] == "owner" and q["status"] == "open"), "people": PP.other_names(root, me)}
        if all:
            res["all"] = PP.requests_of(root, me, everything=True)
        return res

    @r.post("/requests")
    def request_new(req: Request, body: RequestIn):
        changing(req)
        me, root = account(req), sifter_dir()
        if not re.fullmatch(r"[pn][A-Za-z0-9_-]{1,119}", body.stack):
            raise HTTPException(400, "pick one printing of a card")  # an unidentified scan or a whole card name cannot be asked for
        try:
            owner = clean_owner(body.owner)
        except BadImport:
            owner = None
        to = PP.login_for_name(root, owner) if owner else None
        if not to:
            raise HTTPException(400, "that person has no Stacks account to ask")
        ensure_index()
        have, row = held(body.stack, owner)
        if not have or row is None:
            raise HTTPException(400, "they do not have that card")
        if not 1 <= body.qty <= have:
            raise HTTPException(400, f"they have {have} of that card: ask for 1 to {have}")
        card = {"stack": body.stack, "name": row.get("name"), "setName": row.get("setName"), "cardNumber": row.get("cardNumber"),
                "printing": row.get("printing")}
        try:
            return PP.new_request(root, me, to, card, body.qty, body.note)
        except PP.Refused as e:
            raise refuse(e)

    @r.post("/requests/{rid}/{status}")
    def request_move(req: Request, rid: str, status: str):
        """cancelled: by the one who asked. accepted, declined, done: by the one who was asked."""
        changing(req)
        me = account(req)
        try:
            return PP.move_request(sifter_dir(), rid, me, status)
        except PP.Refused as e:
            raise HTTPException(404, str(e))

    # ---- joining with an invitation: the caller is signed in somewhere, but not on our list yet ----
    j = APIRouter(prefix="/api/sifter/join", dependencies=[Depends(gate)])

    def _taken(name: str) -> bool:
        return any(b["owner"].lower() == name.lower() for b in list_batches())

    @j.get("")
    def join_info(req: Request):
        # the invitation rides in a header, never in the address: addresses end up in logs
        inv = PP.peek(sifter_dir(), req.headers.get("x-invite", "")) if load_people() is None else None
        login = resolve_login(req)
        if not inv:
            raise HTTPException(404, "this invitation is no longer good; ask for a new one")
        return {"name": inv["name"], "login": login, "already": bool(login and PP.get(sifter_dir(), login))}

    @j.post("")
    def join_(req: Request, name: str = ""):
        changing(req)
        if load_people() is not None:
            raise HTTPException(400, "invitations are switched off here")
        if not PP.peek(sifter_dir(), req.headers.get("x-invite", "")):  # a bad link costs a read, never a write
            raise HTTPException(400, "this invitation is no longer good; ask for a new one")
        try:
            p = PP.redeem(sifter_dir(), req.headers.get("x-invite", ""), resolve_login(req) or "", clean_owner(name) if name.strip() else "", _taken)
        except (PP.Refused, BadImport) as e:
            raise HTTPException(400, str(e))
        _forget_spellings()
        return {"name": p["name"]}

    top = APIRouter()
    top.include_router(r)
    top.include_router(j)
    return top
