#!/usr/bin/env python3
"""Turns the user's own WhatsApp self-chat into a live Claude Code session.
Every message sent there is treated as a prompt to a persistent `claude`
session (same session ID reused via -r, so context carries across turns).

No plan-mode gate: every message runs with --permission-mode bypassPermissions,
so normal work (bash, edits, writes) executes immediately, no confirmation
needed. The one standing exception is privilege escalation (sudo/su/pkexec/
doas) -- those are hard-blocked via --disallowedTools on every turn by
default. If a task genuinely needs one, Claude proposes the exact command and
asks the user to reply "GO"; only that one follow-up turn drops the block so
the previously-described command can actually run, then the block re-applies.

Replies are prefixed "[claude] " and that prefix is used to make sure the
watcher never reacts to its own messages (self-chat is always is_from_me=1,
so that flag alone can't distinguish prompt from reply).

Attached/quoted media is downloaded and kept, but described via a throwaway
one-off classification call (wa_watcher_common.describe_media, cached by
message ID and shared with family_ai_watcher.py) rather than fed directly
into this persistent session -- since -r replays full history each turn,
raw image tokens would otherwise get re-spent on every turn until the
session resets, not just once."""

import json
import os
import re
import subprocess
import time
import uuid

from wa_watcher_common import (
    describe_media,
    download_media,
    fetch_message_by_id,
    fetch_new_messages,
    load_state as _load_state,
    log as _log,
    save_state as _save_state,
    send_reply as _send_reply,
    start_wake_listener,
)

STATE_PATH = os.path.expanduser("~/whatsapp-mcp/direct_session_watcher_state.json")
LOG_PATH = os.path.expanduser("~/whatsapp-mcp/direct_session_watcher.log")
CHAT_JID = "000000000000000@lid"
POLL_SECONDS = 10
WAKE_PORT = 8091
REPLY_PREFIX = "[claude] "
CLAUDE_TIMEOUT = 900
SUMMARY_TURNS = 25  # reset the session (with a carried-over summary) after this many turns

SUMMARIZE_PROMPT = (
    "Summarize this entire conversation so far in a concise brief (under 200 "
    "words): key facts, decisions made, ongoing tasks/state, anything you'd "
    "be expected to still remember going forward. Plain text, no markdown, "
    "no preamble."
)

AFFIRMATIVE_RE = re.compile(
    r"^\s*(go|yes|y|proceed|do it|confirm|confirmed|ok|okay|approved?)\s*[!.]?\s*$",
    re.IGNORECASE,
)

ATTACH_RE = re.compile(r"^[ \t]*ATTACH:[ \t]*(.+?)[ \t]*$", re.IGNORECASE | re.MULTILINE)

# Hard technical block on privilege escalation, independent of any standing
# Bash allowlist -- prompt-only restrictions proved unreliable earlier.
SUDO_DISALLOWED_TOOLS = "Bash(sudo *) Bash(su *) Bash(pkexec *) Bash(doas *)"

SYSTEM_PROMPT = (
    "You are answering messages sent from the user's own WhatsApp self-chat, "
    "which is being used as a remote interface to this Claude Code session. "
    "Keep replies concise -- this is a WhatsApp message, not a document. "
    "Never send WhatsApp messages yourself via curl, the bridge API, or any "
    "MCP whatsapp tool -- not even for progress updates. The watcher that "
    "invoked you delivers your final text reply as the one WhatsApp message, "
    "with a '[claude] ' tag it adds automatically. Sending directly bypasses "
    "that tag and looks like a different, untagged sender to the user. Just "
    "return your answer as normal text output. "
    "Normal actions (bash, file edits, writes) execute immediately, no "
    "confirmation needed -- just do the work and report what happened. "
    "The one exception is anything requiring sudo/su/pkexec/doas: that is "
    "blocked by default. If a task genuinely needs it, do NOT try to work "
    "around the block -- instead state the exact privileged command you need "
    "to run and why, then end your reply with the line 'Reply GO to allow "
    "this command.' On the turn after the user approves, that one command is "
    "unblocked so you can actually run it -- carry it out and report the "
    "result. "
    "If the user's message has an attached file, its local path is given to "
    "you in a bracketed note prepended to their message -- read it with your "
    "normal file tools if relevant. To send a file (image/video/document) "
    "back to the user, put a line by itself anywhere in your reply: "
    "'ATTACH: /absolute/path/to/file' -- that line is stripped before "
    "sending and the file is attached to the WhatsApp message instead. Only "
    "one file per reply, and it must be a local absolute path that exists."
)


