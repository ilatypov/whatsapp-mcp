"""Finding a conversation by the name of the person in it.

The owner does not think in JIDs. They think "what did Anna say", and Anna
may have said it in her own 1:1, in a group the two of them are in, or in
both. The message store is no help by itself: a 1:1 chat's `name` column is
usually just a number, and a group message's `sender` is a bare phone. So a
name is resolved against the roster (friends.py), which is where the owner
records that a number is Anna, and the answer is the most recent thing that
number said in any watched chat.

The second half of the question is where a reply should go, and that is not
always where the message was. A reply that would embarrass, expose or upset
somebody must not land in their group -- the group reads it, and the person
it is about reads it in front of the group. So the lookup always reports the
1:1 alongside the group, and says when no 1:1 is being watched yet, which is
the cue to add one rather than answer in the room.
"""

import os
import sqlite3
from datetime import datetime, timedelta, timezone

from friends import is_ai_message
from wa_watcher_common import DB_PATH

# The bridge's own whatsmeow store, next to the message mirror. It holds two
# things the message mirror does not: the phone's address book, and the map
# between a contact's phone number and the @lid identity WhatsApp now
# delivers their messages under. Without it a chat that has never received a
# message here is invisible -- there is no row to match a name against -- and
# a live @lid chat looks like a bare number belonging to nobody.
CONTACTS_DB_PATH = os.path.join(os.path.dirname(DB_PATH), "whatsapp.db")

# How far back "recently" reaches when listing what the owner has uploaded.
# A file handed over months ago is not what "what did I send them" means.
UPLOAD_DAYS = 30

# A 1:1 chat's JID, as opposed to a group's (@g.us) or a status feed's.
DM_SUFFIXES = ("@lid", "@s.whatsapp.net", "@c.us")


def _connect():
    return sqlite3.connect(DB_PATH)


def is_dm(jid):
    return bool(jid) and jid.endswith(DM_SUFFIXES) and jid != "status@broadcast"


def _contacts_connect():
    return sqlite3.connect(f"file:{CONTACTS_DB_PATH}?mode=ro", uri=True)


def address_book():
    """{jid: name} -- the phone's contact list as the bridge stored it.

    A contact is known here long before they ever message this machine, so
    this is the only way to find somebody by the name the owner sees on
    their phone. The saved name wins over the one the contact chose for
    themselves, since that is the name the owner typed.
    """
    try:
        con = _contacts_connect()
    except sqlite3.Error:
        return {}
    try:
        rows = con.execute(
            "select their_jid, first_name, full_name, push_name, business_name "
            "from whatsmeow_contacts").fetchall()
    except sqlite3.Error:
        return {}
    finally:
        con.close()
    book = {}
    for jid, first, full, push, biz in rows:
        name = next((n.strip() for n in (full, biz, push, first)
                     if n and n.strip()), "")
        if name and (jid not in book or len(name) > len(book[jid])):
            book[jid] = name
    return book


def _jid(value, suffix):
    value = str(value or "").strip()
    if not value:
        return ""
    return value if "@" in value else f"{value}{suffix}"


def identity_map():
    """{jid: the same person's other JID} -- both directions.

    WhatsApp delivers most incoming messages under an @lid identity while
    everything sent from here addresses the phone number, so one human owns
    two chats. The bridge records the pairing; reading it means the link is
    known rather than guessed from what the two chats talk about.
    """
    try:
        con = _contacts_connect()
    except sqlite3.Error:
        return {}
    try:
        rows = con.execute("select lid, pn from whatsmeow_lid_map").fetchall()
    except sqlite3.Error:
        return {}
    finally:
        con.close()
    pairs = {}
    for lid, phone in rows:
        lid, phone = _jid(lid, "@lid"), _jid(phone, "@s.whatsapp.net")
        if lid and phone:
            pairs[lid] = phone
            pairs[phone] = lid
    return pairs


def identity_jids(jid, pairs=None):
    """Every JID that reaches the same person, this one first."""
    pairs = identity_map() if pairs is None else pairs
    other = pairs.get(jid)
    return [jid, other] if other else [jid]


def person_for(term, roster):
    """The roster's Person for a typed name, or None."""
    people = roster.find_people(term)
    return people[0] if len(people) == 1 else (people[0] if people else None)


