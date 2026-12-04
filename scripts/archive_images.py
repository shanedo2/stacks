#!/usr/bin/env python3
"""Fetch one `small` image per Oracle card (both faces for DFCs) into the KB.

Polite per Scryfall: real User-Agent, one connection, ~5 requests/s, back off
on 429/5xx. Resumable: existing files are skipped. Art-series cards are not
gameplay cards and are skipped. Writes images/small/index.json mapping
oracle_id -> files, with artist names so credit survives offline.

    archive_images.py [--root DIR] [--size small] [--rate 5]
"""
import argparse
import gzip
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

UA = "mtg-overlord-archive/0.1 (personal offline archive; korok)"


def latest_oracle(root):
    files = sorted((root / "cards" / "scryfall").glob("*/oracle-cards-*.jsonl.gz"))
    if not files:
        raise SystemExit("no oracle-cards bulk file; run archive_fetch.py first")
    return files[-1]


def jobs(oracle, size):
    for line in gzip.open(oracle, "rt"):
        c = json.loads(line)
        if c.get("layout") == "art_series":
            continue
        if c.get("image_uris"):
            faces = [(c["image_uris"], c.get("artist"))]
        else:
            faces = [(f.get("image_uris"), f.get("artist")) for f in c.get("card_faces", [])]
        for i, (uris, artist) in enumerate(faces):
            if uris and uris.get(size):
                name = c["id"] + (f"-{i}" if len(faces) > 1 else "") + ".jpg"
                yield c["oracle_id"] if "oracle_id" in c else c["id"], c["name"], artist, uris[size], name


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=Path.home() / "offline-kb" / "mtg")
    ap.add_argument("--size", default="small", choices=["small", "normal"])
    ap.add_argument("--rate", type=float, default=5.0)
    a = ap.parse_args()
    out = a.root / "images" / a.size
    out.mkdir(parents=True, exist_ok=True)
    gap = 1.0 / a.rate
    index, done, skipped, failed = {}, 0, 0, []
    todo = list(jobs(latest_oracle(a.root), a.size))
    print(f"{len(todo)} images to check", flush=True)
    for n, (oid, cname, artist, url, name) in enumerate(todo, 1):
        index.setdefault(oid, {"name": cname, "files": [], "artists": []})
        index[oid]["files"].append(name)
        index[oid]["artists"].append(artist)
        dest = out / name
        if dest.exists() and dest.stat().st_size > 0:
            skipped += 1
            continue
        for attempt in range(5):
            t0 = time.monotonic()
            try:
                r = urllib.request.urlopen(urllib.request.Request(
                    url, headers={"User-Agent": UA, "Accept": "image/*"}), timeout=60)
                data = r.read()
                part = dest.with_name(name + ".part")
                part.write_bytes(data)
                part.rename(dest)
                done += 1
                break
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    failed.append((url, 404))
                    break
                time.sleep(30 if e.code == 429 else 5 * (attempt + 1))
            except Exception:
                time.sleep(5 * (attempt + 1))
            finally:
                time.sleep(max(0.0, gap - (time.monotonic() - t0)))
        else:
            failed.append((url, "gave up"))
        if n % 1000 == 0:
            print(f"{n}/{len(todo)} fetched={done} skipped={skipped} failed={len(failed)}", flush=True)
    (out / "index.json").write_text(json.dumps(index))
    if failed:
        (out / "FAILED.tsv").write_text("".join(f"{u}\t{c}\n" for u, c in failed))
    print(f"done: fetched={done} skipped={skipped} failed={len(failed)}", flush=True)


if __name__ == "__main__":
    sys.exit(main())
