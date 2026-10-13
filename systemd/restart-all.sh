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
#
# try-restart alone never revives the unit whose failure called this script:
# a failed unit is not running, so try-restart skips it, and it stayed down
# (direct-session after an OOM kill, 2026-10-13). A deliberately stopped unit
# is "inactive", not "failed", so restarting the failed ones -- live units
# only, never a retired one -- keeps the rule above intact.
failed=()
while read -r unit; do
  if /usr/bin/systemctl --user is-failed --quiet "$unit"; then
    failed+=("$unit")
  fi
done < <("$SRC_DIR/watcher-units.sh" --live)

/usr/bin/systemctl --user restart whatsapp-mcp.service
/usr/bin/systemctl --user try-restart "${watchers[@]}"
if [ "${#failed[@]}" -gt 0 ]; then
  /usr/bin/systemctl --user reset-failed "${failed[@]}"
  exec /usr/bin/systemctl --user restart "${failed[@]}"
fi
