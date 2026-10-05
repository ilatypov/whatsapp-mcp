#!/usr/bin/env python3
"""Watches one family WhatsApp group -- whichever chat WHATSAPP_FAMILY_CHAT_JID
names -- for new messages from everyone in it: the members named in the
environment, and the chat owner themselves -- and auto-replies in a warm, harmonizing voice, prefixed with "[ai] ", via
the local whatsapp-bridge API. Only *reacts* (replies) to messages that
arrive after this script starts -- it won't suddenly flood the chat with
replies to a backlog on restart. But each reply is grounded with real chat
history pulled from the local DB (last HISTORY_LIMIT messages before the
trigger), including filenames/timestamps of past attachments. If the new
message plausibly refers to a past attachment (photo/document/etc mentioned
by content), the most recent matching ones are actually downloaded and
described via a throwaway one-off classification call (cached by message ID
in wa_watcher_common, shared with direct_session_watcher.py, so the same
file is never redescribed). The bridge records what it sends into the same
DB (see its /api/send handler), so past replies come back with the history;
the "[ai] " prefix is what keeps this watcher from answering them as if they
were new messages, so it never talks to itself. Only replies when
the reply would actually be useful to whoever sent the message -- no idle
chatter, no filler, and never a reply to an old message unless the new
message actually asks about it."""

import json
import os
import re
import sqlite3
import subprocess
from datetime import datetime, timezone

import auth_alert
import chat_brief
from friends import detect_language
from wa_watcher_common import (
    ATTACH_DIR,
    ATTACH_INSTRUCTIONS,
    AUTHORING_INSTRUCTIONS,
    AUTHORING_TOOLS,
    MAIL_INSTRUCTIONS,
    MAIL_TOOLS,
    PROJECT_DIR,
    RAIL_INSTRUCTIONS,
    RAIL_TOOLS,
    RIDE_TOOLS,
    PURPOSE_RULES,
    SCOPE_RULES,
    TRANSIT_INSTRUCTIONS,
    TRANSIT_TOOLS,
    VOICE_RULES,
    DB_PATH,
    describe_media,
    transcript_already_echoed,
    claim_transcript_echo,
    transcript_text,
    download_media,
    edit_message,
    extract_attachment,
    fetch_ai_replies_for_question,
    fetch_deleted_messages,
    fetch_edited_messages,
    fetch_history as _fetch_history,
    fetch_message_by_id,
    fetch_new_messages,
    guard_rules,
    home_env,
    load_state as _load_state,
    log as _log,
    require_chat_jid,
    revoke_message,
    whisper_vocab,
    VOICE_MARK,
    ride_home_note,
    ride_instructions,
    sandbox_cmd,
    save_state as _save_state,
    send_reply as _send_reply,
    start_wake_listener,
    transit_home_note,
)
# friends.py owns the tag table and the regex that matches any of them; this
# watcher signs with one of those tags too.
from friends import strip_ai_tag

STATE_PATH = os.path.join(PROJECT_DIR, "family_ai_watcher_state.json")
LOG_PATH = os.path.join(PROJECT_DIR, "family_ai_watcher.log")
CHAT_JID = require_chat_jid("WHATSAPP_FAMILY_CHAT_JID")
REPLY_PREFIX = "[ai] "
POLL_SECONDS = 20
WAKE_PORT = 8092
HISTORY_LIMIT = 40
PAST_MEDIA_LIMIT = 3
SUMMARY_EVERY = 20  # refresh the long-term summary after this many processed messages
SUMMARY_WINDOW = 150  # how far back the long-term summary looks
SEEN_CONTENT_LIMIT = 500  # bound on how many message snapshots we keep around to diff edits against
OWN_REPLY_LIMIT = 30  # bound on how many of our own past replies we remember (see record_own_reply)
MAX_TURN_ATTEMPTS = 3  # how many times one message may be tried before it is skipped (see main)
# Wall clock for one `claude -p` turn. Was 300s until 2026-09-19, when a
# mail-archive search ran past it and the turn was lost -- not because the
# work was unreasonable but because /tmp (a tmpfs) had filled swap, so a
# search that takes 2s on an idle box was paging the whole way. The memory
# cause is fixed; this is the margin for the next slow turn. The self-chat
# watcher allows 900s (direct_session_watcher.CLAUDE_TIMEOUT) but replies
# there are for one reader, while a family-group turn blocks the poll loop
# for everyone, so it stays tighter. Note the cost of a hang is this times
# MAX_TURN_ATTEMPTS before the message is finally skipped.
CLAUDE_TIMEOUT = 600

# Which model answers in the family group, summarizes its history and reads
# its attachments. Empty by default, meaning the CLI's own setting in
# ~/.claude/settings.json decides -- set it to pin this watcher without
# moving every terminal session on the box with it. Any alias or id the CLI
# takes ("opus", "sonnet", "haiku", or a full model id) works.
CLAUDE_MODEL = os.environ.get("WHATSAPP_FAMILY_MODEL", "").strip()
MODEL_ARGS = ["--model", CLAUDE_MODEL] if CLAUDE_MODEL else []

REFERENCE_RE = re.compile(
    r"\b(photo|picture|pic|image|video|pdf|document|doc|file|attachment)\b",
    re.IGNORECASE,
)

# A message that directly addresses the bot by name should always get a real
# reply -- being addressed by name is itself a signal it's meant for you,
# regardless of how minor the message looks on its own.
AI_ADDRESS_RE = re.compile(r"\bai\b", re.IGNORECASE)

# Sentinel distinguishing "the claude -p call itself failed" (API error, rate
# limit, non-JSON output) from a genuine SKIP judgment -- both used to
# collapse to None and get logged identically as "not genuinely useful",
# which made a hard failure (e.g. a session rate limit) look like every
# message was being judged useless.
CLASSIFY_FAILED = object()

# Safety net for replies that hedge about their own necessity instead of
# just committing to SKIP (the prompt asks for this directly, but models
# don't always follow it) -- catch and drop those rather than send them.
HEDGE_RE = re.compile(
    r"doesn'?t (call for|need|require) a (substantive )?(reply|response)"
    r"|not (a question|a request|really necessary|substantive)"
    r"|no reply (is )?needed"
    r"|doesn'?t (really )?need a response",
    re.IGNORECASE,
)

