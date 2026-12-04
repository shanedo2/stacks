# Offline MTG archive — spec (MTG · LEAD, 2026-10-04)

**Goal:** everything needed to play Magic, answer rules and card questions, and teach it again if the internet is gone. Personal, offline use only.

**Status 2026-10-04 06:15: FETCHED** on Shane's go (relayed by ORCHESTRATOR), into `/home/shane/offline-kb/mtg/` (path from Ops). Actual size at rest is **1.2 GB**: images are 583 MB, not the ~0.5 GB estimated (*superseded*), because they average about 15.7 KB each. See `MTG-STATE.md`. The text below is the original design. When it was written, nothing was downloaded or stored. The research made about 12 page fetches, some HTTP `HEAD`s and about 7 API calls, plus one full GET of the 37 MB M14 rulebook PDF, which went to `/dev/null`. Downloads wait for Shane's yes, relayed by ORCHESTRATOR. Tags: `[verified YYYY-MM-DD — how]`, `[unverified]` or `[estimate]`. Licence readings are `[not a lawyer's read]`, the same as `notes/local-stack-2026-10-04/C-offline-knowledge.md`.

**The short version:** the must-have tier is about **55 MB**, and everything except images is about **0.6 GB**. Images add 0.5–3.3 GB. That is a rounding error beside C's 152 G, so the decisions are about terms and effort, not disk.

## 0. Two copies, two owners
- **Preserved copy** (Ops owns it): this goes on furnace at `/home/shane/offline-kb/mtg/`, a sub-tree of C's path. Each file gets a line in `MANIFEST.sha256`, verified quarterly, and the same cold USB drive holds a third copy. It stays outside the daily backups, because it is public, re-downloadable data.
- **Working copy** (the app owns it): on korok at `~/Claude/mtg-overlord/data/rules/` and `data/scryfall/`, per the repo `CLAUDE.md`. This is what the judge and search read. Ops' copy is filled from the working copy after each verified fetch.

## 1. Rules

| Doc | Source | Size | Cadence |
|---|---|---|---|
| Comprehensive Rules, effective **2026-09-25**: TXT, PDF and DOCX | `media.wizards.com/2026/downloads/MagicCompRules 20260925.{txt,pdf,docx}` (the filename has a space). Link it by scraping `magic.wizards.com/en/rules` each time and never hardcode it. `[verified 2026-10-04 — rules page links; HEAD 200, Last-Modified 2026-08-17]` | TXT 0.98 MB, PDF 2.53 MB, DOCX 0.71 MB. Keep TXT and PDF. | every set release |
| Tournament Rules (MTR), 2026-02-27 | `media.wizards.com/ContentResources/WPN/MTG_MTR_2026_Feb27_EN.pdf`, listed on `wpn.wizards.com/en/rules-documents` `[verified 2026-10-04 — page link, HEAD 200]` | 0.55 MB | when WPN posts |
| Infraction Procedure Guide (IPG), effective 2024-09-23 | `media.wizards.com/ContentResources/WPN/MTG_IPG_2024Sep23_EN.pdf`. This is the newest copy I found, but the URL came through `blogs.magicjudges.org/rules/ipg/` because the WPN page only surfaced the MTR. `[verified 2026-10-04 — GET 200]` | 0.33 MB | when WPN posts |
| Judging at Regular REL (JAR), effective 2024-08-05 | `media.wizards.com/ContentResources/WPN/MTG_JAR_2024Aug2_EN.pdf`, found via `blogs.magicjudges.org/rules/jar/` `[verified 2026-10-04 — HEAD 200]` | 0.16 MB | when WPN posts |
| Commander rules | CR **§903**, which is already in the CR file. Wizards' Banned & Restricted page `magic.wizards.com/en/banned-restricted-list` has a Commander section that is post-Feb-2026: it shows "Lutri … only banned as a companion" `[verified 2026-10-04 — page text]`. The format page with Brackets and Game Changers is `magic.wizards.com/en/formats/commander` `[verified 2026-10-04]`. `mtgcommander.net` still serves a banned list (status 200), but **whether it is maintained since Wizards took over is unverified.** | page snapshots, under 20 MB `[estimate]` | snapshot at every B&R announcement |
| Basic rules / quick start | ⚠ **Wizards no longer offers a Basic Rules PDF.** `magic.wizards.com/en/rules` only links to the `how-to-play` page `[verified 2026-10-04]`. Plan: snapshot `magic.wizards.com/en/how-to-play` and `/en/keyword-glossary` as single-file HTML or print-to-PDF. As a flagged fallback, keep the 2013 M14 rulebook (`media.wizards.com/images/magic/resources/rules/EN_MTGM14_PrintedRulebook_LR.pdf`, 37 MB) `[verified 2026-10-04 — 200]`. ⚠ It teaches rules that no longer exist: planeswalker damage redirection (removed 2018) and damage assignment order (removed 2024). The authored primer in §4 is the real answer. | about 40 MB | re-capture yearly |

