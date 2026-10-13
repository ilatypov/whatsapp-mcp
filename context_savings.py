"""What ":clear" saves: the carried history's cost, in points of each window.

The direct watcher re-sends its plain-text history at the top of every turn
(direct_session_watcher.format_history_for_prompt). A fresh `claude -p` per
turn means that block never hits the prompt cache across turns -- the user
message it sits in is new each time -- so every turn writes it to the cache
once and then reads it back on each further API call inside the turn. Until
the history would have been summarized anyway (SUMMARY_TURNS), dropping it
saves that on every turn still to come.

Everything is measured in Opus-input-equivalent tokens ("units") rather than
dollars: the windows are not billed, and the price ratios between cache
writes, reads and output are stable where the list prices are not. A unit
is turned into window points by what this machine's own transcripts spent
since each window opened, against the utilization the account last reported
(usage_budget). Spend from elsewhere -- claude.ai, another machine -- is in
the utilization but not in the transcripts, which makes a unit look dearer
than it is and the saving run high; the reply says so by calling it an
estimate.

The negative side is re-exploration: a message that continues something the
history held now has to rediscover it with tool calls. Its likelihood comes
from the history itself, split into subjects by vocabulary overlap -- the
longer subjects run, the likelier the next message continues the current
one, and the more often old subjects came back, the likelier one will again.

The cross-check prices one median subject and multiplies by the number of
subjects. It agrees with the main figure when subjects are of similar size
and falls below it when one big subject dominates the history.
"""

import glob
import json
import math
import os
import re
import statistics
import time
from datetime import datetime

import usage_budget
from wa_watcher_common import local_tz

PROJECTS_ROOT = os.path.expanduser("~/.claude/projects")
# The first words of a direct turn's prompt -- format_history_for_prompt's
# header. A turn with no history yet starts otherwise and is not counted,
# which only loses the turns that carried nothing to save.
DIRECT_MARK = "Earlier turns in this conversation, carried forward"
INTENSITY_SECONDS = 30 * 60
CHARS_PER_TOKEN = 4.0

# Relative to an uncached input token on the same model.
W_INPUT = 1.0
W_WRITE_5M = 1.25
W_WRITE_1H = 2.0
W_READ = 0.1
W_OUTPUT = 5.0
# Relative to Opus, by family. An assumption, overridable, and only used to
# fold turns the model guard sent to Sonnet into the same unit.
MODEL_WEIGHT = {
    "opus": float(os.environ.get("WHATSAPP_PRICE_OPUS", "1.0")),
    "sonnet": float(os.environ.get("WHATSAPP_PRICE_SONNET", "0.6")),
    "haiku": float(os.environ.get("WHATSAPP_PRICE_HAIKU", "0.2")),
}

STOPWORDS = set("""
about after again also been before being both could does done each even from
have here into just like make more most much must need only other over said
same should since some such than that their them then there these they this
those through very want were what when where which while will with would your
yours you're it's don't i'm i've that's there's isn't didn't doesn't can't
message messages reply chat turn turns file files
""".split())
SUBJECT_JACCARD = 0.08


def model_weight(model):
    model = (model or "").lower()
    for family, weight in MODEL_WEIGHT.items():
        if family in model:
            return weight
    return 1.0


def usage_units(usage, model=None):
    """One API call's usage in Opus-input-equivalent tokens."""
    usage = usage or {}
    split = usage.get("cache_creation") or {}
    w1h = split.get("ephemeral_1h_input_tokens")
    w5m = split.get("ephemeral_5m_input_tokens")
    if w1h is None and w5m is None:
        w5m, w1h = usage.get("cache_creation_input_tokens") or 0, 0
    units = ((usage.get("input_tokens") or 0) * W_INPUT
             + (w5m or 0) * W_WRITE_5M + (w1h or 0) * W_WRITE_1H
             + (usage.get("cache_read_input_tokens") or 0) * W_READ
             + (usage.get("output_tokens") or 0) * W_OUTPUT)
    return units * model_weight(model)


def _ts(text):
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def _first_user_text(entry):
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    return " ".join(part.get("text", "") for part in content or ()
                    if isinstance(part, dict))


