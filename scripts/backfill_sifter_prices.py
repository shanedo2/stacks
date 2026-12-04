"""One-off: load past TCGplayer market prices from MTGJSON into the Sifter price store.

MTGJSON's AllPrices keeps about 90 days of daily prices per card. This reads two files someone downloaded on
purpose (it fetches nothing itself), keeps only the cards the Sifter holds, and writes them through the same
store the daily Scryfall refresh uses, so unchanged days are not stored twice. Both sources publish the same
TCGplayer market figure (the script prints how closely they agree on shared days). A day that already has a
stored Scryfall row keeps it, and today is always left to Scryfall; other days are filled from MTGJSON.

  python scripts/backfill_sifter_prices.py <AllIdentifiers.json.xz> <AllPrices.json.xz> [--dry-run]

Both files are parsed as a stream: neither is ever held in memory whole.
"""
from __future__ import annotations

import json
import lzma
import os
import re
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("OVERLORD_SIFTER_OPEN", "1")
os.environ["OVERLORD_PRICES_LIVE"] = "0"  # this script never talks to the network

from app import sifter as S  # noqa: E402
from app import sifter_prices as P  # noqa: E402

DEC = json.JSONDecoder()


def entries(path: str):
    """Yield (key, value) for each entry of the top-level "data" object, reading 1 MB at a time."""
    with lzma.open(path, "rt", encoding="utf-8") as fh:
        buf = ""
        while '"data"' not in buf:
            more = fh.read(1 << 16)
            if not more:
                raise ValueError("no data object in " + path)
            buf += more
        buf = buf[buf.index("{", buf.index('"data"')) + 1:]
        while True:
            buf = buf.lstrip(" \n\r\t,")
            if len(buf) < 64:
                buf += fh.read(1 << 20)
                buf = buf.lstrip(" \n\r\t,")
            if not buf or buf[0] == "}":
                return
            try:
                key, end = DEC.raw_decode(buf)
                rest = buf[end:].lstrip(" \n\r\t")
                if not rest.startswith(":"):
                    raise json.JSONDecodeError("need more", buf, end)
                val, vend = DEC.raw_decode(rest[1:].lstrip(" \n\r\t"))
                after = rest[1:].lstrip(" \n\r\t")[vend:]
                if not after.strip():  # the value may have been cut exactly at a number: read on to be sure
                    raise json.JSONDecodeError("need more", buf, end)
            except json.JSONDecodeError:
                more = fh.read(1 << 20)
                if not more:
                    raise
                buf += more
                continue
            yield key, val
            buf = after


def _real_day(day: str) -> bool:
    try:
        P._dt.date.fromisoformat(day)
        return True
    except ValueError:
        return False


def main(ids_path: str, prices_path: str, dry: bool) -> None:
    root = S.sifter_dir()
    if S.ensure_index(background=False) != "ready":
        raise SystemExit("the Scryfall index is not ready")
    held = S.held_sids()
    print(f"held Scryfall ids: {len(held)}")
    uuid_to_sid: dict[str, str] = {}
    for uuid, card in entries(ids_path):
        sid = (card.get("identifiers") or {}).get("scryfallId") if isinstance(card, dict) else None
        if sid in held:
            uuid_to_sid[uuid] = sid
    print(f"MTGJSON cards matched: {len(uuid_to_sid)} covering {len(set(uuid_to_sid.values()))} of our ids")
    by_day: dict[str, dict[tuple[str, str], float]] = {}
    for uuid, doc in entries(prices_path):
        sid = uuid_to_sid.get(uuid)
        if not sid:
            continue
        retail = doc
        for k in ("paper", "tcgplayer", "retail"):  # untrusted file: every level may be missing or the wrong shape
            retail = retail.get(k) if isinstance(retail, dict) else None
        if not isinstance(retail, dict):
            continue
        for fin in P.FINS:
            series = retail.get(fin)
            for day, usd in (series.items() if isinstance(series, dict) else ()):
                u = P._usd(usd)
                if u is not None and isinstance(day, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day) and _real_day(day) and day < P.today():
                    by_day.setdefault(day, {})[(sid, fin)] = u
    days = sorted(by_day)
    print(f"days: {len(days)} from {days[0] if days else '-'} to {days[-1] if days else '-'}; price points: {sum(len(v) for v in by_day.values())}")
    # Same thing measured twice? Compare with what Scryfall already told us on the days both have.
    hist, ratios = P.history(root), []
    for k, h in hist.items():
        for day, usd in h:
            m = by_day.get(day, {}).get(k)
            if m and usd > 0:
                ratios.append(m / usd)
    if len(ratios) >= 2:
        q = statistics.quantiles(ratios, n=20)
        print(f"MTGJSON / Scryfall on shared days: n={len(ratios)} p5={q[0]:.2f} median={q[9]:.2f} p95={q[18]:.2f}, "
              f"within 5%: {sum(0.95 <= r <= 1.05 for r in ratios) / len(ratios):.0%}")
    if dry:
        print("dry run: nothing written")
        return
    keep = {k: dict(h) for k, h in hist.items()}  # a day that already has a stored row keeps it
    wrote = 0
    for day in days:
        rows = [(sid, fin, u) for (sid, fin), u in by_day[day].items() if day not in keep.get((sid, fin), {})]
        wrote += P.record(root, day, rows)
    P.record(root, P.today(), [], {"backfill": f"mtgjson {days[0]}..{days[-1]}"} if days else None)
    print(f"rows written (changes only): {wrote}")


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--dry-run"]
    if len(args) != 2:
        raise SystemExit(__doc__)
    main(args[0], args[1], "--dry-run" in sys.argv)
