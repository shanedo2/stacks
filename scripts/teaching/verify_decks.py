#!/usr/bin/env python3
"""Verify decks.json against the Scryfall Oracle bulk file.

Checks per card: exact name match among real (non-token, non-art-series...) Oracle
entries, and legalities.pauper == "legal". Checks per deck: total == 60, lands == 24,
no nonbasic card above 4 copies, every nonland card's colours within the deck's two
colours (taken from the deck-name prefix, e.g. "W/G"). Prints creature / noncreature /
land counts. Exit status 1 on any failure.
"""
import gzip
import json
import sys
from pathlib import Path

ORACLE = "/home/shane/offline-kb/mtg/cards/scryfall/2026-10-04/oracle-cards-20261004090152.jsonl.gz"
DECKS = Path(__file__).with_name("decks.json")
SKIP_LAYOUTS = {"token", "double_faced_token", "art_series", "emblem", "planar", "scheme", "vanguard"}
BASICS = {"Plains", "Island", "Swamp", "Mountain", "Forest"}


def load_oracle():
    by_name = {}
    with gzip.open(ORACLE, "rt", encoding="utf-8") as f:
        for line in f:
            line = line.strip().rstrip(",")
            if not line or line in ("[", "]"):
                continue
            c = json.loads(line)
            if c.get("layout") in SKIP_LAYOUTS:
                continue
            by_name.setdefault(c["name"], []).append(c)
    return by_name


def main():
    decks = json.loads(DECKS.read_text(encoding="utf-8"))
    oracle = load_oracle()
    failures = 0
    for deck, cards in decks.items():
        colours = set(deck.split()[0].split("/"))
        total = sum(cards.values())
        counts = {"creature": 0, "noncreature": 0, "land": 0}
        problems = []
        for name, n in cards.items():
            entries = oracle.get(name, [])
            if not entries:
                problems.append(f"NO EXACT MATCH: {name}")
                continue
            if len(entries) > 1:
                problems.append(f"AMBIGUOUS ({len(entries)} entries): {name}")
            c = entries[0]
            if c["legalities"].get("pauper") != "legal":
                problems.append(f"NOT PAUPER-LEGAL ({c['legalities'].get('pauper')}): {name}")
            t = c["type_line"]
            if "Land" in t:
                counts["land"] += n
            elif "Creature" in t:
                counts["creature"] += n
            else:
                counts["noncreature"] += n
            if name not in BASICS and n > 4:
                problems.append(f"MORE THAN 4 COPIES: {name} x{n}")
            if "Land" not in t and not set(c.get("colors", [])) <= colours:
                problems.append(f"OFF-COLOUR {c.get('colors')}: {name}")
        if total != 60:
            problems.append(f"TOTAL {total} != 60")
        if counts["land"] != 24:
            problems.append(f"LANDS {counts['land']} != 24")
        status = "OK" if not problems else "FAIL"
        print(f"[{status}] {deck}: total={total} creatures={counts['creature']} "
              f"noncreature spells={counts['noncreature']} lands={counts['land']} "
              f"unique cards={len(cards)} (all exact-name, pauper legal)" if not problems else
              f"[{status}] {deck}: total={total} creatures={counts['creature']} "
              f"noncreature spells={counts['noncreature']} lands={counts['land']}")
        for p in problems:
            print("    " + p)
        failures += len(problems)
    unique = sorted({n for cards in decks.values() for n in cards})
    print(f"Checked {len(unique)} distinct card names across {len(decks)} decks "
          f"against {ORACLE.rsplit('/', 1)[-1]}; failures: {failures}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
