#!/bin/bash
# Block until the bridge is accepting connections on its REST port.
#
# The watchers are ordered After= the bridge, but the bridge is Type=simple:
# systemd considers it started the moment the process is spawned, well before
# whatsmeow has connected and the HTTP listener is up. Without this wait the
# watchers race it, fail to register their wake webhooks, and quietly fall
# back to plain polling for the rest of their lifetime.
set -u
HOST=127.0.0.1
PORT=8080
for _ in $(seq 1 120); do
  if (exec 3<>"/dev/tcp/$HOST/$PORT") 2>/dev/null; then
    exec 3>&-
    exit 0
  fi
  sleep 0.5
done
echo "bridge did not start listening on $HOST:$PORT within 60s" >&2
exit 1
