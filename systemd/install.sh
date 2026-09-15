#!/bin/bash
# Install the WhatsApp user services.
#
# Symlinks the units into ~/.config/systemd/user rather than copying them, so
# edits made here are what systemd actually runs and stay under version
# control -- the same arrangement the units' %h paths assume.
set -euo pipefail

UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Whatever is in the directory, so adding a watcher is one file and no edit
# here. The watcher subset is discovered the same way -- see watcher-units.sh.
UNITS=()
for u in "$SRC_DIR"/*.service "$SRC_DIR"/*.timer; do
  [ -e "$u" ] && UNITS+=("$(basename "$u")")
done
mapfile -t WATCHERS < <("$SRC_DIR/watcher-units.sh")

if [ ! -f "$SRC_DIR/../.env" ]; then
  echo "error: $SRC_DIR/../.env is missing -- copy .env.example to .env and" >&2
  echo "       fill in the chat JIDs before installing." >&2
  exit 1
fi

mkdir -p "$UNIT_DIR"
for u in "${UNITS[@]}"; do
  ln -sfn "$SRC_DIR/$u" "$UNIT_DIR/$u"
  echo "linked $u"
done

systemctl --user daemon-reload
# Only the bridge is enabled: the watchers are PartOf= it, so they start,
# stop and restart along with it.
systemctl --user enable whatsapp-mcp.service "${WATCHERS[@]}" whatsapp-logs.service
# The timer, not the service it triggers: enabling a oneshot service would run
# it at boot and never again, which is the opposite of what it is for.
systemctl --user enable whatsapp-auth-check.timer transit-gtfs.timer via-rail.timer

echo
echo "Installed. Start (or restart) them all with:"
echo "    systemctl --user restart whatsapp-mcp.service"