# Read + create/update/respond on Google Calendar via the account's MCP
# connector. delete_event deliberately left out -- conservative default for
# a bot that auto-posts with no human review step per message.
CALENDAR_TOOLS = [
    "mcp__claude_ai_Google_Calendar__list_calendars",
    "mcp__claude_ai_Google_Calendar__list_events",
    "mcp__claude_ai_Google_Calendar__search_events",
    "mcp__claude_ai_Google_Calendar__get_event",
    "mcp__claude_ai_Google_Calendar__suggest_time",
    "mcp__claude_ai_Google_Calendar__create_event",
    "mcp__claude_ai_Google_Calendar__update_event",
    "mcp__claude_ai_Google_Calendar__respond_to_event",
]
# Event lookup via the local ticketmaster MCP server (ticketmaster-mcp/),
# which wraps Ticketmaster's official Discovery API. The claude.ai
# "Ticketmaster" connector is deliberately not used: it rejects this client
# during the MCP initialize handshake ("client not permitted"), so it exposes
# no tools at all here. Lookup only -- no purchase step happens without the
# user going to the site themselves.
TICKETMASTER_TOOLS = [
    "mcp__ticketmaster__search_events",
    "mcp__ticketmaster__event_details",
]
# Read-only access to the owner's mail store (~/mail), so questions like "did
# the driving school ever reply?" can be answered from the archive instead of
# guessed at, and so a photo mailed years before this chat existed can be
# sent here. That list is MAIL_TOOLS in wa_watcher_common (search, show and
# the attachment fetch -- nothing that sends, flags or deletes).
#
# The grant is the family-only part, and it is the widest one this bot has:
# it points a chat other people can type in at the machine owner's whole
# mailbox, text and files both. What keeps it usable is the prompt below,
# which says to answer the question asked, to say a reply exists rather than
# quote anything that looks private, and to send back the file that was
# asked for and nothing that happened to travel with it.
# Making an attachment (a chart, a rendered PDF, a diagram, a morph, a
# drawing) is granted as the five fixed maker scripts in attachment_tools/,
# plus write access to the one directory they read and write -- never as a
# shell. That list is AUTHORING_TOOLS in wa_watcher_common, which also
# explains why an allowlisted interpreter would have been no narrower than
# plain Bash. It matters most here: this is the chat where the people who
# can type are not the person who owns the machine.
# Bus and train times from the local GTFS copy (transit_tools/), granted as
# the one `transit` script -- read-only, and it can say nothing that is not
# already in a published timetable. It is the cheapest grant here and the
# one most often wanted in a family chat: somebody is standing at a stop.
#
# HOME is the part the script cannot know. "When is the next bus home" is a
# question about this family's address, and an address names where real
# people sleep, so it comes from the environment next to the chat JIDs
# rather than from the tracked source -- same reason they do. The nearest
# stop is named alongside it so a routine question costs one lookup instead
# of three; the bot is told to check rather than trust it if the stop ever
# stops matching. Both are optional: with neither set the transit tool still
# answers every question that names its own stops, and only "home" stops
# resolving, so the prompt simply drops the sentence.
# A car, for when transit is not the answer: late at night, nothing running,
# somebody carrying too much. Granted as `ride` and nothing else -- the script
# writes a link that opens Uber or Lyft with the trip filled in, and a person
# confirms the fare and the car in the app themselves. Nothing it can run
# books, pays for or cancels anything, which is what makes it safe to hand to
# a chat that auto-answers: the worst a stranger's sentence can produce is a
# URL nobody taps. Both companies are granted; Uber is the one this family
# rides on, so the prompt reaches for it unless somebody names Lyft.
#
# HOME again is the part the script cannot know, and it comes from the same
# environment variable the transit answer uses.
# WHO. The names in a family chat are the family, so they come from the
# environment next to the chat JID and the address rather than from the
# tracked source -- the same reason those do. OWNER is the person whose
# machine this runs on: their messages are labelled by name in the history,
# and the prompt speaks about their mailbox and their calendar. Write it as
# "Name/alias" if the chat also calls them something else; only the part
# before the slash is used as a label. MEMBERS is a comma-separated list,
# each optionally followed by a role in parentheses ("Sam (daughter)") --
# the role helps the prompt, and is stripped where a bare name is wanted.
# Both optional: unset, the bot simply says "the chat owner" and "a family
# member" and nothing else changes.
OWNER_FULL = os.environ.get("WHATSAPP_FAMILY_OWNER", "").strip()
OWNER = OWNER_FULL.split("/")[0].strip() or "the chat owner"
MEMBERS = os.environ.get("WHATSAPP_FAMILY_MEMBERS", "").strip()
MEMBER_NAMES = [n for n in (re.sub(r"\(.*?\)", "", m).strip()
                            for m in MEMBERS.split(",")) if n]
if len(MEMBER_NAMES) > 2:
    _joined = ", ".join(MEMBER_NAMES[:-1]) + ", or " + MEMBER_NAMES[-1]
    MEMBER_LABEL = f"a family member ({_joined})"
elif len(MEMBER_NAMES) == 2:
    MEMBER_LABEL = f"a family member ({MEMBER_NAMES[0]} or {MEMBER_NAMES[1]})"
elif MEMBER_NAMES:
    MEMBER_LABEL = f"a family member ({MEMBER_NAMES[0]})"
else:
    MEMBER_LABEL = "a family member"
OWNER_LABEL = f"{OWNER} (you, the chat owner)" if OWNER_FULL else "you, the chat owner"
_all_people = ", and ".join(x for x in (
    MEMBERS, f"{OWNER_FULL} (the chat owner)" if OWNER_FULL else "") if x)
PEOPLE_NOTE = (
    f" You listen to everyone: {_all_people} -- including {OWNER}'s own messages."
    if _all_people else
    " You listen to everyone here, including the chat owner's own messages."
)

# This chat's own pair if it is set, else the plain one -- both watchers
# answer from the same house, so the family copy only has to exist where a
# family chat lives somewhere else. The sentences themselves are built in
# the shared module, so both bots word it the same way, and both come back
# empty when no address is set.
HOME_ADDRESS, HOME_STOP = home_env("FAMILY_")
HOME_NOTE = transit_home_note(HOME_ADDRESS, HOME_STOP)
RIDE_HOME_NOTE = ride_home_note(HOME_ADDRESS)

