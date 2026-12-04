# DECISIONS — mtg-overlord

## 2026-09-21 — design, from the review
- Version 1 (elsewhere, before this repo) stalled on webcam card recognition. **Webcam is parked**; search box first.
- PWA not native. Docker + Tailscale sidecar as own node; node sharing for guests; never Funnel.
- Local judge: FTS5 + existing llama-server via socat unix socket. No second model (RAM: llama-server needs ~35 GiB, box has 62). No paid APIs. Web search = build-time only (Shane).
- Judge fires even when Reader is mid-batch, one at a time (Shane).
- Event log: deltas; compensating-event undo; v1 online-only with optimistic queue; SSE not WebSocket.
- Dead end confirmed before writing code: `extra_hosts: host.docker.internal:host-gateway` → `172.17.0.1`, cannot reach `127.0.0.1:8080` with `route_localnet=0` [checked 2026-09-21 — sysctl, docker network inspect].
- Open: can a shared-node guest resolve `mtg-overlord.<tailnet>.ts.net`? Test with one guest before promising the pod. iOS installed-PWA microphone unverified; spike before stage 6. Whisper in a container needs libs/GPU passthrough; decide at stage 6.
- No past games to backfill.
- Open (stage 4): `_login()` trusts the `Tailscale-User-Login` header from any request. Safe only because uvicorn binds `127.0.0.1` inside the sidecar netns and `serve` is the only path in. Verify serve strips a client-supplied copy; the dev run on the tailnet IP has no auth at all.
- Timer: stage 2 shipped a game-elapsed timer, not per-turn. Per-turn durations are derivable from `turn_pass` `received_at`, so no schema change needed when stage 5 wants them.

## 2026-10-24 — stage 3: judge and voice (Shane, in MTG · Overlord)
- Audio before video. Voice comes forward into stage 3 (was stage 6).
- Design: the phone tracks the game (a tap passes the turn, so whose turn it is is never guessed); each phone has a hold-to-talk button (the holder is the speaker; nothing is recorded otherwise); speech becomes a proposed event shown as a chip and applied only on a tap; "Judge, …" routes to the judge. Mic-only was rejected: crosstalk, no speaker identity, table talk vs plays, always-on capture of guests.
- Order: typed judge first, then the iPhone mic spike (needs https, so a tailnet-only `tailscale serve` address, Shane's 🔐❓), then voice → events with plain grammar first.
- Phones at the table: iPhone. Installed-PWA mic on iOS is the main unknown.
- Judge retrieval: deterministic (typed rule numbers, CR headings, glossary terms, a small synonym map, card names incl. the part before the comma), then FTS5 bm25. One-word glossary terms bring only their own entry (otherwise "Damage" pulled all of 120). A one-word card name must be Capitalised, and quoted if it is also a rules word ("Fight").
- Judge does not take Reader's flock (per 2026-09-21); one judge call at a time, 5 s wait, then retrieval only.
- Tried and not adopted: a "read Oracle literally / opponent never affects its controller" prompt line (Nekusar answer still wrong) and per-request `enable_thinking` (over 200 s with Reader busy; too slow for a table). Measure with an answer key before changing the model call.

## 2026-11-17 — Stacks requests (Shane: "request cards from others we've shared this with … and vice versa")
- Requests live in a `requests` table in `people.sqlite` (they name two accounts by login, and logins stay in that file). One request = one printing in one finish, with the card's name and set copied in. Notification is a count on the Requests button; no email or push. The person asked answers (accepted / declined / done); the asker may cancel. Whoever runs Stacks can list all requests, not answer them. A removed account's requests are deleted. Write-up: `docs/stacks-requests-2026-11-17.md`.

## 2026-11-17 — Stacks guest door: tailnet machine, not Docker or Cloudflare
- Chosen: a second tailscaled as its own machine `stacks` with a unix-socket app copy; Stacks only; one wrapper script commands it; never funnel. Write-up `docs/stacks-tailnet-door-2026-11-17.md`.
- Dead end: the Docker sidecar `mtg-overlord` (2026-09-21 design) was never brought up; it needs a root firewall rule and would put the table and judge in front of guests. Superseded, files kept [checked 2026-11-17 — git log, `ls deploy`].
- Not adopted: the Cloudflare pair (`stacks-public`, `cloudflared-stacks`), drafted and left uninstalled [checked 2026-11-17 — systemctl is-active: not-found].
- Dead end: `sudo` is required for `serve` to a unix socket (Tailscale allows root only); never run in DEV.
- Dead end: `autogroup:shared` alone as the grant source also covers people shared into other machines; the grant names Shane plus the shared group on `tag:stacks:443` only (per the state sheet; policy not re-read here).
- Not run: the second-account test (Shane skipped it).
