#!/usr/bin/env python3
"""Build the judge's retrieval index (stage 3) from the offline archive.

Writes one SQLite file with FTS5 tables over the Comprehensive Rules (rules and
glossary) and Oracle cards with their rulings. The app opens it read-only.

    build_judge_index.py [--root ~/offline-kb/mtg] [--out data/rules/judge.db]

Rebuild after each archive refresh. The rules parser is build_search.rules(),
so the offline search page and the judge read the CR the same way.
"""
import argparse
import gzip
import json
import os
import sqlite3
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_search import latest, rules  # noqa: E402

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE rules (rid INTEGER PRIMARY KEY, num TEXT NOT NULL, text TEXT NOT NULL);
CREATE INDEX rules_num ON rules(num);
CREATE VIRTUAL TABLE rules_fts USING fts5(num, text, content='rules', content_rowid='rid',
  tokenize='porter unicode61 remove_diacritics 2');
CREATE TABLE cards (cid INTEGER PRIMARY KEY, oracle_id TEXT NOT NULL, name TEXT NOT NULL,
  mana TEXT, type TEXT, text TEXT, pt TEXT, ci TEXT, commander TEXT, rulings TEXT NOT NULL);
CREATE TABLE card_names (name_norm TEXT NOT NULL, cid INTEGER NOT NULL, PRIMARY KEY (name_norm, cid));
CREATE VIRTUAL TABLE cards_fts USING fts5(name, type, text, content='cards', content_rowid='cid',
  tokenize='porter unicode61 remove_diacritics 2');
"""


def norm(s):
    """Lowercase, fold accents and curly quotes, keep letters/digits/space. The app uses the same."""
    s = unicodedata.normalize("NFKD", s.replace("’", "'"))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return " ".join("".join(c if c.isalnum() or c == "'" else " " for c in s).split())


def cards(root):
    rulings = defaultdict(list)
    for line in gzip.open(latest(root, "cards/scryfall/*/rulings-*.jsonl.gz"), "rt"):
        r = json.loads(line)
        rulings[r["oracle_id"]].append([r["published_at"], r["comment"]])
    for line in gzip.open(latest(root, "cards/scryfall/*/oracle-cards-*.jsonl.gz"), "rt"):
        c = json.loads(line)
        if c.get("layout") in ("art_series", "token", "double_faced_token", "emblem") or not c.get("oracle_id"):
            continue
        faces = c.get("card_faces") or [c]
        yield {
            "oracle_id": c["oracle_id"],
            "name": c["name"],
            "faces": [f["name"] for f in faces if f.get("name")],
            "mana": c.get("mana_cost") or " // ".join(f.get("mana_cost", "") for f in faces),
            "type": c.get("type_line", ""),
            "text": "\n//\n".join(f.get("oracle_text", "") for f in faces),
            "pt": " // ".join(f"{f['power']}/{f['toughness']}" for f in faces if "power" in f)
                  or " // ".join(f["loyalty"] for f in faces if "loyalty" in f),
            "ci": "".join(c.get("color_identity", [])),
            "commander": c.get("legalities", {}).get("commander", "not_legal"),
            "rulings": sorted(rulings.get(c["oracle_id"], [])),
        }


def build(root, out):
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp)
    con.executescript(SCHEMA)
    crdate, crfile, entries = rules(root)
    con.executemany("INSERT INTO rules (num, text) VALUES (?,?)", entries)
    n_cards = 0
    for c in cards(root):
        cur = con.execute(
            "INSERT INTO cards (oracle_id, name, mana, type, text, pt, ci, commander, rulings) VALUES (?,?,?,?,?,?,?,?,?)",
            (c["oracle_id"], c["name"], c["mana"], c["type"], c["text"], c["pt"], c["ci"], c["commander"],
             json.dumps(c["rulings"])))
        # Players say "Korvold", not "Korvold, Fae-Cursed King": the part before the comma is a name too.
        names = {c["name"], *c["faces"]}
        names |= {n.split(", ")[0] for n in names if ", " in n}
        for n in {norm(n) for n in names}:
            con.execute("INSERT OR IGNORE INTO card_names VALUES (?,?)", (n, cur.lastrowid))
        n_cards += 1
    con.execute("INSERT INTO rules_fts(rules_fts) VALUES ('rebuild')")
    con.execute("INSERT INTO cards_fts(cards_fts) VALUES ('rebuild')")
    carddate = latest(root, "cards/scryfall/*/oracle-cards-*.jsonl.gz").parent.name
    con.executemany("INSERT INTO meta VALUES (?,?)",
                    [("cr_date", crdate), ("cr_file", crfile), ("card_date", carddate), ("root", str(root))])
    con.commit()
    con.execute("VACUUM")
    con.close()
    os.replace(tmp, out)
    return crdate, len(entries), n_cards


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=Path.home() / "offline-kb" / "mtg")
    ap.add_argument("--out", type=Path, default=Path(__file__).resolve().parent.parent / "data" / "rules" / "judge.db")
    a = ap.parse_args()
    crdate, n_rules, n_cards = build(a.root, a.out)
    print(f"{n_rules} rule entries (CR {crdate}), {n_cards} cards -> {a.out}")


if __name__ == "__main__":
    main()
