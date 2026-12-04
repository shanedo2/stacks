# Stacks (MTG Overlord)

A self-hosted Magic: The Gathering Commander companion, built for a home server.

- **Stacks**: a shared card collection for a playgroup. Upload a scan export, see everyone's cards, ask a friend for a card. Accounts come from single-use invite links.
- **Game table**: a phone-friendly PWA for life totals, commander damage, poison, turns and history. Game state is an event log with undo.
- **Rules judge**: answers rules questions from the Comprehensive Rules and Scryfall card data, explained by a local LLM (any llama.cpp `llama-server`).
- **Teaching pages**: how-to-play one-pager, turn structure card, keyword glossary, starter decks.

No paid APIs. Built to run on a private network (Tailscale); it is not hardened for the open internet.

## Run it

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --reload --port 8470
```

Then open http://localhost:8470 (Stacks is at `/stacks`). Tests: `.venv/bin/pytest`.

Rules judge index (after fetching rules and card data with `scripts/archive_fetch.py`):
`.venv/bin/python scripts/build_judge_index.py`

## Layout

- `app/` FastAPI + SQLite. `app/events.py` is the game event model and replay reducer.
- `static/` vanilla-JS PWA. `static/reducer.js` mirrors `events.py`; `tests/test_reducer_parity.py` keeps them equal.
- `deploy/systemd/` sandboxed units for serving Stacks to friends as its own Tailscale machine (`stacks-tailnet`, `tailscaled-stacks`), plus a drafted Cloudflare Access alternative.
- `sifter-exporter/` Chrome extension that exports Roca Sifter scan batches (data and photos) from the TCGplayer seller portal as zips Stacks can import. Read-only; it never touches your login.
- `teaching/` printable teaching pages and PDFs.

Card data from [Scryfall](https://scryfall.com). Magic: The Gathering is © Wizards of the Coast; this is unofficial fan content.

Problems or ideas: open an issue.
