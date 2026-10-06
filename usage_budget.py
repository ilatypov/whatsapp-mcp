"""How much of the account's rate windows any one chat is allowed to eat.

Reading a friend's attachments is worth real tokens. A photo or a PDF goes
through a throwaway `claude -p` with Read access (wa_watcher_common.
describe_media), and even a trivial one of those costs a few cents of cache
creation before it has looked at anything. One chat that turns into a photo
album can therefore spend the five-hour window on pictures and leave the
self-chat -- the one the owner is actually typing in -- refused.

So the work is allowed, and bounded per chat instead of switched off:

  A chat may account for about a fifth of the five-hour window and a tenth
  of the week. Past that its *optional* media stops being described -- the
  attachment still shows up in the prompt as a path and a type, just without
  a sentence saying what is in it.

  The attachment on the message actually being answered is not optional. A
  reply that talks about a photo it was not allowed to look at is worse than
  a slow one, so that read keeps going until the chat is well past the cap
  (ESSENTIAL_HEADROOM) rather than stopping at it.

  Voice notes are never gated. Whisper runs locally in its own venv and
  spends no account budget at all -- only CPU -- so a transcript is free in
  the currency this module counts.

Attribution is an estimate and is meant to be read as one. Claude Code hands
out one aggregate utilization per window for the whole account and no
breakdown, so a chat's share is taken as its share of the spend this stack
has ledgered, scaled by that utilization. Spend from a terminal session the
watchers never saw is in the utilization but not in the ledger, which makes
the estimate run high -- it errs toward stopping optional work early, which
is the right direction to be wrong in.
"""

import errno
import fcntl
import json
import os
import time

# Beside this file, wherever the checkout lives. Not imported from
# wa_watcher_common: that module imports this one, and the ledger is meant to
# be usable on its own.
STATE_PATH = os.environ.get("WHATSAPP_USAGE_BUDGET_FILE") or os.path.join(
    os.path.dirname(os.path.realpath(__file__)), "usage_budget.json")

FIVE_HOUR = 5 * 3600
SEVEN_DAY = 7 * 86400
WINDOWS = (("five_hour", FIVE_HOUR), ("seven_day", SEVEN_DAY))


def _env_float(name, default):
    try:
        return float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


# The caps themselves, as a fraction of each window.
CHAT_FIVE_HOUR_CAP = _env_float("WHATSAPP_CHAT_FIVE_HOUR_CAP", 0.20)
CHAT_SEVEN_DAY_CAP = _env_float("WHATSAPP_CHAT_SEVEN_DAY_CAP", 0.10)
CAPS = {"five_hour": CHAT_FIVE_HOUR_CAP, "seven_day": CHAT_SEVEN_DAY_CAP}

# How far past its cap a chat may go for media on the message being answered.
ESSENTIAL_HEADROOM = _env_float("WHATSAPP_CHAT_ESSENTIAL_HEADROOM", 2.0)

# A utilization reading older than this is not used. The windows roll, so a
# stale number describes an account that no longer exists; better to fall
# back to the plain cost backstop than to gate on last night's figure.
UTILIZATION_MAX_AGE = _env_float("WHATSAPP_UTILIZATION_MAX_AGE", 2 * 3600)

# The backstop, in dollars, for when no utilization reading is available at
# all -- a fresh install, or every watcher so far having run one-shot turns
# that never carried a rate_limit_event. Without it the gate would be a
# no-op exactly when nothing is known, which is the wrong default.
CHAT_COST_CEILING = {
    "five_hour": _env_float("WHATSAPP_CHAT_COST_5H", 2.00),
    "seven_day": _env_float("WHATSAPP_CHAT_COST_7D", 10.00),
}

# Ledger entries older than the longest window are dead weight; drop them on
# write rather than growing a file nobody prunes.
_MAX_AGE = SEVEN_DAY


def _empty():
    return {"entries": [], "windows": {}, "observed_at": 0}


def _window_dict(windows, key):
    """One window's stored reading, old or new shape.

    Before resetsAt was tracked, a window was a bare float. A file written
    by a not-yet-restarted watcher can still hold that shape, so both are
    read here rather than treating the old one as corrupt.
    """
    window = (windows or {}).get(key)
    if isinstance(window, (int, float)):
        return {"utilization": float(window)}
    return window or {}


def _read(path=None):
    try:
        with open(path or STATE_PATH) as f:
            state = json.load(f)
    except (OSError, ValueError):
        return _empty()
    if not isinstance(state, dict):
        return _empty()
    base = _empty()
    base.update(state)
    if not isinstance(base.get("entries"), list):
        base["entries"] = []
    return base


def _update(mutate, path=None):
    """Read-modify-write the ledger under a lock.

    Two watchers and a briefing builder all write this file, and an entry
    lost to a race is a chat billed for less than it spent -- so the whole
    cycle is taken under one flock rather than hoping the writes interleave
    kindly. A lock we cannot take at all is not worth failing a reply over:
    the accounting degrades, the conversation does not.
    """
    path = path or STATE_PATH
    lock_path = path + ".lock"
    lock = None
    try:
        lock = open(lock_path, "a+")
        fcntl.flock(lock, fcntl.LOCK_EX)
    except OSError:
        if lock:
            lock.close()
        lock = None
    try:
        state = _read(path)
        result = mutate(state)
        cutoff = time.time() - _MAX_AGE
        state["entries"] = [e for e in state["entries"]
                            if isinstance(e, dict) and e.get("ts", 0) >= cutoff]
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, path)
        return result
    except OSError as e:
        if e.errno not in (errno.ENOSPC, errno.EACCES, errno.EROFS):
            raise
        return None
    finally:
        if lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_UN)
            finally:
                lock.close()