The judge's citations carry the CR date (the existing rule in the repo `CLAUDE.md`). The CR TXT's encoding and line endings are unverified until it is downloaded, so the FTS build must detect both.

## 2. Cards

**Primary: Scryfall bulk data.** This is a daily gzipped JSONL; read the index at `api.scryfall.com/bulk-data` each time, because the filename timestamps change daily `[verified 2026-10-04 — index JSON]`.

| File | Compressed | Unpacked `[estimate, ~6–8×]` | Tier |
|---|---|---|---|
| `oracle_cards`: one object per card, with legalities including `commander` and `pauper` | 24.6 MB | ~150–200 MB | must |
| `rulings`: joined to cards on `oracle_id` | 5.4 MB | ~30 MB | must |
| `default_cards`: every English printing, for set and collector lookups | 78.7 MB | ~0.5 GB | nice |
| `oracle_tags`: community Tagger tags, e.g. "removal" | 6.0 MB | — | nice |
| `unique_artwork` 37.8 MB, `all_cards` 395 MB (every language), `art_tags` 13 MB | — | — | skip |

- **Store the `.gz` as fetched and stream it.** Don't keep it unpacked in the preserved copy.
- **Scryfall's terms** `[verified 2026-10-04 — scryfall.com/docs/api]`:
  - every request sends a real `User-Agent` and an `Accept` header;
  - `/cards/search` and `/cards/named` are limited to 2/s and other endpoints to 10/s, and an HTTP 429 must be honoured;
  - the `*.scryfall.io` file origins have no rate limit;
  - cache downloads for at least 24 h;
  - for gameplay data, Scryfall's own advice is "once per week or right after set releases" `[verified 2026-10-04 — /docs/api/rate-limits]`.
- **Scryfall's data rules:** no paywall, no "simply repackage, republish, or proxy", no use of its logo or name to imply endorsement, and no new games. A private archive that feeds our own judge and search adds value and isn't republication. ⚠ Handing the raw dump to others would be republication.

**Second source (nice-to-have): MTGJSON** `5.3.0+20261003`, the `Meta.json` date.

| File | Size `[verified 2026-10-04 — HEAD content-length]` |
|---|---|
| `AllPrintings.sqlite.gz` | 247 MB |
| `AllPrintings.json.xz` | 98 MB |
| `AtomicCards.json.gz` | 52 MB |
| `SetList.json` | 11.7 MB |
| `Keywords.json`, `CardTypes.json` | under 50 KB |

- **Recommended file:** `AllPrintings.sqlite.gz`. It is a ready SQL database that needs only Python's standard library, which makes it the no-code fallback, and it is a second source if Scryfall ever disappears.
- **MTGJSON's licence is MIT** (© Zach Halpern) `[verified 2026-10-04 — mtgjson.com/license]`. MIT covers MTGJSON's compilation only. **The card text and names underneath are Wizards' copyright.**

**Wizards Fan Content Policy** `[verified 2026-10-04 — company.wizards.com/en/legal/fancontentpolicy]`. Fan content must be "F-R-E-E": no payment, survey, download or registration gate. It must not be sold or licensed, and it must say it is unofficial. A private archive is not fan content. The policy starts to apply when something is *shared*: the teaching PDFs leaving the household, or a buddy-facing tailnet instance.

