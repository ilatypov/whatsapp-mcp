"""A one-time reading of a chat's recent past, kept as a short briefing.

Adding a chat to the friend roster used to start the watcher from a standing
stop: the cursor watermarks at the newest message (deliberately -- nobody
wants the backlog answered), and each draft then sees only the last thirty
messages. Thirty messages is a conversation's surface. It does not say who
this person is, what was promised last month, which thread is still open, or
how the owner writes to them.

So when a chat is watched, its recent history is read once -- a fortnight by
default, wider when a fortnight is thin, the newest attachments described
along the way -- and boiled down to a couple of hundred words that ride along
in every later prompt. It is a fixed cost paid at watch time, not per message:
the transcript is read by one `claude -p` call, and what the drafting prompt
carries afterwards is the briefing, not the fortnight.

Budget is enforced here rather than trusted to the window: a busy group is
capped by message count, by how many attachments are opened, and by raw
characters, whichever binds first, and every cap is an environment variable
so one chat worth more reading can have it without moving the default for the
rest. Attachment descriptions come from the shared media cache
(wa_watcher_common.describe_media), so a file opened here is not paid for
again when it comes up in a later draft.
"""

import json
import os
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone

from wa_watcher_common import (
    DB_PATH,
    describe_media,
    download_media,
    log as _log,
)

BRIEFS_PATH = os.environ.get("WHATSAPP_FRIENDS_BRIEFS") or os.path.expanduser(
    "~/whatsapp-mcp/friend_chat_briefs.json")


def _env_int(name, default):
    try:
        return int(os.environ.get(name, "").strip())
    except ValueError:
        return default


# The budget. Reading a chat's past is the one place this stack spends a lot
# at once -- a long transcript and, worse, a vision call per attachment -- and
# it is spent again every time a briefing goes stale. So the window is set to
# the smallest one that still says who this person is and what is open, and
# every knob below can be raised for a single chat from the environment when
# that chat is worth it.
DEFAULT_DAYS = _env_int("WHATSAPP_BRIEF_DAYS", 14)
# A fortnight of a quiet chat can be two messages. Widen rather than brief a
# chat on nothing -- but not by much, and still under the caps below.
THIN_MESSAGES = _env_int("WHATSAPP_BRIEF_THIN", 25)
MAX_DAYS = _env_int("WHATSAPP_BRIEF_MAX_DAYS", 120)
MAX_MESSAGES = _env_int("WHATSAPP_BRIEF_MAX_MESSAGES", 250)
# Attachments are the expensive part: each unseen one is its own model call.
# Four of the newest, and set it to 0 to name them without opening any.
MAX_MEDIA = _env_int("WHATSAPP_BRIEF_MAX_MEDIA", 4)
MAX_CHARS = _env_int("WHATSAPP_BRIEF_MAX_CHARS", 24_000)
# A briefing describes a relationship, and those move slowly. Re-reading one
# every six weeks pays for the same facts over and over; a third of a year
# is still well short of the point where it is a briefing about somebody else.
STALE_DAYS = _env_int("WHATSAPP_BRIEF_STALE_DAYS", 120)
BRIEF_WORDS = _env_int("WHATSAPP_BRIEF_WORDS", 200)
CLAUDE_TIMEOUT = 900
# Same model the watcher drafts with (friend_ai_watcher.CLAUDE_MODEL), and
# the same override, so a chat is read and answered by one model rather than
# briefed by one and drafted by another.
CLAUDE_MODEL = os.environ.get("WHATSAPP_FRIENDS_MODEL", "").strip() or "sonnet"

BRIEF_PROMPT = """Below is a transcript of a WhatsApp conversation between {owner} and {audience}, covering the last {days} days ({count} messages). You are reading it once so that a future assistant, drafting replies in this chat, knows what it is walking into.

Write a briefing of at most {words} words, in English, plain text, no markdown. Cover only what the transcript actually shows:

- Who {audience} is to {owner}, as far as the messages reveal it.
- Threads still open: what was asked and not answered, promised and not done, planned and not yet happened, with the dates attached.
- Facts that would be embarrassing to ask again -- names, places, health, work, family, money, anything already established.
- How {owner} writes here: which language, how long, how formal, how they open and close.
- Anything a stand-in should not touch, or should leave to {owner} personally.

Do not invent, do not smooth over a gap, and do not guess at what a message implies. If the transcript does not say, leave it out. If there is very little here, say so in a sentence rather than padding.

Output only the briefing.

TRANSCRIPT:
{transcript}"""


def load_briefs(path=None):
    path = path or BRIEFS_PATH
    if os.path.exists(path):
        try:
            with open(path) as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
    return {}


def save_brief(jid, record, path=None):
    path = path or BRIEFS_PATH
    briefs = load_briefs(path)
    briefs[jid] = record
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(briefs, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)
    return record


