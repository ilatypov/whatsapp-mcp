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

import sqlite3

from friends import is_ai_message
from wa_watcher_common import DB_PATH

# A 1:1 chat's JID, as opposed to a group's (@g.us) or a status feed's.
DM_SUFFIXES = ("@lid", "@s.whatsapp.net", "@c.us")


def _connect():
    return sqlite3.connect(DB_PATH)


def is_dm(jid):
    return bool(jid) and jid.endswith(DM_SUFFIXES) and jid != "status@broadcast"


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


def search_chats(text, limit=15):
    """Chats on the phone whose stored name matches -- for `wadraft watch`.

    Group names are real subjects and match well; a 1:1's name is usually a
    number, so a phone fragment is the way to find one.
    """
    con = _connect()
    try:
        rows = con.execute(
            "select jid, name, last_message_time from chats "
            "where jid like ? or name like ? "
            "order by last_message_time desc limit ?",
            (f"%{text}%", f"%{text}%", limit),
        ).fetchall()
    finally:
        con.close()
    return [{"jid": j, "name": n or j, "last": str(t),
             "kind": "dm" if is_dm(j) else "group"} for j, n, t in rows]


def recent_chats(limit=20):
    con = _connect()
    try:
        rows = con.execute(
            "select jid, name, last_message_time from chats "
            "where jid != 'status@broadcast' "
            "order by last_message_time desc limit ?",
            (limit,),
        ).fetchall()
    finally:
        con.close()
    return [{"jid": j, "name": n or j, "last": str(t),
             "kind": "dm" if is_dm(j) else "group"} for j, n, t in rows]


def counterpart_phones(chat_jid, limit=5):
    """The numbers that speak in a chat other than the owner's own -- the
    cheap way to fill in a Person's `phones` when adding a 1:1."""
    con = _connect()
    try:
        rows = con.execute(
            "select sender, count(*) c from messages where chat_jid=? and is_from_me=0 "
            "group by sender order by c desc limit ?",
            (chat_jid, limit),
        ).fetchall()
    finally:
        con.close()
    return [str(s) for s, _c in rows if s]