## 3. Images (optional)
- **Allowed with conditions** `[verified 2026-10-04 — scryfall.com/docs/api]`. Never crop or cover the artist name or copyright, never distort or recolour, and never watermark. If you use `art_crop`, credit the artist elsewhere in the same view.
- **Recommendation:** one image per Oracle card, using `image_uris` from `oracle_cards`. Double-faced cards keep both faces. **Never download every printing.**
- **Size and count:** about 33–37k unique paper cards. Two Scryfall searches disagreed (32,992 vs 36,830), so treat the count as an order of magnitude `[verified 2026-10-04 — /cards/search total_cards]`. Per-image sizes come from a 4-card sample `[verified 2026-10-04 — HEAD]`, and DFCs add about 5%:

| Size | Pixels | Per image | Total `[estimate]` | Use |
|---|---|---|---|---|
| `small` | 146×204 | ~12.5 KB | **~0.5 GB** | phone kit, search thumbnails (recommended) |
| `normal` | 488×680 | ~85 KB | **~3.3 GB** | readable on a laptop |
| `large` | 672×936 | ~130 KB | ~5 GB | not needed |

- **Polite fetching:** use a real UA, one connection, about 5/s even though the file origins have no hard limit, and resume from a manifest. That is roughly 2 h per size. After the first run, fetch only cards that are new since the last snapshot. Image fetches are not API calls.

## 4. Teaching kit (authored by us, kept local)
- **Four printables**, Letter, B&W-safe, generated from Markdown, cited to the CR by section number and stamped with the CR date:
  1. **Rules primer** (~8 pp.): card types, zones, mana, the stack, combat, state-based actions, with Commander §903 as an appendix.
  2. **How-to-play one-pager.**
  3. **Turn-structure card**: phases and steps (CR §500–514), with the priority points marked.
  4. **Keyword glossary**: evergreen keywords with CR 702.x numbers, built from MTGJSON `Keywords.json` and CR §702.
- **Notice on every page:** "Unofficial Fan Content permitted under the Fan Content Policy. Not approved/endorsed by Wizards."
- **Starter decks (Pauper-legal, so commons only):**
  - Five 60-card two-colour decks, so a 4–5 player pod gets one each. Each is 24 basics, ~16 creatures and ~20 spells, with key cards ×2–4.
  - 35 of the 36 named cards are confirmed Pauper-legal; Air Elemental failed and is dropped `[verified 2026-10-04 — one /cards/search f:pauper query]`.
  - Re-verify against `legalities.pauper` from the archive, which is the offline check.

| Deck | What it teaches | Key cards |
|---|---|---|
| **W/G Big Friends** | mana, combat, pump tricks | Llanowar Elves, Savannah Lions, Elite Vanguard, Grizzly Bears, Elvish Visionary, Giant Spider, Craw Wurm, Serra Angel, Giant Growth, Pacifism, Rampant Growth, Healing Salve |
| **R/W Aggro** | attacking, haste, burn | Raging Goblin, Goblin Piker, Savannah Lions, Elite Vanguard, Hill Giant, Serra Angel, Lightning Bolt, Shock, Fireball, Pacifism |
| **U/B Control** | the stack, counters, card advantage | Coral Merfolk, Wind Drake, Phantom Warrior, Ravenous Rats, Typhoid Rats, Gravedigger, Mulldrifter, Counterspell, Doom Blade, Disfigure, Duress, Mind Rot, Divination, Unsummon |
| **B/G Graveyard** | graveyard, deathtouch, value | Llanowar Elves, Elvish Visionary, Typhoid Rats, Giant Spider, Gravedigger, Craw Wurm, Doom Blade, Plummet, Naturalize, Giant Growth, Rampant Growth |
| **U/R Spells** | instants, responses | Coral Merfolk, Wind Drake, Fire Elemental, Mulldrifter, Counterspell, Unsummon, Divination, Shock, Lightning Bolt, Fireball |