def drop_brief(jid, path=None):
    path = path or BRIEFS_PATH
    briefs = load_briefs(path)
    if jid in briefs:
        del briefs[jid]
        tmp = f"{path}.tmp"
        with open(tmp, "w") as f:
            json.dump(briefs, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    return False


def get_brief(jid, path=None):
    return load_briefs(path).get(jid)


def brief_note(jid, path=None):
    """The briefing as it appears in a drafting prompt, or an empty string."""
    record = get_brief(jid, path)
    text = (record or {}).get("text", "").strip()
    if not text:
        return ""
    return ("Background on this conversation, read once from its recent "
            f"history ({record.get('days')} days to {record.get('built_at', '')[:10]}) "
            "and not re-read since -- treat it as context, not as today's news:\n"
            f"{text}\n")


def is_stale(record, now=None, stale_days=STALE_DAYS):
    if not record:
        return True
    built = record.get("built_at")
    if not built:
        return True
    try:
        when = datetime.fromisoformat(built)
    except ValueError:
        return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return (now - when) > timedelta(days=stale_days)


def cutoff_ts(days, now=None):
    now = now or datetime.now(timezone.utc)
    return (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S+00:00")


def fetch_window(chat_jid, days, limit=MAX_MESSAGES, db_path=None, now=None):
    """The chat's messages over the last `days`, oldest first, newest kept.

    The limit trims from the old end: when a month overflows the budget, the
    part worth keeping is the part nearest today.
    """
    con = sqlite3.connect(db_path or DB_PATH)
    rows = con.execute(
        "select id, sender, content, timestamp, is_from_me, media_type, filename "
        "from messages where chat_jid=? and timestamp>=? "
        "order by timestamp desc limit ?",
        (chat_jid, cutoff_ts(days, now), limit),
    ).fetchall()
    con.close()
    return list(reversed(rows))


def fetch_for_brief(chat_jid, days=DEFAULT_DAYS, db_path=None, now=None):
    """The window to brief from, widened when the asked-for one is thin.

    Returns (rows, days_actually_used).
    """
    rows = fetch_window(chat_jid, days, db_path=db_path, now=now)
    used = days
    while len(rows) < THIN_MESSAGES and used < MAX_DAYS:
        used = min(used * 3, MAX_DAYS)
        wider = fetch_window(chat_jid, used, db_path=db_path, now=now)
        if len(wider) <= len(rows):
            break
        rows = wider
    return rows, used


def format_transcript(rows, speaker_for, chat_jid=None, describe=True,
                      max_media=MAX_MEDIA, max_chars=MAX_CHARS, log_path=None):
    """Render rows as a transcript, opening the most recent attachments.

    `speaker_for(sender, is_from_me)` names who wrote a line -- the caller
    owns that, because only the roster knows which number is whom. Media is
    described newest-first up to max_media; older attachments still appear,
    named but unopened.
    """
    described = {}
    if describe and chat_jid and max_media > 0:
        media_rows = [r for r in rows if r[5]][-max_media:]
        for _id, _sender, _content, ts, _mine, media_type, filename in media_rows:
            try:
                dl = download_media(_id, chat_jid)
                if not dl.get("success"):
                    continue
                desc = describe_media(_id, dl["path"], media_type, log_path,
                                      model=CLAUDE_MODEL)
                if desc:
                    described[_id] = desc
            except Exception as e:  # a missing file must not sink the brief
                if log_path:
                    _log(log_path, f"brief: could not read media [{_id}]: {e}")
    lines = []
    for _id, sender, content, ts, is_from_me, media_type, filename in rows:
        text = (content or "").strip()
        if media_type:
            note = described.get(_id) or (filename or "unnamed")
            text = f"{text} [attached {media_type}: {note}]".strip()
        if not text:
            continue
        lines.append(f"{ts[:16]} {speaker_for(sender, is_from_me)}: {text}")
    transcript = "\n".join(lines)
    if len(transcript) > max_chars:  # keep the recent end
        transcript = transcript[-max_chars:].split("\n", 1)[-1]
    return transcript


def summarize(transcript, owner, audience, days, count, timeout=CLAUDE_TIMEOUT,
              model=None):
    """One throwaway `claude -p` over the transcript. Returns text or None."""
    prompt = BRIEF_PROMPT.format(owner=owner, audience=audience, days=days,
                                 count=count, words=BRIEF_WORDS,
                                 transcript=transcript)
    try:
        result = subprocess.run(
            ["claude", "-p", "--model", model or CLAUDE_MODEL,
             "--output-format", "json"],
            # The transcript goes in on stdin: a month of someone's chat
            # must not be readable in `ps` for the length of the call.
            input=prompt, capture_output=True, text=True, timeout=timeout,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if result.returncode != 0 or payload.get("is_error"):
        return None
    return (payload.get("result") or "").strip() or None


def build_brief(chat_jid, owner, audience, speaker_for, days=DEFAULT_DAYS,
                db_path=None, path=None, log_path=None, describe=True,
                now=None, store=True):
    """Read the window, describe its attachments, summarize, store, return.

    Returns the stored record, or a record with an empty text and a `reason`
    when there was nothing to read or the summarizing call failed -- the
    caller decides whether that is worth telling anyone about.
    """
    rows, used = fetch_for_brief(chat_jid, days, db_path=db_path, now=now)
    built_at = (now or datetime.now(timezone.utc)).isoformat()
    if not rows:
        return {"text": "", "days": used, "messages": 0, "built_at": built_at,
                "reason": "no messages in the window"}
    transcript = format_transcript(rows, speaker_for, chat_jid=chat_jid,
                                   describe=describe, log_path=log_path)
    if not transcript.strip():
        return {"text": "", "days": used, "messages": len(rows),
                "built_at": built_at, "reason": "nothing readable in the window"}
    text = summarize(transcript, owner, audience, used, len(rows))
    if not text:
        return {"text": "", "days": used, "messages": len(rows),
                "built_at": built_at, "reason": "the summarizing call failed"}
    record = {
        "text": text,
        "days": used,
        "messages": len(rows),
        "chars": len(transcript),
        "oldest": rows[0][3],
        "newest": rows[-1][3],
        "built_at": built_at,
    }
    if store:
        save_brief(chat_jid, record, path)
    return record
