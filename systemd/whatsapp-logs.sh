#!/bin/bash
# Create the tmux window that tails the WhatsApp services, one pane each.
#
# The bridge and both watchers run as systemd units, so their output goes to
# the journal and nothing appears in tmux by default. This puts a live tail
# back in the shared "services" session, the same way weechat.sh gives weechat
# its own window -- and it survives a reboot, which a hand-made pane does not.
#
# One pane per unit rather than a single merged tail: the bridge is far
# chattier than either watcher, so interleaved it buries them, and the whole
# point of looking is usually to see whether a watcher reacted to what the
# bridge just received.
set -euo pipefail

SESSION=services
WINDOW=whatsapp
# Bridge first: it is the one the watchers depend on, so it reads top-down.
# The watchers are discovered, not listed -- see watcher-units.sh. --live, so a
# retired watcher does not keep a pane tailing a journal that will never move.
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mapfile -t UNITS < <(echo whatsapp-mcp.service; "$SRC_DIR/watcher-units.sh" --live)

tail_cmd() { echo "journalctl --user -u $1 -f -n 200"; }

panes_now() {
  tmux list-panes -t "$SESSION:$WINDOW" -F x 2>/dev/null | wc -l
}

# Idempotent, and self-healing: an intact window is left alone, but one that
# lost a pane (a journalctl killed, a split closed by hand) is rebuilt rather
# than left half-populated, since a missing pane is invisible until the moment
# you need the log it was showing.
if tmux list-windows -t "$SESSION" -F '#{window_name}' 2>/dev/null | grep -qx "$WINDOW"; then
  if [ "$(panes_now)" -eq "${#UNITS[@]}" ]; then
    echo "tmux window $SESSION:$WINDOW already has ${#UNITS[@]} pane(s)"
    exit 0
  fi
  echo "tmux window $SESSION:$WINDOW has $(panes_now) pane(s), rebuilding"
  tmux kill-window -t "$SESSION:$WINDOW"
fi

# Label the panes, so which log is which does not depend on recognising the
# output. Needs pane-border-status, which is off by default.
tmux set-option -w -t "$SESSION:$WINDOW" pane-border-status top 2>/dev/null || true

# Panes are tracked by pane id (%N), never by index. split-window renumbers
# indices by screen position, so the second unit's pane becomes index 1 and
# pushes the first split down -- titling by index afterwards silently swaps
# the labels, which is worse than no labels at all.
#
# -d so creating the window does not steal focus from whatever is attached.
pane=$(tmux new-window -d -P -F '#{pane_id}' -t "$SESSION" -n "$WINDOW" \
       "$(tail_cmd "${UNITS[0]}")")
tmux select-pane -t "$pane" -T "${UNITS[0]%.service}"

for u in "${UNITS[@]:1}"; do
  # Split the pane just created, so panes read top-down in UNITS order.
  pane=$(tmux split-window -d -P -F '#{pane_id}' -t "$pane" "$(tail_cmd "$u")")
  tmux select-pane -t "$pane" -T "${u%.service}"
  # Re-even after each split: successive splits halve the pane they land in,
  # so without this the last unit gets a sliver.
  tmux select-layout -t "$SESSION:$WINDOW" even-vertical >/dev/null
done

echo "created tmux window $SESSION:$WINDOW with ${#UNITS[@]} pane(s)"
