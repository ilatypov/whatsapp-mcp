#!/bin/bash
# Restart the bridge and every watcher together, in dependency order.
#
# Called by whatsapp-restart-all.service on any unit's OnFailure=. A unit file
# cannot glob, so the watcher list comes from watcher-units.sh instead of being
# spelled out here -- see the note there.
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mapfile -t watchers < <("$SRC_DIR/watcher-units.sh")

# The bridge is restarted outright; the watchers get try-restart, so one that
# is deliberately stopped stays stopped instead of being revived by an
# unrelated failure elsewhere. PartOf= already propagates the bridge's restart
# to whichever watchers are actually running.
/usr/bin/systemctl --user restart whatsapp-mcp.service
exec /usr/bin/systemctl --user try-restart "${watchers[@]}"
