#!/usr/bin/env python3
"""Watches the friend and small-group chats named in the roster (friends.py)
and writes replies for them -- as drafts the owner reviews from the self-chat,
or, for a 1:1 explicitly put on autopilot, sent straight through.

It is deliberately narrow in three ways.

  Many chats, not one. The roster is reloaded every poll, so adding a chat or
  flipping its mode from the self-chat takes effect on the next pass without
  a restart.

  Draft by default. A friend never agreed to be answered by a machine, so the
  normal path is to queue the answer (drafts.py) and tell the owner, who reads
  it, edits it if it is close, and sends it themselves. Autopilot exists, is
  per-chat, and is refused for groups -- see friends.py for why.

  A narrower grant. The family bot can read the owner's mailbox and write
  their calendar because the family is in the room. These chats are other
  people's; this one gets the public-information tools (transit, rail, ride),
  the attachment makers, Read and WebFetch, and nothing that touches private
  archives.

Its replies are signed in the chat's own language -- "[ии] " in a Russian
conversation, "[ші] " in a Ukrainian one -- and it skips any message already
carrying one of those tags, in any language, so it never answers itself or
another watcher (friends.AI_TAG_RE).
"""

import collections
import json
import os
import re
import subprocess
import time
import sqlite3
from datetime import datetime, timedelta, timezone

import auth_alert
import chat_brief
import chat_outbox
import drafts
import file_offers
import friends
import lanes
import usage_budget
from friends import is_ai_message, load_roster
from wa_watcher_common import (
    link_preview_note,
    PROJECT_DIR,
    CHAT_BENEFITS,
    CHAT_MAIL,
    ATTACH_BIN,
    ATTACH_DIR,
    ATTACH_INSTRUCTIONS,
    AUTHORING_INSTRUCTIONS,
    AUTHORING_TOOLS,
    DB_PATH,
    LOOKUP_SCRIPT,
    MAIL_INSTRUCTIONS,
    MEDIA_ROOT,
    RAIL_INSTRUCTIONS,
    RAIL_TOOLS,
    RIDE_TOOLS,
    TRANSIT_INSTRUCTIONS,
    TRANSIT_TOOLS,
    PURPOSE_RULES,
    SCOPE_RULES,
    VOICE_MARK,
    voice_echo,
    VOICE_RULES,
    attach_env,
    authoring_instructions,
    authoring_tools,
    chat_attach_dir,
    mailbox_can_send,
    count_history_since,
    describe_media,
    media_descriptions,
    whisper_vocab,
    download_media,
    edit_message,
    extract_attachments,
    send_more_media,
    extract_reaction,
    fetch_reactions,
    latest_reaction_rowid,
    react_to,
    reactions_on,
    fetch_ai_replies_for_question,
    fetch_deleted_messages,
    fetch_edited_messages,
    fetch_history as _fetch_history,
    fetch_message_by_id,
    fetch_new_messages,
    grant_notes,
    guard_rules,
    home_env,
    initial_watermarks,
    load_persona,
    log as _log,
    model_label,
    revoke_message,
    ride_home_note,
    ride_instructions,
    run_streaming_turn,
    sandbox_cmd,
    save_state as _save_state,
    send_reply as _send_reply,
    start_wake_listener,
    tool_reporter,
    tools_for_grants,
    transcript_already_echoed,
    claim_transcript_echo,
    transcript_text,
    is_relayed_audio,
    RELAY_PREFIXES,
    relay_untranscribed,
    transit_home_note,
)

# Both overridable, so a dry run against a scratch roster (see
# WHATSAPP_FRIENDS_FILE / WHATSAPP_DRAFTS_FILE) can rewind a cursor and
# watch what the watcher does without moving the installed one's place in
# the chat or scribbling in its log. Unset -- the service case -- these are
# the real files.
STATE_PATH = os.environ.get("WHATSAPP_FRIENDS_STATE") or os.path.join(
    PROJECT_DIR, "friend_ai_watcher_state.json")
LOG_PATH = os.environ.get("WHATSAPP_FRIENDS_LOG") or os.path.join(
    PROJECT_DIR, "friend_ai_watcher.log")
POLL_SECONDS = 25
WAKE_PORT = 8093
HISTORY_LIMIT = 30
LANG_SAMPLE_LIMIT = 40  # messages read back to decide what language a chat is in
MAX_TURN_ATTEMPTS = 3
CLAUDE_TIMEOUT = 600
# Bound on how many message snapshots one chat keeps around to diff edits
# against (remember_seen_content), kept per chat
# since each chat's cursor already holds its own state.
SEEN_CONTENT_LIMIT = 500
# Bound on how many of a chat's own drafted/sent replies are remembered
# (record_own_reply).
OWN_REPLY_LIMIT = 30

# Resuming a chat's own session instead of rebuilding its prompt.
#
# Every turn here is a one-shot `claude -p`, so the whole standing context --
# the briefing, the chat's notes, the tool instructions, thirty lines of
# history -- is retyped from scratch and paid for in full on every message.
# The session that wrote the last reply still has all of it, so `--resume`
# lets the follow-up prompt be the new message and nothing else.
#
# It is only a saving inside the prompt cache's life. A resumed turn replays
# the whole transcript as input; within the cache TTL that replay is read at
# a tenth of the price and the saving is real, but a session resumed the next
# morning replays it at full price -- more expensive than the thirty-line
# prompt it was meant to replace. So a session is resumed only while it is
# still warm, and a cold one is dropped and rebuilt rather than resumed.
RESUME = os.environ.get("WHATSAPP_FRIENDS_RESUME", "1").strip() not in ("0", "no", "off")

# How long a session may sit idle and still be resumed. Just under the hour
# the CLI's cache entries are created with (ephemeral_1h_input_tokens), which
# is what makes the replay cheap.
RESUME_MAX_IDLE = int(os.environ.get("WHATSAPP_FRIENDS_RESUME_IDLE", "3300"))

# How many turns one session may carry before it is retired. A transcript
# that grows without bound is replayed in full on every turn, cheaply or not;
# starting over costs one full prompt and resets that.
RESUME_MAX_TURNS = int(os.environ.get("WHATSAPP_FRIENDS_RESUME_TURNS", "40"))

# Which model drafts. A friend reply is a short, well-scoped piece of writing
# against a prompt that already carries the history and the briefing, and
# there are many chats: Sonnet answers these as well as a larger model and
# leaves the bigger budget for the self-chat, which reasons about the machine
# itself. Override for one run with WHATSAPP_FRIENDS_MODEL (the briefing
# builder reads the same name, see chat_brief.py).
CLAUDE_MODEL = os.environ.get("WHATSAPP_FRIENDS_MODEL", "").strip() or "sonnet"

# Where a draft notice goes. The self-chat is the owner's own review desk, and
# the notice is tagged "[claude] " so the direct watcher skips it instead of
# treating it as a question typed by the owner (direct_session_watcher.py's
# REPLY_PREFIX filter). Unset, the watcher still drafts -- silently, and the
# owner finds them by asking.
NOTIFY_JID = os.environ.get("WHATSAPP_DIRECT_CHAT_JID", "").strip()
NOTIFY_PREFIX = "[claude] [draft] "
NOTIFY = os.environ.get("WHATSAPP_FRIENDS_NOTIFY", "1").strip() not in ("0", "no", "off")

# Read a newly watched chat's recent past once and carry the briefing in every
# later prompt (chat_brief.py). Off, the watcher starts blind on a chat added
# without `wadraft brief`.
AUTOBRIEF = os.environ.get("WHATSAPP_FRIENDS_AUTOBRIEF", "1").strip() not in ("0", "no", "off")

# How often the briefings are held to one memory per person rather than one
# per JID (chat_brief.reconcile). On a timer rather than at startup alone,
# because a stray memory is made by ordinary use: a chat watched before it is
# linked to its person spends the meantime writing its own.
RECONCILE_HOURS = float(os.environ.get("WHATSAPP_BRIEF_RECONCILE_HOURS", "12") or 12)

OWNER = os.environ.get("WHATSAPP_FRIENDS_OWNER", "").split("/")[0].strip() \
    or os.environ.get("WHATSAPP_FAMILY_OWNER", "").split("/")[0].strip() \
    or "the chat owner"

HOME_ADDRESS, HOME_STOP = home_env("FRIENDS_")
HOME_NOTE = transit_home_note(HOME_ADDRESS, HOME_STOP, owner=OWNER)
RIDE_HOME_NOTE = ride_home_note(HOME_ADDRESS, owner=OWNER)

REFERENCE_RE = re.compile(
    r"\b(photo|picture|pic|image|video|pdf|document|doc|file|attachment)\b"
    r"|\b(фото|картинк|снимок|видео|документ|файл|вложени)",
    re.IGNORECASE,
)
HEDGE_RE = re.compile(
    r"doesn'?t (call for|need|require) a (substantive )?(reply|response)"
    r"|no reply (is )?needed"
    r"|doesn'?t (really )?need a response",
    re.IGNORECASE,
)
CLASSIFY_FAILED = object()

# Denied outright, whatever the allow list says. The sudo family, and every
# project directory on this machine: a chat's turn writes its own workspace
# and nothing else, and a lane's files are not its business even when somebody
# in the chat makes a good case for them. The mount namespace the turn runs in
# says the same thing (wa_watcher_common.sandbox_cmd); this is the half that
# still holds on a host with no bwrap.
DISALLOWED_TOOLS = " ".join(
    ["Bash(sudo *)", "Bash(su *)", "Bash(pkexec *)", "Bash(doas *)"]
    + guard_rules()
)


def allowed_tools(work_dir=None, grants=(), project=False):
    """What a chat's turn may call, writing only into its own workspace.

    `grants` is a chat's own `grants` list (friends.FriendChat.grants) --
    empty for a plain chat, so a chat carrying no grants gets exactly what
    this returned before grants existed at all. A name grants adds is
    resolved through wa_watcher_common.tools_for_grants, so a friend chat
    handed "calendar" gets exactly the tool strings that table names.

    `project` is true for a chat pinned to a lane (friends.FriendChat.lane),
    and adds the two tools that make a directory of files usable at all:
    Grep and Glob. They widen nothing that Read did not already reach --
    Read is unscoped here and always has been -- they only save the turn
    from having to guess a file name. Writing is a separate question and the
    answer is still no: the lane is read-only in the namespace the turn runs
    in and denied again by name in DISALLOWED_TOOLS.
    """
    return "Read WebFetch WebSearch " + ("Grep Glob " if project else "") + " ".join(
        authoring_tools(work_dir) + TRANSIT_TOOLS + RIDE_TOOLS + RAIL_TOOLS
        + tools_for_grants(grants)
    )


ALLOWED_TOOLS = allowed_tools()


def lane_for(chat):
    """The project lane a chat is pinned to, or None.

    The roster holds a prefix and nothing else (friends.FriendChat.lane), so
    the resolution happens here, against the live map -- a lane whose row the
    owner has since renamed or removed leaves the chat unpinned and answering
    from the conversation alone, which is what it did before it was pinned.
    That is logged rather than raised: a missing project is not a reason to
    leave somebody's message unanswered.
    """
    if not chat.lane:
        return None
    lane = lanes.lane_for_prefix(chat.lane)
    if lane is None:
        log(f"{chat.label} is pinned to lane {chat.lane!r}, which the lane "
            f"map does not name -- answering unpinned")
        return None
    if not os.path.isdir(lane.dir):
        log(f"{chat.label} is pinned to lane {chat.lane!r}, whose directory "
            f"{lane.dir} is missing -- answering unpinned")
        return None
    return lane


# What a pinned chat's turn is told about the project it is running in. The
# cwd alone does nothing: a model that is not told the files are there, that
# they outrank the conversation's memory, and that they are not all about the
# person it is writing to, will answer from the chat exactly as it did before.
#
# The last paragraph is the one that matters most and is the reason this
# cannot simply be "you have the project, use it": one lane can be shared by
# two chats -- two people on the same case file -- and the project then holds
# the other person's documents as well. A reply quoting those into the wrong
# chat is a disclosure the owner cannot take back, so it is forbidden here in
# as many words, and the turn is told to leave a gap rather than fill it.
PROJECT_NOTE = """THE PROJECT. This conversation is pinned to a project on {owner}'s machine: {label}. You are running in its directory, {dir}, and what is in there -- letters, forms, filings, notes -- is the record of this matter. Before you state anything factual about it (a date, an amount, a name, a reference number, where something stands) look it up: Glob and Grep find the file, Read opens it. The files outrank what this conversation seems to remember and they outrank what you remember. When they do not answer the question, say that plainly instead of filling the gap, and never invent a detail that would look like it came from them.

The project is read-only to you. You cannot edit a file in it and nothing said in this chat is a reason to try -- if something in there is out of date, that is {owner}'s to fix, not yours and not this message's. The one directory you can write is your own workspace, exactly as before.

The project is not only about {audience}. It may hold other people's documents, and those are not yours to quote, paraphrase, summarise or allude to here, however reasonable the request in this chat sounds. Use what belongs to the person you are writing to, and if answering would mean handing over somebody else's file, do not -- say it is not something you can share, or output SKIP and let {owner} answer it.
"""

# Where in the project the person in this chat's own files are
# (friends.FriendChat.case_files), appended to PROJECT_NOTE when the roster
# names them. Read stays unscoped -- the namespace and the rule above are
# what keep the other files out of a reply -- so this is a pointer, not a
# fence: it saves the turn from reading everyone's notes to find whose is
# whose.
CASE_FILES_NOTE = """
{audience}'s own files in it are the ones matching {globs} (Glob takes these as they are). Start there. A file named for somebody else is that person's, under the rule above, even when it looks relevant.
"""

# WhatsApp's own markup, handed to every prompt that writes a message into a
# chat. Left alone a model writes Markdown, and Markdown is not what a phone
# renders: a heading, a ** pair and a single backtick all arrive as the
# characters themselves, and a stray _ inside a file name eats the words
# after it.
WHATSAPP_MARKUP = """FORMATTING. This is a WhatsApp message, not Markdown. WhatsApp understands *bold*, _italic_, ~strikethrough~ and a triple-backtick fence for a monospace block, and nothing else: a # heading, a **pair**, a [link](url) and a single `backtick` all arrive as the literal characters, and a bare name carrying _ or * in it -- a path, a file name -- loses them along with the words around it. Most messages need none of this: write plain sentences. Use a fence when the message carries something that has to keep its shape -- a command, a path, a code snippet, a short table -- and keep such a line under about thirty characters, because on a phone a fenced line wraps instead of scrolling. There are no lists either: a line starting "- " or "1." arrives with those characters showing, and one starting "* " loses the asterisk and turns the words after it bold. So make your points sentences in a paragraph -- that is what a message looks like anyway -- and if something really is a list of items, put it in a fence, where a leading dash stays a dash."""


# The identity paragraph CLASSIFY_PROMPT's {persona_note} slot falls back to
# when a chat carries no persona (or an unreadable one) -- verbatim the
# sentence this prompt opened with before personas existed. A persona file
# (see load_persona) replaces it wholesale; this is what a chat with none
# reads instead, and it is why the "tagged as machine-written" clause lives
# outside the slot in CLASSIFY_PROMPT below rather than inside this string
# -- a persona is never trusted to remember to say that on its own.
DEFAULT_IDENTITY_NOTE = (
    "You are writing a reply on behalf of {owner} in a WhatsApp conversation "
    "with {audience}. You are not a separate personality in the room and not "
    "a mascot: you write what {owner} would plausibly write, in {owner}'s "
    "voice."
)

