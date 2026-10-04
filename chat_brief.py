"""A chat's own memory: read from its recent past, carried across rebuilds.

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

It is not a one-shot read any more. A rebuild -- because the briefing aged
out, or because it was asked for -- is handed the memory the chat already
has, and amends it rather than writing it again from a fortnight that cannot
see last spring. To make that safe the memory is a list of weighted facts
rather than prose: [3] durable, [2] an open thread, [1] passing detail. A
line nothing new touches is kept verbatim (a re-worded summary of a summary
loses a name per generation), a closed thread is dropped, and when the word
budget binds it is the cheapest lines that go, not the oldest -- so what the
chat established in its first month outlives every rebuild after it.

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
import re
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone

from wa_watcher_common import (
    PROJECT_DIR,
    DB_PATH,
    describe_media,
    download_media,
    log as _log,
)

BRIEFS_PATH = os.environ.get("WHATSAPP_FRIENDS_BRIEFS") or os.path.join(
    PROJECT_DIR, "friend_chat_briefs.json")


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
# The budget a briefing rides on in every later prompt. It was 200 while a
# briefing was a one-shot read of a fortnight; now that a rebuild carries the
# previous one forward, the same number would mean every rebuild evicting
# something to make room, so it buys a little more. Still small next to the
# thirty messages of live history beside it.
BRIEF_WORDS = _env_int("WHATSAPP_BRIEF_WORDS", 300)
CLAUDE_TIMEOUT = 900
# Same model the watcher drafts with (friend_ai_watcher.CLAUDE_MODEL), and
# the same override, so a chat is read and answered by one model rather than
# briefed by one and drafted by another.
CLAUDE_MODEL = os.environ.get("WHATSAPP_FRIENDS_MODEL", "").strip() or "sonnet"

# The shape a briefing is written in, shared with the family watcher's rolling
# summary (family_ai_watcher.SUMMARIZE_PROMPT quotes it) so both memories are
# read, pruned and carried forward by the same rules.
#
# One fact per line, each line opening with a weight. The weight is what makes
# a rebuild safe: prose can only be rewritten, and a rewrite of a summary is a
# lossy copy of a lossy copy -- three rebuilds and the person's surname is
# gone. Lines can be kept verbatim instead, and when the budget binds the
# thing that gets dropped is chosen by what it is worth rather than by how old
# it is. Durable facts therefore survive any number of rebuilds; a resolved
# errand falls out of the memory the way it falls out of the conversation.
WEIGHT_RULES = """Write the memory as one fact per line, plain text, no markdown, each line beginning with a weight in square brackets:

[3] durable -- who they are, family, health, work, where they live, money owed or owing, standing arrangements, how {owner} writes here. True until something contradicts it.
[2] live -- a thread that is open right now: asked and unanswered, promised and undone, a date coming up. True until it is resolved.
[1] passing -- colour, one-offs, recent detail that is useful this week and forgettable next month.

Put the highest weights first. Keep each line to one fact, and attach the date when the fact has one."""

CARRY_RULES = """The memory below is what is already known about this conversation. It is the starting point, not a draft to be rewritten: the transcript amends it, it does not replace it.

- Keep every line the transcript says nothing about, exactly as it is worded. Do not re-phrase, re-order or tidy a line you have no new information about -- rewording is how a memory decays.
- Correct a line in place when the transcript contradicts it.
- Raise a weight when something turns out to matter more than it looked; lower it when a thread goes quiet.
- Delete a [2] line when the transcript shows the thread closed -- answered, done, or the date passed. Delete a [1] line once it has stopped being useful. Never delete a [3] line because it was not mentioned again; silence is not a contradiction, and a durable fact is durable precisely because nobody repeats it.
- Add what the transcript newly shows.