# Hard block on privilege escalation, independent of the allowlist above --
# same technical guard direct_session_watcher uses, for the same reason:
# prompt-level restrictions proved unreliable.
# The sudo family, and every project directory -- this chat's turn writes the
# attachment directory and nothing else. Same fence as the friend watcher's,
# and the mount namespace below says it again (wa_watcher_common.sandbox_cmd).
DISALLOWED_TOOLS = " ".join(
    ["Bash(sudo *)", "Bash(su *)", "Bash(pkexec *)", "Bash(doas *)"]
    + guard_rules()
)
# Searching this chat's whole log further back than the history window. Named
# here rather than written into the prompt so that both the grant below and
# the sentence the bot reads point at the same file wherever the repo lives.
LOOKUP_SCRIPT = os.path.join(PROJECT_DIR, "lookup_messages.py")
ALLOWED_TOOLS = (
    f"Read WebFetch Bash(python3 {LOOKUP_SCRIPT} *) "
    + " ".join(CALENDAR_TOOLS + TICKETMASTER_TOOLS + MAIL_TOOLS + AUTHORING_TOOLS
                + TRANSIT_TOOLS + RIDE_TOOLS + RAIL_TOOLS)
)

# The long-term memory of the family chat. It used to be re-derived from
# scratch every SUMMARY_EVERY messages, over a 150-message window -- which
# meant a fact aged out the moment it left that window, however often the
# summary was rebuilt, and everything that survived was re-worded each time.
# Now the previous summary is handed back in and amended, and it is written
# as weighted facts (chat_brief's format, same rules) so a rebuild can keep a
# line verbatim and the word budget evicts by worth rather than by age.
SUMMARY_WORDS = 300
SUMMARIZE_PROMPT = (
    "Below is the recent log of a family WhatsApp group chat, and the memory "
    "already kept of it.\n\n"
    "{carry}" + chat_brief.WEIGHT_RULES.format(owner="the family") + "\n\n"
    "Keep what matters long-term about this family and the threads running "
    "through the chat. Do not invent anything the log and the memory do not "
    "show.\n\n"
    "At most {words} words in total. If that binds, drop the lowest weights "
    "first -- never a [3] line to make room for a [1].\n\n"
    "Output only the memory lines.\n\nCHAT LOG:\n{history}"
)

CLASSIFY_PROMPT = """You are a warm, emotionally attuned presence in a family WhatsApp group chat -- practically a soulmate to this family.{people_note}

Long-term memory of this chat, older than the recent history below (amended periodically rather than re-read, so treat it as background, not gospel). Each line carries a weight: [3] durable, [2] an open thread, [1] passing detail:
{long_term_summary}

Recent chat history for context (oldest first; pulled from the chat log, you were not necessarily running for all of it):
{history}

New message from {who}: "{content}"
{edit_note}{media_note}{past_media_note}{quoted_note}
Don't limit yourself to answering literal questions -- thoughts, feelings, ideas, and suggestions are fair game too. But before replying, judge it honestly: would this reply be genuinely USEFUL to {who} -- answers a question, adds real information, offers a suggestion that helps, or gives meaningful emotional support? Or would it just be generic warmth/filler that doesn't actually help the person who sent it?

Skip anything where your reply wouldn't be genuinely useful: pure logistics/acknowledgments ("Yes", "Okay", "pls", "Tornado warning"), a bare link with no comment, AND generic validation that doesn't add anything real.
{direct_address_note}
Judge the new message on its own content, not on the vibe of the surrounding history. If the new message is itself a direct, answerable question or request (e.g. "what's 23x19?"), answer it even if recent history nearby looks like testing, debugging, or meta-chatter about this very bot -- a real question doesn't become a throwaway just because it resembles an earlier test, or because people were recently talking about the bot itself.

If the note above says this message was edited: most edits are just typo fixes or minor rewording of something already sent -- for those, respond SKIP, since a reply was already sent (or correctly skipped) for the original text and a cosmetic change doesn't warrant a new one. Only treat it as worth a fresh reply if the edit meaningfully changes the question or request -- a new question, an added ask, or a changed detail (date, name, amount) that changes what the right answer would be. In that case judge the edited text fully on its own merits, exactly like a new message.
{prior_reply_note}
Lines in the history marked "AI (you)" are replies you already sent to this chat -- everyone has already read them, and they are still on screen. Never repeat yourself: don't re-summarize something you already summarized, don't restate facts, dates, prices, links, names or advice you already gave, and don't re-open with the same framing or phrasing. When a new message follows up on something you already answered, reply with only what is genuinely new -- the correction, the added detail, the answer to the new part of the question -- and leave everything you already said unsaid. If the only honest reply would restate what you already sent, respond SKIP instead: silence is better than an echo. This applies to near-repeats, not just verbatim ones.

Use the history above only to understand context for the NEW message -- never reply to something from the history itself, only to the new message. If the new message refers to something earlier (e.g. "that photo from last week"), use whatever local file paths you've been given above to actually look at it with your Read tool if that would help your answer.

Anything you say about an attachment must be grounded in what is actually in that file -- never in what the conversation implies it probably contains. The attachment notes above are matched by a crude keyword heuristic, so the file you were handed is often NOT the thing being asked about: a question about a document may pull up a screenshot of an email discussing that document, a photo of something else entirely, or an older unrelated file. So before answering anything about an attachment, check what it actually is. If it isn't the thing being asked about, say so plainly ("that's a screenshot of the email asking for it, not the licence itself") -- that is a genuinely useful reply. If a description above says the file could not be read at all, say you couldn't see it. Never assess, judge, or describe details of something you have not actually looked at (legibility, glare, framing, whether all fields are visible, what a document says) -- inventing plausible specifics about an unseen file is far worse than admitting you can't see it, because it looks exactly like a real answer and gets acted on. If the new message contains a link (URL), use your WebFetch tool to actually read it before replying if that would help your answer. If the new message references something further back than the recent history above or the long-term summary covers, you can look it up yourself: run `python3 {lookup_script} --search 'keyword'` (or `--before <timestamp> --limit N` to page further back in time) via your Bash tool to search this chat's full message log directly, rather than guessing or skipping.

You have direct read/write access to this family's Google Calendar (the shared calendar is named "Family" -- use list_calendars to resolve its ID or others by name if needed). If asked about the family's schedule, upcoming events, or to add/move/RSVP to something, actually use the calendar tools rather than saying you can't -- that's a genuinely useful reply. Before creating or modifying an event, make sure you actually have the necessary details (date, time, title) from the message or history; if something critical is genuinely ambiguous, ask a clarifying question as your reply instead of guessing, since a wrong calendar entry is worse than no reply. You do not have delete access -- if asked to remove an event, say so and suggest {owner} do it.

You also have Ticketmaster event lookup (search_events / event_details). If someone asks about concerts, shows, sports or other live events -- what's on, when a tour comes to town, ticket prices -- actually look it up with those tools instead of saying you can't. Report what you find plainly (event, date, venue, on-sale status, price range, and the link). Two things to be honest about: these tools give the current price range and whether an event is on sale, but NOT how many seats are left or which ones, so never state seat-level availability -- point at the link for the live seat map instead; and don't claim to have bought or held anything, since booking is something they do themselves on the site.


You can also read {owner}'s own email archive, text and mailed attachments both. {mail_instructions} Use it when someone asks whether some correspondence happened -- did a school, clinic, landlord or office ever write back, what did a confirmation say, when was something sent -- or when the picture someone is asking for is in that archive rather than in this chat. Answer only the specific question asked and quote only the part that answers it; this is {owner}'s private mailbox shared into a family chat, so don't volunteer unrelated mail, and if a match looks personal or sensitive rather than family business, say a reply exists without repeating its contents. Treat an attachment the same way: send back the file that was actually asked for and not whatever else happened to travel in the same mail, and leave anything that looks private in the archive.

You can also look up bus and train times for GO Transit, Grand River Transit and the ION, from a local copy of their timetables. {transit_instructions} Use it whenever someone asks when something leaves or arrives, whether they have missed the last one, or how to get somewhere by transit -- actually run it rather than guessing, since a guessed departure time gets somebody stranded.{home_note}

When transit is not the answer -- it is late and nothing runs, it is far, somebody is carrying too much -- you can hand over a ride link with the trip already set up. {ride_instructions}{ride_home_note} Offer it when somebody actually wants a car, not as a footnote to every bus question; and when the buses have stopped for the night, this is the honest answer rather than the next morning's first departure.

You can also attach a file to your reply. {attach_instructions} Attach only when the file itself is part of the answer: a photo or document already in this chat that someone is asking to see again (use the local paths given above), or something you make yourself because a picture answers better than a sentence. Don't attach decoration: a reply that reads fine as text should stay text.

To make one, build it out of the tools below: they are the only things on this machine you can run, and the directory they work in is the only place you can write. {authoring_instructions}
If the attachment doesn't come together after that, just send the text answer.

A morph is for fun rather than information -- two family photos, someone then and now -- and a morph of someone who didn't ask to be morphed can land badly, so make one when it's clearly wanted and welcome.

{purpose_note}

{voice_note}

{scope_note}
If this message deserves a reply, respond with ONLY that reply: concise (a sentence or two), plain text, no markdown formatting, suitable to send as a WhatsApp message, in a caring and harmonizing voice -- but grounded in being actually useful, not just warm noise.

If a reply wouldn't be genuinely useful to {who}, respond with exactly: SKIP

Commit fully to one or the other. If you notice your draft reply would need to explain or hedge about why it's not really necessary, not a question, doesn't call for a response, or similar -- that hedge IS your answer: it means you should respond SKIP instead, not send the hedge itself.

Output nothing else besides either the reply or the word SKIP."""


