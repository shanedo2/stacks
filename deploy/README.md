> **2026-11-17: this Docker compose design was never started and is superseded.** What runs: `mtg-scanlog.service` (user unit, :8470) and, for Stacks guests, `systemd/stacks-tailnet.service` + `systemd/tailscaled-stacks.service` (system units, installed). Drafts not installed: `systemd/stacks-public.service`, `systemd/cloudflared-stacks.service`. Command the `stacks` machine only with `scripts/stacks_ts.sh`; never funnel. See `docs/stacks-tailnet-door-2026-11-17.md` `[checked 2026-11-17 — systemctl is-active / is-enabled, md5sum]`. The steps below are history.

# deploy

1. `tailscale.env` (mode 600, gitignored): `TS_AUTHKEY=tskey-auth-…` — tagged `tag:mtg-overlord`, reusable, **non-ephemeral**. Key itself lives in 1Password.
2. Admin console: HTTPS certificates + MagicDNS on. ACL: `{"action":"accept","src":["autogroup:shared"],"dst":["tag:mtg-overlord:443"]}`.
3. `OVERLORD_OWNER=<your tailscale login>` in the shell or a `.env` beside this file, so only you can delete games.
4. `docker compose -f deploy/docker-compose.yml up -d --build` from the repo root. App: `https://mtg-overlord.<tailnet>.ts.net`.
5. ⚠ sudo (Shane): `DOCKER-USER` iptables rule dropping traffic from this stack's bridge subnet to `100.64.0.10` and the LAN, before the first guest.

Undo: `docker compose -f deploy/docker-compose.yml down` (keeps `ts-state/` and `../data/`; delete those to fully remove).