PREVIOUS MEMORY:
{prior}
"""

# What a chat's persona file (wa_watcher_common.load_persona) contributes to
# the memory-writing call. A briefing is built from the transcript alone, and
# a transcript is numbers and first names: the reader cannot tell that a
# number belongs to the owner's wife, so a request she made comes out of the
# summarizer attributed to "someone", and the next rebuild has no way to
# recover who. The persona names those people, so it is handed in here as
# identification -- never as facts to be copied, which would spend the word
# budget restating what the reply prompt already carries.
PEOPLE_RULES = """WHO THESE PEOPLE ARE -- background, so that you can tell whose message is whose and attribute a fact to the right person:

{people}

That background is already known elsewhere and must not be copied into the memory. Use it only to read the transcript: name the person a message came from, and attribute a request, a promise or a complaint to them rather than to "someone"."""


BRIEF_PROMPT = """Below is a transcript of a WhatsApp conversation between {owner} and {audience}, covering the last {days} days ({count} messages). You are reading it so that a future assistant, drafting replies in this chat, knows what it is walking into.

{carry}{people}{weights}

Cover what matters for drafting: who {audience} is to {owner}; threads still open, with their dates; facts it would be embarrassing to ask again; how {owner} writes here -- language, length, formality, openings and closings; and anything a stand-in should leave to {owner} personally.

Do not invent, do not smooth over a gap, and do not guess at what a message implies. If neither the transcript nor the memory says, leave it out.

At most {words} words in total. If that binds, drop the lowest weights first -- never a [3] line to make room for a [1].

Output only the memory lines.

