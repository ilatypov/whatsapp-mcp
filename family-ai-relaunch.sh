#!/bin/bash
set -e
cd /home/user/whatsapp-mcp

# Chat JIDs live in .env (gitignored), not in the tracked source.
set -a
. ./.env
set +a

for pid in $(pgrep -f "python3 family_ai_watcher.py" 2>/dev/null); do
  kill "$pid" 2>/dev/null || true
done

sleep 1
exec python3 family_ai_watcher.py
