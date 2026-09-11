#!/bin/bash
set -e
BRIDGE_DIR="/home/user/whatsapp-mcp/whatsapp-bridge"
cd "$BRIDGE_DIR"

for pid in $(ls /proc | grep -E '^[0-9]+$'); do
  [ "$pid" = "$$" ] && continue
  if [ "$(readlink -f "/proc/$pid/cwd" 2>/dev/null)" = "$BRIDGE_DIR" ]; then
    kill "$pid" 2>/dev/null || true
  fi
done

sleep 1
exec go run main.go