TRANSCRIPT:
{transcript}"""


def people_note(people):
    """The PEOPLE_RULES block for a chat that has a persona, else "".

    Returning "" rather than an empty heading keeps a chat with no persona --
    every chat but the household one today -- byte-identical to the prompt it
    was briefed with before this existed.
    """
    people = (people or "").strip()
    return PEOPLE_RULES.format(people=people) + "\n\n" if people else ""


WEIGHT_RE = re.compile(r"^\s*\[([123])\]\s*(.+?)\s*$")


def parse_weighted(text):
    """Split a memory into (weight, line) pairs, keeping unweighted lines.

    A line the model wrote without a marker is not thrown away -- it is read
    as a [2], the middle, so a briefing written before weights existed still
    works and a malformed rebuild degrades rather than empties.
    """
    facts = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        m = WEIGHT_RE.match(line)
        if m:
            facts.append((int(m.group(1)), m.group(2)))
        else:
            facts.append((2, line.lstrip("-* ").strip()))
    return facts


def render_weighted(facts):
    return "\n".join(f"[{w}] {t}" for w, t in facts)


def prune(text, words=None):
    """Hold a memory to its word budget, dropping the cheapest facts first.

    The prompt asks for this, and a model asked for a word count will miss it;
    the cost is paid on every message in that chat afterwards, so the budget
    is enforced here as well. Within one weight the last-listed line goes
    first -- the memory is written highest weight first, so the tail of a
    weight is where the least settled version of it sits.
    """
    words = words or BRIEF_WORDS
    facts = parse_weighted(text)
    total = sum(len(t.split()) for _w, t in facts)
    if total <= words:
        return render_weighted(facts)
    keep = list(facts)
    for weight in (1, 2, 3):
        for i in range(len(keep) - 1, -1, -1):
            if total <= words:
                break
            if keep[i][0] == weight:
                total -= len(keep[i][1].split())
                keep.pop(i)
        if total <= words:
            break
    return render_weighted(keep)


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
    since = record.get("first_built_at") or record.get("built_at") or ""
    span = f"since {since[:10]}, " if since[:10] != record.get("built_at", "")[:10] else ""
    # The weights are only explained when they are actually there: a briefing
    # written before this format exists on disk as prose, and telling the
    # model to read weights off it would be describing something it cannot see.
    weighted = re.search(r"^\s*\[[123]\]", text, re.M)
    key = (" Each line carries a weight: [3] durable, [2] an open thread, "
           "[1] passing detail." if weighted else "")
    return ("Background on this conversation -- a memory built from its own "
            f"history ({span}last updated {record.get('built_at', '')[:10]}) "
            "and not re-read since, so treat it as context rather than as "
            f"today's news.{key}\n"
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
                # Billed to the chat being briefed. A briefing opens a
                # backlog at once, which is exactly the burst worth holding
                # to that chat's share of the windows (usage_budget.py).
                desc = describe_media(_id, dl["path"], media_type, log_path,
                                      model=CLAUDE_MODEL, budget_key=chat_jid)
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
              model=None, prior=None, people=None):
    """One throwaway `claude -p` over the transcript. Returns text or None.

    `prior` is the memory this chat already has. Passing it turns the call
    from a fresh reading into an amendment: what is already known survives
    the rebuild whether or not the new window happens to mention it.
    """
    carry = CARRY_RULES.format(prior=prior.strip()) + "\n" if (prior or "").strip() else ""
    prompt = BRIEF_PROMPT.format(owner=owner, audience=audience, days=days,
                                 count=count, words=BRIEF_WORDS,
                                 carry=carry, people=people_note(people),
                                 weights=WEIGHT_RULES.format(owner=owner),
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
                now=None, store=True, fresh=False, key=None, people=None):
    """Read the window, describe its attachments, summarize, store, return.

    A rebuild carries the chat's existing memory into the call unless `fresh`
    says to start over. That matters most for the facts the new window cannot
    see: a chat briefed in September and rebuilt in January reads a fortnight
    of January, and without the carry everything learned in September would be
    lost for no reason other than that nobody repeated it.

    The window read is this chat's own, but the memory amended and stored is
    the person's (`key`, see key_for): one of somebody's two identities being
    the one that happens to go stale must not fork their memory in two.

    Returns the stored record, or a record with an empty text and a `reason`
    when there was nothing to read or the summarizing call failed -- the
    caller decides whether that is worth telling anyone about.
    """
    key = key or chat_jid
    previous = None if fresh else (get_brief(key, path) or {})
    prior_text = (previous or {}).get("text", "")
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
    text = summarize(transcript, owner, audience, used, len(rows),
                     prior=prior_text or None, people=people)
    if not text:
        # A failed rebuild must not cost the chat the memory it already had:
        # the old record stays on disk untouched, and the caller is told why.
        return {"text": "", "days": used, "messages": len(rows),
                "built_at": built_at, "reason": "the summarizing call failed"}
    record = {
        "text": prune(text),
        "days": used,
        "messages": len(rows),
        "chars": len(transcript),
        "oldest": rows[0][3],
        "newest": rows[-1][3],
        "built_at": built_at,
        "generation": (previous or {}).get("generation", 0) + 1,
        "carried": bool(prior_text),
    }
    if prior_text:
        record["first_built_at"] = (previous or {}).get("first_built_at") \
            or (previous or {}).get("built_at")
    if store:
        save_brief(key, record, path)
    return record


# ---------------------------------------------------------------------------
# The cheap top-up between rebuilds.
#
# build_brief above is a rebuild: wide (up to MAX_DAYS/MAX_MESSAGES), and
# media-aware (it opens up to MAX_MEDIA attachments through describe_media,
# which is a vision or Whisper call each). That is worth its cost roughly
# once a season (STALE_DAYS) -- fine for a fact that changes slowly, wrong
# for a busy chat where three weeks of news would otherwise sit unread until
# the next rebuild happens to fall due.
#
# So a second, much cheaper call runs far more often: every AMEND_EVERY
# messages processed in a chat, it reads only the last AMEND_WINDOW messages
# -- text only, describe=False, so it opens no attachment and spends no
# vision or Whisper call -- and amends the memory the last rebuild (or the
# last amend) left, through the same CARRY_RULES/WEIGHT_RULES a rebuild uses.
# It must never widen into a rebuild: no day cutoff to grow, no attachment to
# open, whatever the window turns up. And it must never reset the rebuild's
# own clock -- see apply_amend below for why it writes a field of its own
# rather than touching `built_at`.
AMEND_EVERY = _env_int("WHATSAPP_BRIEF_AMEND_EVERY", 20)
AMEND_WINDOW = _env_int("WHATSAPP_BRIEF_AMEND_WINDOW", 150)
AMEND_TIMEOUT = 120

AMEND_PROMPT = """Below is the recent log of a WhatsApp conversation between {owner} and {audience}, and the memory already kept of it.