def latest_from(term, roster, per_chat=1):
    """Most recent messages from a named person across the watched chats.

    Returns [{chat, jid, label, kind, sender, ts, content, id}], newest
    first. Matching is by the person's recorded phone numbers when the
    roster knows them; failing that, by the chat itself answering to the
    name, which is how a 1:1 with somebody who has no Person record still
    resolves.
    """
    person = person_for(term, roster)
    phones = person.phones if person else []
    hits = []
    con = _connect()
    try:
        for chat in roster.chats.values():
            rows = []
            if phones:
                marks = ",".join("?" * len(phones))
                rows = con.execute(
                    f"select id, sender, content, timestamp, media_type, filename "
                    f"from messages where chat_jid=? and is_from_me=0 "
                    f"and sender in ({marks}) order by timestamp desc limit ?",
                    (chat.jid, *phones, per_chat * 4),
                ).fetchall()
            if not rows and not phones and chat.matches(term):
                rows = con.execute(
                    "select id, sender, content, timestamp, media_type, filename "
                    "from messages where chat_jid=? and is_from_me=0 "
                    "order by timestamp desc limit ?",
                    (chat.jid, per_chat * 4),
                ).fetchall()
            kept = 0
            for msg_id, sender, content, ts, media_type, filename in rows:
                if is_ai_message(content):
                    continue
                hits.append({
                    "chat": chat, "jid": chat.jid, "label": chat.label,
                    "kind": chat.kind, "mode": chat.mode, "sender": sender,
                    "ts": str(ts), "id": msg_id,
                    "content": (content or "").strip(),
                    "media_type": media_type, "filename": filename,
                })
                kept += 1
                if kept >= per_chat:
                    break
    finally:
        con.close()
    hits.sort(key=lambda h: h["ts"], reverse=True)
    return hits


def dm_for(term, roster):
    """({'jid':..., 'watched':bool, 'label':...}, ...) -- the 1:1 with this
    person, whether or not it is on the roster.

    Three places it can come from, in order of how much the owner has
    already said about it: the Person record's `dm`, a watched 1:1 that
    answers to the name, and finally the message store, matched on the
    person's phone numbers. The last one is the interesting case: it is a
    real chat that exists on the phone but is not being watched, which is
    exactly what "add a 1:1 where the group would be the wrong room" needs.
    """
    person = person_for(term, roster)
    if person and person.dm:
        chat = roster.chats.get(person.dm)
        return {"jid": person.dm, "watched": chat is not None,
                "label": chat.label if chat else person.name}
    for chat in roster.chats.values():
        if chat.kind == "dm" and chat.matches(term):
            return {"jid": chat.jid, "watched": True, "label": chat.label}
    phones = person.phones if person else []
    if not phones:
        return None
    marks = ",".join("?" * len(phones))
    con = _connect()
    try:
        row = con.execute(
            f"select m.chat_jid, max(m.timestamp) from messages m "
            f"where m.sender in ({marks}) group by m.chat_jid "
            f"order by max(m.timestamp) desc",
            tuple(phones),
        ).fetchall()
    finally:
        con.close()
    for jid, _ts in row:
        if is_dm(jid):
            chat = roster.chats.get(jid)
            return {"jid": jid, "watched": chat is not None,
                    "label": chat.label if chat else (person.name if person else jid)}
    return None


def _local_chats():
    """{jid: last_message_time} for every chat the mirror has seen, plus the
    name the mirror stored (a group subject, or a bare number for a 1:1)."""
    con = _connect()
    try:
        rows = con.execute(
            "select jid, name, last_message_time from chats "
            "where jid != 'status@broadcast'").fetchall()
    finally:
        con.close()
    return {j: (n or "", str(t or "")) for j, n, t in rows}


def display_name(jid, book=None, pairs=None, local=None):
    """The most human name known for a chat.

    The address book wins, since that is the name the owner typed; then the
    contact behind this chat's other identity; then whatever the message
    mirror stored, which is a group's subject or a 1:1's bare number; then
    the jid, which at least identifies the chat.
    """
    book = address_book() if book is None else book
    pairs = identity_map() if pairs is None else pairs
    local = _local_chats() if local is None else local
    other = pairs.get(jid)
    return (book.get(jid) or (book.get(other) if other else "")
            or local.get(jid, ("", ""))[0] or jid)


def _hit(jid, book, local, pairs):
    last = local.get(jid, ("", ""))[1]
    other = pairs.get(jid)
    return {
        "jid": jid,
        "name": display_name(jid, book, pairs, local),
        "last": last,
        "kind": "dm" if is_dm(jid) else "group",
        "known": jid in local,
        "contact": jid in book or (other in book if other else False),
        "other": other or "",
        "other_known": bool(other) and other in local,
    }