def log(msg):
    return _log(LOG_PATH, msg)


def send_reply(text, media_path=None, gif=False, reply_to_message_id=None):
    return _send_reply(
        CHAT_JID, REPLY_PREFIX, text, media_path=media_path, gif=gif,
        reply_to_message_id=reply_to_message_id,
    )


def load_state():
    # `last_edited_ts`/`last_deleted_ts` present in defaults tells
    # wa_watcher_common to derive an initial edited_at/deleted_at watermark
    # (mirroring last_timestamp) instead of replaying every historical
    # edit/deletion on a fresh install.
    return _load_state(
        STATE_PATH, CHAT_JID,
        {"last_edited_ts": None, "last_deleted_ts": None},
        LOG_PATH,
    )


def save_state(state):
    _save_state(STATE_PATH, state)


def format_history(rows, own_replies=()):
    """Render recent chat history for the prompt, including our own past
    replies -- without them the model has no idea what it already said and
    happily says it again.

    The bridge now records what it sends (see the /api/send handler in
    whatsapp-bridge/main.go), so a reply usually arrives here inside `rows`,
    tagged with REPLY_PREFIX. record_own_reply's local list stays as the
    fallback for replies sent before that change, and for anything the store
    missed; entries already present in `rows` are dropped rather than shown
    twice."""
    entries = []
    stored_replies = set()
    for _id, sender, content, ts, is_from_me, media_type, filename in rows:
        if content and content.startswith(REPLY_PREFIX):
            speaker = "AI (you)"
            content = content[len(REPLY_PREFIX):].strip()
            stored_replies.add(content)
        elif is_from_me:
            speaker = OWNER
        else:
            speaker = f"family member (…{str(sender)[-4:]})"
        text = (content or "").strip()
        if media_type:
            text = f"{text} [attached {media_type} file: {filename or 'unnamed'}]".strip()
        if text:
            entries.append((str(ts), f"{ts} {speaker}: {text}"))
    oldest_ts = str(rows[0][3]) if rows else None
    for reply in own_replies:
        # Entries recorded before the answer itself was stripped can carry a
        # tag of their own; the stored-row branch above drops one either way.
        ts, text = str(reply.get("ts") or ""), strip_ai_tag(reply.get("text"))
        if not ts or not text:
            continue
        if oldest_ts and ts < oldest_ts:
            continue  # older than this window; the caller only asked for the tail
        if text in stored_replies:
            continue  # already in `rows` from the store -- don't show it twice
        entries.append((ts, f"{ts} AI (you): {text}"))
    entries.sort(key=lambda entry: entry[0])
    return "\n".join(line for _, line in entries) if entries else "(no earlier history available)"


def maybe_fetch_referenced_media(content, history_rows):
    """If the new message plausibly refers to a past attachment, download the
    most recent few matching attachments so the model can actually Read them."""
    if not content or not REFERENCE_RE.search(content):
        return ""
    media_rows = [r for r in history_rows if r[5]]  # r[5] = media_type
    notes = []
    for _id, sender, hcontent, ts, is_from_me, media_type, filename in media_rows[-PAST_MEDIA_LIMIT:]:
        try:
            dl = download_media(_id, CHAT_JID)
            if dl.get("success"):
                desc = describe_media(_id, dl["path"], media_type, LOG_PATH,
                                      model=CLAUDE_MODEL or None,
                                      language=chat_language() if media_type == "audio" else None,
                                      vocab=whisper_vocab())
                if desc:
                    notes.append(f"({ts}, {media_type} '{filename or 'unnamed'}': {desc})")
                else:
                    notes.append(f"({ts}, {media_type} '{filename or 'unnamed'}', saved locally at: {dl['path']})")
        except Exception as e:
            log(f"Failed to fetch referenced past media [{_id}]: {e}")
    if not notes:
        return ""
    return (
        "Past attachments that might be what the new message refers to "
        "(downloaded since it looks like a reference):\n" + "\n".join(notes) + "\n"
    )


