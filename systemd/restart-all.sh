#!/bin/bash
# Restart the bridge and every watcher together, in dependency order.
#
# Called by whatsapp-restart-all.service on any unit's OnFailure=. A unit file
# cannot glob, so the watcher list comes from watcher-units.sh instead of being
# spelled out here -- see the note there.
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mapfile -t watchers < <("$SRC_DIR/watcher-units.sh")

exec /usr/bin/systemctl --user restart whatsapp-mcp.service "${watchers[@]}"