def search_chats(text, limit=15):
    """Conversations matching a typed fragment -- for `wadraft watch`.

    Searched in both places, because neither is complete on its own: the
    message mirror knows only chats that have received something since the
    bridge was installed, and the address book knows no @lid identity by
    name. A contact found by name therefore drags in the @lid chat their
    messages actually arrive on, which is the one worth watching.

    Matching is done in Python rather than SQL LIKE so that a Cyrillic name
    matches case-insensitively too.
    """
    needle = (text or "").strip().lower()
    book, local, pairs = address_book(), _local_chats(), identity_map()
    found = set()
    for jid, (name, _last) in local.items():
        # A live @lid chat's own name is a bare number and it may have no
        # address-book row of its own, so the contact behind its paired
        # phone number is part of what this chat answers to.
        other = pairs.get(jid, "")
        haystack = " ".join((jid, name, book.get(jid, ""),
                             book.get(other, "") if other else "")).lower()
        if needle in haystack:
            found.add(jid)
    for jid, name in book.items():
        if needle in name.lower() or needle in jid.lower():
            found.add(jid)
            other = pairs.get(jid)
            if other:
                found.add(other)
    hits = [_hit(jid, book, local, pairs) for jid in found]
    # A chat with no local history sorts last: it is real, but there is
    # nothing here to ground a reply in and it may be the dead half of a pair.
    hits.sort(key=lambda h: (h["last"] or ""), reverse=True)
    return hits[:limit]


def recent_chats(limit=20):
    """The most recently active chats, named from the address book.

    Most of them are @lid chats whose stored name is a meaningless number;
    resolving each through the lid map to the contact behind it is what
    makes the list readable.
    """
    book, local, pairs = address_book(), _local_chats(), identity_map()
    jids = sorted(local, key=lambda j: local[j][1] or "", reverse=True)
    return [_hit(j, book, local, pairs) for j in jids[:limit]]


def recent_uploads(limit=10, days=UPLOAD_DAYS, jids=None):
    """[{id, chat_jid, ts, media_type, filename}] -- files the owner sent,
    newest first, across every chat unless `jids` narrows it.

    The half of the file trail nothing else lists. Inbound media is found by
    what was said around it; an upload of the owner's own is remembered only
    as "that PDF I sent them", which is a question about time and chat, not
    about content -- so it is answered by a list in that order.

    Read straight from the message rows, which the bridge writes before any
    watcher sees them. There is no ledger of files and should not be one.
    """
    if jids is not None and not jids:
        return []
    # A date-shaped string stays text and compares against the stored
    # timestamps; a bare number would be cast by the column's affinity.
    cutoff = (datetime.now(timezone.utc)
              - timedelta(days=days)).strftime("%Y-%m-%d")
    sql = ("select id, chat_jid, timestamp, media_type, filename from messages "
           "where is_from_me=1 and media_type is not null and media_type != '' "
           "and timestamp >= ?")
    params = [cutoff]
    if jids is not None:
        jids = list(jids)
        sql += f" and chat_jid in ({','.join('?' * len(jids))})"
        params += jids
    sql += " order by timestamp desc limit ?"
    params.append(limit)
    con = _connect()
    try:
        rows = con.execute(sql, params).fetchall()
    finally:
        con.close()
    return [{"id": msg_id, "chat_jid": chat_jid, "ts": str(ts),
             "media_type": media_type, "filename": filename or ""}
            for msg_id, chat_jid, ts, media_type, filename in rows]


def display_names(jids):
    """{jid: the most human name known for it}, for several chats at once.

    One pass over the two address sources instead of three queries per jid,
    which matters when naming a list of chats rather than one.
    """
    book, pairs, local = address_book(), identity_map(), _local_chats()
    return {jid: display_name(jid, book, pairs, local) for jid in jids}


def counterpart_phones(chat_jid, limit=5):
    """The numbers that speak in a chat other than the owner's own -- the
    cheap way to fill in a Person's `phones` when adding a 1:1.

    For a 1:1 the chat's own number counts even when nothing has arrived
    yet, and so does the other half of its lid pairing: the same human
    speaks as one number here and the other one there, and a Person that
    knows both is what lets a name resolve across their two chats.
    """
    con = _connect()
    try:
        rows = con.execute(
            "select sender, count(*) c from messages where chat_jid=? and is_from_me=0 "
            "group by sender order by c desc limit ?",
            (chat_jid, limit),
        ).fetchall()
    finally:
        con.close()
    phones = [str(s) for s, _c in rows if s]
    if is_dm(chat_jid):
        for jid in identity_jids(chat_jid):
            number = jid.split("@")[0]
            if number and number not in phones:
                phones.append(number)
    return phones
