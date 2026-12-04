#!/usr/bin/env python3
"""Fetch the offline MTG archive (ARCHIVE-SPEC.md) into the KB.

Stdlib only. Every file lands in a dated directory, is written via .part and
renamed, and is recorded in SOURCES.tsv; MANIFEST.sha256 is rebuilt over the
whole tree at the end. Upstream checksums (MTGJSON .sha256, Kiwix meta4) are
verified when published. Re-running skips files already present.

    archive_fetch.py [--root DIR] [--tier must|nice|all]
"""
import argparse
import datetime as dt
import hashlib
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

UA = "mtg-overlord-archive/0.1 (personal offline archive; korok)"
TODAY = dt.date.today().isoformat()
WOTC = "https://media.wizards.com"
WPN = WOTC + "/ContentResources/WPN"

# Page snapshots: raw HTML, enough to recover the text offline.
SNAPSHOTS = {
    "wotc-rules.html": "https://magic.wizards.com/en/rules",
    "wotc-how-to-play.html": "https://magic.wizards.com/en/how-to-play",
    "wotc-keyword-glossary.html": "https://magic.wizards.com/en/keyword-glossary",
    "wotc-banned-restricted.html": "https://magic.wizards.com/en/banned-restricted-list",
    "wotc-commander-format.html": "https://magic.wizards.com/en/formats/commander",
    "wpn-rules-documents.html": "https://wpn.wizards.com/en/rules-documents",
    "mtgcommander-banned-list.html": "https://mtgcommander.net/index.php/banned-list/",
}
# IPG/JAR are not linked from the WPN page (see ARCHIVE-SPEC §1); pinned here.
RULES_FIXED = {
    "MTG_IPG_2024Sep23_EN.pdf": WPN + "/MTG_IPG_2024Sep23_EN.pdf",
    "MTG_JAR_2024Aug2_EN.pdf": WPN + "/MTG_JAR_2024Aug2_EN.pdf",
}
RULES_NICE = {
    "EN_MTGM14_PrintedRulebook_STALE-2013.pdf":
        WOTC + "/images/magic/resources/rules/EN_MTGM14_PrintedRulebook_LR.pdf",
    "MTGHOB_EN_DkCklst.pdf": WPN + "/deck_checklists/hob/MTGHOB_EN_DkCklst.pdf",
}
SCRYFALL_MUST = ["oracle_cards", "rulings"]
SCRYFALL_NICE = ["default_cards", "oracle_tags"]
MTGJSON = "https://mtgjson.com/api/v5/"
MTGJSON_FILES = ["AllPrintings.sqlite.gz", "Keywords.json", "SetList.json",
                 "CardTypes.json", "Meta.json"]
ZIM = "wiki_en_all_maxi_2026-03.zim"
ZIM_URL = "https://download.kiwix.org/zim/other/" + ZIM


def req(url, accept="*/*"):
    return urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})


def get_bytes(url, accept="*/*"):
    with urllib.request.urlopen(req(url, accept), timeout=60) as r:
        return r.read()


class Fetcher:
    def __init__(self, root):
        self.root = root
        self.sources = root / "SOURCES.tsv"
        if not self.sources.exists():
            self.sources.write_text("path\turl\tfetched\tbytes\tsha256\tupstream_check\n")

    def fetch(self, url, dest, expect_sha256=None, accept="*/*"):
        dest = self.root / dest
        rel = dest.relative_to(self.root)
        if dest.exists() and dest.stat().st_size > 0:
            print(f"skip  {rel} (present)")
            return dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        h = hashlib.sha256()
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req(url, accept), timeout=120) as r, open(part, "wb") as f:
                    while chunk := r.read(1 << 20):
                        f.write(chunk)
                        h.update(chunk)
                break
            except Exception as e:  # network blips: back off, retry, then give up loudly
                h = hashlib.sha256()
                print(f"retry {rel}: {e}", file=sys.stderr)
                time.sleep(5 * (attempt + 1))
        else:
            raise SystemExit(f"FAILED {url}")
        digest = h.hexdigest()
        check = "none published"
        if expect_sha256:
            if digest != expect_sha256.lower():
                part.unlink()
                raise SystemExit(f"CHECKSUM MISMATCH {rel}: got {digest}, want {expect_sha256}")
            check = "sha256 matches upstream"
        part.rename(dest)
        size = dest.stat().st_size
        with open(self.sources, "a") as f:
            f.write(f"{rel}\t{url}\t{dt.datetime.now().isoformat(timespec='seconds')}\t{size}\t{digest}\t{check}\n")
        print(f"ok    {rel} {size:,} B ({check})")
        return dest