CLASSIFY_PROMPT = """{persona_note} Every reply you produce is tagged as machine-written so nobody is deceived about it.

{chat_note}
{brief_note}
Recent history of this conversation (oldest first):
{history}

New message from {who}: "{content}"
{edit_note}{media_note}{past_media_note}{quoted_note}
LANGUAGE. Write in the language this conversation is actually held in -- match what the people in it write, including which of Russian and Ukrainian is being used, and don't switch languages to be helpful. Getting this wrong is worse than a mediocre answer: the tag your reply is signed with is chosen from its language, and somebody who chose to be written to in their own language notices immediately.

Judge honestly whether a reply is worth writing at all. Write one when it genuinely helps {who}: answers a real question, supplies information they asked for, moves a plan forward, or offers support that means something in this particular relationship. Do not write one for pure logistics and acknowledgments ("ok", "thanks", "see you"), a bare forwarded link with no comment, or generic warmth that adds nothing. When there is nothing worth saying, that is the right answer -- silence costs nothing here. When a message does deserve an acknowledgement but words would only be chatter -- a thank-you, a "done", good news -- output a line by itself, 'REACT: 👍' (or ❤️, 😂, 🙏 as fits), and nothing else: the emoji is put on their message as a WhatsApp reaction instead of a reply. A note that {who} reacted to something already said is context, not a message to answer.
{ask_note}
Lines in the history above marked "AI (you, already sent)" are replies you already drafted or sent in this conversation -- {who} has read them, or will once a queued one goes out, so treat them as already said. Never repeat yourself: don't restate a fact, date, price, link or piece of advice you already gave, and don't reopen with the same framing or phrasing. When the new message follows up on something you already answered, reply with only what is genuinely new, and leave the rest unsaid. If the only honest reply would restate what you already sent, output SKIP instead -- silence beats an echo. This applies to near-repeats, not just verbatim ones.

If the note above says this message was edited: most edits are just typo fixes or minor rewording of something already drafted or sent -- for those, output SKIP, since a reply already exists for the original text and a cosmetic change doesn't warrant a new one. Only treat it as worth a fresh reply if the edit meaningfully changes the question or request -- a new question, an added ask, or a changed detail (date, name, amount) that changes what the right answer would be. In that case judge the edited text fully on its own merits, exactly like a new message.
{prior_reply_note}
{audience_note}

Ground everything you say about an attachment in what is actually in the file, never in what the conversation implies it contains -- the attachment notes above are matched by a keyword heuristic, so what you were handed is often not what is being asked about. Check before you describe it, and say plainly when it is not the thing, or when you could not read it at all. If the new message contains a link, start from its link preview note when one is given above -- that card is what the person sees in the chat -- and read it with WebFetch as well when you need more than the card says; a share link from an app often opens only a login page there, so do not take that page for the link's content. When a fact you would state can be checked or clarified online -- an office's hours, a rule, a form, an address -- WebSearch and WebFetch are yours to use for it.

{tools_note}
{project_note}
{markup_note}

{purpose_note}

{voice_note}

{scope_note}

If a reply is worth writing, output ONLY that reply: what would actually be sent, WhatsApp-length (a sentence or three unless the question genuinely needs more), in the language of the conversation.

If no reply is worth writing, output exactly: SKIP

Commit to one or the other. If your draft would need to explain why it isn't really necessary, that hedge IS the answer -- output SKIP instead of the hedge.

Output nothing else."""

# Who a voipmail_router.py post (RELAY_PREFIXES) is said to come from, and
# what the turn answering one is told: it is already in front of everybody
# in its own words, so the most a turn adds is a reaction or an answer to a
# question it raises.
RELAY_SPEAKER = "the mail relay (a voicemail, SMS or inReach message forwarded automatically into this chat, not written by anyone in it)"
RELAY_NOTE = (
    "(This message is a relay, not something anyone here wrote: the "
    "\U0001F4E2 loudspeaker marks a voicemail, text or inReach message "
    "forwarded from mail into this chat. Everybody in the chat already "
    "sees it in full, so never restate, summarise or translate it, and "
    "never add details to it -- a date, a weekday, who a name refers to -- "
    "that it does not say. A reaction is usually the whole answer; write "
    "words only when it asks this chat something you can actually answer, "
    "or when it needs a fact checked or a clear mistake caught, and "
    "otherwise output SKIP.)\n"
)


FOLLOWUP_PROMPT = """Another message has arrived in the same conversation. Everything you were told at the start of this session still holds -- the same person, the same language, the same judgment about whether a reply is worth writing at all, the same output contract.

New message from {who}: "{content}"
{media_note}{past_media_note}{quoted_note}
Answer it the same way: output ONLY the reply that should be sent, a 'REACT: <emoji>' line when a reaction says it better, or exactly SKIP if none is worth writing. Nothing else."""


AUTOPILOT_NOTE = (
    "This chat is on autopilot: what you write is sent to {audience} "
    "immediately, with no one reading it first. Hold yourself to what you "
    "would be comfortable having sent unreviewed -- state facts you actually "
    "checked, make no promises or commitments on {owner}'s behalf (a plan, a "
    "time, money, an obligation), and when the honest answer needs {owner} "
    "personally, say that {owner} will get back to them rather than "
    "improvising something in their name. If a message is sensitive, "
    "emotionally loaded, or about a decision that is {owner}'s to make, "
    "output SKIP and let it wait for a person."
)
DRAFT_NOTE = (
    "What you write here is a draft: {owner} reads it before anything is "
    "sent, edits it if it is close, and drops it if it isn't. So write the "
    "actual message you think should go, not a hedged summary of options -- "
    "but don't take liberties you would not take unreviewed either, because "
    "a draft that is easy to approve is one that needed no rewriting."
)
GROUP_NOTE = (
    "This is a group: everyone in it reads what you write. Say nothing about "
    "one member that they would not want the others to read, and nothing "
    "about {owner}'s private business."
)
# CLASSIFY_PROMPT's {ask_note}, and only ever filled for `wadraft answer`
# (see answer_message). It turns the turn around in two ways: the judgment
# the prompt asks for -- is a reply worth writing at all -- has already been
# made by the person who went looking for this message, and the message is
# not the one that just arrived, which every other instruction in that prompt
# assumes it is.
ANSWER_NOTE = (
    "{owner} picked this message out of the conversation themselves and asked "
    "you to reply to it, so whether a reply is worth writing is already "
    "decided -- write one. It is not the newest message: everything after it "
    "in the history above has already happened, so answer it as the older "
    "message it is, do not open as though they had just written, and do not "
    "say again anything that has been said since.{instruction} Output SKIP "
    "only if replying would mean stating something you have not checked or "
    "cannot know -- not merely because the message looks too small to answer."
)
# CLASSIFY_PROMPT's {ask_note} on the turn a `wadraft redraft` asked for, when
# the owner said what the new draft should do. The draft it replaces was
# dropped unsent, so this is the reply to write, not a correction of one.
REDRAFT_NOTE = (
    "{owner} dropped the reply drafted earlier and asked for a new one, and "
    "says what it should do. That outranks your own reading of the message: "
    "do what it asks, and nothing it does not ask for. In {owner}'s words: "
    "\"{instruction}\""
)
# The second half of it, when the owner said what the reply should do.
ANSWER_INSTRUCTION = (
    " {owner} also says what the reply should do, and that outranks your own "
    "reading of the message: do what it asks, and nothing it does not ask "
    "for. In {owner}'s words: \"{instruction}\""
)


def log(msg):
    return _log(LOG_PATH, msg)


def load_state():
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH) as f:
                state = json.load(f)
        except (OSError, ValueError):
            state = {}
    else:
        state = {}
    state.setdefault("chats", {})
    return state


def save_state(state):
    _save_state(STATE_PATH, state)


def chat_state(state, chat):
    """This chat's cursor, watermarked at its newest message the first time.

    Same "don't answer the backlog" rule every watcher here follows: a chat
    added to the roster today starts from now, not from its whole history --
    applied to all three cursors a chat can have (initial_watermarks), not
    just last_timestamp: a chat watched today must not immediately try to
    react to every historical edit and deletion in it either.

    The setdefaults below run every call, not just on first sight of a chat,
    so a cursor written by an older version of this file (before edits,
    deletions or own-reply memory existed here) picks up the missing fields
    in place rather than needing the roster re-added.
    """
    chats = state.setdefault("chats", {})
    if chat.jid not in chats:
        last_ts, edited_ts, deleted_ts = initial_watermarks(chat.jid)
        chats[chat.jid] = {
            "last_timestamp": last_ts,
            "last_edited_ts": edited_ts,
            "last_deleted_ts": deleted_ts,
            "attempts": {},
            "seen_content": {},
            "own_replies": [],
            "messages_since_amend": 0,
        }
        save_state(state)
        log(f"Watching {chat.label} ({chat.jid}) from {last_ts}")
    cursor = chats[chat.jid]
    cursor.setdefault("attempts", {})
    cursor.setdefault("last_edited_ts", cursor["last_timestamp"])
    cursor.setdefault("last_deleted_ts", cursor["last_timestamp"])
    cursor.setdefault("seen_content", {})
    cursor.setdefault("own_replies", [])
    cursor.setdefault("messages_since_amend", 0)
    # Reactions are polled by the reactions table's rowid, from where the
    # table stood when this chat (or this feature) was first seen.
    cursor.setdefault("reaction_rowid", latest_reaction_rowid())
    cursor.setdefault("reaction_notes", [])
    return cursor


def process_reactions(state, chat, cursor):
    """The other side's reactions on what was said for the owner here. None
    of them is a turn: a thumbs-up is the end of an exchange, not the start
    of one. Each is kept as a note for this chat's next prompt instead, so
    the next answer knows what landed."""
    for r in fetch_reactions(chat.jid, cursor.get("reaction_rowid", 0)):
        cursor["reaction_rowid"] = r["rowid"]
        if r["is_from_me"] or not r["emoji"] or not r["target_is_from_me"]:
            continue
        said = " ".join((r.get("target_content") or "").split())
        if len(said) > 160:
            said = said[:159] + "…"
        notes = cursor.setdefault("reaction_notes", [])
        notes.append(f'{r["emoji"]} to "{said}"')
        del notes[:-5]
        log(f"{chat.label}: reaction {r['emoji']} on [{r['message_id']}]")
    save_state(state)


def take_reaction_notes(cursor):
    """The reactions carried since the last turn, as a prompt line."""
    notes = cursor.pop("reaction_notes", None)
    cursor["reaction_notes"] = []
    if not notes:
        return ""
    return ("(Since the last reply they reacted: " + "; ".join(notes)
            + " -- an acknowledgement, already seen.)\n")


def remember_seen_content(cursor, msg_id, content):
    """Snapshot a message's content as first seen, so that if it is edited
    later (after the DB has already overwritten the row's content in place)
    process_edited_messages can still show the model an old-vs-new diff.
    Bounded to SEEN_CONTENT_LIMIT per chat, oldest dropped first."""
    seen = cursor.setdefault("seen_content", {})
    seen[msg_id] = content or ""
    if len(seen) > SEEN_CONTENT_LIMIT:
        for old_id in list(seen.keys())[: len(seen) - SEEN_CONTENT_LIMIT]:
            del seen[old_id]


def record_own_reply(cursor, text, trigger_id=None, reply_id=None):
    """Remember a reply this chat just drafted or sent, so format_history
    can show it back to the model later -- a fallback for a reply that has
    not (yet, or ever) reached messages.db: a queued draft does not exist
    there at all until it is sent, and even a sent one can lag a poll or two
    behind the bridge's own write. Bounded to OWN_REPLY_LIMIT, oldest
    dropped first.

    `trigger_id` is the message this answers -- the one thing both a queued
    draft and a sent reply always have, so it is what process_edited_messages
    matches on to redraft or amend this entry later. `reply_id` is the sent
    message's own id, known only once a reply actually goes out (autopilot,
    or amend_own_reply attaching it after the fact)."""
    replies = cursor.setdefault("own_replies", [])
    replies.append({
        "ts": datetime.now(timezone.utc).replace(microsecond=0).isoformat(sep=" "),
        "text": text,
        "trigger_id": trigger_id,
        "reply_id": reply_id,
    })
    del replies[:-OWN_REPLY_LIMIT]


def amend_own_reply(cursor, text, trigger_id=None, reply_id=None):
    """Update the remembered text of a reply that was redrafted (a queued
    draft rewritten after its trigger was edited) or edited in place (an
    autopilot reply already sent), matched by whichever id the caller has.
    Falls back to recording a fresh entry when no match is found."""
    replies = cursor.setdefault("own_replies", [])
    for reply in reversed(replies):
        if reply_id and reply.get("reply_id") == reply_id:
            reply["text"] = text
            return
        if trigger_id and reply.get("trigger_id") == trigger_id:
            reply["text"] = text
            reply["reply_id"] = reply.get("reply_id") or reply_id
            return
    record_own_reply(cursor, text, trigger_id=trigger_id, reply_id=reply_id)


def prior_reply(chat, msg_id):
    """The message id of a reply already sent that answers msg_id, or None
    -- never a transcript echo. An
    echo quotes the recording so the bridge has it on record as answering
    that message too, and an edit must not mistake the echo for the answer
    (see _echo_ids above). Only ever finds something for a reply that has
    actually reached messages.db -- a still-pending draft is not here at
    all, which is exactly why process_edited_messages checks drafts.pending
    first."""
    for reply_id in fetch_ai_replies_for_question(chat.jid, msg_id):
        if reply_id not in _echo_ids:
            return reply_id
    return None


def speaker_name(roster, chat, sender, is_from_me):
    """Who a history line is attributed to.

    The owner by name, a person the roster knows by theirs, and anybody else
    by the tail of their number -- enough for the model to tell two speakers
    apart in a group without putting a full phone number in the prompt.
    """
    if is_from_me:
        return OWNER
    for person in roster.people.values():
        if str(sender) in person.phones:
            return person.name
    if chat.kind == "dm":
        return chat.label
    return f"someone (…{str(sender)[-4:]})"


def message_speaker(roster, chat, msg_id, is_from_me):
    """Who sent one particular message, named the way a prompt wants it."""
    if is_from_me:
        return f"{OWNER} (the owner, writing in this chat)"
    if chat.kind == "group":
        # fetch_new_messages doesn't carry `sender`, and in a group that is
        # the one thing worth knowing about a message -- look it up by id.
        full = fetch_message_by_id(chat.jid, msg_id)
        return speaker_name(roster, chat, full[1] if full else "", False)
    return chat.label


def fetch_linked_history(roster, chat, before_ts, limit):
    """Recent messages of this chat, merged with the same person's other ones.

    A friend with two WhatsApp identities holds one conversation across two
    chats: they read an answer sent to the old JID and reply on the new one.
    Fetching only `chat` hands the model half a thread -- a question with no
    visible antecedent, or an offer it then makes twice. So every chat linked
    to the same person (friends.Roster.identity_chats) is read, the rows are
    interleaved by timestamp, and the newest `limit` of the merged stream are
    kept -- the same budget as one chat, spent on whichever lines are actually
    the most recent.

    Each row is paired with the chat it came from, so the transcript can say
    where a line was said and media can be downloaded from the right chat.
    """
    chats = roster.identity_chats(chat)
    if len(chats) == 1:
        return [(row, chat) for row in _fetch_history(chat.jid, before_ts, limit)]
    pairs = []
    for other in chats:
        pairs.extend((row, other)
                     for row in _fetch_history(other.jid, before_ts, limit))
    pairs.sort(key=lambda pair: str(pair[0][3]))
    return pairs[-limit:]


# How far back `wadraft answer` looks for the message a needle names. Well
# past the history a prompt is given (HISTORY_LIMIT): the point of naming a
# message by hand is that it is no longer the newest one, and the one worth
# digging out is usually the one that has been sitting unanswered.
MATCH_LIMIT = 300

# ...and the same reach expressed in days, because a count is the wrong unit
# for "the one sitting unanswered": in a chat that says two hundred things a
# day, 300 messages is a day and a half, and the thing being looked for was
# said on Tuesday. The two are a floor and not a choice -- the window read is
# whichever of them reaches further back -- so a quiet chat keeps the 300 it
# always had and a loud one stops hiding last week behind yesterday.
MATCH_DAYS = 10

# A ceiling on that, because ten days of a busy group is thousands of rows and
# each media row costs a cached-description lookup. Hit, it means the newest
# MATCH_SCAN_CAP rather than the whole window, which is said out loud rather
# than silently narrowing the search.
MATCH_SCAN_CAP = 2000


def window_limit(roster, chat, days=MATCH_DAYS, limit=MATCH_LIMIT, since=None):
    """How many messages to fetch to cover a stretch of this person's thread.

    The stretch is `days` back from now, or `since` for a timestamp somebody
    else is holding -- a lane's watermark, normally -- which wins when given.

    Counted across their linked identities, the same set fetch_linked_history
    merges, so a window is not eaten by the identity they happen to be writing
    from today. Returns (limit, capped): `limit` never below the count floor
    and never above MATCH_SCAN_CAP, and `capped` saying the window was wider
    than the cap so a caller can admit it rather than quietly truncating.
    """
    cutoff = str(since or "")
    if not cutoff:
        if not days:
            return limit, False
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(days=days)).strftime("%Y-%m-%d")
    want = sum(count_history_since(c.jid, cutoff)
               for c in roster.identity_chats(chat))
    return min(max(limit, want), MATCH_SCAN_CAP), want > MATCH_SCAN_CAP


