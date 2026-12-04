#!/bin/sh
# The ONLY way to give commands to the "stacks" Tailscale machine (tailscaled-stacks.service).
# A bare `tailscale ...` acts on korok's own machine and its live routes; this always names the stacks daemon's socket.
# The socket path is fixed here and cannot be overridden. `funnel` is refused. This script does not judge other
# subcommands (up --ssh, serve --tcp ...): what the machine can reach is limited by its unit's sandbox and the tailnet policy.
# Usage: scripts/stacks_ts.sh status | up --hostname=stacks --advertise-tags=tag:stacks | serve status
#        sudo scripts/stacks_ts.sh serve --bg unix:/run/stacks-ts/stacks.sock     (Tailscale lets only root serve a unix socket)
SOCK=/var/lib/tailscaled-stacks/tailscaled.sock
for a in "$@"; do
  case "$a" in funnel) echo "refused: Stacks is never put on the public internet with funnel" >&2; exit 2 ;; -socket|-socket=*|--socket|--socket=*) echo "refused: the socket is fixed" >&2; exit 2 ;; esac
done
[ -S "$SOCK" ] || { echo "the stacks daemon is not running, or you cannot open its folder (no $SOCK)" >&2; exit 1; }
exec /usr/bin/tailscale --socket="$SOCK" "$@"
