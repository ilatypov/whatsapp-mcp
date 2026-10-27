"""The draft queue: answers the friend watcher wrote but has not sent.

A friend chat is somebody else's chat. The family bot posts straight into
its group because the owner is in that group and everyone in it knows what
the thing is; a friend has not agreed to be answered by a machine. So the
default path is not "send", it is "write it down and show it to the owner":
the watcher queues a draft here, and the owner reviews it from the self-chat
through bin/wadraft, which is what the whatsapp-drafts skill drives.

One JSON file, a list of records, newest last:

    id          short handle the owner types ("d7")
    chat_jid    where it would go, and the label it goes by
    text        the reply as written, editable before it is sent
    prefix      the language tag it will be signed with (see friends.py)
    attachment  a local file the reply would carry, for review
    reply_to    the message id to quote-reply, when quoting makes sense
    trigger     what was said that produced this, for the owner's glance
    stateless   written outside the chat's live session, by hand
    outbox      ids of the email/MyBenefits messages it shows or carries
                (chat_outbox.py; sent right after it, never before)
    status      pending | sent | dropped

Sent and dropped records stay for a while rather than being deleted, so
"what did it tell her yesterday" is answerable; they are pruned by count.

The same file also carries each chat's *holds*: while a draft for a chat is
still waiting, the watcher does not write a second one -- a queue of two
replies to the same conversation is two messages nobody agreed to send, and
the later one is written by a session that believes the earlier one went
out. Messages that arrive during that wait are recorded here instead, and
the owner releases them with `wadraft redraft`, which asks the watcher to
re-read the chat from just before a chosen one. Holds live next to the
drafts because both processes already take this file's lock; keeping the
request in the watcher's own state file would race with the cursor it
rewrites every poll.

The file is shared by two processes -- the watcher appending, the CLI
editing -- so every read-modify-write takes an flock and rewrites the file
atomically. The lock is a separate file: locking the data file itself would
race with the atomic replace that is the point of writing it that way.
"""

import fcntl
import json
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DRAFTS_PATH = Path(__file__).resolve().parent / "var" / "drafts.json"
KEEP_CLOSED = 60  # how many sent/dropped records to keep before pruning
HELD_LIMIT = 20   # how many held messages to remember per chat
PENDING = "pending"
SENT = "sent"
DROPPED = "dropped"


