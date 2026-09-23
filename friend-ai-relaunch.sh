#!/bin/bash
set -e
# The checkout this script sits in, whoever it belongs to and wherever it
# lives -- everything below is relative to it.
cd "$(dirname "$(readlink -f "$0")")"

# The self-chat JID and the owner's name live in .env (gitignored); the
# roster of watched chats lives in friends.json, not here.
set -a
. ./.env
set +a

for pid in $(pgrep -f "python3 friend_ai_watcher.py" 2>/dev/null); do
  kill "$pid" 2>/dev/null || true
done

sleep 1
# Through the same wrapper systemd uses, so a hand relaunch and a
# service start end up on the same credential.
exec ./systemd/with-claude-token python3 friend_ai_watcher.py
