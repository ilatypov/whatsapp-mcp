#!/bin/bash
set -e
# This script's own directory, so the checkout can live anywhere.
BRIDGE_DIR="$(dirname "$(readlink -f "$0")")"
cd "$BRIDGE_DIR"

for pid in $(ls /proc | grep -E '^[0-9]+$'); do
  [ "$pid" = "$$" ] && continue
  if [ "$(readlink -f "/proc/$pid/cwd" 2>/dev/null)" = "$BRIDGE_DIR" ]; then
    kill "$pid" 2>/dev/null || true
  fi
done

sleep 1
exec go run main.go