def log(msg):
    return _log(LOG_PATH, msg)


def send_reply(text, media_path=None):
    return _send_reply(CHAT_JID, REPLY_PREFIX, text, media_path=media_path)


def load_state():
    return _load_state(
        STATE_PATH, CHAT_JID,
        {"session_id": None, "pending_sudo_confirmation": False},
        LOG_PATH,
    )


def save_state(state):
    _save_state(STATE_PATH, state)


PROGRESS_TOOLS = {"Bash", "Edit", "Write", "NotebookEdit"}


def describe_tool_use(item):
    name = item.get("name", "?")
    tool_input = item.get("input", {}) or {}
    if name == "Bash":
        detail = tool_input.get("description") or tool_input.get("command", "")
    elif name in ("Edit", "Write", "NotebookEdit"):
        detail = tool_input.get("file_path") or tool_input.get("notebook_path", "")
    else:
        detail = ""
    detail = " ".join(detail.split())[:120]
    return f"→ {name}: {detail}" if detail else f"→ {name}"


def summarize_session(state):
    """Ask the current (about-to-be-retired) session to summarize itself, so
    the next session can carry forward what matters without dragging along
    the full transcript -- that's what was inflating token usage."""
    if not state.get("session_id"):
        return None
    args = [
        "claude", "-p", SUMMARIZE_PROMPT,
        "-r", state["session_id"],
        "--disallowedTools", "Bash Edit Write NotebookEdit",
    ]
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            log(f"Session summarization failed: {result.stderr.strip()[:300]}")
            return None
        return result.stdout.strip() or None
    except Exception as e:
        log(f"Session summarization error: {e}")
        return None


def run_claude(message, state, allow_sudo_this_turn, on_progress):
    if not state.get("session_id") and state.get("summary"):
        message = (
            f"(Context was reset earlier to save tokens. Summary of the "
            f"conversation before the reset: {state['summary']})\n\n{message}"
        )
        state["summary"] = None

    args = [
        "claude", "-p", message,
        "--permission-mode", "bypassPermissions",
        "--output-format", "stream-json",
        "--verbose",
        "--append-system-prompt", SYSTEM_PROMPT,
    ]
    if not allow_sudo_this_turn:
        args += ["--disallowedTools", SUDO_DISALLOWED_TOOLS]
    if state["session_id"]:
        args += ["-r", state["session_id"]]
    else:
        state["session_id"] = str(uuid.uuid4())
        args += ["--session-id", state["session_id"]]

    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.time() + CLAUDE_TIMEOUT
    final_text = None
    last_text = None
    try:
        for line in proc.stdout:
            if time.time() > deadline:
                proc.kill()
                if last_text:
                    return (
                        f"{last_text}\n\n(turn exceeded {CLAUDE_TIMEOUT}s and was "
                        f"stopped there -- above is the last partial output; "
                        f"session context is preserved for the next message)"
                    )
                return (
                    f"(turn exceeded {CLAUDE_TIMEOUT}s and was stopped before "
                    f"producing any reply text -- session context is preserved "
                    f"for the next message)"
                )
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue

            etype = event.get("type")
            if etype == "assistant":
                for item in event.get("message", {}).get("content", []):
                    if item.get("type") == "tool_use" and item.get("name") in PROGRESS_TOOLS:
                        on_progress(describe_tool_use(item))
                    elif item.get("type") == "text" and item.get("text", "").strip():
                        last_text = item["text"].strip()
            elif etype == "result":
                final_text = (event.get("result") or "").strip()
    finally:
        proc.wait(timeout=10)

    if proc.returncode != 0 and not final_text:
        stderr = proc.stderr.read().strip()
        log(f"claude -p failed (sudo_allowed={allow_sudo_this_turn}): {stderr[:500]}")
        return f"(error running claude: {stderr[:200]})"
    return final_text or "(no response)"