def scan_transcripts(since, root=PROJECTS_ROOT, direct_dir=None):
    """(spend, turns): units spent per assistant call since `since`, and one
    record per direct turn.

    `spend` is [(ts, units)] for every API call in every transcript on this
    machine, subagents included, deduplicated by message id -- a streamed
    message is written several times with the same usage. `turns` are the
    top-level transcripts in the watcher's own project directory whose
    first prompt is a direct turn's: {ts, calls, units, write_share}.
    """
    spend, turns = [], []
    paths = glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True)
    for path in paths:
        try:
            if os.path.getmtime(path) < since:
                continue
            handle = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        top = direct_dir and os.path.dirname(path) == direct_dir
        seen, first_user, start = set(), None, None
        calls = units = 0.0
        with handle:
            for line in handle:
                if first_user is None and top and '"user"' in line:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        entry = {}
                    if entry.get("type") == "user":
                        first_user = _first_user_text(entry)
                        start = _ts(entry.get("timestamp"))
                if '"usage"' not in line or '"assistant"' not in line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                message = entry.get("message") or {}
                key = message.get("id") or entry.get("uuid")
                if entry.get("type") != "assistant" or key in seen:
                    continue
                seen.add(key)
                ts = _ts(entry.get("timestamp"))
                if ts is None or ts < since:
                    continue
                usage = message.get("usage") or {}
                cost = usage_units(usage, message.get("model"))
                spend.append((ts, cost))
                calls += 1
                units += cost
        if top and first_user and first_user.startswith(DIRECT_MARK) \
                and calls and start:
            turns.append({"ts": start, "calls": calls, "units": units})
    return spend, turns


def _words(text):
    return {w for w in re.findall(r"[a-z][a-z'_-]{3,}", text.lower())
            if w not in STOPWORDS}


def subjects(history):
    """Split turns into subjects; [(token count, word set)], plus revisits.

    A turn opens a new subject when its words barely overlap the subject
    in progress. A new subject that overlaps an earlier, finished one as
    much as a continuation would is counted as a revisit.
    """
    segments, revisits = [], 0
    for turn in history:
        text = f"{turn.get('user', '')} {turn.get('assistant', '')}"
        words, tokens = _words(text), len(text) / CHARS_PER_TOKEN
        if segments:
            cur_tokens, cur_words = segments[-1]
            union = cur_words | words
            if union and len(cur_words & words) / len(union) >= SUBJECT_JACCARD:
                segments[-1] = (cur_tokens + tokens, cur_words | words)
                continue
            for _old_tokens, old_words in segments[:-1]:
                union = old_words | words
                if union and len(old_words & words) / len(union) >= SUBJECT_JACCARD:
                    revisits += 1
                    break
        segments.append((tokens, words))
    return segments, revisits


def project(history_text, history, turn_count, summary_turns, now=None,
            root=PROJECTS_ROOT, direct_dir=None, budget_path=None):
    """The figures ":clear" reports, or None when there is nothing carried."""
    now = time.time() if now is None else now
    carried = len(history_text) / CHARS_PER_TOKEN
    if not history or carried <= 0:
        return None

    readings = {key: usage_budget.window_reading(key, path=budget_path, now=now)
                for key, _ in usage_budget.WINDOWS}
    opened = {}
    for key, secs in usage_budget.WINDOWS:
        resets = readings[key].get("resets_at")
        opened[key] = (resets - secs) if resets and resets > now else now - secs
    spend, turns = scan_transcripts(min(opened.values()), root, direct_dir)

    # Points per unit, per window. The raw reading is used even when it is
    # older than the budget gate likes: inside one window it only climbs,
    # so a stale one makes a unit look cheaper, never dearer.
    per_unit, left = {}, {}
    for key, secs in usage_budget.WINDOWS:
        used = readings[key].get("utilization_raw")
        spent = sum(u for ts, u in spend if ts >= opened[key])
        per_unit[key] = (used * 100 / spent) if used and spent else None
        resets = readings[key].get("resets_at")
        left[key] = (resets - now) if resets and resets > now else secs

    week = [t for t in turns if t["ts"] >= now - usage_budget.SEVEN_DAY]
    recent = [t for t in turns if t["ts"] >= now - INTENSITY_SECONDS]
    calls = statistics.mean(t["calls"] for t in week) if week else 3.0
    turn_units = statistics.median(t["units"] for t in week) if week else None
    rate = len(recent) / (INTENSITY_SECONDS / 3600)       # turns per hour
    remaining = max(summary_turns - turn_count, 1)
    hours_to_reset = remaining / rate if rate else None

    # Every remaining turn writes the block once, at the 1h-TTL price the
    # CLI uses, then reads it back on each further call of the turn.
    per_token_turn = W_WRITE_1H + W_READ * max(calls - 1, 0)

    def turns_in(key):
        if not rate:
            return 1.0
        return min(remaining, rate * left[key] / 3600)

    segments, revisits = subjects(history)
    length = len(history) / len(segments)                # turns per subject
    revisit_rate = revisits / len(segments)
    median_subject = statistics.median(t for t, _ in segments)

    out = {
        "carried": carried, "turns": len(history), "subjects": len(segments),
        "rate": rate, "calls": calls, "remaining": remaining,
        "hours_to_reset": hours_to_reset, "windows": {},
    }
    for key, _secs in usage_budget.WINDOWS:
        n = turns_in(key)
        rediscover = (1 - 1 / length) + (max(n - 1, 0) / length) * revisit_rate
        save = carried * per_token_turn * n
        cost = rediscover * (turn_units or 0)
        check = median_subject * len(segments) * per_token_turn * n
        scale = per_unit[key]
        used = readings[key].get("utilization_raw")
        out["windows"][key] = {
            "left": (1 - used) * 100 if used is not None else None,
            "resets": readings[key].get("resets_at"),
            "turns": n, "rediscover": rediscover,
            "save": save * scale if scale else None,
            "cost": cost * scale if scale else None,
            "net": (save - cost) * scale if scale else None,
            "check": check * scale if scale else None,
        }
    return out


