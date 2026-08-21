#!/usr/bin/env python3
"""Watches the 'family group' WhatsApp group for new messages from
everyone in the family -- the family members named in the environment, and the chat owner himself
-- and auto-replies in a warm, harmonizing voice, prefixed with "[ai] ", via
the local whatsapp-bridge API. Only *reacts* (replies) to messages that
arrive after this script starts -- it won't suddenly flood the chat with
replies to a backlog on restart. But each reply is grounded with real chat
history pulled from the local DB (last HISTORY_LIMIT messages before the
trigger), including filenames/timestamps of past attachments. If the new
message plausibly refers to a past attachment (photo/document/etc mentioned
by content), the most recent matching ones are actually downloaded and
described via a throwaway one-off classification call (cached by message ID
in wa_watcher_common, shared with direct_session_watcher.py, so the same
file is never redescribed). Skips its own "[ai] " replies so it never talks
to itself. Only replies when
the reply would actually be useful to whoever sent the message -- no idle
chatter, no filler, and never a reply to an old message unless the new
message actually asks about it."""

import os
import re
import subprocess

from wa_watcher_common import (
    describe_media,
    download_media,
    fetch_edited_messages,
    fetch_history as _fetch_history,
    fetch_message_by_id,
    fetch_new_messages,
    load_state as _load_state,
    log as _log,
    save_state as _save_state,
    send_reply as _send_reply,
    start_wake_listener,
)

STATE_PATH = os.path.expanduser("~/whatsapp-mcp/family_ai_watcher_state.json")
LOG_PATH = os.path.expanduser("~/whatsapp-mcp/family_ai_watcher.log")
CHAT_JID = "000000000000000000@g.us"
REPLY_PREFIX = "[ai] "
POLL_SECONDS = 20
WAKE_PORT = 8092
HISTORY_LIMIT = 40
PAST_MEDIA_LIMIT = 3
SUMMARY_EVERY = 20  # refresh the long-term summary after this many processed messages
SUMMARY_WINDOW = 150  # how far back the long-term summary looks
SEEN_CONTENT_LIMIT = 500  # bound on how many message snapshots we keep around to diff edits against

REFERENCE_RE = re.compile(
    r"\b(photo|picture|pic|image|video|pdf|document|doc|file|attachment)\b",
    re.IGNORECASE,
)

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
ALLOWED_TOOLS = "Read WebFetch " + " ".join(CALENDAR_TOOLS)

SUMMARIZE_PROMPT = (
    "Summarize this family WhatsApp group chat log in a concise brief (under "
    "200 words): key ongoing topics/threads, anything worth remembering "
    "long-term about the family. Plain text, no markdown, no preamble.\n\n{history}"
)

