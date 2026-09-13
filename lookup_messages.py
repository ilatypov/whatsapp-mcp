#!/usr/bin/env python3
"""Read-only CLI for looking up messages in the family group chat on demand,
instead of always paying for a big fixed history window in every prompt --
backs a scoped Bash grant given to family_ai_watcher.py's `claude -p` calls.

Security-critical: CHAT_JID is hardcoded to the family group chat and this
script does NOT accept a chat/JID argument from the caller. That's the
boundary that stops the family bot's Bash-scoped tool from ever being usable
to read the user's private direct-session chat or any other chat. Do not make
this configurable.

No writes, no other side effects, no network calls."""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from wa_watcher_common import fetch_history, require_chat_jid, search_history

CHAT_JID = require_chat_jid("WHATSAPP_FAMILY_CHAT_JID")
REPLY_PREFIX = "[ai] "

# How the owner's own messages are labelled in the output. Their name is real
# personal data, so it comes from the environment exactly as it does in
# family_ai_watcher.py, not from this tracked source. Optional: unset, the
# label just says "the chat owner".
OWNER = os.environ.get("WHATSAPP_FAMILY_OWNER", "").split("/")[0].strip() or "the chat owner"


def format_row(row):
    _id, sender, content, ts, is_from_me, media_type, filename = row
    if content and content.startswith(REPLY_PREFIX):
        speaker = "AI (you)"
    elif is_from_me:
        speaker = OWNER
    else:
        speaker = f"family member (…{str(sender)[-4:]})"
    text = (content or "").strip()
    line = f"{ts} {speaker}: {text}"
    if media_type:
        line += f" [attached {media_type}: {filename or 'unnamed'}]"
    return line


def main():
    parser = argparse.ArgumentParser(
        description="Read-only lookup of past messages in the family WhatsApp group chat."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--search", metavar="TEXT", help="substring search over message content")
    group.add_argument("--before", metavar="TIMESTAMP", help="fetch messages before this timestamp")
    parser.add_argument("--limit", type=int, default=20, help="max messages to return (default 20)")
    args = parser.parse_args()

    if args.search is not None:
        rows = search_history(CHAT_JID, args.search, args.limit)
    else:
        rows = fetch_history(CHAT_JID, args.before, args.limit)

    if not rows:
        print("(no matching messages found)")
        return

    for row in rows:
        print(format_row(row))


if __name__ == "__main__":
    main()