def note_windows(info, path=None):
    """Remember the account utilization carried by a `rate_limit_event`.

    Only the stream-json watchers ever see one of these; a one-shot
    `claude -p --output-format json` turn does not report rate limits at
    all. So the friend watcher, which is the thing being gated, is reading a
    number some other watcher wrote down -- which is fine, because the
    windows it describes are the account's, not any one watcher's.
    """
    if not isinstance(info, dict):
        return
    windows = info.get("unifiedWindows") or {}
    keep = {}
    for key, _secs in WINDOWS:
        window = windows.get(key) or {}
        used = window.get("utilization")
        if isinstance(used, (int, float)):
            entry = {"utilization": float(used)}
            resets_at = window.get("resetsAt")
            if isinstance(resets_at, (int, float)):
                entry["resets_at"] = float(resets_at)
            keep[key] = entry
    if not keep:
        return

    def mutate(state):
        state["windows"] = keep
        state["observed_at"] = time.time()

    _update(mutate, path)


def window_reading(key="five_hour", path=None, now=None):
    """The raw utilization and reset time for one window, account-wide.

    Unlike `estimate`, this is not scaled by any chat's share of the
    ledger -- it is the number `rate_limit_note` itself would print, for a
    caller that needs the account's own standing rather than one chat's
    slice of it. `utilization` is None when the reading is missing or
    older than UTILIZATION_MAX_AGE; `utilization_raw` is the same number
    with no age gate at all, and `resets_at` is returned regardless of
    staleness, since "this window already rolled over" is exactly the
    thing a stale reading can still tell you -- and inside a window whose
    reset time has not arrived, an old utilization is a floor rather than
    a guess, because utilization within one window only ever climbs.
    """
    now = time.time() if now is None else now
    state = _read(path)
    observed_at = state.get("observed_at") or 0
    fresh = (now - observed_at) <= UTILIZATION_MAX_AGE
    window = _window_dict(state.get("windows"), key)
    used = window.get("utilization")
    numeric = float(used) if isinstance(used, (int, float)) else None
    return {
        "utilization": numeric if fresh else None,
        "utilization_raw": numeric,
        "resets_at": window.get("resets_at"),
        "observed_at": observed_at,
        "fresh": fresh,
    }


def record(chat_key, cost, kind="turn", path=None, now=None):
    """Ledger one metered call against the chat that caused it.

    `cost` is the `total_cost_usd` a turn reports. It is not what the
    subscription is billed -- there is no bill -- but it is the only
    per-call number on the wire that is proportional to what the windows
    actually measure, which is all a share needs it to be.
    """
    if not chat_key or not isinstance(cost, (int, float)) or cost <= 0:
        return

    def mutate(state):
        state["entries"].append({
            "ts": float(now if now is not None else time.time()),
            "chat": str(chat_key),
            "kind": kind,
            "cost": float(cost),
        })

    _update(mutate, path)


def estimate(chat_key, path=None, now=None):
    """This chat's estimated share of each window, plus what it has spent.

    Returns {window: {"share", "used", "total", "estimate", "cap"}}, where
    `estimate` is the fraction of that window attributed to the chat, or
    None when no utilization reading is fresh enough to scale by.
    """
    now = time.time() if now is None else now
    state = _read(path)
    observed_at = state.get("observed_at") or 0
    windows = state.get("windows") or {}
    fresh = (now - observed_at) <= UTILIZATION_MAX_AGE

    out = {}
    for key, secs in WINDOWS:
        cutoff = now - secs
        used = total = 0.0
        for entry in state["entries"]:
            if not isinstance(entry, dict) or entry.get("ts", 0) < cutoff:
                continue
            cost = entry.get("cost") or 0
            total += cost
            if entry.get("chat") == str(chat_key):
                used += cost
        share = (used / total) if total > 0 else 0.0
        utilization = _window_dict(windows, key).get("utilization") if fresh else None
        out[key] = {
            "share": share,
            "used": used,
            "total": total,
            "cap": CAPS[key],
            "estimate": (utilization * share
                         if isinstance(utilization, (int, float)) else None),
        }
    return out


def may_spend(chat_key, essential=False, path=None, now=None):
    """Whether `chat_key` may pay for another metered call right now.

    Returns (allowed, reason) -- the reason is for the log, so a skipped
    description can be told apart from a failed one when somebody asks why
    a reply did not mention the photo.
    """
    if not chat_key:
        return True, ""
    headroom = ESSENTIAL_HEADROOM if essential else 1.0
    # One read for both windows: this is called on the path to every
    # attachment, and the ledger is a file two watchers are writing.
    windows = estimate(chat_key, path=path, now=now)
    for key, _secs in WINDOWS:
        window = windows[key]
        limit = window["cap"] * headroom
        est = window["estimate"]
        if est is not None:
            if est > limit:
                return False, (f"{key}: about {est * 100:.0f}% of the window is "
                               f"this chat, over its {limit * 100:.0f}% share")
        elif window["used"] > CHAT_COST_CEILING[key] * headroom:
            # No utilization to scale by, so fall back to raw spend.
            return False, (f"{key}: ${window['used']:.2f} spent on this chat with "
                           f"no utilization reading, over the "
                           f"${CHAT_COST_CEILING[key] * headroom:.2f} backstop")
    return True, ""


def summary(chat_key, path=None, now=None):
    """One log line about where a chat stands. None when nothing is known."""
    windows = estimate(chat_key, path=path, now=now)
    parts = []
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        window = windows[key]
        if window["estimate"] is not None:
            parts.append(f"{label} ~{window['estimate'] * 100:.0f}% "
                         f"of {window['cap'] * 100:.0f}% (${window['used']:.2f})")
        elif window["used"]:
            parts.append(f"{label} ${window['used']:.2f}")
    return " · ".join(parts) or None