def resolve_quoted_message(quoted_message_id):
    """If the new message is a WhatsApp reply-to-earlier-message, look that
    message up directly by ID -- it can be arbitrarily old, well outside
    normal session context -- and download its media if any."""
    if not quoted_message_id:
        return ""
    row = fetch_message_by_id(CHAT_JID, quoted_message_id)
    if not row:
        return "[This message replies to an earlier message not found in local history.]\n"
    _id, sender, content, ts, is_from_me, media_type, filename = row
    text = (content or "").strip()
    note = f"[This message replies to an earlier one -- {ts}: \"{text}\""
    if media_type:
        try:
            dl = download_media(_id, CHAT_JID)
            if dl.get("success"):
                desc = describe_media(_id, dl["path"], media_type, LOG_PATH)
                if desc:
                    note += f" (attached {media_type} file: {desc})"
                else:
                    note += f" (attached {media_type} file, saved locally at: {dl['path']})"
            else:
                note += f" (attached {media_type} file, download failed: {dl.get('message')})"
        except Exception as e:
            note += f" (attached {media_type} file, download failed: {e})"
    return note + "]\n"


def extract_attachment(text):
    m = ATTACH_RE.search(text)
    if not m:
        return None, text
    path = m.group(1).strip()
    cleaned = ATTACH_RE.sub("", text, count=1).strip()
    return path, cleaned


def main():
    state = load_state()
    wake_event = start_wake_listener(WAKE_PORT, LOG_PATH)
    log("Direct Claude session watcher started, polling every %ds (or immediately on webhook wake)" % POLL_SECONDS)
    try:
        send_reply("sup?")
    except Exception as e:
        log(f"Failed to send startup greeting: {e}")
    while True:
        try:
            rows = fetch_new_messages(CHAT_JID, state["last_timestamp"])

            for msg_id, content, ts, _is_from_me, media_type, filename, quoted_message_id in rows:
                has_text = bool(content and content.strip())
                is_own_reply = has_text and content.startswith(REPLY_PREFIX)
                has_media = bool(media_type)

                if (has_text or has_media) and not is_own_reply:
                    prompt = content or ""
                    quoted_note = resolve_quoted_message(quoted_message_id)
                    if quoted_note:
                        prompt = f"{quoted_note}{prompt}".strip()
                    if has_media:
                        try:
                            dl = download_media(msg_id, CHAT_JID)
                            if dl.get("success"):
                                desc = describe_media(msg_id, dl["path"], media_type, LOG_PATH)
                                if desc:
                                    note = (
                                        f"[User attached a {media_type} file "
                                        f"({filename or 'unnamed'}): {desc} -- saved locally at "
                                        f"{dl['path']} if you need to look yourself for more detail]"
                                    )
                                else:
                                    note = (
                                        f"[User attached a {media_type} file "
                                        f"({filename or 'unnamed'}), saved locally at: {dl['path']}]"
                                    )
                            else:
                                note = (
                                    f"[User attached a {media_type} file but download "
                                    f"failed: {dl.get('message')}]"
                                )
                        except Exception as e:
                            note = f"[User attached a {media_type} file but download failed: {e}]"
                        prompt = f"{note}\n{prompt}".strip()

                    log(f"New message [{msg_id}]: {prompt[:200]}")

                    allow_sudo = bool(state.get("pending_sudo_confirmation")) and content and AFFIRMATIVE_RE.match(content)
                    state["pending_sudo_confirmation"] = False

                    def on_progress(note, _msg_id=msg_id):
                        try:
                            send_reply(note)
                            log(f"  [{_msg_id}] {note}")
                        except Exception as e:
                            log(f"Failed to send progress note: {e}")

                    reply = run_claude(prompt, state, allow_sudo, on_progress)
                    attach_path, reply_text = extract_attachment(reply)
                    state["pending_sudo_confirmation"] = "reply go to allow this command" in reply_text.lower()

                    try:
                        result = send_reply(reply_text, media_path=attach_path)
                        log(f"[sudo_allowed={allow_sudo}] Replied: {reply_text[:200]} "
                            f"attach={attach_path} -> {result}")
                    except Exception as e:
                        log(f"Failed to send reply: {e}")

                    state["turn_count"] = state.get("turn_count", 0) + 1
                    if state["turn_count"] >= SUMMARY_TURNS:
                        summary = summarize_session(state)
                        if summary:
                            state["summary"] = summary
                            log(f"Session reset after {state['turn_count']} turns, summary: {summary[:200]}")
                        else:
                            log(f"Session reset after {state['turn_count']} turns (summarization failed, no carry-over)")
                        state["session_id"] = None
                        state["turn_count"] = 0

                state["last_timestamp"] = ts
                save_state(state)
        except Exception as e:
            log(f"Watcher loop error: {e}")

        wake_event.wait(timeout=POLL_SECONDS)
        wake_event.clear()


if __name__ == "__main__":
    main()
