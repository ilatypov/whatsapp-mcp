#!/bin/bash
set -e
cd /home/user/whatsapp-mcp

for pid in $(pgrep -f "python3 family_ai_watcher.py" 2>/dev/null); do
  kill "$pid" 2>/dev/null || true
done

sleep 1
exec python3 family_ai_watcher.py