- **Teaching reference, nice-to-have:** the Kiwix **MTG Wiki ZIM** `zim/other/wiki_en_all_maxi_2026-03.zim`, 148 MB, "The unofficial Magic: The Gathering Encyclopedia" `[verified 2026-10-04 — library.kiwix.org catalog]`.
  - It goes into **Ops' kiwix-serve library** from C, not into the app.
  - `mtg.wiki` is CC BY-NC-SA 4.0 `[verified 2026-10-04 — site footer]`. Which wiki the ZIM was scraped from is `[unverified]`.
- The set's deck checklist is a nice-to-have for the Hobbit draft night: `MTGHOB_EN_DkCklst.pdf` on the WPN page `[verified 2026-10-04 — link]`.

## 5. Offline Q&A
**Three levels of fallback, each working without the one above it:**
1. **Judge, using AI** (mtg-overlord stage 3, design from 2026-09-21; it already has Shane's go):
   - SQLite FTS5 over cards, rulings, CR and glossary;
   - deterministic hits first: the longest card-name match, a rule-number regex, and a synonym map (commander tax → 903.8, and so on);
   - then one call to Reader's llama-server through the socat bridge, which takes the lock and yields to Asks;
   - answers cite the CR section and date, the Oracle text, and the ruling dates.
   - It does **not** depend on Shane accepting the CTO's off-hours "local worker" slice (`A-local-orchestrator.md`). It shares that slice's lock and yield mechanism, not its approval.
   - ⚠ If korok is gone, so is llama-server. The fallback then is B's model archive plus a laptop running a small model over the same SQLite file.
2. **Search, no AI, no server** (the recommended fallback deliverable): a static `search.html` plus `cards.js` and `rules.js`, loaded with `<script src>` tags so it works from `file://`.
   - It runs from the USB stick or a phone in any browser.
   - Data is a slimmed Oracle subset: name, cost, type, text, P/T, Commander and Pauper legality, rulings. That is about 30–40 MB `[estimate]`, with substring and keyword search over the CR.
   - Built by the same fetch script.
3. **Floor:** the CR TXT plus `grep`, and the MTGJSON SQLite plus the `sqlite3` CLI.

## 6. Storage and layout

| Tier | Contents | Stored |
|---|---|---|
| **Must-have** | CR (TXT, PDF), MTR, IPG, JAR, page snapshots, Scryfall `oracle_cards` and `rulings`, teaching PDFs, `search.html` bundle | **~55 MB** gz, plus ~40 MB for the search bundle |
| **Nice-to-have** | `default_cards`, `oracle_tags`, MTGJSON `AllPrintings.sqlite.gz`, `SetList`, `Keywords`, the MTG Wiki ZIM, the M14 rulebook, the HOB checklist | **~0.53 GB** |
| **Images** | `small` / `normal` | **0.5 / 3.3 GB** |

Layout on furnace (Ops owns the final path):
```
/home/shane/offline-kb/mtg/
  rules/<CR-date>/     cards/scryfall/<YYYY-MM-DD>/   cards/mtgjson/<version>/
  images/small/        images/normal/                 teaching/   search/
  MANIFEST.sha256      README.txt   (what each file is, source URL, fetch date)
```
- Keep the last 2 dated snapshots of cards and rules.
- The ZIM sits in C's library directory.
- **Phone kit:** CR PDF, the teaching PDFs, `search/` and `images/small/`, about 0.6 GB. It slots into C's phone kit.

**Cadence:**
- Scryfall: monthly and after each set release.
- CR: each set release.
- MTR, IPG, JAR: when WPN posts.
- B&R: at each announcement.
- ZIM: when Kiwix republishes.

The first fetch is manual. A timer is a separate ask to ORCHESTRATOR.

## Shane decides
1. **Must-have tier (~55 MB)** onto the korok working copy and furnace: yes/no. *Recommended yes.* It unblocks the stage-3 judge and the search page.
2. **Images:** none, `small` (0.5 GB) or `normal` (3.3 GB). *Recommended `small`.*
3. **Nice-to-have (~0.53 GB),** mainly MTGJSON SQLite as the second source and the MTG Wiki ZIM. *Recommended yes.*
4. **Teaching kit:** go to author the four printables and the five decks, kept local and unpublished.
5. **Storage path and the furnace copy:** Ops' call, through ORCHESTRATOR.