def rules(fx, tier):
    d = Path("rules") / TODAY
    page = get_bytes("https://magic.wizards.com/en/rules").decode("utf-8", "replace")
    cr = sorted(set(re.findall(r'href="(https://media\.wizards\.com/[^"]*MagicCompRules[^"]*\.(?:txt|pdf))"', page)))
    if not cr:
        raise SystemExit("no Comprehensive Rules links found on magic.wizards.com/en/rules")
    for url in cr:
        fx.fetch(url.replace(" ", "%20"), d / urllib.parse.unquote(url.rsplit("/", 1)[1]))
    wpn = get_bytes("https://wpn.wizards.com/en/rules-documents").decode("utf-8", "replace")
    for url in sorted(set(re.findall(r'(https://media\.wizards\.com/ContentResources/WPN/MTG_MTR_[^"]+\.pdf)', wpn))):
        fx.fetch(url, d / url.rsplit("/", 1)[1])
    for name, url in RULES_FIXED.items():
        fx.fetch(url, d / name)
    for name, url in SNAPSHOTS.items():
        fx.fetch(url, d / "snapshots" / name, accept="text/html")
    if tier != "must":
        for name, url in RULES_NICE.items():
            fx.fetch(url, d / name)


def scryfall(fx, tier):
    d = Path("cards/scryfall") / TODAY
    idx = json.loads(get_bytes("https://api.scryfall.com/bulk-data", "application/json"))
    (fx.root / d).mkdir(parents=True, exist_ok=True)
    (fx.root / d / "bulk-data.json").write_text(json.dumps(idx, indent=1))
    want = SCRYFALL_MUST + (SCRYFALL_NICE if tier != "must" else [])
    by_type = {b["type"]: b for b in idx["data"]}
    for t in want:
        url = by_type[t]["jsonl_download_uri"]
        fx.fetch(url, d / url.rsplit("/", 1)[1])
        time.sleep(0.2)


def mtgjson(fx):
    meta = json.loads(get_bytes(MTGJSON + "Meta.json"))
    d = Path("cards/mtgjson") / meta["data"]["version"]
    for name in MTGJSON_FILES:
        try:
            sha = get_bytes(MTGJSON + name + ".sha256").decode().split()[0]
        except Exception:
            sha = None  # Meta.json changes between calls; no stable checksum
        if name == "Meta.json":
            sha = None
        fx.fetch(MTGJSON + name, d / name, expect_sha256=sha)


def zim(fx):
    meta4 = get_bytes(ZIM_URL + ".meta4").decode()
    sha = re.search(r'<hash type="sha-256">([0-9a-f]{64})</hash>', meta4).group(1)
    (fx.root / "wiki").mkdir(exist_ok=True)
    (fx.root / "wiki" / (ZIM + ".meta4")).write_text(meta4)
    fx.fetch(ZIM_URL, Path("wiki") / ZIM, expect_sha256=sha)


def manifest(root):
    lines = []
    for p in sorted(root.rglob("*")):
        if p.is_file() and p.name != "MANIFEST.sha256" and not p.name.endswith(".part"):
            h = hashlib.sha256()
            with open(p, "rb") as f:
                while chunk := f.read(1 << 20):
                    h.update(chunk)
            lines.append(f"{h.hexdigest()}  {p.relative_to(root)}")
    (root / "MANIFEST.sha256").write_text("\n".join(lines) + "\n")
    print(f"manifest: {len(lines)} files")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=Path.home() / "offline-kb" / "mtg")
    ap.add_argument("--tier", choices=["must", "nice", "all"], default="all")
    ap.add_argument("--only", choices=["rules", "scryfall", "mtgjson", "zim", "manifest"])
    a = ap.parse_args()
    a.root.mkdir(parents=True, exist_ok=True)
    fx = Fetcher(a.root)
    steps = {"rules": lambda: rules(fx, a.tier), "scryfall": lambda: scryfall(fx, a.tier)}
    if a.tier != "must":
        steps.update(mtgjson=lambda: mtgjson(fx), zim=lambda: zim(fx))
    for name, fn in steps.items():
        if a.only in (None, name):
            print(f"== {name}")
            fn()
    manifest(a.root)


if __name__ == "__main__":
    main()