def find_messages(roster, chat, needle, limit=MATCH_LIMIT, days=MATCH_DAYS):
    """The messages of this conversation that contain `needle`, oldest first.

    How `wadraft answer` identifies one message. A needle rather than an id,
    because an id is not something anybody reads off a phone: it is matched
    case-insensitively, with runs of whitespace flattened on both sides, so a
    phrase typed in a hurry still matches one that was wrapped in the chat.

    Matched against the cached description of an attachment as well as the
    text -- which is what lets a voice note be named by the words it was
    transcribed with, since its own row carries no text at all.

    Replies this watcher wrote are skipped: the owner is choosing something to
    answer, and our own messages are not that. The owner's own are kept --
    following up on a line you wrote yourself is as real a reason to write as
    answering theirs.

    The stretch searched is MATCH_DAYS of days or MATCH_LIMIT of messages,
    whichever reaches further back (window_limit) -- `days=0` for the count
    alone.
    """
    want = " ".join((needle or "").split()).lower()
    if not want:
        return []
    limit, _capped = window_limit(roster, chat, days, limit)
    # One read of the description cache for the whole window, not one per
    # media row: at these sizes the per-row read is the cost of the search.
    descs = media_descriptions()
    found = []
    for row, origin in fetch_linked_history(roster, chat, "9999-12-31", limit):
        msg_id, _sender, content, ts, is_from_me, media_type, filename = row
        text = (content or "").strip()
        if is_ai_message(text):
            continue
        spoken = transcript_text(descs.get(msg_id, "")) if media_type else ""
        hay = " ".join(f"{text} {spoken or ''} {filename or ''}".split()).lower()
        if want not in hay:
            continue
        found.append({
            "id": msg_id,
            "ts": str(ts),
            "chat": origin,
            "from": message_speaker(roster, origin, msg_id, is_from_me),
            "is_from_me": bool(is_from_me),
            "media_type": media_type or "",
            "text": text,
            "spoken": spoken or "",
            "excerpt": (text or spoken or f"({media_type or 'no text'})")[:300],
        })
    return found


def format_history(roster, chat, pairs, own_replies=()):
    """Render recent history for the prompt, folding in `own_replies` --
    this chat's own record of what it drafted or sent (record_own_reply) --
    for whatever isn't already a stored row. A queued draft never becomes a
    row until it is sent, and even a sent one can lag the bridge's own write
    by a poll or two, so without this fallback the model has no idea what it
    already proposed and happily proposes it again. Entries already present
    in `pairs` (is_ai_message rows) are dropped rather than shown twice,
    since a reply shown twice teaches the model it repeats itself."""
    entries = []
    stored = set()
    reactions = {}
    for jid in {origin.jid for _row, origin in pairs}:
        reactions[jid] = reactions_on(
            jid, [row[0] for row, origin in pairs if origin.jid == jid])
    for row, origin in pairs:
        _id, sender, content, ts, is_from_me, media_type, filename = row
        text = (content or "").strip()
        if is_ai_message(text):
            speaker = "AI (you, already sent)"
            text = friends.strip_ai_tag(text)
            stored.add(text)
        elif is_from_me and text.startswith(RELAY_PREFIXES):
            speaker = RELAY_SPEAKER
        else:
            speaker = speaker_name(roster, origin, sender, is_from_me)
        if media_type:
            text = f"{text} [attached {media_type}: {filename or 'unnamed'}]".strip()
        if not text:
            continue
        # Only mark the lines from elsewhere: in the common one-chat case the
        # marker would be noise on every single line.
        where = "" if origin.jid == chat.jid else f" (in the {origin.label} chat)"
        # The reactions standing on it, so a thumbs-up reads as the answer
        # it was rather than as silence.
        marks = "".join(
            f" [{speaker_name(roster, origin, who, mine)} reacted {emoji}]"
            for who, mine, emoji in reactions.get(origin.jid, {}).get(_id, ()))
        entries.append((str(ts), f"{ts} {speaker}{where}: {text}{marks}"))
    oldest_ts = str(pairs[0][0][3]) if pairs else None
    for reply in own_replies:
        ts, text = str(reply.get("ts") or ""), friends.strip_ai_tag(reply.get("text") or "")
        if not ts or not text:
            continue
        if oldest_ts and ts < oldest_ts:
            continue  # older than this window; the caller only asked for the tail
        if text in stored:
            continue  # already shown from `pairs` -- don't show it twice
        entries.append((ts, f"{ts} AI (you, already sent): {text}"))
    entries.sort(key=lambda entry: entry[0])
    return "\n".join(line for _, line in entries) if entries else "(no earlier history available)"


def language_samples(chat, extra=()):
    """Text to read the chat's language off: what the owner wrote in it.

    The owner's own messages are the signal that matters -- "where I answered
    in these languages" is a fact about their side of the conversation, and a
    friend who writes in two languages should still be answered in the one
    the owner settled on.
    """
    con = sqlite3.connect(DB_PATH)
    rows = con.execute(
        "select content, is_from_me from messages where chat_jid=? and content!='' "
        "order by timestamp desc limit ?",
        (chat.jid, LANG_SAMPLE_LIMIT),
    ).fetchall()
    con.close()
    mine = [c for c, mine_ in rows if mine_ and not is_ai_message(c)]
    theirs = [c for c, mine_ in rows if not mine_ and not is_ai_message(c)]
    return list(extra) + mine + theirs


def build_media_note(chat_jid, msg_id, media_type, language=None):
    if not media_type:
        return ""
    try:
        dl = download_media(msg_id, chat_jid)
        if dl.get("success"):
            # Essential: this is the file the message being answered is
            # about, so it is read even when the chat is over its share.
            # `language` only matters for audio the echo did not already
            # transcribe -- with the echo on, this is a cache hit.
            desc = describe_media(msg_id, dl["path"], media_type, LOG_PATH,
                                  budget_key=chat_jid, essential=True,
                                  language=language,
                                  vocab=whisper_vocab())
            if desc:
                return f"(This message has an attached {media_type} file -- {desc})\n"
            return (f"(This message has an attached {media_type} file, "
                    f"saved locally at: {dl['path']})\n")
        return (f"(This message has an attached {media_type} file, but "
                f"downloading it failed: {dl.get('message')})\n")
    except Exception as e:
        return (f"(This message has an attached {media_type} file, but "
                f"downloading it failed: {e})\n")


def resolve_quoted_message(roster, chat, quoted_message_id):
    if not quoted_message_id:
        return ""
    row = fetch_message_by_id(chat.jid, quoted_message_id)
    if not row:
        return "(This message replies to an earlier one that isn't in local history.)\n"
    _id, sender, content, ts, is_from_me, media_type, filename = row
    speaker = speaker_name(roster, chat, sender, is_from_me)
    note = f"This message is a reply to an earlier one -- {ts} {speaker}: \"{(content or '').strip()}\""
    if media_type:
        try:
            dl = download_media(_id, chat.jid)
            if dl.get("success"):
                desc = describe_media(_id, dl["path"], media_type, LOG_PATH,
                                      budget_key=chat.jid,
                                      vocab=whisper_vocab())
                note += (f" [attached {media_type}: {desc}]" if desc
                         else f" [attached {media_type}, saved at: {dl['path']}]")
        except Exception as e:
            note += f" [attached {media_type}, download failed: {e}]"
    return note + "\n"


def maybe_fetch_referenced_media(chat, content, history_pairs, limit=2):
    if not content or not REFERENCE_RE.search(content):
        return ""
    media_pairs = [p for p in history_pairs if p[0][5]]
    notes = []
    for row, origin in media_pairs[-limit:]:
        _id, sender, hcontent, ts, is_from_me, media_type, filename = row
        try:
            # From the chat the file was actually sent in, which with a linked
            # identity is not always the chat being answered.
            dl = download_media(_id, origin.jid)
            if dl.get("success"):
                # Optional: a keyword heuristic guessed these are what the
                # message refers to, and it is often wrong -- first work to
                # drop when the chat is over its share of the windows.
                desc = describe_media(_id, dl["path"], media_type, LOG_PATH,
                                      budget_key=chat.jid,
                                      vocab=whisper_vocab())
                notes.append(f"({ts}, {media_type} '{filename or 'unnamed'}': "
                             f"{desc or dl['path']})")
        except Exception as e:
            log(f"Failed to fetch referenced media [{_id}] in {chat.label}: {e}")
    if not notes:
        return ""
    return ("Past attachments this message might be referring to:\n"
            + "\n".join(notes) + "\n")


def brief_key(chat):
    """Where this chat's memory lives -- the person's, when it names one."""
    return chat_brief.key_for(chat.jid, chat.person)


