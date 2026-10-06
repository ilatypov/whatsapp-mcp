"""Keep the direct chat on Opus except when the account's 5h window is hot.

Opus is the standing choice for this chat; Sonnet exists only to keep
answering through a window the owner is about to be locked out of
entirely. The switch is tied to two account-wide facts, both read from the
ledger `usage_budget.py` already keeps (written by whichever watcher last
saw a stream-json `rate_limit_event` -- this module never calls the API
itself):

  Cross WHATSAPP_MODEL_GUARD_THRESHOLD of the five-hour window -> Sonnet.
  Reach that window's own resetsAt -> Opus, unconditionally.

The second rule outranks the first on purpose. A dip in utilization before
resetsAt does not mean the window is calm, it can spike back within the
same five hours, so only the window actually rolling over is trusted to
mean "safe to go back". That also makes the revert independent of anything
periodic running: resetsAt is a wall-clock fact from the last reading, so
the first turn after that instant is already back on Opus.

The decision is taken when a turn builds its `claude -p` argv, which is the
only moment it can be taken without cost: a turn in flight keeps the model
it started with, and the switch lands between conversations by
construction. Nothing is written and no service is restarted -- an earlier
draft of this flipped WHATSAPP_DIRECT_MODEL in .env from a five-minute
timer and reloaded the unit, which meant restarting the process that was
answering a message in order to change which model answered the next one.
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import usage_budget  # noqa: E402

ENV_VAR = "WHATSAPP_DIRECT_MODEL"
BASE_MODEL = "opus"
HOT_MODEL = "sonnet"
THRESHOLD = float(os.environ.get("WHATSAPP_MODEL_GUARD_THRESHOLD", "0.90"))


def decide(reading, now):
    """BASE_MODEL, HOT_MODEL, or None (not enough known to act)."""
    resets_at = reading.get("resets_at")
    if isinstance(resets_at, (int, float)):
        if now >= resets_at:
            return BASE_MODEL
        # Still inside the window the reading describes, so its age does not
        # matter: utilization only climbs until the reset, and the quiet
        # hour that made the reading stale is also the hour in which nothing
        # was spent. Using the age-gated field here would drop a 95% reading
        # and answer the next question on Opus, which is the one turn the
        # switch exists for.
        utilization = reading.get("utilization_raw")
    else:
        utilization = reading.get("utilization")
    if utilization is None:
        return None
    return HOT_MODEL if utilization >= THRESHOLD else BASE_MODEL


def model_for(base_model, now=None, path=None):
    """Which model a turn starting now should use, given the configured one.

    Only the hot verdict overrides: `base_model` is whatever the chat is
    pinned to (ENV_VAR, possibly empty for the CLI's own default), and a
    calm or unreadable window leaves that exactly as it is rather than
    asserting BASE_MODEL over a deliberate setting.
    """
    now = time.time() if now is None else now
    reading = usage_budget.window_reading("five_hour", path=path, now=now)
    return HOT_MODEL if decide(reading, now) == HOT_MODEL else base_model


def main():
    """Print what a turn starting now would be given, and why."""
    now = time.time()
    reading = usage_budget.window_reading("five_hour", now=now)
    resets_at = reading.get("resets_at")
    print(f"utilization={reading.get('utilization_raw')} "
          f"threshold={THRESHOLD} "
          f"observed={time.strftime('%H:%M:%S', time.localtime(reading.get('observed_at') or 0))} "
          f"resets={time.strftime('%H:%M:%S', time.localtime(resets_at)) if resets_at else '?'}")
    base = os.environ.get(ENV_VAR, "").strip() or BASE_MODEL
    print(f"verdict={decide(reading, now)} -> {model_for(base, now=now)}")


if __name__ == "__main__":
    main()
