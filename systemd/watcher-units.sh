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
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

for unit in "$SRC_DIR"/*.service; do
  [ -e "$unit" ] || continue
  if grep -qx 'PartOf=whatsapp-mcp.service' "$unit"; then
    basename "$unit"
  fi
done | sort