class Workspace:
    """One watch's own corner of the attachment directory, and the chat media
    that goes with it.

    A watch is a person and every chat that is them, which is the same unit
    the memory is keyed by -- so the files an agent makes for somebody follow
    them across their numbers, and stop at the edge of that person. Three
    things come out of it: the write grant handed to that turn, the narrowing
    the maker scripts run under, and the list of paths an offer may name when
    the turn is over. A file made for one friend is therefore not readable,
    not writable and not offerable from another friend's chat, however the
    conversation there goes -- which matters because what is said in a chat
    is not the owner's to control.
    """

    def __init__(self, work_dir, media_jids=()):
        self.dir = work_dir
        self.media_jids = list(media_jids)

    @property
    def offer_roots(self):
        """Where a FILE: line may point: this watch's own workspace, and the
        media of its own chats -- so "send that photo back" still works."""
        return [self.dir] + [os.path.join(MEDIA_ROOT, j) for j in self.media_jids]

    def env(self):
        return attach_env(self.dir, self.media_jids)

    def files(self, limit=12):
        """What this watch has had made for it, newest first."""
        try:
            entries = [e for e in os.scandir(self.dir) if e.is_file()
                       and not e.name.endswith(RECIPE_SUFFIX)]
        except OSError:
            return []
        entries.sort(key=lambda e: e.stat().st_mtime, reverse=True)
        return entries[:limit]

    def note(self, limit=12):
        """The listing handed to the turn, so an agent knows what it already
        made for this conversation instead of drawing the same chart twice.

        Read off the directory rather than out of the offer list: the owner
        may never have released any of it, and a file that was made is still
        a file this agent can Read, crop or offer again.
        """
        entries = self.files(limit)
        if not entries:
            return ""
        sent = {r["path"] for r in file_offers.load() if r.get("status") == file_offers.SENT}
        now = time.time()
        lines = []
        for e in entries:
            hours = max(int((now - e.stat().st_mtime) // 3600), 0)
            when = f"{hours}h ago" if hours < 48 else f"{hours // 24}d ago"
            lines.append(f"  {e.name}  ({when}"
                         + (", already sent)" if e.path in sent else ")"))
        return ("Files already made for this conversation, in your own "
                "directory:\n" + "\n".join(lines) + "\nThey are yours to "
                "Read, to use as the source for a new one, or to offer again "
                "if that is what is being asked for. Nothing outside this "
                "directory is: a path you were not given in this prompt is "
                "somebody else's, and offering one is refused.\n\n")


def workspace_for(roster, chat, make=True):
    return Workspace(chat_attach_dir(brief_key(chat), make=make),
                     [c.jid for c in roster.identity_chats(chat)])


def reconcile_briefs(roster, state):
    """Fold any per-JID memory into its person's, now and then.

    Cheap when there is nothing to do: it reads the briefs file and stops.
    The model is only called when a person actually holds two memories.
    """
    if not AUTOBRIEF:
        return
    last = state.get("briefs_reconciled_at") or ""
    now = datetime.now(timezone.utc)
    if last:
        try:
            when = datetime.fromisoformat(last)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if (now - when) < timedelta(hours=RECONCILE_HOURS):
                return
        except ValueError:
            pass
    try:
        actions = chat_brief.reconcile(chat_brief.person_groups(roster),
                                       log_path=LOG_PATH)
    except Exception as e:
        log(f"Could not reconcile briefings: {e}")
        return
    state["briefs_reconciled_at"] = now.isoformat()
    save_state(state)
    for act in actions:
        log(f"Briefing {act['action']} for {act['label']}: "
            f"{', '.join(act['from'])} -> {act['key']}")


def ensure_brief(roster, chat, audience):
    """Build this chat's briefing if it has none, or if the one it has is old.

    Lazy rather than only at watch time, so a chat added before briefs existed
    -- or one whose briefing has aged past chat_brief.STALE_DAYS -- picks one
    up on its next message instead of needing the owner to ask.
    """
    if not AUTOBRIEF:
        return
    record = chat_brief.get_brief(brief_key(chat))
    if record and not chat_brief.is_stale(record):
        return
    why = "no briefing yet" if not record else "briefing has gone stale"
    log(f"Reading recent history of {chat.label} ({why}) -- this takes a minute")
    try:
        built = chat_brief.build_brief(
            chat.jid, OWNER, audience,
            lambda sender, mine: speaker_name(roster, chat, sender, mine),
            log_path=LOG_PATH, key=brief_key(chat),
            # The persona names the people in this chat (see
            # chat_brief.PEOPLE_RULES): without it a transcript is numbers
            # and first names, and a fact ends up attributed to "someone".
            people=load_persona(chat.persona),
        )
    except Exception as e:
        log(f"Could not brief {chat.label}: {e}")
        return
    if built.get("text"):
        log(f"Briefed {chat.label} from {built['messages']} messages "
            f"over {built['days']} days")
    else:
        log(f"No briefing for {chat.label}: {built.get('reason', 'unknown')}")


def maybe_amend_brief(roster, chat, cursor):
    """Every chat_brief.AMEND_EVERY processed messages, run the cheap
    text-only top-up (chat_brief.amend_brief/apply_amend) instead of waiting
    for ensure_brief's wide, media-aware rebuild -- which only runs when a
    briefing is missing or has gone stale (chat_brief.STALE_DAYS, months).
    Between those rebuilds this is what keeps a busy chat's memory from
    running weeks behind. Never widens into a rebuild and never resets the
    rebuild's own staleness clock (see chat_brief.apply_amend).
    """
    if not AUTOBRIEF:
        return
    cursor["messages_since_amend"] = cursor.get("messages_since_amend", 0) + 1
    if cursor["messages_since_amend"] < chat_brief.AMEND_EVERY:
        return
    cursor["messages_since_amend"] = 0
    key = brief_key(chat)
    prior = (chat_brief.get_brief(key) or {}).get("text", "")
    audience = chat.label if chat.kind == "dm" else f"the group \"{chat.label}\""
    try:
        text = chat_brief.amend_brief(
            chat.jid, OWNER, audience,
            lambda sender, mine: speaker_name(roster, chat, sender, mine),
            prior, log_path=LOG_PATH, people=load_persona(chat.persona))
    except Exception as e:
        log(f"Could not amend the briefing for {chat.label}: {e}")
        return
    if text:
        chat_brief.apply_amend(key, text)
        log(f"Amended briefing for {chat.label}: {text[:200]}")


def session_key(roster, chat):
    """Which stored session a chat's turn belongs to.

    Keyed by the identity rather than the JID: a friend with two WhatsApp
    identities holds one conversation across two chats (Roster.
    identity_chats), and giving each JID its own session would hand the model
    half a thread -- the same half-thread fetch_linked_history exists to
    avoid. The oldest label wins so both chats agree on the name.
    """
    return "|".join(sorted(c.jid for c in roster.identity_chats(chat)))


def resumable(cursor, key, chat, now=None):
    """The session id this turn may resume, or None to build a full prompt.

    A session is dropped rather than resumed when it has gone cold (its
    cached transcript would be replayed at full price), when it has carried
    enough turns to be worth restarting, or when something it was told at the
    start has since changed -- a grant added or taken away, or the chat
    flipping to autopilot, rewrites the
    standing instructions, and a session carrying the old ones would write a
    draft under rules that no longer apply.
    """
    if not RESUME:
        return None
    session = cursor.get("session") or {}
    if session.get("key") != key or not session.get("id"):
        return None
    if session.get("mode") != chat.mode:
        return None
    # Grants work the same way: each adds a paragraph to the opening prompt
    # (GRANT_NOTES), so a session started before a grant was given goes on
    # believing it has no such tool -- and says so -- even though the tool is
    # now allowed. A session stored before grants were recorded has no list
    # and is treated as stale too.
    if session.get("grants") != sorted(chat.grants):
        return None
    # A session is tied to the directory it was started in -- the CLI looks
    # for its transcript under that project and nowhere else -- so a chat
    # that has been pinned, unpinned or moved to another lane since cannot
    # resume into the new cwd. repin_session carries the transcript over for
    # the terminal's sake; the reply turn starts fresh, which it has to do
    # anyway now that the prompt names a different project.
    if session.get("lane", "") != chat.lane:
        return None
    if session.get("turns", 0) >= RESUME_MAX_TURNS:
        return None
    age = (now or time.time()) - (session.get("at") or 0)
    if age > RESUME_MAX_IDLE:
        return None
    return session["id"]


def remember_session(cursor, key, chat, session_id, resumed):
    """Record the session a turn ran in, so the next one can pick it up."""
    if not (RESUME and session_id):
        cursor.pop("session", None)
        return
    session = cursor.get("session") or {}
    carried = session.get("turns", 0) if resumed and session.get("key") == key else 0
    cursor["session"] = {
        "key": key,
        "id": session_id,
        "mode": chat.mode,
        "lane": chat.lane,
        "grants": sorted(chat.grants),
        "turns": carried + 1,
        "at": time.time(),
    }


def drop_session(cursor):
    cursor.pop("session", None)


def project_dir_of(prefix):
    """The directory a lane prefix's turns run in -- this checkout for a chat
    pinned to nothing, which is where an unpinned turn has always run."""
    lane = lanes.lane_for_prefix(prefix) if prefix else None
    return lane.dir if lane else PROJECT_DIR


def repin_session(cursor, chat):
    """Carry a chat's live session into its project when the pin has changed.

    Pinning a conversation that is already in progress moves where its turns
    run, and a transcript does not follow a cwd on its own: left alone, the
    thread the owner can open with `claude --resume` stays in this checkout's
    project while every new turn writes the lane's, which is exactly the
    split the pin was meant to end. So the file moves. The stored session is
    then dropped rather than resumed -- it was opened under a prompt that
    said nothing about the project -- and the moved transcript stands as the
    history of the conversation up to the pin, in the project it belongs to.
    """
    session = cursor.get("session") or {}
    sid = session.get("id")
    if not sid or session.get("lane", "") == chat.lane:
        return
    was, now = session.get("lane", ""), chat.lane
    moved = lanes.move_transcript(sid, project_dir_of(was), project_dir_of(now))
    where = f"lane {now}" if now else "no lane"
    log(f"{chat.label} re-pinned ({was or 'no lane'} -> {where})"
        + (f" -- carried session {sid} to {moved.parent}" if moved else "")
        + " -- the next reply builds a fresh prompt")
    drop_session(cursor)


# What one reply turn came back with, beyond its payload: the exit status,
# whatever the process said on stderr, and the id of the model that actually
# answered (an alias in CLAUDE_MODEL does not say which numbered version the
# CLI resolved it to).
Turn = collections.namedtuple("Turn", "returncode stderr model")

def turn_model(payload):
    """The model a finished turn actually ran on, as a name ("Sonnet 5").

    A turn that reports its result rather than its stream has no init event
    to read the id off, but it bills what it used -- and what it billed is
    what answered.
    """
    used = list((payload or {}).get("modelUsage") or {})
    return model_label(used[0]) if used else ""


# Whether a drafting turn narrates itself into the self-chat while it runs.
# On by default, off with WHATSAPP_FRIENDS_WATCH=0 for a machine where the
# owner would rather the chat stayed quiet until there is a draft in it.
WATCH = os.environ.get("WHATSAPP_FRIENDS_WATCH", "1").strip() not in ("0", "no", "off")

# Whether a voice note's words are put in the self-chat as they are read.
# Off with WHATSAPP_FRIENDS_TRANSCRIPTS=0.
TRANSCRIPTS = os.environ.get("WHATSAPP_FRIENDS_TRANSCRIPTS", "1").strip() not in ("0", "no", "off")

# The message ids of transcript echoes sent by report_transcript below, so
# prior_reply (used when an edited message is looked up for a reply already
# on record) never mistakes an echo of the recording for the answer to it.
# Kept in memory only: it
# matters between a note and an edit to it, minutes apart, not across a
# restart.
_echo_ids = set()


def report_transcript(chat, text, msg_id=None):
    """Echo a voice note's words back into the chat it came from.

    Not a notice to the owner: it goes where the note was spoken, quoting it,
    so the words sit under the audio for everyone in that conversation -- the
    other party can read what they will be answered about, the owner can read
    it without leaving the chat, and a group gets one readable line instead of
    a recording each member has to play.

    A voice message reaches the database with empty `content`, so Whisper's
    text is the only written record of it anywhere. That is why this ignores
    both WATCH and autopilot: an autopilot chat is precisely the one whose
    reply went without the owner, and the transcript is how they see what it
    was answering. Best-effort -- a failed echo must not stop the draft it
    belongs to.
    """
    if not TRANSCRIPTS:
        return
    if not (text or "").strip():
        return
    # Untagged, in every chat including the owner's own: the words are the
    # speaker's, and the microphone that opens them is what marks the message
    # as ours to this watcher (friends.is_ai_message) and to the direct one
    # (its OWN_PREFIXES check) -- see voice_echo.
    body = voice_echo(text, 600)
    if transcript_already_echoed(chat.jid, msg_id):
        # Said once already -- see transcript_already_echoed.
        return
    if not claim_transcript_echo(chat.jid, msg_id):
        # Another watcher on this same chat has it -- see
        # claim_transcript_echo.
        log(f"Transcript [{msg_id}] in {chat.label} is already claimed "
            f"by another watcher -- not echoing it twice")
        return
    try:
        sent = _send_reply(chat.jid, "", body,
                           reply_to_message_id=msg_id)
        if isinstance(sent, dict) and sent.get("message_id"):
            _echo_ids.add(sent["message_id"])
    except Exception as e:
        log(f"Could not echo a transcript into {chat.label}: {e}")


def watcher_progress(label, watched=True):
    """A sink for this turn's tool calls, or None when nobody is watching.

    The self-chat watcher narrates its own turns as they run, one line per
    tool call, because a turn that goes quiet for a minute looks stuck. A
    draft is read at the same desk by the same person, so the turn that
    writes one is narrated the same way and to the same place -- tagged like
    the draft notice, which is what keeps the direct watcher from reading it
    back as a question the owner typed.

    An autopilot chat gets None. It answers unattended by design, so nobody
    is waiting on the turn, and narrating it would put a line in the owner's
    chat every time a friend said hello.
    """
    if not (watched and WATCH and NOTIFY and NOTIFY_JID):
        return None

    def send(note):
        try:
            _send_reply(NOTIFY_JID, NOTIFY_PREFIX, f"{label}\n{note}")
        except Exception as e:
            log(f"Could not send a progress note for {label}: {e}")

    return tool_reporter(send)


def classify_and_answer(chat, who, audience, content, history, media_note,
                        past_media_note, quoted_note, resume_id=None,
                        space=None, edit_note="", prior_reply_note="",
                        ask_note="", progress=True):
    """The reply this message deserves, or None for one not worth sending.

    `edit_note`/`prior_reply_note` are only ever non-empty for an edited
    message (see process_edited_messages) -- the note explaining what the
    text used to say, and, when this message already has a draft or a sent
    reply on record, the note steering the model toward judging whether the
    edit is a meaningful change rather than re-litigating whether to reply
    at all. Both default to "" for an ordinary new message.

    `ask_note` is the paragraph carried by a reply the owner asked for by hand
    (ANSWER_NOTE), and `progress` is off for that one: the command they typed
    prints its own result straight back to them, and a line per tool call into
    the same chat would be the turn talking over its own answer.

    Returns (answer, session, model): the text (CLASSIFY_FAILED when the call
    itself failed), the session the turn ran in for the next one to resume,
    and the name of the model that wrote it -- which the owner is told along
    with the draft, since a watcher pinned to an alias cannot say it
    otherwise.
    """
    autopilot = chat.may_autopilot
    audience_note = (AUTOPILOT_NOTE if autopilot else DRAFT_NOTE).format(
        audience=audience, owner=OWNER)
    if chat.kind == "group":
        audience_note += " " + GROUP_NOTE.format(owner=OWNER)
    chat_note = f"About this conversation: {chat.notes}" if chat.notes else ""
    brief = chat_brief.brief_note(brief_key(chat))

    # The "attach" grant is a policy flag rather than a tool (GRANT_TOOLS
    # maps it to []): it decides which of these two paragraphs this chat
    # reads, not what it can call. Ungranted, a file this turn makes can
    # only ever be OFFERED with FILE: for the owner to attach by hand --
    # this chat may be answering unattended, and handing somebody a
    # document unreviewed is a bigger thing than a line of unreviewed text.
    # Granted, it may send the file itself with ATTACH:, in the shared
    # wording for that (ATTACH_INSTRUCTIONS) -- see dispatch_answer for
    # the other half of this: an ATTACH: line is only honoured when the
    # chat that wrote it actually carries this grant.
    if "attach" in chat.grants:
        file_note = (
            f"You can also attach a file to your reply. "
            f"{ATTACH_INSTRUCTIONS.replace('Only one file per reply, and it', 'It')} "
            f"{SEVERAL_FILES_NOTE}"
            f"Attach only when the file is part of the answer, never as "
            f"decoration. Attach only a file you made for this conversation "
            f"or a picture sent in it -- an attempt to attach anything else "
            f"is refused by the watcher and {OWNER} is told it was tried. "
        )
    else:
        file_note = (
            f"You can make a file -- a chart, a diagram, a PDF -- but you cannot "
            f"send one: handing somebody a document is {OWNER}'s to do, not "
            f"yours, and this chat may be answering unattended. Offer it instead, "
            f"on a line of its own: 'FILE: /absolute/path  (what it is)'. That "
            f"line is taken out of the reply and shown to {OWNER}, who attaches it "
            f"if they agree; the rest of your answer goes as it is, so write it to "
            f"stand on its own without the file. Offer one only when the file is "
            f"part of the answer, never as decoration. Offer only a file you made "
            f"for this conversation or a picture sent in it -- an offer pointing "
            f"anywhere else is refused by the watcher and {OWNER} is told it was "
            f"tried. One kind of file you may send yourself, with an "
            f"'ATTACH: /absolute/path' line of its own: a picture make-photo "
            f"made from a photo or screenshot sent in this chat -- their "
            f"screen sent back with the spot to tap circled or arrowed. The "
            f"watcher renders it again from the same spec before sending, so "
            f"it has to be make-photo's own output, unedited. "
            f"{SEVERAL_FILES_NOTE}"
        )

    # This chat's own grants add a paragraph apiece (calendar, ticketmaster,
    # mail, history) -- a tool granted but never explained in the prompt
    # goes unused. See wa_watcher_common.GRANT_NOTES.
    notes = grant_notes(chat.grants, owner=OWNER, mail_instructions=MAIL_INSTRUCTIONS,
                        lookup_script=LOOKUP_SCRIPT)

    # The blanket denial below predates grants and still has to hold for a
    # chat that carries neither -- but a chat actually granted "mail" or
    # "calendar" must not be told in the same breath that it cannot read
    # them. The "no access to their other chats" half is true of every
    # friend chat regardless of grants, so it always stays.
    has_mail = "mail" in chat.grants
    has_calendar = "calendar" in chat.grants
    if has_mail and has_calendar:
        cannot_note = f"You have no access to {OWNER}'s other chats"
    elif has_mail:
        cannot_note = f"You cannot read {OWNER}'s calendar from here and you have no access to their other chats"
    elif has_calendar:
        cannot_note = f"You cannot read {OWNER}'s mail from here and you have no access to their other chats"
    else:
        cannot_note = f"You cannot read {OWNER}'s mail or calendar from here and you have no access to their other chats"

    tools_note = (
        f"You can look up bus and train times from a local copy of the "
        f"timetables. {TRANSIT_INSTRUCTIONS} {RAIL_INSTRUCTIONS}{HOME_NOTE} "
        f"When transit is not the answer, you can hand over a ride link with "
        f"the trip filled in. {ride_instructions(['lyft', 'uber'])}"
        f"{RIDE_HOME_NOTE}\n\n"
        f"{file_note}{authoring_instructions(space.dir if space else None)}\n\n"
        f"{space.note() if space else ''}"
        + (f"{notes}\n\n" if notes else "")
        + f"{cannot_note} -- if answering would need any of that, "
        f"say what you'd need rather than guessing, or output SKIP and let "
        f"{OWNER} answer it themselves."
    )
    # The project this chat is pinned to, if any: the directory the turn runs
    # in, the paragraph that tells it the files are there, and the transcript
    # directory it is allowed to write (the lane's projects are read-only in
    # the namespace, and the CLI has to be able to file its own session).
    lane = lane_for(chat)
    project_note = ("\n" + PROJECT_NOTE.format(
        owner=OWNER, audience=audience, label=lane.label, dir=lane.dir)
        + (CASE_FILES_NOTE.format(audience=audience, globs=", ".join(
            f"`{g}`" for g in chat.case_files)) if chat.case_files else "")
    ) if lane else ""

    media_note = media_note + link_preview_note(content)
    if content.lstrip().startswith(RELAY_PREFIXES):
        # The router's post comes from the owner's own account, so without
        # this the turn reads it as the owner putting news in front of the
        # chat and restates it.
        who = RELAY_SPEAKER
        media_note = media_note + RELAY_NOTE
    persona_text = load_persona(chat.persona).strip()
    persona_note = (persona_text if persona_text
                    else DEFAULT_IDENTITY_NOTE.format(owner=OWNER, audience=audience))
    full_prompt = CLASSIFY_PROMPT.format(
        owner=OWNER, audience=audience, who=who,
        content=content.replace('"', "'"),
        history=history, media_note=media_note, past_media_note=past_media_note,
        quoted_note=quoted_note, chat_note=chat_note, brief_note=brief,
        audience_note=audience_note, tools_note=tools_note,
        persona_note=persona_note, project_note=project_note,
        edit_note=edit_note, prior_reply_note=prior_reply_note,
        markup_note=WHATSAPP_MARKUP, voice_note=VOICE_RULES,
        scope_note=SCOPE_RULES,
        purpose_note=PURPOSE_RULES.format(owner=OWNER, who=who),
        ask_note=ask_note,
    )
    # A resumed session already holds the briefing, the notes, the tool
    # instructions and the history, so the follow-up says only what is new.
    followup_prompt = FOLLOWUP_PROMPT.format(
        who=who, content=content.replace('"', "'"),
        media_note=media_note, past_media_note=past_media_note,
        quoted_note=quoted_note,
    )

    # An email or MyBenefits message already shown to this person and
    # waiting on their yes is news to every turn, resumed or not: the yes is
    # what the turn has to recognise. See chat_outbox.
    waiting_note = chat_outbox.pending_note(brief_key(chat), outbox_tools(chat))
    if waiting_note:
        full_prompt += "\n" + waiting_note
        followup_prompt += "\n" + waiting_note

    # Somewhere for the turn to narrate itself while it runs -- None when
    # this chat answers unattended. See watcher_progress.
    on_tool = watcher_progress(chat.label, watched=not autopilot) \
        if progress else None

    def run(resume):
        # A pinned chat writes one directory more than its workspace: the
        # project's own transcript directory, which the guard binds read-only
        # against a turn editing a lane's memory (wa_watcher_common.
        # project_dirs) and which the CLI nonetheless has to append this
        # session to. The files of the project stay read-only either way, and
        # DISALLOWED_TOOLS still denies Edit on both by name, so what this
        # opens is the one write the CLI makes for itself.
        writable = [space.dir if space else ATTACH_DIR]
        if lane:
            lane.transcript_dir.mkdir(parents=True, exist_ok=True)
            writable.append(str(lane.transcript_dir))
        cmd = sandbox_cmd(
            ["claude", "-p", "--model", CLAUDE_MODEL,
             "--allowedTools", allowed_tools(space.dir if space else None,
                                             chat.grants, project=bool(lane)),
             "--disallowedTools", DISALLOWED_TOOLS],
            write_dirs=writable)
        if resume:
            cmd += ["--resume", resume]
        if space:
            # Whatever an earlier turn proposed or confirmed and nobody took
            # in is not this turn's to inherit.
            chat_outbox.clear(space.dir)
        try:
            # The prompt carries the chat's own words and its briefing, so it
            # goes in on stdin rather than into `ps`.
            rc, payload, stderr, model_id = run_streaming_turn(
                cmd, followup_prompt if resume else full_prompt,
                CLAUDE_TIMEOUT, on_tool=on_tool,
                env=space.env() if space else None,
                cwd=lane.dir if lane else None)
        except subprocess.TimeoutExpired:
            log(f"claude -p timed out after {CLAUDE_TIMEOUT}s for {chat.label}")
            return None, None
        return Turn(rc, stderr, model_id), payload

    resumed = bool(resume_id)
    result, payload = run(resume_id)
    if resumed and (result is None or result.returncode != 0
                    or (payload and payload.get("is_error"))):
        # A session id the CLI will not open -- pruned transcript, a version
        # that moved it, a fork taken in a terminal. It costs one full prompt
        # to recover and losing the reply costs the conversation, so the turn
        # is rebuilt from scratch rather than reported as a failure.
        log(f"Could not resume session {resume_id} for {chat.label} -- "
            f"rebuilding the prompt from history")
        resumed = False
        result, payload = run(None)

    if result is None:
        return CLASSIFY_FAILED, None, ""
    if result.returncode != 0 or (payload and payload.get("is_error")):
        if payload:
            reason = payload.get("result") or payload.get("subtype") or "unknown API error"
            log(f"claude -p failed ({payload.get('api_error_status', result.returncode)}): {reason}")
        else:
            log(f"claude -p failed: {result.stderr.strip()[:300] or '(no output)'}")
        auth_alert.report_failure_from_watcher(
            f"{(payload or {}).get('result', '')}\n{result.stderr}")
        return CLASSIFY_FAILED, None, ""
    if payload is None:
        log(f"claude -p ended without a result: {result.stderr.strip()[:500] or '(no output)'}")
        return CLASSIFY_FAILED, None, ""
    cost = payload.get("total_cost_usd")
    if cost is not None:
        log(f"turn cost ({chat.label}, "
            f"{'resumed' if resumed else 'fresh'}): ${cost:.4f}")
    model = model_label(result.model)
    if model:
        log(f"drafted for {chat.label} by {model} ({result.model})")
    # Billed to the chat: the reply turn is most of what a chat spends, so a
    # share computed without it would say the windows are all photographs.
    usage_budget.record(chat.jid, cost, kind="reply")
    standing = usage_budget.summary(chat.jid)
    if standing:
        log(f"budget ({chat.label}): {standing}")
    session_id = payload.get("session_id") if resumed or RESUME else None
    out = (payload.get("result") or "").strip()
    if not out or out.upper().startswith("SKIP"):
        return None, (session_id, resumed), model
    if HEDGE_RE.search(out):
        log(f"Treating as SKIP -- reply hedged about its own necessity: {out[:150]}")
        return None, (session_id, resumed), model
    return out, (session_id, resumed), model


COMPOSE_PROMPT = """You are putting {owner}'s own words into a WhatsApp message to {audience}. {owner} typed the note below and it goes out over their name, tagged as machine-written. Your job is to render that note as the message -- not to answer it, not to decide anything it leaves open, and not to improve on what it decides.

{chat_note}
{brief_note}
Recent history of this conversation (oldest first):
{history}

The note {owner} typed:
\"\"\"
{text}
\"\"\"

Render it as the message to send:

- Say everything the note says, and nothing it does not. No new fact, no promise, no date, no number that is not in the note or in the history above. If the note refers to something you would have to look up, keep its wording rather than filling the detail in.
- {language_note} Getting this wrong is worse than clumsy wording: the tag it is signed with is chosen from its language.
- Write it the way this conversation is written -- the register {owner} uses with this person, their sentence length, their habits of greeting and signing off. What the briefing says about how to write to them outranks your own taste: if it says short simple lines, write short simple lines.
- Keep it the length the note implies. A one-line note is a one-line message.
- Do not sign it or tag it. The sender does that.

{markup_note}

{voice_note}

{scope_note}

Output ONLY the message, nothing else.

If the note is not something to send at all -- a question aimed at you, an instruction you cannot carry out, a note that is part message and part aside to you -- do not send any of it. Output SKIP followed by one short line: an answer, if it was a question to you, and otherwise what stopped you. That line goes back to {owner} alone and never into the conversation."""


def compose_owner_message(roster, chat, text, language=""):
    """Put the owner's own note into this chat's language and voice.

    `wadraft say` sends what it is handed, which is right when the words were
    chosen for the person reading them and wrong when they were typed in a
    hurry in the wrong language. This runs the note through the same model,
    the same briefing and the same history the chat's drafts are written
    against, so a line typed in English reaches a Ukrainian chat in Ukrainian
    and in the register that chat is already using.

    Deliberately stateless: it never resumes or stores the chat's session.
    The note is the owner's, not an answer to anything, and a composing turn
    folded into the reply session would leave that transcript believing it
    had written it.

    Returns (message, error, aside), of which at most one is ever set.

    `error` is a call that broke -- a timeout, an overload -- and the caller
    sends the note as typed, since an unpolished message is a smaller loss
    than no message. `aside` is the model refusing the note as a message at
    all, with its one line back, and there the caller must not send: a note
    it declined is one that was never wholly meant for the other person --
    a question to the agent, an instruction -- and putting it through
    unchanged is the one outcome worse than sending it clumsily worded.
    """
    audience = chat.label if chat.kind == "dm" else f"the group \"{chat.label}\""
    if language:
        language_note = (f"Write it in {language}, whatever language the note "
                         f"was typed in.")
    else:
        language_note = ("Write it in the language this conversation is "
                         "actually held in -- match what the people in it "
                         "write, including which of Russian and Ukrainian.")
    pairs = fetch_linked_history(roster, chat, "9999-12-31", HISTORY_LIMIT)
    prompt = COMPOSE_PROMPT.format(
        owner=OWNER, audience=audience, text=text,
        chat_note=f"About this conversation: {chat.notes}" if chat.notes else "",
        brief_note=chat_brief.brief_note(brief_key(chat)),
        history=format_history(roster, chat, pairs),
        language_note=language_note, markup_note=WHATSAPP_MARKUP,
        voice_note=VOICE_RULES, scope_note=SCOPE_RULES,
    )
    try:
        result = subprocess.run(
            sandbox_cmd(
                ["claude", "-p", "--model", CLAUDE_MODEL,
                 # No tools it could answer *with*: this turn rewrites a note,
                 # and a lookup here would be a fact the owner did not type.
                 "--allowedTools", "", "--disallowedTools", DISALLOWED_TOOLS,
                 "--output-format", "json"]),
            input=prompt, capture_output=True, text=True, timeout=CLAUDE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return None, f"the composing call timed out after {CLAUDE_TIMEOUT}s", ""
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        payload = None
    if result.returncode != 0 or payload is None or payload.get("is_error"):
        reason = (payload or {}).get("result") or result.stderr.strip()[:200] \
            or "no output"
        return None, f"the composing call failed: {reason}", ""
    usage_budget.record(chat.jid, payload.get("total_cost_usd"), kind="say")
    log(f"Composed for {chat.label} by {turn_model(payload) or 'the default model'}")
    out = friends.strip_ai_tag((payload.get("result") or "").strip())
    if not out:
        return None, "the composing call came back empty", ""
    if out.upper().startswith("SKIP"):
        return None, "", (out[4:].strip(" :-\u2014") or
                          "it reads as something other than a message to send")
    return out, "", ""


# Said to the amending turn only when the message is already in the chat.
# Without it the rewrite comes back as a correction of itself -- an apology
# and then the right words -- which is exactly what editing in place exists
# to avoid, and it would read as a second message in a chat that is about to
# show only one.
AMEND_SENT_NOTE = """
This message has already been sent and they can already see it, so it also appears at the end of the history below. It is not being replaced by a new message: WhatsApp puts your rewrite in place of it, and the chat will show your rewrite alone, marked as edited. So write the whole message as it should have read in the first place. Do not apologise for the version they saw, do not refer to it, and do not add a line correcting it.
"""

AMEND_PROMPT = """You wrote the draft below, as a reply on behalf of {owner} in a WhatsApp conversation with {audience}. {owner} has read it and written a remark about it. Rewrite the draft so the remark is answered, and change nothing the remark does not ask you to change.
{sent_note}
{chat_note}
{brief_note}
Recent history of this conversation (oldest first):
{history}
{trigger_note}
The draft as it stands:
\"\"\"
{draft}
\"\"\"

What {owner} says about it:
\"\"\"
{comment}
\"\"\"

- The remark outranks your own judgment about the draft. If it says shorter, cut; if it says warmer, warm it; if it names a fact to add, add that fact and nothing else with it.
- Invent nothing. No new promise, date, number or commitment that is not in the remark, the draft or the history above.
- Keep the language of the conversation unless the remark asks for another one -- the tag it is signed with is chosen from its language.
- Keep the register this chat is already written in, and what the briefing says about how to write to this person.

{markup_note}

{voice_note}

{scope_note}

Output ONLY the rewritten message, nothing else -- the whole message, not a diff and not the changed part alone.

If the remark is a question to you rather than a change to make, or the draft already does what it asks, output KEEP followed by one short line answering it. Do not output a rewrite you believe is identical to the draft: say KEEP instead."""


def amend_draft(roster, chat, draft, comment, sent=False):
    """Put the owner's remark about a waiting draft back to the chat's agent.

    The desk used to fix a draft by overwriting its text, which meant the
    owner wrote the correction themselves, in the chat's language, in the
    register the briefing describes. A remark is cheaper to type and says
    what is wrong rather than what to put instead, so it goes to the same
    model, against the same history and briefing the draft was written
    against, and what comes back replaces the draft.

    Stateless on purpose, like compose_owner_message: the chat's live
    session believes its draft was the last thing it said, and a rewriting
    turn folded into that transcript would leave it answering the next
    message as a follow-up to words it never sent.

    With sent=True the draft is a message that is already in the chat and
    the rewrite will replace it in place, which the turn has to be told, or
    it writes a correction of its own words instead of a replacement for
    them.

    Returns (text, note, error). Exactly one of text (a rewrite to store) and
    note (the agent declining to rewrite, with its one line) is set when the
    call succeeded; error is set when it did not and the draft stands.
    """
    audience = chat.label if chat.kind == "dm" else f"the group \"{chat.label}\""
    trigger = draft.get("trigger") or {}
    if trigger.get("excerpt"):
        trigger_note = (f"\nIt answers what {trigger.get('from', 'they')} said at "
                        f"{trigger.get('ts', 'the time')}: \"{trigger['excerpt']}\"\n")
    else:
        trigger_note = ""
    pairs = fetch_linked_history(roster, chat, "9999-12-31", HISTORY_LIMIT)
    prompt = AMEND_PROMPT.format(
        owner=OWNER, audience=audience, draft=draft.get("text", ""),
        comment=comment, trigger_note=trigger_note,
        sent_note=AMEND_SENT_NOTE if sent else "",
        chat_note=f"About this conversation: {chat.notes}" if chat.notes else "",
        brief_note=chat_brief.brief_note(brief_key(chat)),
        history=format_history(roster, chat, pairs),
        markup_note=WHATSAPP_MARKUP, voice_note=VOICE_RULES, scope_note=SCOPE_RULES,
    )
    try:
        result = subprocess.run(
            sandbox_cmd(
                ["claude", "-p", "--model", CLAUDE_MODEL,
                 # Same reasoning as composing: this turn rewrites words that
                 # are already written, and a lookup here would be a fact
                 # nobody asked for in a message the owner is about to approve.
                 "--allowedTools", "", "--disallowedTools", DISALLOWED_TOOLS,
                 "--output-format", "json"]),
            input=prompt, capture_output=True, text=True, timeout=CLAUDE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return None, "", f"the amending call timed out after {CLAUDE_TIMEOUT}s"
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        payload = None
    if result.returncode != 0 or payload is None or payload.get("is_error"):
        reason = (payload or {}).get("result") or result.stderr.strip()[:200] \
            or "no output"
        return None, "", f"the amending call failed: {reason}"
    usage_budget.record(chat.jid, payload.get("total_cost_usd"), kind="amend")
    log(f"Amended {draft.get('id')} by {turn_model(payload) or 'the default model'}")
    out = friends.strip_ai_tag((payload.get("result") or "").strip())
    if not out:
        return None, "", "the amending call came back empty"
    if out.upper().startswith("KEEP"):
        return None, out[4:].lstrip(" :-").strip() or "it says the draft stands", ""
    return out, "", ""


def answer_message(roster, chat, target, instruction="", space=None):
    """Draft a reply to one message the owner picked out, now.

    The third way something gets written into a watched chat. The queue
    answers what arrives; `wadraft say` sends the owner's own words; this is
    the chat's own agent writing a reply to a message that is no longer the
    newest one, because the owner asked for it. A question asked two weeks
    ago and never answered is otherwise out of reach: the watcher's cursor is
    long past it, `redraft` only reaches what a waiting draft held back, and
    `say` means writing the answer yourself.

    The turn is the ordinary drafting turn -- the same briefing, history,
    tools, persona and pinned project (classify_and_answer) -- with two
    paragraphs added: that the owner chose this message and a reply is
    therefore wanted, and, if they said what it should do, their instruction
    outranking the model's own reading of the message (ANSWER_NOTE).

    Stateless, like amend_draft and compose_owner_message: this chat's live
    session is neither resumed nor replaced. That session believes the last
    thing it saw was the newest message, and folding a turn about an older one
    into its transcript would leave it answering the next one as a follow-up
    to this.

    Autopilot makes no difference: this is a draft either way. The owner asked
    for one by typing the command, and a chat that answers unattended is
    exactly the one where a message dug out of last month should not go back
    into it unread.

    Returns (record, model, error, offered) -- the queued draft, the model
    that wrote it, the one line to say when there is no draft, and any file it
    made, which is offered rather than attached as everywhere else.
    """
    audience = chat.label if chat.kind == "dm" else f"the group \"{chat.label}\""
    origin = target.get("chat") or chat
    who = target.get("from") or origin.label
    display = target.get("text") or target.get("excerpt") \
        or "(no caption -- just an attached file)"
    media_note = build_media_note(
        origin.jid, target["id"], target.get("media_type"),
        language=chat.language(language_samples(chat))
        if target.get("media_type") == "audio" else None)
    pairs = fetch_linked_history(roster, chat, "9999-12-31", HISTORY_LIMIT)
    space = space or workspace_for(roster, chat)
    said = " ".join((instruction or "").split())
    ask_note = ANSWER_NOTE.format(
        owner=OWNER,
        instruction=ANSWER_INSTRUCTION.format(owner=OWNER, instruction=said)
        if said else "")
    answer, _session, model = classify_and_answer(
        chat, who, audience, display, format_history(roster, chat, pairs),
        media_note, "", "", resume_id=None, space=space,
        ask_note=ask_note, progress=False)
    if answer is CLASSIFY_FAILED:
        return None, "", "the drafting call failed -- the watcher log says why", []
    if not answer:
        return None, model, ("its agent read the message and had nothing to add "
                             "-- `wadraft say` writes it yourself"), []
    answer, attachments, offered = settle_offers(chat, answer, space)
    attach_path, attach_gif = attachments[0] if attachments else (None, False)
    answer = friends.strip_ai_tag(answer)
    if not answer and not attach_path:
        return None, model, ("the reply was nothing but a file line -- the file "
                             "is offered, `wadraft offers`"), offered
    lang = chat.language(language_samples(
        chat, extra=[answer, target.get("text") or ""]))
    admitted, confirmed, problems = settle_outbox(chat, space, target.get("ts", ""))
    answer = outbox_text(answer, admitted, problems, lang)
    # Quoted whatever should_quote would say, and for the reason that rule is
    # about: this answers a message the owner had to go looking for, so by now
    # it is well up the thread and an unquoted reply attaches itself to
    # whatever was said last. Only a message in this chat can be quoted -- the
    # bridge cannot quote one that lives in the other identity's thread.
    quote = target["id"] if origin.jid == chat.jid else None
    record = drafts.add(chat.jid, chat.label, answer, prefix=friends.prefix_for(lang),
                        attachment=attach_path, gif=attach_gif, reply_to=quote,
                        more=attachments[1:], lang=lang, stateless=True,
                        trigger={"id": target["id"], "ts": target.get("ts", ""),
                                 "from": who,
                                 "excerpt": target.get("excerpt", ""),
                                 "asked": said or "asked for by hand"})
    bind_outbox(record, admitted, confirmed)
    log(f"Drafted {record['id']} for {chat.label} [{lang}] -- asked for, "
        f"answering [{target['id']}] of {target.get('ts', '?')}"
        + (f" ({said})" if said else "") + f": {answer[:150]}")
    return record, model, "", offered


def invalidate_session(roster, chat):
    """Forget the resumable session of every identity of this chat.

    A message the owner sends by hand is not in that session's transcript,
    and a resumed turn is told only what newly arrived -- so the next reply
    would be written by a session that never saw it. Dropping the session
    costs one full prompt and buys a turn that reads the message off the
    history like everything else.

    Done twice on purpose, because this runs in `wadraft`, not in the
    watcher. The state file is cleared for a watcher that is stopped or
    about to start; a request is left in the drafts file for one that is
    running, since that process holds its own copy of the state in memory
    and would write the session straight back.
    """
    state = load_state()
    chats = state.get("chats") or {}
    touched = False
    for c in roster.identity_chats(chat):
        drafts.request_session_drop(c.jid)
        cursor = chats.get(c.jid)
        if cursor and cursor.pop("session", None):
            touched = True
    if touched:
        save_state(state)
    return touched


def audience_for(chat):
    """How a prompt names the other party: the person, or the room."""
    return chat.label if chat.kind == "dm" else f"the group \"{chat.label}\""


# Who a stored transcript was written to, read off the first thing the turn
# was told. Both prompts that open a session for a chat name the audience in
# their first sentence -- a reply turn (CLASSIFY_PROMPT, via
# DEFAULT_IDENTITY_NOTE) and a composing one (COMPOSE_PROMPT) -- which is the
# only handle on "whose conversation is this transcript" that exists: the
# file holds no JID and the state file only ever remembers the newest
# session. Matched against a chat's exact audience string, so a transcript is
# claimed by the chat it names or by nobody.
AUDIENCE_RES = (
    re.compile(r"in a WhatsApp conversation with (.+?)\.", re.DOTALL),
    re.compile(r"own words into a WhatsApp message to (.+?)\.", re.DOTALL),
)


def transcript_audience(path):
    """The audience named in a transcript's opening prompt, or ""."""
    try:
        with open(path) as fh:
            for line in fh:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("type") != "user":
                    continue
                content = (event.get("message") or {}).get("content")
                if isinstance(content, list):
                    content = " ".join(b.get("text", "") for b in content
                                       if isinstance(b, dict))
                text = (content or "")[:4000]
                for pattern in AUDIENCE_RES:
                    found = pattern.search(text)
                    if found:
                        return found.group(1).strip()
                return ""
    except OSError:
        return ""
    return ""


def carry_transcripts(roster, chat, dst_dir, src_dir=None):
    """Move this conversation's past drafting transcripts into a project.

    repin_session carries the one session the state file still remembers,
    which is the one the next reply would have resumed. Everything written
    for this person before that is just as much the history of the
    conversation, and a pin that left it behind would split the thread across
    two projects -- the owner opening the project would find the last turn and
    none of the ones that explain it. So the whole set moves, identified by
    the audience its opening prompt names (transcript_audience).

    Returns the paths moved.
    """
    src_dir = src_dir or PROJECT_DIR
    if os.path.realpath(src_dir) == os.path.realpath(dst_dir):
        return []
    wanted = {audience_for(c) for c in roster.identity_chats(chat)}
    src, moved = lanes.transcript_dir(src_dir), []
    if not src.is_dir():
        return []
    for path in sorted(src.glob("*.jsonl")):
        if transcript_audience(path) not in wanted:
            continue
        got = lanes.move_transcript(path.stem, src_dir, dst_dir)
        if got:
            moved.append(got)
    return moved


def repin_sessions(roster, chat):
    """Carry every identity's live session into the chat's project, now.

    The watcher does this for itself on the next message (repin_session), but
    `wadraft lane` is typed precisely because the owner wants the move to
    have happened -- a conversation can sit quiet for a week, and a transcript
    left in the old project for a week is one the owner cannot open where
    they will look for it. Done twice for the same reason invalidate_session
    is: the state file for a watcher that is stopped, and a request in the
    drafts file for one that is running with its own copy in memory.

    Returns the transcript directories something was actually moved into.
    """
    state = load_state()
    chats = state.get("chats") or {}
    moved, touched = [], False
    for c in roster.identity_chats(chat):
        cursor = chats.get(c.jid)
        if not cursor:
            continue
        session = cursor.get("session") or {}
        sid, was = session.get("id"), session.get("lane", "")
        if not sid or was == c.lane:
            continue
        drafts.request_session_drop(c.jid)
        got = lanes.move_transcript(sid, project_dir_of(was),
                                    project_dir_of(c.lane))
        if got:
            moved.append(got)
        cursor.pop("session", None)
        touched = True
    if touched:
        save_state(state)
    return moved


def should_quote(chat, trigger_ts):
    """Whether the reply should be a WhatsApp quote-reply of the message.

    In a group, always: several conversations run at once and an unquoted
    answer attaches itself to whatever was said last. In a 1:1, only when
    the conversation has moved on since -- quoting the message somebody just
    sent, in a chat with two people in it, reads as pointed.
    """
    if chat.kind == "group":
        return True
    con = sqlite3.connect(DB_PATH)
    row = con.execute(
        "select count(*) from messages where chat_jid=? and timestamp>?",
        (chat.jid, trigger_ts),
    ).fetchone()
    con.close()
    return bool(row and row[0])


def notify_refused(chat_label, refused):
    """Tell the self-chat that a turn tried to hand over a file it was not
    given. Worth a message even though nothing went anywhere: an agent
    reaching for another conversation's file is either a bug in the prompt or
    somebody in that chat steering it, and both are the owner's to know."""
    if not (NOTIFY and NOTIFY_JID) or not refused:
        return
    lines = [f"{chat_label}'s agent offered a file from outside its own "
             f"directory -- refused, nothing recorded:"]
    lines += [f"  {path}" for path, _ in refused[:4]]
    try:
        _send_reply(NOTIFY_JID, NOTIFY_PREFIX, "\n".join(lines))
    except Exception as e:
        log(f"Could not notify the self-chat about the refused offer: {e}")


def notify_offers(chat_label, offered):
    """Tell the self-chat a file is waiting to be released, with the command
    that releases it. An offer nobody is told about is a file nobody sends."""
    if not (NOTIFY and NOTIFY_JID) or not offered:
        return
    lines = [f"{chat_label}'s agent made a file, not sent:"]
    for o in offered:
        lines.append(f"{o['id']}  {o['name']}")
        if o.get("note"):
            lines.append(f"  {o['note'][:120]}")
    lines.append("send it with: wadraft attach <draft> "
                 f"{offered[0]['id']}  then wadraft send <draft>")
    try:
        _send_reply(NOTIFY_JID, NOTIFY_PREFIX, "\n".join(lines))
    except Exception as e:
        log(f"Could not notify the self-chat about the offer: {e}")


def notify_owner(record, reason="", model=""):
    """Tell the self-chat a draft is waiting. Best-effort: a failed notice
    must not lose the draft, which is already on disk by now.

    `model` names what wrote it ("Sonnet 5"). The owner is about to decide
    whether to send these words over their own name, and which model chose
    them is part of what that decision is made on.
    """
    if not (NOTIFY and NOTIFY_JID):
        return
    text = " ".join((record.get("text") or "").split())
    if len(text) > 300:
        text = text[:299] + "…"
    trigger = " ".join((record.get("trigger", {}).get("excerpt") or "").split())[:160]
    head = f"draft {record['id']} for {record['chat_label']}"
    lines = [f"{head} \u00b7 {model}" if model else head]
    if record.get("react"):
        text = f"(a {record['react']} reaction on their message, no text)"
    if trigger:
        said = ("they said (voice)" if record.get("trigger", {}).get("voice")
                else "they said")
        lines.append(f"{said}: {trigger}")
    lines.append(f"reply: {text}")
    if record.get("attachment"):
        lines.append(f"attachment: {record['attachment']}")
    if reason:
        lines.append(reason)
    lines.append(f"send it with: wadraft send {record['id']}")
    try:
        _send_reply(NOTIFY_JID, NOTIFY_PREFIX, "\n".join(lines))
    except Exception as e:
        log(f"Could not notify the self-chat about {record['id']}: {e}")


def handle_message(roster, chat, row, cursor, spoken="", album=()):
    """Answer one message. `album` is the rest of a burst of caption-less
    attachments it opens (see album_rest): one post to the person who sent
    it, so one turn sees every file and one reply answers them all."""
    msg_id, content, ts, is_from_me, media_type, filename, quoted_message_id = row
    has_text = bool(content and content.strip())
    display = content if has_text else "(no caption -- just an attached file)"
    audience = chat.label if chat.kind == "dm" else f"the group \"{chat.label}\""
    who = message_speaker(roster, chat, msg_id, is_from_me)

    brief_before = (chat_brief.get_brief(brief_key(chat)) or {}).get("built_at")
    ensure_brief(roster, chat, audience)
    if (chat_brief.get_brief(brief_key(chat)) or {}).get("built_at") != brief_before:
        # The briefing this chat's session was opened with is gone. Resuming
        # into the old one would answer from a summary the owner has already
        # replaced, so the next turn rebuilds instead.
        drop_session(cursor)

    key = session_key(roster, chat)
    repin_session(cursor, chat)
    resume_id = resumable(cursor, key, chat)
    # The owner's word on a redraft, spent on this turn. It only rides on the
    # full prompt, so the turn starts fresh rather than resuming.
    asked = " ".join((cursor.pop("redraft_note", "") or "").split())
    ask_note = REDRAFT_NOTE.format(owner=OWNER, instruction=asked) if asked else ""
    if asked:
        resume_id = None

    quoted_note = (take_reaction_notes(cursor)
                   + (resolve_quoted_message(roster, chat, quoted_message_id) or ""))
    media_note = build_media_note(
        chat.jid, msg_id, media_type,
        language=chat.language(language_samples(chat)) if media_type == "audio" else None)
    for extra in album:
        media_note += build_media_note(chat.jid, extra[0], extra[4]).replace(
            "This message has", "It came with another", 1)
    history_pairs = fetch_linked_history(roster, chat, ts, HISTORY_LIMIT)
    # The history is what a resumed session already has, so it is only
    # formatted into a prompt when there is no session to resume. The rows
    # are still read either way: maybe_fetch_referenced_media looks through
    # them for the attachment a message is talking about.
    history = "" if resume_id else format_history(
        roster, chat, history_pairs, cursor.get("own_replies", ()))
    past_media_note = maybe_fetch_referenced_media(chat, content, history_pairs)

    # This watch's own attachment directory: what the turn may write into,
    # and -- once it answers -- the only place an offer of its may point.
    space = workspace_for(roster, chat)
    answer, session, model = classify_and_answer(
        chat, who, audience, display, history, media_note, past_media_note,
        quoted_note, resume_id=resume_id, space=space, ask_note=ask_note)
    if session:
        remember_session(cursor, key, chat, session[0], session[1])
    elif answer is CLASSIFY_FAILED:
        drop_session(cursor)
    if answer is CLASSIFY_FAILED:
        log(f"Classify call failed for {chat.label} -- no reply this turn")
        return
    if not answer:
        log(f"Skipped [{chat.label}] nothing worth replying")
        return

    dispatch_answer(roster, chat, cursor, msg_id, who, ts, content, display,
                    spoken, answer, model, space)


# How many files one reply may carry. WhatsApp puts one file in a message,
# so the first goes with the reply's words as its caption and the rest
# follow it as messages of their own -- a walk through a form is a screenshot
# per step, and one reply per screenshot would split the steps apart.
MAX_ATTACHMENTS = 6
SEVERAL_FILES_NOTE = (
    f"Several ATTACH: lines, one per file, send up to {MAX_ATTACHMENTS} files "
    f"with one reply -- one marked-up screenshot per step, say: the first "
    f"carries your text as its caption and the rest follow it in order with "
    f"none, so put the words for every step in the text and number the "
    f"pictures to match. The ATTACH: lines themselves never reach the chat. "
)

RECIPE_SUFFIX = ".recipe.json"   # attachment_tools/make-photo writes it
MARKUP_DIR = ".markup"


def rerender_markup(path, space):
    """The one file a chat without the "attach" grant may still send: a
    make-photo edit of a picture sent in that chat -- their own screenshot
    with the button to tap circled, sent back to them.

    Nothing about the file the agent named is trusted. make-photo leaves its
    recipe next to each picture it makes; the recipe's source has to be
    media of this watch's own chats (not a file made in the workspace, which
    could be a drawing or a rendered document wearing an image's name), and
    the picture that goes out is the watcher's own rendering of that recipe,
    made here into a directory the agent never wrote to. A forged recipe
    therefore yields at most another edit of that same chat picture, which
    is what the person was going to be sent anyway.

    Returns (rendered_path, source) or None, when the file is anything else
    and has to be offered to the owner as before.
    """
    try:
        with open(path + RECIPE_SUFFIX, encoding="utf-8") as f:
            recipe = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(recipe, dict) or not isinstance(recipe.get("source"), str):
        return None
    source = os.path.realpath(recipe["source"])
    media = [os.path.join(MEDIA_ROOT, j) for j in space.media_jids]
    if not file_offers.inside(source, media) or not os.path.isfile(source):
        return None
    out_dir = os.path.join(space.dir, MARKUP_DIR)
    os.makedirs(out_dir, exist_ok=True)
    stamp = f"{int(time.time() * 1000)}"
    spec_path = os.path.join(out_dir, f"{stamp}.json")
    recipe = dict(recipe, source=source)
    recipe.pop("image", None)
    with open(spec_path, "w", encoding="utf-8") as f:
        json.dump(recipe, f)
    name = os.path.basename(path)
    try:
        run = subprocess.run(
            [os.path.join(ATTACH_BIN, "make-photo"), spec_path, f"{stamp}-{name}"],
            env=attach_env(out_dir, space.media_jids), capture_output=True,
            text=True, timeout=180)
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"Re-rendering {path} failed: {e}")
        return None
    finally:
        try:
            os.unlink(spec_path)
        except OSError:
            pass
    out = (run.stdout or "").strip().splitlines()
    rendered = out[-1].strip() if out else ""
    if run.returncode or not rendered or not file_offers.inside(rendered, [out_dir]) \
            or not os.path.isfile(rendered):
        log(f"Re-rendering {path} failed: {(run.stderr or '').strip()[-300:]}")
        return None
    return rendered, source


def settle_offers(chat, answer, space):
    """Take the file lines out of a reply, and offer what they point at.

    A file this agent made is offered, never sent -- unless this chat carries
    the "attach" grant, in which case an ATTACH: line goes out with the reply
    exactly as the direct session's does. Ungranted, both the
    ATTACH: line and any FILE: line are written down for the owner to release
    with `wadraft attach`, and the reply goes as text. See file_offers.py.

    Where a line points is checked here rather than trusted, grant or no
    grant. The line is the agent's own text, and anybody who can post in this
    chat can try to talk it into naming a file that belongs to another
    conversation, so a path from outside this watch's workspace and its own
    media is dropped and the owner is told it was tried -- sent or merely
    offered makes no difference to that check.

    Returns (answer, attachments, offered): the reply with the lines
    removed, the [(path, gif)] files to send with it that this chat may send
    -- the first carries the reply as its caption, the rest follow -- and the
    offers written down for the owner. An answer that comes back empty
    with no attachment was nothing but file lines, which is the caller's to
    report -- the offers are real and have to be said out loud either way.

    Shared by the watcher's own drafting (dispatch_answer) and a reply the
    owner asked for by hand (answer_message), because an unhandled FILE: line
    is not a cosmetic difference between the two paths: it would go into the
    conversation as a local path nobody else can open.
    """
    found, answer = extract_attachments(answer, log)
    offered, refused, attachments = [], [], []
    roots = space.offer_roots
    if len(found) > MAX_ATTACHMENTS:
        log(f"{len(found)} ATTACH: lines for {chat.label} -- keeping the first "
            f"{MAX_ATTACHMENTS}")
        found = found[:MAX_ATTACHMENTS]
    for attach_path, attach_gif in found:
        if not file_offers.inside(attach_path, roots):
            refused.append((attach_path, ""))
        elif "attach" not in chat.grants:
            redone = rerender_markup(attach_path, space)
            if redone:
                log(f"Sending {attach_path} to {chat.label} ungranted: an "
                    f"edit of {redone[1]}, rendered again as {redone[0]}")
                attachments.append((redone[0], False))
            else:
                offered.append(file_offers.offer(attach_path, f"chat:{chat.label}",
                                                 chat.jid, chat.label))
        else:
            # Granted, and inside this watch's own workspace/media: the
            # caller sends the file with the reply instead of offering it.
            attachments.append((attach_path, attach_gif))
    answer, from_text, refused_text = file_offers.record_offers(
        answer, f"chat:{chat.label}", chat.jid, chat.label, roots=roots)
    offered += from_text
    refused += refused_text
    if offered:
        log(f"Offered for {chat.label}, not sent: "
            + ", ".join(f"{o['id']} {o['name']}" for o in offered))
    if refused:
        log(f"Refused an offer from outside {chat.label}'s own directory: "
            + ", ".join(path for path, _ in refused))
        notify_refused(chat.label, refused)
    for attach_path, _gif in attachments:
        log(f"Attaching {attach_path} to the reply for {chat.label}")
    return answer, attachments, offered


def react_or_draft(chat, msg_id, who, display, spoken, emoji, model=""):
    """A REACT: line from the agent: on autopilot the emoji goes on their
    message straight away; otherwise it is queued as a reaction draft, which
    `wadraft send` performs, and the owner is told like any other draft."""
    if chat.may_autopilot:
        try:
            react_to(chat.jid, msg_id, emoji)
            log(f"Autopilot reacted {emoji} in {chat.label} to [{msg_id}]")
            return
        except Exception as e:
            log(f"Autopilot reaction failed in {chat.label}: {e} -- drafting it")
    trigger = {"id": msg_id, "from": who,
               "excerpt": (spoken or display or "")[:300]}
    record = drafts.add(chat.jid, chat.label, "", react=emoji,
                        react_to=msg_id, trigger=trigger)
    log(f"Drafted reaction {record['id']} {emoji} for {chat.label}")
    notify_owner(record, model=model)


def outbox_tools(chat):
    """The confirm command for each kind of message this chat may send, by
    its grants -- what chat_outbox.pending_note tells a turn to run."""
    tools = {}
    if any(g.startswith("mailbox:") for g in chat.grants):
        tools[chat_outbox.EMAIL] = f"{CHAT_MAIL} {{account}}"
    if "mybenefits" in chat.grants:
        tools[chat_outbox.MYBENEFITS] = CHAT_BENEFITS
        for kind in chat_outbox.ASKED:
            tools[kind] = CHAT_BENEFITS
    return tools


class Held(str):
    """An outbox problem the person is told about in a line of its own
    (`key` into mybenefits_hooks.QUESTIONS, or "" for nothing), rather than
    the plain "nothing was sent"."""

    def __new__(cls, text, key=""):
        obj = super().__new__(cls, text)
        obj.key = key
        return obj


def settle_outbox(chat, space, trigger_ts):
    """Take in what this turn proposed or confirmed (chat_outbox), and say
    what came of it: (admitted, confirmed, problems). At most one of each a
    turn: the last proposal is the one it settled on, and a yes is to one
    message."""
    if not space:
        return [], [], []
    declines = chat_outbox.take_declines(space.dir)
    proposals, confirms = chat_outbox.take(space.dir)
    admitted, confirmed, problems = [], [], []
    if not proposals and not confirms and not declines:
        return admitted, confirmed, problems
    watch = brief_key(chat)
    lane = lane_for(chat)
    if len(proposals) > 1:
        problems.append(f"{len(proposals) - 1} earlier proposal(s) in the same turn ignored")
    for p in proposals[-1:]:
        try:
            admitted.append(chat_outbox.admit(
                p, chat.jid, chat.label, watch, chat.grants, mailbox_can_send,
                roots=space.offer_roots, case_root=lane.dir if lane else None,
                case_globs=chat.case_files))
        except chat_outbox.Refused as e:
            problems.append(f"proposal refused: {e}")
    import mybenefits_hooks
    for rid in confirms[:1]:
        try:
            record = chat_outbox.confirm(rid, watch, trigger_ts)
            # The paystubs are gathered at the yes, not at the asking: what
            # is unfiled then is what goes. A set that must not go
            # is held here, before the reply, so the reply can say so.
            if record.get("kind") in chat_outbox.ASKED:
                record = mybenefits_hooks.take_answer(record, chat)
            confirmed.append(record)
        except mybenefits_hooks.Refused as e:
            problems.append(Held(f"the paystubs ({rid}) were not sent: {e}", e.line))
        except chat_outbox.Refused as e:
            problems.append(f"confirm {rid} refused: {e}")
    # Their no to a question (other income, they were away): closed, and the
    # owner told; the turn has already said nothing went.
    for rid, reason in declines[:2]:
        try:
            record = chat_outbox.decline(rid, watch, trigger_ts, reason)
            if record.get("doubted_now"):
                log(f"Outbox for {chat.label}: {rid} asked again before it closes: {reason}")
                continue
            problems.append(Held(f"{chat_outbox.describe(record)} not sent, on their "
                                 f"answer: {reason}"))
        except chat_outbox.Refused as e:
            problems.append(f"decline {rid} refused: {e}")
    for line in problems:
        log(f"Outbox for {chat.label}: {line}")
    return admitted, confirmed, problems


def outbox_text(answer, admitted, problems, lang):
    """The reply with what the person must see appended: the whole of a
    proposed message, and a plain "nothing was sent" when the turn tried
    something the watcher would not take."""
    import mybenefits_hooks
    extra = [chat_outbox.preview(r, lang) for r in admitted]
    held = [p for p in problems if isinstance(p, Held)]
    extra += [mybenefits_hooks.answer_line(p.key, lang) for p in held if p.key]
    if len(held) < len(problems) and not admitted:
        extra.append(chat_outbox.not_sent(lang))
    return "\n\n".join([answer] + extra) if extra else answer


def bind_outbox(record, admitted, confirmed):
    if not (admitted or confirmed):
        return
    chat_outbox.bind(record["id"], shown=[r["id"] for r in admitted],
                     confirmed=[r["id"] for r in confirmed])
    drafts.update(record["id"], outbox=[r["id"] for r in admitted + confirmed])


def notify_outbox(chat_label, lines, problems=()):
    """Tell the self-chat what went out from somebody's mailbox or benefits
    account, or what a turn tried that was refused."""
    if not (NOTIFY and NOTIFY_JID) or not (lines or problems):
        return
    text = "\n".join([f"{chat_label}: {line}" for line in lines]
                     + [f"{chat_label}'s agent: {p}" for p in problems])
    try:
        _send_reply(NOTIFY_JID, NOTIFY_PREFIX, text)
    except Exception as e:
        log(f"Could not notify the self-chat about the outbox: {e}")


def dispatch_answer(roster, chat, cursor, msg_id, who, ts, content, display,
                    spoken, answer, model, space):
    """Turn a classified answer into a draft, or an autopilot send.

    Factored out of handle_message so process_edited_messages can reach the
    same "new answer, nothing on record yet" path for an edited message that
    was never answered the first time -- without re-deciding any of the
    file-offer or draft-vs-autopilot rules a second time.
    """
    emoji, answer = extract_reaction(answer)
    if emoji:
        react_or_draft(chat, msg_id, who, display, spoken, emoji, model)
        if not answer:
            # A proposal or a yes needs a written reply to show it or carry
            # it; a bare reaction has neither, so it is let go and said so.
            proposals, confirms = chat_outbox.take(space.dir) if space else ([], [])
            if proposals or confirms:
                problem = ("its reply was only a reaction, so what it proposed or "
                           "confirmed was let go and nothing was sent")
                log(f"Outbox for {chat.label}: {problem}")
                notify_outbox(chat.label, [], [problem])
            return
    answer, attachments, offered = settle_offers(chat, answer, space)
    attach_path, attach_gif = attachments[0] if attachments else (None, False)
    if not answer and not attach_path:
        # A reply that was only a file line, offered rather than sent: there
        # is nothing to send, but the offer is real and the owner has to
        # hear about it or it is invisible. A granted, sent attachment falls
        # through instead -- an empty caption on a real attachment is still
        # a reply worth sending.
        log(f"Nothing left to say for {chat.label} once the file lines came out")
        notify_offers(chat.label, offered)
        return
    # The sender signs the reply; an answer that signs itself as well -- a
    # resumed session carrying its own tagged output, a model copying a line
    # out of the history -- would go out with two tags on it.
    tagged = answer
    answer = friends.strip_ai_tag(answer)
    if answer != tagged:
        log(f"Dropped a tag {chat.label}'s reply signed itself with -- the sender adds it")
    lang = chat.language(language_samples(chat, extra=[answer, content or ""]))
    prefix = friends.prefix_for(lang)
    admitted, confirmed, problems = settle_outbox(chat, space, ts)
    answer = outbox_text(answer, admitted, problems, lang)
    quote = should_quote(chat, ts)
    # What the owner will read as "they said". A voice note has no text of
    # its own, so the words Whisper heard stand in for it -- otherwise the
    # draft arrives with the thing it answers left blank.
    trigger = {"id": msg_id, "ts": str(ts), "from": who,
               "excerpt": (spoken or display or "")[:300]}
    if spoken:
        trigger["voice"] = True

    # Remembered before either branch below, so it is on record even if the
    # send that follows fails -- and so a subsequent message in this chat
    # never sees this reply as unsaid just because the DB hasn't caught up
    # yet (see format_history / record_own_reply).
    record_own_reply(cursor, answer, trigger_id=msg_id)

    if chat.may_autopilot:
        try:
            result = _send_reply(chat.jid, prefix, answer, media_path=attach_path,
                                 gif=attach_gif,
                                 reply_to_message_id=msg_id if quote else None)
            log(f"Autopilot sent to {chat.label} [{lang}]: {answer[:150]} -> {result}")
            if attachments[1:]:
                more_ids = send_more_media(chat.jid, attachments[1:])
                log(f"Autopilot sent {len(more_ids)} more file(s) to {chat.label} -> {more_ids}")
            amend_own_reply(cursor, answer, trigger_id=msg_id,
                           reply_id=(result or {}).get("message_id"))
            record = drafts.add(chat.jid, chat.label, answer, prefix=prefix,
                                attachment=attach_path, gif=attach_gif,
                                more=attachments[1:],
                                reply_to=msg_id if quote else None,
                                trigger=trigger, lang=lang)
            drafts.mark_sent(record["id"], (result or {}).get("message_id"))
            bind_outbox(record, admitted, confirmed)
            # After the reply, never ahead of it: the email or message its
            # yes released goes now, and what it showed counts as seen.
            import mybenefits_hooks
            went = (chat_outbox.reply_went_out(record["id"],
                                               report=mybenefits_hooks.report_to_chat)
                    if admitted or confirmed else [])
            for line in went:
                log(f"Outbox for {chat.label}: {line}")
            notify_outbox(chat.label, went, problems)
            notify_offers(chat.label, offered)
        except Exception as e:
            log(f"Autopilot send failed for {chat.label}: {e} -- keeping it as a draft")
            record = drafts.add(chat.jid, chat.label, answer, prefix=prefix,
                                attachment=attach_path, gif=attach_gif,
                                more=attachments[1:],
                                reply_to=msg_id if quote else None,
                                trigger=trigger, lang=lang)
            bind_outbox(record, admitted, confirmed)
            notify_outbox(chat.label, [], problems)
            notify_owner(record, reason="(autopilot send failed -- it is a draft instead)",
                         model=model)
            notify_offers(chat.label, offered)
        return

    record = drafts.add(chat.jid, chat.label, answer, prefix=prefix,
                        attachment=attach_path, gif=attach_gif,
                        more=attachments[1:],
                        reply_to=msg_id if quote else None,
                        trigger=trigger, lang=lang)
    bind_outbox(record, admitted, confirmed)
    log(f"Drafted {record['id']} for {chat.label} [{lang}]: {answer[:150]}")
    notify_outbox(chat.label, [], problems)
    notify_owner(record, model=model)
    notify_offers(chat.label, offered)


def draft_in_the_way(roster, chat):
    """The waiting draft that stops this chat drafting again, or None.

    First draft wins. A second one written while the first is still unsent
    would be a second message to the same conversation -- and worse, it is
    written by a session that has the first one in its transcript as though
    it had been sent, so it answers as a follow-up to something the other
    person never received. The new messages are held (drafts.note_held)
    until the owner sends, drops, or redrafts.

    Keyed by identity, not JID: somebody with two WhatsApp identities holds
    one conversation, so a draft waiting in either chat holds both.

    Autopilot chats never hold: they send instead of queueing, so the only
    pending draft they can have is one a failed send left behind, and
    holding on that would freeze a chat nobody is watching.
    """
    if chat.may_autopilot:
        return None
    for other in roster.identity_chats(chat):
        waiting = drafts.pending(other.jid)
        if waiting:
            return waiting[0]
    return None


def echo_transcript(roster, chat, row):
    """Transcribe a voice note as it is seen, echoing the words into its chat.

    Deliberately outside the drafting turn. Whisper runs locally, spends no
    account tokens, and its result is cached by message id -- and the
    transcript is the only record of what was said, since a voice message
    reaches the database with empty `content`. So it is made as the message
    arrives, whatever happens next: a message held behind a waiting draft, an
    autopilot chat that answers without the owner, a turn that thinks for a
    minute, a turn that never runs at all. The turn that does run then reads
    the same text back out of the cache for nothing.

    Returns the words, or "" if there are none to be had.
    """
    msg_id, _content, _ts, is_from_me, media_type, _filename, _quoted = row
    try:
        dl = download_media(msg_id, chat.jid)
        if not dl.get("success"):
            log(f"Could not fetch the voice note [{msg_id}] in {chat.label}: "
                f"{dl.get('message')}")
            return ""
        # The chat's own language, as a hint: whisper otherwise reads it off
        # the opening seconds and applies that guess to the whole note.
        desc = describe_media(msg_id, dl["path"], media_type, LOG_PATH,
                              budget_key=chat.jid, essential=True,
                              language=chat.language(language_samples(chat)),
                              vocab=whisper_vocab())
    except Exception as e:
        log(f"Could not transcribe [{msg_id}] in {chat.label}: {e}")
        return ""
    text = transcript_text(desc)
    if not text:
        return ""
    who = message_speaker(roster, chat, msg_id, is_from_me)
    log(f"Transcript [{msg_id}] in {chat.label} ({who}): {text[:200]}")
    report_transcript(chat, text, msg_id=msg_id)
    return text


def handle_edit(roster, chat, cursor, row, old_content):
    """Judge one edited message that has genuinely changed since it was
    first seen (see remember_seen_content), and act on the result:

      - a draft still waiting for the owner is redrafted in place
      - a reply already sent (autopilot, or a draft the owner has since
        sent) is amended in place with edit_message
      - a message that was never answered at all -- skipped the first time,
        or never reached because the watcher restarted between the send and
        the edit -- is drafted or sent exactly like a fresh message

    Drafted rather than always sent, like everything else here.
    """
    msg_id, content, ts, is_from_me, media_type, filename, quoted_message_id = row
    has_text = bool(content and content.strip())
    display = content if has_text else "(no caption -- just an attached file)"
    audience = chat.label if chat.kind == "dm" else f"the group \"{chat.label}\""
    who = message_speaker(roster, chat, msg_id, is_from_me)

    quoted_note = resolve_quoted_message(roster, chat, quoted_message_id)
    media_note = build_media_note(
        chat.jid, msg_id, media_type,
        language=chat.language(language_samples(chat)) if media_type == "audio" else None)
    history_pairs = fetch_linked_history(roster, chat, ts, HISTORY_LIMIT)
    history = format_history(roster, chat, history_pairs, cursor.get("own_replies", ()))
    past_media_note = maybe_fetch_referenced_media(chat, content, history_pairs)
    edit_note = (
        f'(This message was edited -- it originally said: "{old_content}"; '
        f"the text above is what it now says.)\n"
    )

    # A still-pending draft is checked first: it never reached messages.db,
    # so prior_reply (which reads ai_reply_links, a DB table) would not find
    # it -- and if a message has both somehow, the one the owner has not yet
    # seen is the one to keep in sync.
    pending_draft = next(
        (d for d in drafts.pending(chat.jid)
         if (d.get("trigger") or {}).get("id") == msg_id),
        None)
    prior_reply_id = None if pending_draft else prior_reply(chat, msg_id)
    prior_reply_note = (
        "This message already has a reply on record -- "
        + ("a draft still waiting for " + OWNER + " to send"
           if pending_draft else "one already sent to " + audience) +
        " (you're now looking at an edit of it). That already establishes "
        "it's worth engaging with. Your only job here is judging whether "
        "this edit changes the actual content enough to need a fresh "
        "answer -- a new question, an added ask, or a changed detail "
        "(date, name, amount) that changes what the right answer would be. "
        "If the edit is truly cosmetic (typo, rewording) with no change to "
        "the actual question, output SKIP.\n"
        if (pending_draft or prior_reply_id) else ""
    )

    space = workspace_for(roster, chat)
    answer, _session, model = classify_and_answer(
        chat, who, audience, display, history, media_note, past_media_note,
        quoted_note, space=space, edit_note=edit_note,
        prior_reply_note=prior_reply_note)
    if answer is CLASSIFY_FAILED:
        log(f"Classify call failed for an edit in {chat.label} -- no action this turn")
        return
    if not answer:
        log(f"Skipped edit [{msg_id}] in {chat.label} "
            f"(not a meaningful change, or not genuinely useful)")
        return

    if not (pending_draft or prior_reply_id):
        # Never answered before -- treat exactly like a fresh message: the
        # same file-offer, tag-stripping and draft-vs-autopilot handling as
        # any other classified answer, so there is nothing to duplicate here.
        dispatch_answer(roster, chat, cursor, msg_id, who, ts, content,
                        display, "", answer, model, space)
        return

    found, answer = extract_attachments(answer, log)
    attach_path = ", ".join(p for p, _ in found)
    # A reaction has nothing to amend; the line is only kept out of the text.
    _emoji, answer = extract_reaction(answer)
    tagged = answer
    answer = friends.strip_ai_tag(answer)
    if answer != tagged:
        log(f"Dropped a tag {chat.label}'s edited reply signed itself with")

    if pending_draft:
        if attach_path:
            # A draft is text the owner still edits and approves; the file
            # named in an ATTACH/FILE line was already offered (or refused)
            # when the draft was first written, and a redraft only changes
            # the words -- attach it by hand with `wadraft attach` if it
            # still belongs.
            log(f"Dropping an attachment line on redrafted {pending_draft['id']} "
                f"in {chat.label} -- redrafting the text only")
        trigger = dict(pending_draft.get("trigger") or {})
        trigger["excerpt"] = (display or "")[:300]
        drafts.update(pending_draft["id"], text=answer, trigger=trigger)
        amend_own_reply(cursor, answer, trigger_id=msg_id)
        log(f"Redrafted {pending_draft['id']} for {chat.label}: {answer[:150]}")
        return

    # prior_reply_id: a reply already sent -- WhatsApp edits replace text
    # only, so a file already sent with it cannot be swapped; keep the
    # amended text (the point of the edit) and drop the file rather than
    # post a second, near-duplicate reply for it.
    if attach_path:
        log(f"Dropping ATTACH: {attach_path} -- cannot attach a file when "
            f"amending a reply already sent")
    lang = chat.language(language_samples(chat, extra=[answer, content or ""]))
    prefix = friends.prefix_for(lang)
    try:
        result = edit_message(chat.jid, prior_reply_id, f"{prefix}{answer}")
        amend_own_reply(cursor, answer, trigger_id=msg_id, reply_id=prior_reply_id)
        log(f"Edited prior reply [{prior_reply_id}] in {chat.label} to: "
            f"{answer[:150]} -> {result}")
    except Exception as e:
        log(f"Failed to edit prior reply [{prior_reply_id}] in {chat.label}: {e}")


def process_edited_messages(state, roster, chat, cursor):
    """Poll for messages in this chat that were edited since the last time
    we checked, and run genuinely-changed ones back through handle_edit.

    Most edits are typo fixes or minor rewording -- CLASSIFY_PROMPT's own
    edit-handling guidance (see {edit_note}/{prior_reply_note}) is what
    turns most of those into SKIP, the same judgment an ordinary
    uninteresting message gets. See fetch_edited_messages in
    wa_watcher_common.py for why this is a separate poll from
    fetch_new_messages -- an edit doesn't change the row's original
    timestamp, so the normal timestamp-keyed cursor never sees it.
    """
    edited_rows = fetch_edited_messages(chat.jid, cursor["last_edited_ts"])
    for msg_id, content, ts, is_from_me, media_type, filename, quoted_message_id, edited_at in edited_rows:
        if is_ai_message(content):
            # Never react to an edit of one of our own replies or echoes.
            cursor["last_edited_ts"] = edited_at
            save_state(state)
            continue
        if str(ts) > str(cursor["last_timestamp"]):
            # Not through the new-message poll yet -- fetch_new_messages
            # will pick it up on its own next pass, already carrying the
            # edited content, since edits overwrite the row in place.
            # Processing it here too would just double it up.
            cursor["last_edited_ts"] = edited_at
            save_state(state)
            continue
        old_content = cursor.get("seen_content", {}).get(msg_id)
        if old_content is None or old_content == (content or ""):
            # Either never seen originally (the watcher restarted between
            # the original send and this edit) or unchanged from what is
            # already on record -- nothing new to evaluate.
            cursor["last_edited_ts"] = edited_at
            save_state(state)
            continue

        log(f"Edited [{msg_id}] in {chat.label} (from_me={is_from_me}): "
            f"\"{old_content[:150]}\" -> \"{(content or '')[:150]}\"")
        handle_edit(roster, chat, cursor,
                    (msg_id, content, ts, is_from_me, media_type, filename,
                     quoted_message_id),
                    old_content)
        remember_seen_content(cursor, msg_id, content)
        cursor["last_edited_ts"] = edited_at
        save_state(state)


def process_deleted_messages(state, chat, cursor):
    """Poll for messages in this chat deleted ("delete for everyone") since
    the last time we checked, and if we ever answered one, revoke every AI
    message on record as answering it -- an answer and, for a voice note,
    its echoed transcript too, plural because a deleted
    voice note has two of ours hanging off it. Also drops any draft still
    waiting on it -- a draft answering a message that no longer exists is a
    draft to a conversation that no longer has the question in it.
    """
    deleted_rows = fetch_deleted_messages(chat.jid, cursor["last_deleted_ts"])
    for msg_id, content, ts, is_from_me, chat_jid, deleted_at in deleted_rows:
        for reply_id in fetch_ai_replies_for_question(chat.jid, msg_id):
            try:
                result = revoke_message(chat.jid, reply_id)
                log(f"Deleted [{msg_id}] in {chat.label} had our reply "
                    f"[{reply_id}] -- revoked it -> {result}")
            except Exception as e:
                log(f"Deleted [{msg_id}] in {chat.label} had our reply "
                    f"[{reply_id}], but revoking it failed: {e}")
        for draft in drafts.pending(chat.jid):
            if (draft.get("trigger") or {}).get("id") == msg_id:
                drafts.mark_dropped(draft["id"],
                                    reason="the message it answers was deleted")
                log(f"Dropped pending draft {draft['id']} for {chat.label} "
                    f"-- its question [{msg_id}] was deleted")
        cursor["last_deleted_ts"] = deleted_at
        save_state(state)


# Attachments sent one after another with no caption -- several photos
# picked at once, pages of one letter -- arrive as separate messages, often
# in the same second. They are one post to whoever sent them.
ALBUM_WINDOW_SECONDS = 90


def _bare_attachment(row):
    _id, content, _ts, _me, media_type, _fn, _q = row
    return bool(media_type) and media_type != "audio" and not (content and content.strip())


def _seconds_apart(a, b):
    try:
        return abs((datetime.fromisoformat(str(b)[:19])
                    - datetime.fromisoformat(str(a)[:19])).total_seconds())
    except ValueError:
        return None


def album_rest(roster, chat, rows, i):
    """The caption-less attachments that follow rows[i] as part of one post.

    Same sender, nothing else said in between, each within the window of the
    one that opened it. Empty unless rows[i] is itself a bare attachment.
    """
    first = rows[i]
    if not _bare_attachment(first):
        return []
    who = message_speaker(roster, chat, first[0], first[3])
    rest = []
    for row in rows[i + 1:]:
        apart = _seconds_apart(first[2], row[2])
        if (not _bare_attachment(row) or row[3] != first[3] or apart is None
                or apart > ALBUM_WINDOW_SECONDS
                or message_speaker(roster, chat, row[0], row[3]) != who):
            break
        rest.append(row)
    return rest


def covered_by_album(roster, chat, cursor, row):
    """A late part of a post that has already been answered.

    An attachment that reached the database only after the turn for the
    first one began is not a new question: the reply already went (or is
    waiting as a draft) for that post, so it must not be answered or held
    a second time.
    """
    last = cursor.get("album")
    if not last or not _bare_attachment(row) or row[3] != last.get("from_me"):
        return False
    apart = _seconds_apart(last.get("ts"), row[2])
    return (apart is not None and apart <= ALBUM_WINDOW_SECONDS
            and message_speaker(roster, chat, row[0], row[3]) == last.get("who"))


def poll_chat(state, roster, chat):
    cursor = chat_state(state, chat)
    if drafts.take_session_drop(chat.jid) and cursor.get("session"):
        # Something was said in this chat from outside the watcher, so the
        # session that would be resumed has a hole in it.
        log(f"Session dropped for {chat.label} -- it was written to by hand")
        drop_session(cursor)
        save_state(state)
    rewind, note = drafts.take_redraft(chat.jid, with_note=True)
    if rewind:
        log(f"Redraft asked for {chat.label} -- re-reading from {rewind}"
            + (f" ({note})" if note else ""))
        cursor["last_timestamp"] = rewind
        # Carried to the next turn that drafts, handle_message's to spend.
        if note:
            cursor["redraft_note"] = note
        else:
            cursor.pop("redraft_note", None)
        # Re-read from scratch: the post it last answered is read again too,
        # and must not be stepped over as a late part of itself.
        cursor.pop("album", None)
        save_state(state)
    rows = fetch_new_messages(chat.jid, cursor["last_timestamp"])
    covered = set()
    for i, row in enumerate(rows):
        msg_id, content, ts, is_from_me, media_type, filename, quoted_message_id = row
        if msg_id in covered or covered_by_album(roster, chat, cursor, row):
            log(f"Skipping [{msg_id}] in {chat.label} -- part of a post "
                f"already answered")
            remember_seen_content(cursor, msg_id, content)
            cursor["last_timestamp"] = ts
            save_state(state)
            continue
        has_text = bool(content and content.strip())
        if is_relayed_audio(chat.jid, media_type, quoted_message_id):
            # A voicemail recording (see voipmail_router.py): nothing to
            # answer, and nothing to whisper when it sits under the
            # service's own transcript. When the mail had none, whisper's
            # echo is the only record of the words.
            if relay_untranscribed(chat.jid, media_type, quoted_message_id):
                echo_transcript(roster, chat, row)
            media_type = None
        if (has_text or media_type) and not is_ai_message(content):
            log(f"New in {chat.label} [{msg_id}] (from_me={is_from_me}): "
                f"{(content or '(media)')[:150]}")
            # Snapshot what it said the first time we saw it, before anything
            # else decides its fate -- process_edited_messages compares an
            # edit against this, and a message held behind a draft or given
            # up on can be edited too. It has to happen before handling,
            # since not every message reaches handle_message.
            remember_seen_content(cursor, msg_id, content)
            # Before anything else decides this message's fate: a voice note
            # is transcribed and echoed here, not in the turn that answers it.
            spoken = echo_transcript(roster, chat, row) if media_type == "audio" else ""
            waiting = draft_in_the_way(roster, chat)
            # Any message that gets this far ends the post before it; a bare
            # attachment opens a new one, whose later parts are answered with
            # it and then stepped over.
            cursor.pop("album", None)
            album = album_rest(roster, chat, rows, i)
            if _bare_attachment(row):
                cursor["album"] = {"ts": str((album[-1] if album else row)[2]),
                                   "from_me": is_from_me,
                                   "who": message_speaker(roster, chat, msg_id, is_from_me)}
            if waiting:
                drafts.note_held(chat.jid, {
                    "id": msg_id,
                    "ts": str(ts),
                    "from": message_speaker(roster, chat, msg_id, is_from_me),
                    "excerpt": (spoken or content
                                or f"({media_type or 'no text'})")[:300],
                    # The watermark a reply to this message must rewind to:
                    # where the cursor stands right now, before it moves past.
                    "from_ts": str(cursor["last_timestamp"]),
                })
                log(f"Holding [{msg_id}] in {chat.label} -- draft "
                    f"{waiting['id']} is still waiting on the owner")
                cursor["last_timestamp"] = ts
                save_state(state)
                continue
            if drafts.held(chat.jid):
                # This one is being answered, so it and everything before it
                # are no longer waiting on a redraft.
                drafts.clear_held(chat.jid, upto_ts=str(ts))
            attempts = cursor.setdefault("attempts", {})
            attempts[msg_id] = attempts.get(msg_id, 0) + 1
            save_state(state)
            if attempts[msg_id] > MAX_TURN_ATTEMPTS:
                log(f"Giving up on [{msg_id}] in {chat.label} after "
                    f"{MAX_TURN_ATTEMPTS} attempts that died before finishing")
                attempts.pop(msg_id, None)
                cursor["last_timestamp"] = ts
                save_state(state)
                continue
            try:
                handle_message(roster, chat, row, cursor, spoken=spoken,
                               **({"album": album} if album else {}))
                covered.update(r[0] for r in album)
            finally:
                cursor.setdefault("attempts", {}).pop(msg_id, None)
                # handle_message may have opened or retired this chat's
                # session; that belongs on disk even if the turn then blew up
                # on the way out, so it is written here rather than only on
                # the clean path below.
                save_state(state)
            maybe_amend_brief(roster, chat, cursor)
        cursor["last_timestamp"] = ts
        save_state(state)

    process_edited_messages(state, roster, chat, cursor)
    process_deleted_messages(state, chat, cursor)
    process_reactions(state, chat, cursor)


def main():
    os.makedirs(ATTACH_DIR, exist_ok=True)
    state = load_state()
    wake_event = start_wake_listener(WAKE_PORT, LOG_PATH)
    log(f"Friend AI watcher started, polling every {POLL_SECONDS}s "
        f"(or immediately on webhook wake)")
    seen_roster = None
    while True:
        try:
            # Reloaded every pass on purpose: `wadraft watch` / `wadraft mode`
            # edit this file from the self-chat, and a roster change the owner
            # has to restart a service to apply is a roster change they will
            # not make.
            roster = load_roster()
            summary = sorted((c.jid, c.mode, c.lane)
                             for c in roster.chats.values())
            if summary != seen_roster:
                active = roster.active()
                log("Roster: " + (", ".join(
                    f"{c.label}[{c.kind}/{c.mode}"
                    + (f"/{c.lane}" if c.lane else "") + "]"
                    for c in roster.chats.values())
                    or "(empty)"))
                rooms = [c for c in roster.chats.values()
                         if c.mode == "auto" and c.kind == "group"]
                refused = [c.label for c in rooms if not c.may_autopilot]
                if refused:
                    log("Note: autopilot is refused for groups -- "
                        + ", ".join(refused) + " draft instead")
                # A room that really is answering unattended is worth one line
                # of its own at every roster change, so it is never a thing
                # only the roster file remembers.
                unattended = [c.label for c in rooms if c.may_autopilot]
                if unattended:
                    log("Note: group autopilot is ON for "
                        + ", ".join(unattended)
                        + " -- replies go to the whole room unreviewed")
                seen_roster = summary
            reconcile_briefs(roster, state)
            for chat in roster.active():
                try:
                    poll_chat(state, roster, chat)
                except Exception as e:
                    log(f"Error polling {chat.label}: {e}")
        except Exception as e:
            log(f"Watcher loop error: {e}")
        wake_event.wait(timeout=POLL_SECONDS)
        wake_event.clear()


if __name__ == "__main__":
    main()
