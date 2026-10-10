#!/bin/bash
# Print the watcher units shipped in this directory, one per line.
#
# Which watchers exist is a per-deployment choice: this repo's base carries
# the direct self-chat watcher, and a fork can drop another .service in here
# without touching the installer, the log window or the restart-all unit.
# Rather than repeat a list in each of those, they ask here.
#
# The marker is PartOf=whatsapp-mcp.service, which is what actually makes a
# unit a watcher: it lives and dies with the bridge. The bridge itself does
# not carry the marker, so it cannot match its own dependents.
#
# With --live, a watcher whose unit carries a `# retired` line is left out.
# Retirement is repo intent, not machine state: a unit that is merely stopped
# is a watcher having a bad day and still wants its log pane, whereas a retired
# one should not be enabled by the installer or watched for output at all. It
# stays in the plain listing, because restart-all uses try-restart and a
# retired unit someone started by hand still needs the new credential.
set -euo pipefail

live_only=
case "${1:-}" in
  --live) live_only=1 ;;
  '') ;;
  *) echo "usage: $(basename "$0") [--live]" >&2; exit 2 ;;
esac

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

for unit in "$SRC_DIR"/*.service; do
  [ -e "$unit" ] || continue
  grep -qx 'PartOf=whatsapp-mcp.service' "$unit" || continue
  if [ -n "$live_only" ] && grep -qx '# retired' "$unit"; then
    continue
  fi
  basename "$unit"
done | sort