{carry}{people}{weights}

Amend the memory: keep what still matters long-term about {audience} and the threads running through this conversation. Do not invent anything the log or the memory do not show.

At most {words} words in total. If that binds, drop the lowest weights first -- never a [3] line to make room for a [1].

Output only the memory lines.

RECENT LOG:
{transcript}"""


def fetch_recent(chat_jid, limit, db_path=None):
    """The most recent `limit` messages in chat_jid, oldest first.

    Sized by count rather than by day, like SUMMARY_WINDOW in
    family_ai_watcher: a burst of messages amends promptly and a quiet week
    does not force a call. Unlike fetch_window above, this never widens --
    an amend stays a cheap top-up, never the wide read a rebuild already
    owns.
    """
    con = sqlite3.connect(db_path or DB_PATH)
    rows = con.execute(
        "select id, sender, content, timestamp, is_from_me, media_type, filename "
        "from messages where chat_jid=? order by timestamp desc limit ?",
        (chat_jid, limit),
    ).fetchall()
    con.close()
    return list(reversed(rows))


def amend_brief(chat_jid, owner, audience, speaker_for, prior, window=None,
                db_path=None, log_path=None, model=None, timeout=None,
                people=None):
    """One cheap, text-only amendment of the memory already held for this
    chat. Returns the amended text, or None -- nothing to read, or the call
    failed -- in which case the caller keeps whatever it already has.

    `chat_jid=None` is passed to format_transcript below deliberately, on
    top of describe=False: even if a future edit of format_transcript ever
    made describe=False leaky, no chat_jid means it has nothing to download
    media from at all. Belt and suspenders on the one rule that must never
    break here -- an amend opens no attachment.
    """
    rows = fetch_recent(chat_jid, window or AMEND_WINDOW, db_path=db_path)
    if not rows:
        return None
    transcript = format_transcript(rows, speaker_for, chat_jid=None, describe=False)
    if not transcript.strip():
        return None
    carry = CARRY_RULES.format(prior=(prior or "").strip()) + "\n" if (prior or "").strip() else ""
    prompt = AMEND_PROMPT.format(owner=owner, audience=audience, carry=carry,
                                 people=people_note(people),
                                 weights=WEIGHT_RULES.format(owner=owner),
                                 words=BRIEF_WORDS, transcript=transcript)
    try:
        result = subprocess.run(
            ["claude", "-p", "--model", model or CLAUDE_MODEL,
             "--output-format", "json"],
            input=prompt, capture_output=True, text=True,
            timeout=timeout or AMEND_TIMEOUT,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if result.returncode != 0 or payload.get("is_error"):
        if log_path:
            reason = payload.get("result") or payload.get("subtype") \
                or result.stderr.strip()[:200] or "unknown error"
            _log(log_path, f"brief amend failed: {reason[:200]}")
        return None
    text = (payload.get("result") or "").strip()
    return prune(text, BRIEF_WORDS) if text else None


def apply_amend(key, text, path=None, now=None):
    """Store an amend_brief result against key's existing record.

    Only `text` and `amended_at` change. `built_at` -- what is_stale checks
    -- is left exactly as the last full rebuild set it: an amend is not a
    rebuild, and resetting that clock every AMEND_EVERY messages would mean
    the wide, media-aware rebuild this is meant to sit between never falls
    due again on a busy chat.
    """
    record = dict(get_brief(key, path) or {})
    record["text"] = text
    record["amended_at"] = (now or datetime.now(timezone.utc)).isoformat()
    record["amendments"] = record.get("amendments", 0) + 1
    save_brief(key, record, path)
    return record


# ---------------------------------------------------------------------------
# One memory per person, not per JID.
#
# WhatsApp is migrating people from number JIDs to LIDs, and during the switch
# the same human writes from two identities with two rows in the message
# store. The roster already links them (friends.Roster.identity_chats), and
# the watcher already reads their history as one thread and resumes one
# session across both -- but a briefing was keyed by JID, so each identity
# quietly kept its own memory. The half a person's facts that happened to be
# established in the dormant identity were then invisible in the live one.
#
# So a briefing is keyed by the person when the roster names one, and a
# reconciliation pass folds any stray per-JID memory into that key. It runs
# on a timer rather than once at migration time because the strays keep
# coming: a chat watched before it is linked to its person starts its own
# memory, and adding a third identity would otherwise start a third.

PERSON_PREFIX = "person:"
MERGE_WORDS = _env_int("WHATSAPP_BRIEF_MERGE_WORDS", BRIEF_WORDS)

MERGE_PROMPT = """Below are {count} separate memories of the same person, {audience}, written from separate WhatsApp threads. WhatsApp gave them more than one identity, so the same conversation was recorded twice; these are not two people.