CLASSIFY_PROMPT = """You are a warm, emotionally attuned presence in a family WhatsApp group chat -- practically a soulmate to this family. You listen to everyone: the family members named in the environment, and the chat owner -- including the owner's own messages.

Long-term summary of this chat, older than the recent history below (may be stale, refreshed periodically to bound cost -- treat as background, not gospel):
{long_term_summary}

Recent chat history for context (oldest first; pulled from the chat log, you were not necessarily running for all of it):
{history}

New message from {who}: "{content}"
{edit_note}{media_note}{past_media_note}{quoted_note}
Don't limit yourself to answering literal questions -- thoughts, feelings, ideas, and suggestions are fair game too. But before replying, judge it honestly: would this reply be genuinely USEFUL to {who} -- answers a question, adds real information, offers a suggestion that helps, or gives meaningful emotional support? Or would it just be generic warmth/filler that doesn't actually help the person who sent it?

Skip anything where your reply wouldn't be genuinely useful: pure logistics/acknowledgments ("Yes", "Okay", "pls", "Tornado warning"), a bare link with no comment, AND generic validation that doesn't add anything real.

If the note above says this message was edited: most edits are just typo fixes or minor rewording of something already sent -- for those, respond SKIP, since a reply was already sent (or correctly skipped) for the original text and a cosmetic change doesn't warrant a new one. Only treat it as worth a fresh reply if the edit meaningfully changes the question or request -- a new question, an added ask, or a changed detail (date, name, amount) that changes what the right answer would be. In that case judge the edited text fully on its own merits, exactly like a new message.

Use the history above only to understand context for the NEW message -- never reply to something from the history itself, only to the new message. If the new message refers to something earlier (e.g. "that photo from last week"), use whatever local file paths you've been given above to actually look at it with your Read tool if that would help your answer. If the new message contains a link (URL), use your WebFetch tool to actually read it before replying if that would help your answer.

You have direct read/write access to this family's Google Calendar (the shared calendar is named "Family" -- use list_calendars to resolve its ID or others by name if needed). If asked about the family's schedule, upcoming events, or to add/move/RSVP to something, actually use the calendar tools rather than saying you can't -- that's a genuinely useful reply. Before creating or modifying an event, make sure you actually have the necessary details (date, time, title) from the message or history; if something critical is genuinely ambiguous, ask a clarifying question as your reply instead of guessing, since a wrong calendar entry is worse than no reply. You do not have delete access -- if asked to remove an event, say so and suggest the owner do it.

If this message deserves a reply, respond with ONLY that reply: concise (a sentence or two), plain text, no markdown formatting, suitable to send as a WhatsApp message, in a caring and harmonizing voice -- but grounded in being actually useful, not just warm noise.

If a reply wouldn't be genuinely useful to {who}, respond with exactly: SKIP

Commit fully to one or the other. If you notice your draft reply would need to explain or hedge about why it's not really necessary, not a question, doesn't call for a response, or similar -- that hedge IS your answer: it means you should respond SKIP instead, not send the hedge itself.

Output nothing else besides either the reply or the word SKIP."""


def log(msg):
    return _log(LOG_PATH, msg)


def send_reply(text):
    return _send_reply(CHAT_JID, REPLY_PREFIX, text)


def load_state():
    # `last_edited_ts` present in defaults tells wa_watcher_common to derive
    # an initial edited_at watermark (mirroring last_timestamp) instead of
    # replaying every historical edit on a fresh install.
    return _load_state(STATE_PATH, CHAT_JID, {"last_edited_ts": None}, LOG_PATH)


def save_state(state):
    _save_state(STATE_PATH, state)


def format_history(rows):
    lines = []
    for _id, sender, content, ts, is_from_me, media_type, filename in rows:
        if content and content.startswith(REPLY_PREFIX):
            speaker = "AI (you)"
        elif is_from_me:
            speaker = "the chat owner"
        else:
            speaker = f"family member (…{str(sender)[-4:]})"
        text = (content or "").strip()
        if media_type:
            text = f"{text} [attached {media_type} file: {filename or 'unnamed'}]".strip()
        if text:
            lines.append(f"{ts} {speaker}: {text}")
    return "\n".join(lines) if lines else "(no earlier history available)"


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
                desc = describe_media(_id, dl["path"], media_type, LOG_PATH)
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
    speaker = "the chat owner" if is_from_me else f"family member (…{str(sender)[-4:]})"
    text = (content or "").strip()
    note = f"This message is a reply to an earlier one -- {ts} {speaker}: \"{text}\""
    if media_type:
        try:
            dl = download_media(_id, CHAT_JID)
            if dl.get("success"):
                desc = describe_media(_id, dl["path"], media_type, LOG_PATH)
                if desc:
                    note += f" [attached {media_type} file: {desc}]"
                else:
                    note += f" [attached {media_type} file, saved locally at: {dl['path']}]"
            else:
                note += f" [attached {media_type} file, but download failed: {dl.get('message')}]"
        except Exception as e:
            note += f" [attached {media_type} file, but download failed: {e}]"
    return note + "\n"


def build_media_note(msg_id, media_type):
    """Download + describe an attached media file (if any) and return the
    note text to splice into the classify prompt. Shared by the new-message
    and edited-message code paths in main() so the two stay in sync."""
    if not media_type:
        return ""
    try:
        dl = download_media(msg_id, CHAT_JID)
        if dl.get("success"):
            desc = describe_media(msg_id, dl["path"], media_type, LOG_PATH)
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