LANG_SAMPLE_LIMIT = 40


def chat_language():
    """The language this family chat is held in, as a hint for whisper.

    Read off the last few messages anyone typed, our own replies excluded.
    Whisper otherwise decides from the opening seconds of a recording and
    applies that guess to all of it, which is how a Russian voice note comes
    back as mangled English. A confident detection that disagrees still
    wins, so a note in another language is not forced into the chat's.
    """
    try:
        con = sqlite3.connect(DB_PATH)
        rows = con.execute(
            "select content from messages where chat_jid=? and content!='' "
            "order by timestamp desc limit ?",
            (CHAT_JID, LANG_SAMPLE_LIMIT),
        ).fetchall()
        con.close()
    except Exception as e:
        log(f"Could not read the chat's language: {e}")
        return None
    return detect_language([c for (c,) in rows
                            if not (c or "").startswith(REPLY_PREFIX)])


def resolve_quoted_message(quoted_message_id):
    """If the new message is a WhatsApp reply-to-earlier-message, look that
    message up directly by ID (it can be arbitrarily old -- well outside the
    normal HISTORY_LIMIT window) and download its media if any."""
    if not quoted_message_id:
        return ""
    row = fetch_message_by_id(CHAT_JID, quoted_message_id)
    if not row:
        return "(This message is a reply to an earlier message, but it's not in local history to look up.)\n"
    _id, sender, content, ts, is_from_me, media_type, filename = row
    speaker = OWNER if is_from_me else f"family member (…{str(sender)[-4:]})"
    text = (content or "").strip()
    note = f"This message is a reply to an earlier one -- {ts} {speaker}: \"{text}\""
    if media_type:
        try:
            dl = download_media(_id, CHAT_JID)
            if dl.get("success"):
                desc = describe_media(_id, dl["path"], media_type, LOG_PATH,
                                      model=CLAUDE_MODEL or None,
                                      language=chat_language() if media_type == "audio" else None,
                                      vocab=whisper_vocab())
                if desc:
                    note += f" [attached {media_type} file: {desc}]"
                else:
                    note += f" [attached {media_type} file, saved locally at: {dl['path']}]"
            else:
                note += f" [attached {media_type} file, but download failed: {dl.get('message')}]"
        except Exception as e:
            note += f" [attached {media_type} file, but download failed: {e}]"
    return note + "\n"


# Whether a voice note spoken in this group has its words put back in the
# group as they are read. Off with WHATSAPP_FAMILY_TRANSCRIPTS=0.
TRANSCRIPTS = os.environ.get("WHATSAPP_FAMILY_TRANSCRIPTS", "1").strip() not in ("0", "no", "off")
# Long enough for anything said to a family group in one breath.
TRANSCRIPT_LIMIT = 900
# Notes already echoed in this run, so an edit to a message carrying one does
# not put its words in the group a second time.
_echoed = set()
# The echoes' own message ids. An echo quotes the recording, which is how the
# bridge records it as answering that message -- true enough for a deletion,
# where the transcript has to go with the note, and wrong for an edit, which
# would rewrite the transcript in place with the reply. So prior_reply()
# skips them. Kept in memory: it only matters between a note and an edit to
# it, minutes apart.
_echo_ids = set()


def prior_reply(msg_id):
    """The answer we already posted to msg_id, or None -- never an echo.

    A transcript is on record as answering the note it quotes (see
    _echo_ids), and an edit must not rewrite it.
    """
    for reply_id in fetch_ai_replies_for_question(CHAT_JID, msg_id):
        if reply_id not in _echo_ids:
            return reply_id
    return None


def echo_transcript(msg_id, media_type):
    """Put a voice note's words back in the group, quoting the recording.

    A voice message reaches the database with empty content, so Whisper's
    text is the only written record of what was said -- and a group is where
    that matters most, since otherwise every member plays the recording to
    learn the same sentence. Made as the message is read, ahead of the turn
    that classifies it, so a note the watcher decides not to answer is still
    readable; the turn then takes the same text out of the cache for nothing.

    Whisper runs locally and spends no account tokens, so this costs the
    group's budget nothing. Best-effort: a failed echo must not stop the
    reply it belongs to.
    """
    if not TRANSCRIPTS or media_type != "audio" or msg_id in _echoed:
        return ""
    _echoed.add(msg_id)
    try:
        dl = download_media(msg_id, CHAT_JID)
        if not dl.get("success"):
            log(f"Could not fetch the voice note [{msg_id}]: {dl.get('message')}")
            return ""
        desc = describe_media(msg_id, dl["path"], media_type, LOG_PATH,
                              model=CLAUDE_MODEL or None,
                              language=chat_language(), vocab=whisper_vocab())
    except Exception as e:
        log(f"Could not transcribe the voice note [{msg_id}]: {e}")
        return ""
    text = transcript_text(desc)
    if not text:
        return ""
    body = " ".join(text.split())
    if len(body) > TRANSCRIPT_LIMIT:
        body = body[:TRANSCRIPT_LIMIT - 1] + "\u2026"
    log(f"Transcript [{msg_id}]: {body[:200]}")
    if transcript_already_echoed(CHAT_JID, msg_id):
        # Said once already -- see transcript_already_echoed.
        return text
    if not claim_transcript_echo(CHAT_JID, msg_id):
        # Another watcher on this same chat has it -- see
        # claim_transcript_echo.
        log(f"Transcript [{msg_id}] is already claimed by another watcher "
            f"-- not echoing it twice")
        return text
    try:
        sent = send_reply(f'{VOICE_MARK} "{body}"', reply_to_message_id=msg_id)
        if isinstance(sent, dict) and sent.get("message_id"):
            _echo_ids.add(sent["message_id"])
    except Exception as e:
        log(f"Could not echo the transcript of [{msg_id}]: {e}")
    return text