def _sig1(value):
    """Round to one significant digit, half away from zero: every figure
    here is an estimate good to about 10%, so a second digit would be noise."""
    if not value:
        return 0
    mag = 10 ** math.floor(math.log10(abs(value)))
    return math.copysign(math.floor(abs(value) / mag + 0.5) * mag, value)


def _n(value):
    """A shown estimate: one significant digit, no trailing .0."""
    v = _sig1(value)
    return f"{v:.0f}" if abs(v) >= 1 else f"{v:.1g}"


def _pp(value):
    """Percentage points: one significant digit, then whole points only."""
    if value is None:
        return "n/a"
    v = math.copysign(math.floor(abs(_sig1(value)) + 0.5), value)
    return f"{v:.0f}" if v else "0"


def render(figures, cleared=True):
    """The WhatsApp reply: one sentence, one narrow table, one sentence."""
    if not figures:
        return ("Nothing was carried, so there was nothing to clear."
                if cleared else "Nothing is carried yet, so a clear saves nothing.")
    w5, w7 = figures["windows"]["five_hour"], figures["windows"]["seven_day"]
    head = (f"{'Cleared' if cleared else 'Clearing would drop'} "
            f"{figures['turns']} turns, about {_n(figures['carried'] / 1000)}k "
            f"tokens in {figures['subjects']} subjects.")
    def _left(value):
        # The account's own reading, not an estimate, so whole points as-is.
        return "n/a" if value is None else f"{max(value, 0):.0f}"

    def _ends(value, fmt):
        # Local time of the window's reset: the hour for 5h, the day for 7d.
        return ("n/a" if not value
                else datetime.fromtimestamp(value, local_tz()).strftime(fmt))

    rows = [("", "% in 5h", "% in 7d"),
            ("ends", _ends(w5["resets"], "%H:%M"), _ends(w7["resets"], "%a")),
            ("left", _left(w5["left"]), _left(w7["left"])),
            ("save", _pp(w5["save"]), _pp(w7["save"])),
            ("redo", _pp(-w5["cost"] if w5["cost"] is not None else None),
             _pp(-w7["cost"] if w7["cost"] is not None else None)),
            ("net", _pp(w5["net"]), _pp(w7["net"])),
            ("check", _pp(w5["check"]), _pp(w7["check"]))]
    table = "\n".join(f"{a:<6}{b:>8}{c:>8}" for a, b, c in rows)
    if figures["rate"]:
        pace = (f"At {_n(figures['rate'])} turns an hour (last 30 min) the "
                f"history would have been summarized in about "
                f"{_n(figures['hours_to_reset'])}h, {_n(figures['remaining'])} "
                f"turns away; that is {_n(w5['turns'])} turns in this 5h "
                f"window.")
    else:
        pace = ("No turns in the last 30 min, so only the next one is "
                "counted.")
    tail = (f" A turn averages {_n(figures['calls'])} model calls, each "
            f"re-reading the history. Redo is the chance of having to "
            f"rediscover dropped context ({_n(w5['rediscover'])} expected "
            f"times in 5h) times a median turn; check is one median subject times the "
            f"subject count; left is what the account last reported unused and ends is when that window resets, local time. Each figure is percentage points of that "
            f"usage window's limit (1 means 1% of the 5h allowance), rounded to one significant digit since each is good to about 10%, "
            f"estimated from this machine's "
            f"logs against the account's last reading.")
    return f"{head}\n```\n{table}\n```\n{pace}{tail}"
