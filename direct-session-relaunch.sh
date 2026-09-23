#!/bin/bash
set -e
# The checkout this script sits in, whoever it belongs to and wherever it
# lives -- everything below is relative to it.
cd "$(dirname "$(readlink -f "$0")")"

# Chat JIDs live in .env (gitignored), not in the tracked source.
set -a
. ./.env
set +a

for pid in $(pgrep -f "python3 direct_session_watcher.py" 2>/dev/null); do
  kill "$pid" 2>/dev/null || true
done

sleep 1
# Through the same wrapper systemd uses, so a hand relaunch and a
# service start end up on the same credential.
exec ./systemd/with-claude-token python3 direct_session_watcher.py