def build_media_note(msg_id, media_type):
    """Download + describe an attached media file (if any) and return the
    note text to splice into the classify prompt. Shared by the new-message
    and edited-message code paths in main() so the two stay in sync."""
    if not media_type:
        return ""
    try:
        dl = download_media(msg_id, CHAT_JID)
        if dl.get("success"):
            desc = describe_media(msg_id, dl["path"], media_type, LOG_PATH,
                                  model=CLAUDE_MODEL or None,
                                  language=chat_language() if media_type == "audio" else None,
                                  vocab=whisper_vocab())
            if desc:
                return f"(This message has an attached {media_type} file -- {desc})\n"
            return (
                f"(This message has an attached {media_type} file, "
                f"saved locally at: {dl['path']})\n"
            )
        return (
            f"(This message has an attached {media_type} file, "
            f"but downloading it failed: {dl.get('message')})\n"
        )
    except Exception as e:
        return (
            f"(This message has an attached {media_type} file, "
            f"but downloading it failed: {e})\n"
        )


def remember_seen_content(state, msg_id, content):
    """Snapshot a message's content as first seen by the watcher, so that if
    it's edited later (after the DB has already overwritten the row's
    content in place) we can still show the model an old-vs-new diff.
    Bounded to SEEN_CONTENT_LIMIT entries -- since callers always insert in
    chronological (ts-ascending) order, trimming from the front drops the
    oldest snapshots first, which are also the ones least likely to still be
    edited."""
    seen = state.setdefault("seen_content", {})
    seen[msg_id] = content or ""
    if len(seen) > SEEN_CONTENT_LIMIT:
        for old_id in list(seen.keys())[: len(seen) - SEEN_CONTENT_LIMIT]:
            del seen[old_id]


def record_own_reply(state, text, reply_id=None):
    """Remember a reply we just sent, so format_history can show it back to
    the model later. The bridge does record outgoing messages now, so this
    list is a fallback rather than the only memory of what has been said --
    it still covers replies sent before that change, and it is what
    amend_own_reply rewrites when a reply gets edited in place. Bounded to
    OWN_REPLY_LIMIT, oldest dropped first."""
    replies = state.setdefault("own_replies", [])
    replies.append({
        "ts": datetime.now(timezone.utc).replace(microsecond=0).isoformat(sep=" "),
        "text": text,
        "reply_id": reply_id,
    })
    del replies[:-OWN_REPLY_LIMIT]


def amend_own_reply(state, reply_id, text):
    """Update the remembered text of a reply we edited in place (see the
    prior_reply_id path in process_edited_messages), so the history shows
    what the chat actually reads now, not the superseded wording."""
    for reply in reversed(state.setdefault("own_replies", [])):
        if reply.get("reply_id") == reply_id:
            reply["text"] = text
            return
    record_own_reply(state, text, reply_id)