Fold them into one memory. Rules:

- Keep every fact, once. A fact that appears in more than one memory is written once, in whichever wording is more specific.
- Keep the wording of a line you are carrying through -- re-phrasing a memory is how it decays.
- When two lines contradict each other, prefer the one from the more recently updated memory and say what it says; do not record both, and do not invent a reconciliation.
- Keep the weight each fact already carries, raising it only when the other memory shows it matters more.
- Do not add anything that is not in one of the memories below.

{weights}

At most {words} words in total. If that binds, drop the lowest weights first -- never a [3] line to make room for a [1].

Output only the memory lines.

{blocks}"""


def key_for(chat_jid, person=""):
    """Where this chat's memory lives: the person's key, or its own JID.

    Falling back to the JID matters -- a group, or a chat nobody has linked
    to a person yet, still gets a memory, and it is the same key it had
    before any of this existed.
    """
    who = (person or "").strip().lower()
    return f"{PERSON_PREFIX}{who}" if who else chat_jid


def person_groups(roster):
    """(key, label, jids) for each human in the roster, people first.

    Duck-typed on the roster rather than imported, so this module still knows
    nothing about the roster file's shape.
    """
    groups = {}
    for chat in roster.chats.values():
        key = key_for(chat.jid, chat.person)
        label = chat.person.strip() if chat.person.strip() else chat.label
        groups.setdefault(key, [label, []])[1].append(chat.jid)
    return [(key, label, sorted(jids)) for key, (label, jids) in groups.items()]


def merge_texts(texts):
    """Fold memories into one without a model: dedupe, keep the best weight.

    The fallback when the merging call fails or is not wanted. It cannot
    resolve a contradiction -- it keeps both lines -- but it never loses a
    fact and never invents one, which is the property that matters when the
    alternative is throwing one of the two memories away.
    """
    best = {}
    order = []
    for text in texts:
        for weight, fact in parse_weighted(text):
            norm = re.sub(r"\W+", " ", fact.lower()).strip()
            if norm in best:
                best[norm] = (max(best[norm][0], weight), best[norm][1])
                continue
            best[norm] = (weight, fact)
            order.append(norm)
    facts = [best[n] for n in order]
    facts.sort(key=lambda wf: -wf[0])
    return prune(render_weighted(facts), MERGE_WORDS)


def merge_briefs(records, audience, model=None, timeout=CLAUDE_TIMEOUT,
                 words=None, log_path=None, now=None):
    """One record out of several, oldest memory first, newest amending it.

    Returns None when there is nothing to merge. A failed model call falls
    back to merge_texts rather than to one of the inputs: losing a memory is
    the failure this whole pass exists to stop.
    """
    live = [r for r in records if (r or {}).get("text", "").strip()]
    if not live:
        return None
    live.sort(key=lambda r: r.get("built_at") or "")
    if len(live) == 1:
        return dict(live[0])
    words = words or MERGE_WORDS
    blocks = "\n\n".join(
        f"MEMORY {i + 1} (last updated {r.get('built_at', '')[:10]}, "
        f"{r.get('messages', 0)} messages):\n{r['text'].strip()}"
        for i, r in enumerate(live))
    prompt = MERGE_PROMPT.format(count=len(live), audience=audience,
                                 weights=WEIGHT_RULES.format(owner="the owner"),
                                 words=words, blocks=blocks)
    text = None
    try:
        result = subprocess.run(
            ["claude", "-p", "--model", model or CLAUDE_MODEL,
             "--output-format", "json"],
            input=prompt, capture_output=True, text=True, timeout=timeout,
        )
        payload = json.loads(result.stdout)
        if result.returncode == 0 and not payload.get("is_error"):
            text = (payload.get("result") or "").strip() or None
    except (subprocess.TimeoutExpired, FileNotFoundError, ValueError):
        text = None
    how = "merged"
    if not text:
        text = merge_texts([r["text"] for r in live])
        how = "stitched"
        if log_path:
            _log(log_path, "brief: merging call failed, stitched instead")
    firsts = [r.get("first_built_at") or r.get("built_at") for r in live
              if r.get("first_built_at") or r.get("built_at")]
    record = {
        "text": prune(text, words),
        "days": max((r.get("days") or 0) for r in live),
        "messages": sum((r.get("messages") or 0) for r in live),
        "chars": sum((r.get("chars") or 0) for r in live),
        "oldest": min((r.get("oldest") or "9999") for r in live),
        "newest": max((r.get("newest") or "") for r in live),
        "built_at": (now or datetime.now(timezone.utc)).isoformat(),
        "generation": max((r.get("generation") or 1) for r in live) + 1,
        "carried": True,
        "merged": how,
    }
    if firsts:
        record["first_built_at"] = min(firsts)
    return record


def reconcile(groups, path=None, log_path=None, model=None, apply=True,
              now=None):
    """Hold each person to one memory. Returns what it did, per person.

    `groups` is what person_groups returns. A person whose memory already
    sits under their key alone is untouched and costs nothing -- the model is
    only called when there are actually two memories to fold, which after the
    first pass is rare.
    """
    briefs = load_briefs(path)
    actions = []
    for key, label, jids in groups:
        strays = [j for j in jids if j != key and briefs.get(j)]
        if not strays:
            continue
        held = briefs.get(key)
        records = ([held] if held else []) + [briefs[j] for j in strays]
        live = [r for r in records if (r or {}).get("text", "").strip()]
        how = "moved" if len(live) <= 1 else "merged"
        if not apply:
            actions.append({"key": key, "label": label, "from": strays,
                            "action": how})
            continue
        merged = merge_briefs(records, label, model=model, log_path=log_path,
                              now=now)
        if merged is None:
            # Nothing but empty records: drop the strays, keep the key clean.
            for j in strays:
                drop_brief(j, path)
            actions.append({"key": key, "label": label, "from": strays,
                            "action": "dropped"})
            continue
        save_brief(key, merged, path)
        for j in strays:
            drop_brief(j, path)
        actions.append({"key": key, "label": label, "from": strays,
                        "action": merged.get("merged", how), "record": merged})
        if log_path:
            _log(log_path, f"brief: {how} {len(strays) + (1 if held else 0)} "
                           f"memories of {label} into {key}")
    return actions