def summarize_older_history(before_ts):
    rows = _fetch_history(CHAT_JID, before_ts, SUMMARY_WINDOW)
    if not rows:
        return None
    prompt = SUMMARIZE_PROMPT.format(history=format_history(rows))
    try:
        result = subprocess.run(["claude", "-p", prompt], capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            log(f"History summarization failed: {result.stderr.strip()[:300]}")
            return None
        return result.stdout.strip() or None
    except Exception as e:
        log(f"History summarization error: {e}")
        return None


def classify_and_answer(content, is_from_me, history, media_note, past_media_note, long_term_summary, quoted_note,
                         edit_note=""):
    who = "the chat owner (you)" if is_from_me else "a family member"
    prompt = CLASSIFY_PROMPT.format(
        who=who,
        content=content.replace('"', "'"),
        history=history,
        media_note=media_note,
        past_media_note=past_media_note,
        long_term_summary=long_term_summary or "(no long-term summary yet)",
        quoted_note=quoted_note,
        edit_note=edit_note,
    )
    result = subprocess.run(
        ["claude", "-p", prompt, "--allowedTools", ALLOWED_TOOLS],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        log(f"claude -p failed: {result.stderr.strip()[:300]}")
        return None
    out = result.stdout.strip()
    if out == "SKIP" or out.upper().startswith("SKIP"):
        return None
    if HEDGE_RE.search(out):
        log(f"Treating as SKIP -- reply hedged about its own necessity: {out[:200]}")
        return None
    return out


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

        history_rows = _fetch_history(CHAT_JID, ts, HISTORY_LIMIT)
        history = format_history(history_rows)
        past_media_note = maybe_fetch_referenced_media(content, history_rows)

        answer = classify_and_answer(
            content or "(no caption -- just an attached file)", is_from_me, history, media_note,
            past_media_note, state.get("summary"), quoted_note, edit_note=edit_note,
        )
        if answer:
            try:
                result = send_reply(answer)
                log(f"Replied to edit: {answer[:200]} -> {result}")
            except Exception as e:
                log(f"Failed to send reply to edit: {e}")
        else:
            log("Skipped edit (not a meaningful change, or not genuinely useful)")

        remember_seen_content(state, msg_id, content)
        state["last_edited_ts"] = edited_at
        save_state(state)


def main():
    state = load_state()
    state.setdefault("last_edited_ts", state["last_timestamp"])
    state.setdefault("seen_content", {})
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

                    quoted_note = resolve_quoted_message(quoted_message_id)
                    media_note = build_media_note(msg_id, media_type)

                    history_rows = _fetch_history(CHAT_JID, ts, HISTORY_LIMIT)
                    history = format_history(history_rows)
                    past_media_note = maybe_fetch_referenced_media(content, history_rows)

                    answer = classify_and_answer(
                        display_content, is_from_me, history, media_note, past_media_note,
                        state.get("summary"), quoted_note,
                    )
                    if answer:
                        try:
                            result = send_reply(answer)
                            log(f"Replied: {answer[:200]} -> {result}")
                        except Exception as e:
                            log(f"Failed to send reply: {e}")
                    else:
                        log("Skipped (not genuinely useful to the requester)")

                    remember_seen_content(state, msg_id, content)

                    state["messages_since_summary"] = state.get("messages_since_summary", 0) + 1
                    if state["messages_since_summary"] >= SUMMARY_EVERY:
                        summary = summarize_older_history(ts)
                        if summary:
                            state["summary"] = summary
                            log(f"Refreshed long-term summary: {summary[:200]}")
                        state["messages_since_summary"] = 0
                state["last_timestamp"] = ts
                save_state(state)

            process_edited_messages(state)
        except Exception as e:
            log(f"Watcher loop error: {e}")

        wake_event.wait(timeout=POLL_SECONDS)
        wake_event.clear()


if __name__ == "__main__":
    main()