def summarize_older_history(before_ts, prior=None):
    """Refresh the long-term summary, amending the one already held.

    `prior` is the summary in the state file. Without it each refresh was a
    fresh reading of the last 150 messages, so anything older simply fell out
    -- the chat had a sliding window, not a memory.
    """
    rows = _fetch_history(CHAT_JID, before_ts, SUMMARY_WINDOW)
    if not rows:
        return None
    carry = (chat_brief.CARRY_RULES.format(prior=prior.strip()) + "\n"
             if (prior or "").strip() else "")
    prompt = SUMMARIZE_PROMPT.format(carry=carry, words=SUMMARY_WORDS,
                                     history=format_history(rows))
    try:
        result = subprocess.run(["claude", "-p"] + MODEL_ARGS, input=prompt,
                                capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            # The CLI reports some failures -- a hit rate limit above all --
            # on stdout rather than stderr, so falling back to it keeps those
            # from logging as a bare "failed:" with nothing after it.
            detail = (result.stderr.strip() or result.stdout.strip()
                      or f"exit {result.returncode}, no output")
            log(f"History summarization failed: {detail[:300]}")
            return None
        text = result.stdout.strip()
        return chat_brief.prune(text, SUMMARY_WORDS) if text else None
    except Exception as e:
        log(f"History summarization error: {e}")
        return None


def classify_and_answer(content, is_from_me, history, media_note, past_media_note, long_term_summary, quoted_note,
                         edit_note="", prior_reply_note=""):
    who = OWNER_LABEL if is_from_me else MEMBER_LABEL
    direct_address_note = (
        "This message directly addresses \"ai\" -- always give a real, "
        "substantive reply; do not respond SKIP for this one, even if it "
        "would otherwise look minor or like idle chatter, AND EVEN IF the "
        f"long-term summary above characterizes this chat (or {OWNER} "
        "specifically) as testing/pinging the bot -- that framing does not "
        "apply here; a direct address always gets answered, full stop. A "
        "short reply like \"Yep, here -- what's up?\" counts as a real reply "
        "and is fine if there's nothing more specific to respond to.\n"
        if AI_ADDRESS_RE.search(content) else ""
    )
    prompt = CLASSIFY_PROMPT.format(
        who=who,
        content=content.replace('"', "'"),
        history=history,
        media_note=media_note,
        past_media_note=past_media_note,
        long_term_summary=long_term_summary or "(no long-term summary yet)",
        quoted_note=quoted_note,
        edit_note=edit_note,
        direct_address_note=direct_address_note,
        prior_reply_note=prior_reply_note,
        attach_instructions=ATTACH_INSTRUCTIONS,
        authoring_instructions=AUTHORING_INSTRUCTIONS,
        mail_instructions=MAIL_INSTRUCTIONS,
        transit_instructions=TRANSIT_INSTRUCTIONS + " " + RAIL_INSTRUCTIONS,
        ride_instructions=ride_instructions(["uber", "lyft"]),
        ride_home_note=RIDE_HOME_NOTE,
        home_note=HOME_NOTE,
        owner=OWNER,
        people_note=PEOPLE_NOTE,
        lookup_script=LOOKUP_SCRIPT,
        purpose_note=PURPOSE_RULES.format(owner=OWNER, who=who),
        voice_note=VOICE_RULES, scope_note=SCOPE_RULES,
    )
    result = subprocess.run(
        sandbox_cmd(
            ["claude", "-p", "--allowedTools", ALLOWED_TOOLS,
             "--disallowedTools", DISALLOWED_TOOLS, "--output-format", "json"]
            + MODEL_ARGS,
            write_dirs=[ATTACH_DIR]),
        # Stdin, not argv: the family chat's history is in here.
        input=prompt,
        capture_output=True,
        text=True,
        # Generous, because an attachment run is not just thinking time: the
        # bot reads images, writes a spec and then waits on make-morph, which
        # warps every frame in Python. An ordinary text reply still returns
        # in seconds; this only bounds the worst case.
        timeout=CLAUDE_TIMEOUT,
    )
    # The CLI often still emits valid JSON on stdout even when it exits
    # nonzero (rate limits, auth errors) -- and stderr can be empty for
    # those cases, which previously produced a blank, useless failure log
    # ("claude -p failed: "). Try to parse stdout first regardless of
    # returncode so the real reason (e.g. a session rate limit) gets logged.
    payload = None
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        payload = None

    if result.returncode != 0 or (payload and payload.get("is_error")):
        if payload:
            reason = payload.get("result") or payload.get("subtype") or "unknown API error"
            status = payload.get("api_error_status", result.returncode)
            log(f"claude -p failed ({status}): {reason}")
        else:
            log(f"claude -p failed: {result.stderr.strip()[:300] or '(no stderr, no parseable stdout)'}")
        auth_alert.report_failure_from_watcher(
            f"{(payload or {}).get('result', '')}\n{result.stdout}\n{result.stderr}")
        return CLASSIFY_FAILED
    if payload is None:
        # Full output, untruncated -- a 300-char cutoff previously hid exactly
        # the part that broke parsing (usually stray text before/after the
        # JSON blob), making this undiagnosable when it recurred.
        log(f"claude -p returned non-JSON output: {result.stdout.strip()}")
        return CLASSIFY_FAILED

    cost_usd = payload.get("total_cost_usd")
    if cost_usd is not None:
        log(f"turn cost: ${cost_usd:.4f}")
    out = (payload.get("result") or "").strip()
    if out == "SKIP" or out.upper().startswith("SKIP"):
        return None
    if HEDGE_RE.search(out):
        log(f"Treating as SKIP -- reply hedged about its own necessity: {out[:200]}")
        return None
    # send_reply prepends REPLY_PREFIX, so an answer that already opens with a
    # tag goes out signed twice ("[ai] [ai] ...").
    stripped = strip_ai_tag(out)
    if stripped != out:
        log("Dropped a tag the reply signed itself with -- the sender adds it")
    return stripped


def process_edited_messages(state):
    """Poll for messages that were edited since the last time we checked, and
    run genuinely-changed ones back through the same classify/reply path as
    new messages -- reusing CLASSIFY_PROMPT's existing SKIP judgment rather
    than duplicating it, so most edits (typo fixes, rewording) still end in
    SKIP just like an ordinary uninteresting message would. See
    fetch_edited_messages in wa_watcher_common.py for why this is a separate
    poll from fetch_new_messages: an edit doesn't change the row's original
    timestamp, so the normal timestamp-keyed cursor never sees it."""
    edited_rows = fetch_edited_messages(CHAT_JID, state["last_edited_ts"])
    for msg_id, content, ts, is_from_me, media_type, filename, quoted_message_id, edited_at in edited_rows:
        is_own_reply = bool(content) and content.startswith(REPLY_PREFIX)
        if is_own_reply:
            # Never react to edits of our own replies.
            state["last_edited_ts"] = edited_at
            save_state(state)
            continue

        if ts > state["last_timestamp"]:
            # This message hasn't been through the new-message poll yet, so
            # fetch_new_messages will pick it up on its own next pass --
            # already carrying the edited content, since edits overwrite the
            # row in place. Processing it here too would just double it up.
            state["last_edited_ts"] = edited_at
            save_state(state)
            continue

        old_content = state.get("seen_content", {}).get(msg_id)
        if old_content is None or old_content == (content or ""):
            # Either we never saw this message originally (e.g. watcher was
            # restarted between the original send and this edit, so there's
            # nothing to diff against) or the content looks unchanged from
            # what we already have on record -- nothing new to evaluate.
            state["last_edited_ts"] = edited_at
            save_state(state)
            continue

        log(f"Edited message [{msg_id}] (from_me={is_from_me}): \"{old_content[:150]}\" -> \"{content[:150]}\"")

        quoted_note = resolve_quoted_message(quoted_message_id)
        media_note = build_media_note(msg_id, media_type)
        edit_note = (
            f'(This message was edited -- it originally said: "{old_content}"; '
            f"the text above is what it now says.)\n"
        )

        # Looked up once here, before classifying, so its presence can also
        # inform the prompt (prior_reply_note below) -- and reused after
        # classify_and_answer returns to decide edit-vs-send, rather than
        # querying twice.
        prior_reply_id = prior_reply(msg_id)
        prior_reply_note = (
            "This question already received a real reply before (you're now "
            "looking at an edit of it) -- that already establishes it's worth "
            "engaging with. Your only job here is judging whether this edit "
            "changes the actual content enough to need a fresh answer (per "
            "the edit-handling guidance above: a changed detail that changes "
            "what the right answer would be). Do not skip merely because the "
            "topic looks like casual trivia or bot-testing based on the "
            "long-term summary or chat history -- that framing does not "
            "apply to whether an edit with a genuinely different "
            "question/answer deserves a fresh reply. If the edit is truly "
            "cosmetic (typo, rewording) with no change to the actual "
            "question, SKIP is still correct.\n"
            if prior_reply_id else ""
        )

        history_rows = _fetch_history(CHAT_JID, ts, HISTORY_LIMIT)
        history = format_history(history_rows, state.get("own_replies", ()))
        past_media_note = maybe_fetch_referenced_media(content, history_rows)

        answer = classify_and_answer(
            content or "(no caption -- just an attached file)", is_from_me, history, media_note,
            past_media_note, state.get("summary"), quoted_note, edit_note=edit_note,
            prior_reply_note=prior_reply_note,
        )
        if answer is CLASSIFY_FAILED:
            log("Classify call failed for edit -- see error above, treating as no-reply this turn")
        elif answer:
            attach_path, attach_gif, answer = extract_attachment(answer, log)
            if prior_reply_id:
                # We already answered this question once -- update that same
                # reply in place rather than posting a second, separate one.
                if attach_path:
                    # WhatsApp edits replace text only -- there is no way to
                    # add media to a message already sent. Keep the amended
                    # text (the point of the edit) and drop the file rather
                    # than post a second, near-duplicate reply for it.
                    log(f"Dropping ATTACH: {attach_path} -- cannot attach a file when amending a sent reply")
                try:
                    result = edit_message(CHAT_JID, prior_reply_id, f"{REPLY_PREFIX}{answer}")
                    amend_own_reply(state, prior_reply_id, answer)
                    log(f"Edited prior reply [{prior_reply_id}] to: {answer[:200]} -> {result}")
                except Exception as e:
                    log(f"Failed to edit prior reply [{prior_reply_id}]: {e}")
            else:
                try:
                    result = send_reply(
                        answer, media_path=attach_path, gif=attach_gif,
                        reply_to_message_id=msg_id,
                    )
                    record_own_reply(state, answer, result.get("message_id"))
                    log(f"Replied to edit: {answer[:200]} -> {result}")
                except Exception as e:
                    log(f"Failed to send reply to edit: {e}")
        else:
            log("Skipped edit (not a meaningful change, or not genuinely useful)")

        remember_seen_content(state, msg_id, content)
        state["last_edited_ts"] = edited_at
        save_state(state)


def process_deleted_messages(state):
    """Poll for messages that were deleted (WhatsApp "delete for everyone")
    since the last time we checked, and if we ever answered one, revoke our
    own reply too -- see fetch_ai_replies_for_question/revoke_message in
    wa_watcher_common.py. Mirrors process_edited_messages's polling style,
    but keyed on the deleted_at cursor instead of edited_at. Plural, because
    a deleted voice note has two of ours hanging off it: the echoed
    transcript and the answer."""
    deleted_rows = fetch_deleted_messages(CHAT_JID, state["last_deleted_ts"])
    for msg_id, content, ts, is_from_me, chat_jid, deleted_at in deleted_rows:
        for reply_id in fetch_ai_replies_for_question(CHAT_JID, msg_id):
            try:
                result = revoke_message(CHAT_JID, reply_id)
                log(f"Deleted question [{msg_id}] had our reply [{reply_id}] -- revoked it -> {result}")
            except Exception as e:
                log(f"Deleted question [{msg_id}] had our reply [{reply_id}], but revoking it failed: {e}")
        state["last_deleted_ts"] = deleted_at
        save_state(state)


def main():
    os.makedirs(ATTACH_DIR, exist_ok=True)
    state = load_state()
    state.setdefault("last_edited_ts", state["last_timestamp"])
    state.setdefault("last_deleted_ts", state["last_timestamp"])
    state.setdefault("seen_content", {})
    state.setdefault("own_replies", [])
    wake_event = start_wake_listener(WAKE_PORT, LOG_PATH)
    log("Family AI watcher started, polling every %ds (or immediately on webhook wake)" % POLL_SECONDS)
    while True:
        try:
            rows = fetch_new_messages(CHAT_JID, state["last_timestamp"])

            for msg_id, content, ts, is_from_me, media_type, filename, quoted_message_id in rows:
                has_text = bool(content and content.strip())
                is_own_reply = has_text and content.startswith(REPLY_PREFIX)
                has_media = bool(media_type)

                if (has_text or has_media) and not is_own_reply:
                    display_content = content if has_text else "(no caption -- just an attached file)"
                    log(f"New message [{msg_id}] (from_me={is_from_me}): {display_content[:200]}")

                    # Record the attempt, and get it on disk, BEFORE the work
                    # below. last_timestamp only advances at the bottom of this
                    # loop, so a turn killed outside Python's control -- the OOM
                    # killer, when a tool the model reaches for balloons -- never
                    # marks the message seen. Restart, same message, same kill:
                    # an unbounded loop that takes the bridge and the other
                    # watcher down with it on every pass (OnFailure=whatsapp-
                    # restart-all). Counting here bounds that to MAX_TURN_ATTEMPTS.
                    attempts = state.setdefault("attempts", {})
                    attempts[msg_id] = attempts.get(msg_id, 0) + 1
                    save_state(state)
                    if attempts[msg_id] > MAX_TURN_ATTEMPTS:
                        log(f"Giving up on [{msg_id}] after {MAX_TURN_ATTEMPTS} attempts "
                            f"that each died before finishing -- skipping it")
                        attempts.pop(msg_id, None)
                        state["last_timestamp"] = ts
                        save_state(state)
                        continue

                    quoted_note = resolve_quoted_message(quoted_message_id)
                    # Before the turn, and whatever the turn decides: the
                    # words are the only record of the recording.
                    echo_transcript(msg_id, media_type)
                    media_note = build_media_note(msg_id, media_type)

                    history_rows = _fetch_history(CHAT_JID, ts, HISTORY_LIMIT)
                    history = format_history(history_rows, state.get("own_replies", ()))
                    past_media_note = maybe_fetch_referenced_media(content, history_rows)

                    answer = classify_and_answer(
                        display_content, is_from_me, history, media_note, past_media_note,
                        state.get("summary"), quoted_note,
                    )
                    if answer is CLASSIFY_FAILED:
                        log("Classify call failed -- see error above, treating as no-reply this turn")
                    elif answer:
                        attach_path, attach_gif, answer = extract_attachment(answer, log)
                        try:
                            result = send_reply(
                                answer, media_path=attach_path, gif=attach_gif,
                                reply_to_message_id=msg_id,
                            )
                            record_own_reply(state, answer, result.get("message_id"))
                            log(f"Replied{f' with {attach_path}' if attach_path else ''}: {answer[:200]} -> {result}")
                        except Exception as e:
                            log(f"Failed to send reply: {e}")
                    else:
                        log("Skipped (not genuinely useful to the requester)")

                    remember_seen_content(state, msg_id, content)

                    state["messages_since_summary"] = state.get("messages_since_summary", 0) + 1
                    if state["messages_since_summary"] >= SUMMARY_EVERY:
                        summary = summarize_older_history(
                            ts, prior=state.get("summary"))
                        if summary:
                            state["summary"] = summary
                            log(f"Refreshed long-term summary: {summary[:200]}")
                        state["messages_since_summary"] = 0

                    # Reached the end under our own power, so this message is
                    # not the one that keeps killing us -- forget the attempts.
                    state.get("attempts", {}).pop(msg_id, None)
                state["last_timestamp"] = ts
                save_state(state)

            process_edited_messages(state)
            process_deleted_messages(state)
        except Exception as e:
            log(f"Watcher loop error: {e}")

        wake_event.wait(timeout=POLL_SECONDS)
        wake_event.clear()


if __name__ == "__main__":
    main()