def drafts_path():
    path = Path(os.environ.get("WHATSAPP_DRAFTS_FILE") or DEFAULT_DRAFTS_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _lock_path(path):
    return path.with_suffix(path.suffix + ".lock")


@contextmanager
def _locked(path):
    lock = _lock_path(path)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _read(path):
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return {"seq": 0, "drafts": [], "holds": {}}
    raw.setdefault("seq", 0)
    raw.setdefault("drafts", [])
    raw.setdefault("holds", {})
    return raw


def _write(path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat(sep=" ")


def load(path=None):
    """Every record, oldest first. Read-only -- no lock needed."""
    return _read(Path(path) if path else drafts_path())["drafts"]


def pending(chat_jid=None, path=None):
    return [d for d in load(path)
            if d.get("status") == PENDING
            and (chat_jid is None or d.get("chat_jid") == chat_jid)]


def get(draft_id, path=None):
    for d in load(path):
        if d.get("id") == draft_id:
            return d
    return None


def add(chat_jid, chat_label, text, prefix="", attachment=None, gif=False,
        reply_to=None, trigger=None, lang="", path=None, stateless=False,
        react=None, react_to=None, more=None):
    """Queue a draft and return the stored record (with its new id).

    `react`/`react_to` make it a reaction draft instead: sending it puts that
    emoji on message `react_to` in the chat, and `text` is then empty.

    `more` is the [(path, gif)] files that follow the first one, each sent as
    a message of its own after the reply.

    `stateless` marks a draft written outside the chat's live session -- one
    the owner asked for by hand. That session never saw it, so whoever sends
    it has to drop the session rather than leave a resumed turn writing as
    though nothing had gone out.
    """
    target = Path(path) if path else drafts_path()
    with _locked(target):
        data = _read(target)
        data["seq"] += 1
        record = {
            "id": f"d{data['seq']}",
            "chat_jid": chat_jid,
            "chat_label": chat_label,
            "lang": lang,
            "prefix": prefix,
            "text": text,
            "attachment": attachment,
            "gif": bool(gif),
            "reply_to": reply_to,
            "trigger": trigger or {},
            "stateless": bool(stateless),
            "created": _now(),
            "status": PENDING,
        }
        if more:
            record["more_attachments"] = [[p, bool(g)] for p, g in more]
        if react:
            record["react"] = react
            record["react_to"] = react_to
        data["drafts"].append(record)
        _prune(data)
        _write(target, data)
    return record


def update(draft_id, path=None, **fields):
    """Change fields on one record in place. Returns the record, or None."""
    target = Path(path) if path else drafts_path()
    with _locked(target):
        data = _read(target)
        for record in data["drafts"]:
            if record.get("id") == draft_id:
                record.update(fields)
                record["updated"] = _now()
                _prune(data)
                _write(target, data)
                return record
    return None


def mark_sent(draft_id, message_id=None, path=None):
    return update(draft_id, status=SENT, sent_id=message_id, sent_at=_now(), path=path)


def mark_dropped(draft_id, reason="", path=None):
    return update(draft_id, status=DROPPED, drop_reason=reason, path=path)


def note_held(chat_jid, message, path=None):
    """Record a message left unanswered because a draft was already waiting.

    `message` carries the excerpt the owner reads plus `from_ts`: the cursor
    the watcher stood at when it skipped this message, which is exactly the
    watermark to rewind to for a reply to it.
    """
    target = Path(path) if path else drafts_path()
    with _locked(target):
        data = _read(target)
        hold = data["holds"].setdefault(chat_jid, {})
        messages = hold.setdefault("messages", [])
        if any(m.get("id") == message.get("id") for m in messages):
            return None
        record = dict(message)
        record["noted"] = _now()
        messages.append(record)
        del messages[:-HELD_LIMIT]
        _write(target, data)
    return record


def held(chat_jid=None, path=None):
    """Held messages for one chat, or {jid: [...]} for every chat holding."""
    data = _read(Path(path) if path else drafts_path())
    holds = data.get("holds") or {}
    if chat_jid is not None:
        return list((holds.get(chat_jid) or {}).get("messages") or [])
    return {jid: list(h.get("messages") or [])
            for jid, h in holds.items() if h.get("messages")}


def clear_held(chat_jid, upto_ts=None, path=None):
    """Forget held messages -- all of them, or those at or before `upto_ts`."""
    target = Path(path) if path else drafts_path()
    with _locked(target):
        data = _read(target)
        hold = data["holds"].get(chat_jid)
        if not hold or not hold.get("messages"):
            return
        if upto_ts is None:
            hold["messages"] = []
        else:
            hold["messages"] = [m for m in hold["messages"]
                                if str(m.get("ts", "")) > str(upto_ts)]
        _write(target, data)


def request_redraft(chat_jid, from_ts, note="", path=None):
    """Ask the watcher to re-read this chat from `from_ts` and draft again.

    The held list is cleared with the request: everything from that point on
    is about to be read again, and whatever is not answered will be held anew.
    `note` is what the owner said the new draft should do, carried to the
    turn that writes it.
    """
    target = Path(path) if path else drafts_path()
    with _locked(target):
        data = _read(target)
        hold = data["holds"].setdefault(chat_jid, {})
        hold["redraft_from"] = str(from_ts)
        if note:
            hold["redraft_note"] = note
        else:
            hold.pop("redraft_note", None)
        hold["messages"] = []
        _write(target, data)


def take_redraft(chat_jid, path=None, with_note=False):
    """Consume a pending redraft request, returning its watermark or None.

    With `with_note` the answer is (watermark, the owner's note or ""), and
    (None, "") when nothing was asked for.
    """
    target = Path(path) if path else drafts_path()
    # Polled for every chat on every pass; the common answer is "nothing",
    # and that answer does not need the lock.
    data = _read(target)
    if not ((data.get("holds") or {}).get(chat_jid) or {}).get("redraft_from"):
        return (None, "") if with_note else None
    with _locked(target):
        data = _read(target)
        hold = data["holds"].get(chat_jid) or {}
        from_ts = hold.pop("redraft_from", None)
        note = hold.pop("redraft_note", "") if from_ts is not None else ""
        if from_ts is None:
            return (None, "") if with_note else None
        _write(target, data)
    return (from_ts, note) if with_note else from_ts


def request_session_drop(chat_jid, path=None):
    """Ask the watcher to forget this chat's resumable session.

    The watcher holds its state file in memory for the life of the process
    and writes it back after every poll, so a session another process erases
    from that file is simply written back. This asks through the drafts file
    instead, which is the channel both processes already share under a lock.
    """
    target = Path(path) if path else drafts_path()
    with _locked(target):
        data = _read(target)
        data["holds"].setdefault(chat_jid, {})["drop_session"] = True
        _write(target, data)


def take_session_drop(chat_jid, path=None):
    """Consume a pending session-drop request. True if there was one."""
    target = Path(path) if path else drafts_path()
    # Polled for every chat on every pass; the common answer is "nothing",
    # and that answer does not need the lock.
    data = _read(target)
    if not ((data.get("holds") or {}).get(chat_jid) or {}).get("drop_session"):
        return False
    with _locked(target):
        data = _read(target)
        hold = data["holds"].get(chat_jid) or {}
        if not hold.pop("drop_session", None):
            return False
        _write(target, data)
    return True


def _prune(data):
    """Keep every pending record and the last KEEP_CLOSED closed ones."""
    closed = [d for d in data["drafts"] if d.get("status") != PENDING]
    if len(closed) <= KEEP_CLOSED:
        return
    drop = {id(d) for d in closed[: len(closed) - KEEP_CLOSED]}
    data["drafts"] = [d for d in data["drafts"] if id(d) not in drop]


def summarize(record, width=160):
    """One line for a listing."""
    text = " ".join((record.get("text") or "").split())
    if record.get("react"):
        text = f"[react {record['react']}] {text}".rstrip()
    if len(text) > width:
        text = text[: width - 1] + "…"
    mark = {PENDING: "·", SENT: "✓", DROPPED: "✗"}.get(record.get("status"), "?")
    files = bool(record.get("attachment")) + len(record.get("more_attachments") or ())
    extra = ((" +file" if files == 1 else f" +{files} files") if files else "") + (
        " +outbox" if record.get("outbox") else "")
    return f"{mark} {record.get('id')}  {record.get('chat_label')}{extra}: {text}"
