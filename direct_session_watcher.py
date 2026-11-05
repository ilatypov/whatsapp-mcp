#!/usr/bin/env python3
"""Turns the user's own WhatsApp self-chat into a live Claude Code session.
Every message sent there is treated as a prompt to a fresh, one-off `claude
-p` call -- no session is ever resumed. Cross-turn continuity instead comes
from a lightweight, text-only log (state["history"]: the verbatim user
message and final reply text for each past turn, nothing about tool calls)
that gets rendered as plain text and prepended to each new message. This
avoids Claude Code replaying the full internal transcript (every past
Bash/Edit/Write/NotebookEdit call and its output) on every single turn,
which is what session-resume (`-r`) would otherwise do.

No plan-mode gate: every message runs with --permission-mode bypassPermissions,
so normal work (bash, edits, writes) executes immediately, no confirmation
needed. The one standing exception is privilege escalation (sudo/su/pkexec/
doas) -- those are hard-blocked via --disallowedTools on every turn by
default. If a task genuinely needs one, Claude proposes the exact command and
asks the user to reply "GO"; only that one follow-up turn drops the block so
the previously-described command can actually run, then the block re-applies.

Turns run with --strict-mcp-config -- no local MCP servers, none of the
account's claude.ai connectors -- because this watcher needs none of them
(it reads the message database itself and posts to the bridge over HTTP),
and they cost ~190 MB while a turn runs plus ~8k tokens of tool schemas in
every prompt. A single turn can have them back by being prefixed "mcp:",
which is the only way to reach a connector with no local equivalent
(Calendar, Wolfram, Courtroom5).

Not every message is a prompt. A message prefixed "w:" is a wadraft command
line, run as typed with no model behind it at all (see run_wadraft) -- the
review desk reached directly, because a turn spent on a session that would
only have run the same command is a turn wasted. "r:" is the same for a ride
link, and "x:" the general case: any of this machine's local tools, named by
the first word after the colon (see run_raw and RAW_TOOLS). A message prefixed with a
project's letters goes to that project's own resumed session instead (see
lanes.py). Both are sticky, and route() declines to guess which one an
unprefixed message belongs to when the last answer the user saw came from a
different lane than the sticky one.

Replies are prefixed "[claude] " and that prefix is used to make sure the
watcher never reacts to its own messages (self-chat is always is_from_me=1,
so that flag alone can't distinguish prompt from reply). The bridge records
what it sends into the same messages.db this poller reads (see its /api/send
handler), so the local mirror holds both halves of the conversation rather
than only the questions -- which makes the prefix load-bearing rather than
belt-and-braces: it is the only thing standing between a stored reply and
the watcher answering itself.

Attached/quoted media is downloaded and kept, but described via a throwaway
one-off classification call (wa_watcher_common.describe_media, cached by
message ID and shared with every other watcher) rather than fed directly
into the conversation -- the text-only history above still gets resent every
turn, so raw image tokens would otherwise get re-spent turn after turn
instead of being paid for once."""

import calendar
import json
import os
import re
import select
import shlex
import subprocess
import sys
import tempfile
import threading
import time

import auth_alert
import file_offers
import friends
import lane_notes
import lane_runner
import lanes
import model_guard
import context_savings
import drafts
import usage_budget
from wa_watcher_common import (
    PROJECT_DIR,
    ATTACH_DIR,
    PipeReader,
    describe_tool_use,
    model_label,
    tool_reporter,
    tool_task,
    ATTACH_INSTRUCTIONS,
    REACTION_INSTRUCTIONS,
    DB_PATH,
    TRANSIT_INSTRUCTIONS,
    RAIL_INSTRUCTIONS,
    VOICE_MARK,
    voice_echo,
    RELAY_PREFIXES,
    is_relayed_audio,
    relay_untranscribed,
    VOICE_RULES,
    home_env,
    ride_home_note,
    ride_instructions,
    transit_home_note,
    describe_media,
    transcript_already_echoed,
    claim_transcript_echo,
    transcript_text,
    whisper_vocab,
    download_media,
    extract_attachment,
    extract_reaction,
    fetch_reactions,
    latest_reaction_rowid,
    react_to,
    fetch_ai_replies_for_question,
    fetch_deleted_messages,
    fetch_latest_timestamp,
    fetch_message_by_id,
    fetch_new_messages,
    load_state as _load_state,
    rate_limit_note,
    strip_rate_footer,
    rate_limit_summary,
    log as _log,
    require_chat_jid,
    revoke_message,
    save_state as _save_state,
    send_reply as _send_reply,
    start_wake_listener,
    system_prompt_file,
    user_message_json,
)

STATE_PATH = os.path.join(PROJECT_DIR, "direct_session_watcher_state.json")
LOG_PATH = os.path.join(PROJECT_DIR, "direct_session_watcher.log")
CHAT_JID = require_chat_jid("WHATSAPP_DIRECT_CHAT_JID")
POLL_SECONDS = 10
WAKE_PORT = 8091
REPLY_PREFIX = "[claude] "
# Everything this machine posts into the self-chat, not just the replies. The
# auth alert lands here too, as "[auth] ..."; taken for a message, it is a
# turn that fails auth, which raises another alert -- on 2026-10-09 that ran
# every 20s until the watcher was stopped.
# A voice note's echoed transcript opens with VOICE_MARK and no tag (see
# voice_echo), whichever watcher sent it.
OWN_PREFIXES = (REPLY_PREFIX, "[auth] ", *RELAY_PREFIXES, VOICE_MARK)
CLAUDE_TIMEOUT = 900
# Which model answers here. Unset, the CLI's own default (~/.claude/settings.json)
# decides, which is what this watcher did before the variable existed -- so the
# self-chat can be pinned to one model without moving every terminal session
# with it, or left to follow the global setting.
DIRECT_MODEL = os.environ.get("WHATSAPP_DIRECT_MODEL", "").strip()
# Describing an interjected photo happens between two reads of a resident's
# pipe, so it is capped well under the 120 s a first-turn attachment gets:
# better a bare path than a turn that goes quiet for two minutes.
INTERJECT_MEDIA_TIMEOUT = 45
# Whether a voice note's words are put back in the chat as they are read,
# under the tag of the lane the note was routed to. Off with
# WHATSAPP_DIRECT_TRANSCRIPTS=0.
TRANSCRIPTS = os.environ.get("WHATSAPP_DIRECT_TRANSCRIPTS", "1").strip() not in ("0", "no", "off")
# Long enough for anything dictated at a lane, short of pasting a lecture
# back into the chat.
TRANSCRIPT_LIMIT = 900
# How often a running turn looks for a message that arrived after it started,
# and how long its read waits before looking again. The whole value of an
# interjection is landing before the thing it wants changed, so both are
# short -- an idle select() costs nothing.
INTERJECT_SECONDS = 2
POLL_TICK = 0.5
# Reset the lightweight history (with a carried-over summary) after this many
# turns. Under the old -r-resumed design this had to stay low (25) because
# every turn re-sent the *entire* tool-call transcript, so cost grew fast.
# Now each turn only re-sends plain user/assistant text, no tool calls or
# their output, so the same turn count costs far less -- raised to 60 to
# reset less often, while still bounding how large the plain-text history
# (and the one-off summarization call) can grow.
SUMMARY_TURNS = 60
# When summarization itself fails (a rate limit catches the one-off call too,
# say) the reset is deferred and retried on the next turn rather than dropping
# the history with no carry-over. This bounds that deferral: once the history
# reaches this many turns it is reset regardless, summary or not.
SUMMARY_HARD_LIMIT = 90

SUMMARIZE_PROMPT = (
    "Summarize this conversation so far in a concise brief (under 200 "
    "words): key facts, decisions made, ongoing tasks/state, anything you'd "
    "be expected to still remember going forward. Plain text, no markdown, "
    "no preamble.\n\n{history}"
)

AFFIRMATIVE_RE = re.compile(
    r"^\s*(go|yes|y|proceed|do it|confirm|confirmed|ok|okay|approved?)\s*[!.]?\s*$",
    re.IGNORECASE,
)

# Hard technical block on privilege escalation, independent of any standing
# Bash allowlist -- prompt-only restrictions proved unreliable earlier.
SUDO_DISALLOWED_TOOLS = "Bash(sudo *) Bash(su *) Bash(pkexec *) Bash(doas *)"

# The wadraft lane: "w: send d12" is the command line, run as typed. No model
# sits in front of it -- the whole point is to reach the review desk without
# spending a turn on a session that would only have run the same command.
WADRAFT_BIN = os.path.join(PROJECT_DIR, "bin", "wadraft")
# Most subcommands are a file read and print. The ones below run a `claude -p`
# of their own -- a briefing, a note put into the chat's voice, a draft
# rewritten to a remark -- so the ceiling has to clear that, and the phone is
# told to wait rather than left watching nothing.
WADRAFT_TIMEOUT = 600
WADRAFT_SLOW = ("brief", "briefs", "redraft", "amend", "say")
# Its output is read on a phone, so a long one is trimmed rather than sent
# whole. Which end to keep depends on the command: a transcript's newest line
# is its last, a listing's most important line is its first.
WADRAFT_MAX_CHARS = 3000
WADRAFT_TAIL_COMMANDS = ("read", "held")

# The ride lane: "r: home to Conestoga Mall" is the trip, and the ride script
# answers it with no model in front of it. Same bargain as the wadraft lane --
# a link is one command's worth of work, and a session that would only have
# run that command is a turn spent on nothing. Lyft unless another service is
# named, which is this chat's own preference and matches its prompt.
RIDE_SCRIPT = os.path.join(PROJECT_DIR, "ride_tools", "ride")
RIDE_SERVICES = ("lyft", "uber", "both", "where")
# Two geocodes and an OSRM route, each of which can be slow the first time and
# is cached after; nothing here waits on a model.
RIDE_TIMEOUT = 120
RIDE_HELP = (
    "```\n"
    "r: home to Conestoga Mall\n"
    "  a Lyft link, both ends\n"
    "  resolved, road distance\n"
    "r: uber home to Union\n"
    "  Uber instead of Lyft\n"
    "r: both home to the airport\n"
    "  one link of each\n"
    "r: -p xl home to Pearson\n"
    "  a bigger Lyft (xl, lux)\n"
    "r: where Kitchener GO\n"
    "  what an address resolves\n"
    "  to, before riding on it\n"
    "r: help\n"
    "  this page\n"
    "```\n"
    "The word *home* is your own address. No model runs on these, and "
    "nothing is booked: the link opens the app, which shows the fare before "
    "you confirm."
)


def ride_argv(text):
    """The argv a "r:" message means.

    Three conveniences, and nothing else -- this lane is the script, not a
    layer over it. A trip with no service named gets Lyft, since that is what
    this chat asks for by default. A flag may lead, so the service is looked
    for at the first word that is not one. And a bare "home" becomes the
    owner's own address, because that substitution is the one thing the
    script cannot do for itself and the reason a person would rather type
    three words than an address.
    """
    try:
        argv = shlex.split(text)
    except ValueError:
        # An odd number of quotes: a plain split still runs, and the script
        # says what it made of the words.
        argv = text.split()
    lead = next((a for a in argv if not a.startswith("-")), "")
    if lead.lower() not in RIDE_SERVICES:
        argv.insert(0, "lyft")
    if HOME_ADDRESS:
        argv = [HOME_ADDRESS if a.lower() in ("home", "дом") else a for a in argv]
    return argv


def ride_message(text):
    """The script's output as one WhatsApp message.

    The addresses, the distance and any warning go in a fence, where
    WhatsApp cannot eat the punctuation in a street name. Every link stays
    outside it on a line of its own: the whole point of the answer is a thing
    to tap, and a URL is only reliably tappable as bare text.
    """
    parts, buf = [], []

    def flush():
        block = "\n".join(buf).strip()
        buf.clear()
        if block:
            parts.append("```\n" + block + "\n```")

    for line in text.splitlines():
        if line.strip().startswith("http"):
            flush()
            parts.append(line.strip())
        else:
            buf.append(line)
    flush()
    return "\n".join(parts)


def run_ride(body):
    """One turn on the ride lane: the message after "r:" is the trip.

    No model runs here and nothing is sent to one. A bad invocation is not
    caught in advance either -- the script's own usage is a better answer
    than anything this function could write about it.
    """
    text = (body or "").strip()
    if not text or text.lower().lstrip("-") in ("help", "h", "?"):
        return RIDE_HELP
    argv = ride_argv(text)
    try:
        proc = subprocess.run([sys.executable, RIDE_SCRIPT] + argv,
                              cwd=PROJECT_DIR, capture_output=True, text=True,
                              timeout=RIDE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return f"(ride is still resolving that after {RIDE_TIMEOUT}s -- gave up waiting)"
    except Exception as e:
        return f"(could not run ride: {e})"
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if not out:
        return "```\n" + (err or "(no output)") + "\n```"
    body_text = ride_message("\n\n".join(p for p in (out, err) if p))
    # Said every time, because it is the one thing about a ride link a person
    # can get wrong: it is an offer, not a car on its way.
    return body_text + "\nThe app shows the fare before you confirm; nothing is booked here."


# The raw lane: "x: transit next 4023" is one of this machine's own tools,
# run as typed. Same bargain as the wadraft and ride lanes, generalised -- a
# command whose answer is its own output does not need a model in front of it,
# and a turn spent deciding to run it is a turn wasted. The whitelist is what
# makes it a lane rather than a shell: each entry is a tool this chat already
# talks about, so "x:" is a second way into the same toolbox, not a new
# capability. Aliases exist because the phone keyboard charges by the letter.
RAW_TOOLS = {
    "transit": (os.path.join(PROJECT_DIR, "transit_tools", "transit"), 300,
                "next trip stops alerts"),
    "via": (os.path.join(PROJECT_DIR, "rail_tools", "via"), 300,
            "station status trains"),
    "ride": (RIDE_SCRIPT, RIDE_TIMEOUT, "Lyft/Uber link (r: too)"),
    "wadraft": (WADRAFT_BIN, WADRAFT_TIMEOUT, "draft queue (w: too)"),
    "waref": (os.path.join(PROJECT_DIR, "bin", "waref"), 300,
              "resolve list put"),
    "mail-search": (os.path.expanduser("~/mail/bin/mail-search"), 300,
                    "search local mail"),
    "mail-show": (os.path.expanduser("~/mail/bin/mail-show"), 300,
                  "one message by cid"),
    "gdrive": (os.path.expanduser("~/spells/bin/gdrive_sync.py"), 600,
               "search download sync"),
    "photo": (os.path.join(PROJECT_DIR, "attachment_tools", "make-photo"), 300,
              "crop blur annotate"),
    "sms": (os.path.expanduser("~/spells/bin/voipms-sms"), 120,
            "read send numbers"),
}
# Short because the phone keyboard charges by the letter, and every line of
# the help page has to fit WhatsApp's narrow monospace column.
RAW_ALIASES = {
    "t": "transit", "v": "via", "r": "ride", "w": "wadraft", "ref": "waref",
    "m": "mail-search", "mail": "mail-search", "show": "mail-show",
    "drive": "gdrive", "p": "photo",
}
# Long enough that the phone is told to wait rather than left watching
# nothing, in the same spirit as the wadraft lane's slow commands.
RAW_SLOW_AFTER = 120


def raw_help():
    """The tools this lane will run, one fenced block.

    Built from the table rather than written out, so a tool added above is
    documented by the act of adding it. A tool whose script is not on this
    machine is listed as missing instead of silently working until tried.
    """
    lines = []
    for name, (path, _timeout, what) in RAW_TOOLS.items():
        mark = "" if os.path.exists(path) else "  (not installed)"
        alias = sorted(a for a, target in RAW_ALIASES.items() if target == name)
        head = name + (" / " + ", ".join(alias) if alias else "")
        lines.append(f"{head}{mark}\n  {what}")
    return ("```\n"
            "x: transit next 4023\n"
            "x: t trip Waterloo to Union\n"
            "x: via status 84\n"
            "x: m from:anna since:week\n"
            "x: help\n"
            "```\n"
            "The message after the colon is the command line, run as typed. "
            "No model reads it and none reads the output -- you do. What it "
            "will run:\n"
            "```\n" + "\n".join(lines) + "\n```")


def raw_argv(text):
    """(name, path, timeout, argv) for an "x:" message, or (None, "", 0, argv).

    The first word names the tool and the rest is its own argv, untouched --
    no flag is rewritten and no default is inserted, because this lane is the
    tools and not a layer over them. An unknown first word returns None, and
    the caller answers with the list rather than guessing at a tool.
    """
    try:
        argv = shlex.split(text)
    except ValueError:
        # An odd number of quotes: a plain split still runs, and the tool's
        # own usage says what it made of the words.
        argv = text.split()
    if not argv:
        return None, "", 0, argv
    key = argv[0].lower()
    name = RAW_ALIASES.get(key, key)
    row = RAW_TOOLS.get(name)
    if row is None:
        return None, "", 0, argv
    path, timeout, _what = row
    return name, path, timeout, argv[1:]


def run_raw(body, on_progress=None):
    """One turn on the raw lane: the message after "x:" is a local command.

    Nothing is sent to a model, in either direction. A bad invocation is not
    caught in advance either -- every tool here prints its own usage, and
    that usage is a better answer than anything this function could write.
    """
    text = (body or "").strip()
    if not text or text.lower().lstrip("-") in ("help", "h", "?", "tools"):
        return raw_help()
    name, path, timeout, argv = raw_argv(text)
    if name is None:
        return f"No local tool called *{text.split()[0]}*.\n\n" + raw_help()
    if not os.path.exists(path):
        return f"```\n{name} is not installed on this machine:\n{path}\n```"
    if on_progress and timeout > RAW_SLOW_AFTER:
        on_progress(f"running {name} {' '.join(argv[:2])} -- give it a minute")
    try:
        proc = subprocess.run([sys.executable, path] + argv,
                              cwd=PROJECT_DIR, capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        return f"({name} is still running after {timeout}s -- gave up waiting)"
    except Exception as e:
        return f"(could not run {name}: {e})"
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    # Both streams matter: a usage message goes to stderr and an exit code of
    # 2, while a tool that declines to answer often prints why on stdout.
    whole = "\n\n".join(part for part in (out, err) if part) or "(no output)"
    return "```\n" + trim_output(whole, argv[0] if argv else name) + "\n```"


# How many "lane X answered, and here is what the chat looked like after it"
# marks to keep. Only the newest one older than a given message is ever read,
# so this is just enough history to survive a few turns answered out of order.
POSTED_MARKS = 20

# Every direct turn runs --strict-mcp-config; this prefix buys one that does
# not. Deliberately not sticky and deliberately not a lane: it is a property
# of a single turn, not of a conversation, and a lane's MCP setting is fixed
# when its resident starts, so an escaped turn is always answered here.
MCP_ESCAPE_PREFIX = "mcp"

# What ":help" answers with: one line per prefix, in the order a person meets
# them. The blurbs are short because this column has to fit WhatsApp's narrow
# monospace width -- see prefix_help for the arithmetic.
PREFIX_BLURBS = (
    (lanes.DIRECT_PREFIX, "this chat, default"),
    (lanes.WADRAFT_PREFIX, "wadraft, no model"),
    (lanes.RIDE_PREFIX, "ride, no model"),
    (lanes.RAW_PREFIX, "any tool, no model"),
    (MCP_ESCAPE_PREFIX, "MCP for one turn"),
)


def lane_people(lane_table, roster=None):
    """[(first name, prefix)] -- which lane each pinned person's chat uses.

    A lane row in the help names a directory, which is no help at all to
    somebody asking where one person's case is handled: the project is called
    ~/odsp and the person is not. Folded per human by lane_notes.thread_key,
    so two identities of one friend are one row, and first names only because
    this column is narrow and the roster's labels are sentences. A roster that
    will not load costs the second block and nothing else -- the prefixes are
    the part that must always print.
    """
    if roster is None:
        try:
            roster = friends.load_roster()
        except Exception as e:                        # noqa: BLE001
            log(f"Prefix help: no roster, listing prefixes only: {e}")
            return []
    rows = []
    for prefix in sorted(lane_table):
        for _key, chat in lane_notes.pinned_threads(lane_table[prefix],
                                                    roster):
            first = (chat.person or chat.label or "").strip().split()
            if first:
                rows.append((first[0], prefix))
    rows.sort(key=lambda row: (row[0].lower(), row[1]))
    return rows


def prefix_help(lane_table, roster=None):
    """Every prefix this chat answers to, as one fenced block.

    Built from the map and the built-in list, so a lane added to lanes.json
    is documented by the act of adding it. A project lane is named by its
    directory and not by its label: the label is a sentence and would wrap,
    which in a column is worse than saying less. The people pinned to the
    lanes follow in a second block rather than on the lane's own row, for the
    same width reason -- three names beside "~/odsp" is a wrapped row, and a
    wrapped row in a column is unreadable.
    """
    home = os.path.expanduser("~")
    rows = [(":help", "this page")]
    rows += [(f"{prefix}:", what) for prefix, what in PREFIX_BLURBS]
    for prefix in sorted(lane_table):
        shown = str(lane_table[prefix].dir)
        if shown.startswith(home):
            shown = "~" + shown[len(home):]
        rows.append((f"{prefix}:", shown))
    width = max(len(left) for left, _ in rows) + 1
    block = "\n".join(f"{left:<{width}}{what}" for left, what in rows)
    page = ("```\n" + block + "\n```\n"
            "A message with no prefix goes to whichever of these answered "
            "last. The modelless three print their own examples: "
            "\"w: help\", \"r: help\" and \"x: help\". \":clear\" drops "
            "this chat's carried history and says what that saves; "
            "\":clear?\" (or \":clean?\") only says, and with a project lane "
            "last used, says what /clear would save in that lane's session.")
    people = lane_people(lane_table, roster)
    if people:
        pad = max(len(name) for name, _ in people) + 1
        keyw = max(len(prefix) for _, prefix in people)
        page += ("\nWhose chats a lane is drafted with:\n```\n"
                 + "\n".join(f"{name:<{pad}}{prefix:>{keyw}}:"
                              for name, prefix in people)
                 + "\n```")
    return page

# Where "home" is, for the transit and ride answers in the prompt below.
# This chat is the owner's own, so it takes the plain environment pair rather
# than a watcher-specific one; unset, both tools still answer anything that
# names its own stops and addresses.
HOME_ADDRESS, HOME_STOP = home_env()

# How to write for WhatsApp, which both the direct lane and every project
# lane are bound by -- the chat window is the same either way.
WHATSAPP_FORMAT_RULES = (
    "Keep replies concise -- this is a WhatsApp message, not a document. "
    "WhatsApp understands its own small markup and no more: *bold*, "
    "_italic_, ~strikethrough~, and a triple-backtick fence for a monospace "
    "block. Markdown headings, ** pairs, bullet syntax and pipe tables "
    "arrive as the literal characters. So put anything that is not prose -- "
    "a command to run, a code snippet, a diff, command output, a file "
    "listing, a table -- inside a triple-backtick block, where it stays "
    "aligned and can be copied in one tap, and keep the prose outside it. "
    "A fence does not scroll sideways on a phone -- it wraps. That only "
    "matters when the line has columns in it: a wrapped row destroys the "
    "very alignment you used the fence for, so keep any line whose columns "
    "must line up under about 30 characters -- shorten labels, drop units, "
    "stack a wide table into two narrow ones rather than letting a row run "
    "long. A fenced line with nothing to align -- a sentence, a single "
    "path, one command -- may run as long as it needs to and wrap "
    "harmlessly. Never break such a line yourself: a path or command split "
    "across two lines can no longer be copied in one tap, which was the "
    "other reason to fence it. "
    "A single backtick is not WhatsApp markup: it arrives as a literal "
    "backtick character and the text inside it is still formatted, so "
    "`some_file_name.py` reaches the user with visible backticks and with "
    "its underscores eaten by an italic span. Never use single backticks. "
    "For the same reason any bare name carrying _ or * or ~ -- a snake_case "
    "identifier, a path, a glob -- must go inside a triple-backtick fence, "
    "or be written in prose without those characters. "
    "If a reply has no prose in it at all -- it is only output, only a "
    "table, only a command -- then fence the whole reply end to end rather "
    "than sending bare lines that WhatsApp will reformat. "
)

# What the user sees while a turn is still running: one short note per tool
# call, built from the call's own arguments. Most tools name a file or a
# pattern and read fine on their own; Bash carries a command line, which is
# the wrong thing to put in a chat -- so the note uses the `description`
# field, and this asks for it to be written. Shared, because a lane's calls
# are narrated by the same reporter.
TOOL_NOTE_RULE = (
    "While a turn runs, the user watches it through one short note per tool "
    "call, written from the call itself. Bash is the one that needs you: its "
    "note is the `description` field verbatim, so put a description on every "
    "Bash call -- a plain sentence saying what the command is for (\"Restart "
    "the watcher service\"), never the command line restated. Without one "
    "the note can only name the program being run, which tells the user "
    "much less. A subagent's `description` is used the same way. "
)

# Why the reply must come back as text rather than be sent directly. Also
# shared: a lane's reply is relayed by the same watcher, under one more tag.
WHATSAPP_RELAY_RULE = (
    "Never send WhatsApp messages yourself via curl, the bridge API, or any "
    "MCP whatsapp tool -- not even for progress updates. The watcher that "
    "invoked you delivers your final text reply as the one WhatsApp message, "
    "with a '[claude] ' tag it adds automatically. Sending directly bypasses "
    "that tag and looks like a different, untagged sender to the user. Just "
    "return your answer as normal text output. "
)

SYSTEM_PROMPT_BASE = (
    "You are answering messages sent from the user's own WhatsApp self-chat, "
    "which is being used as a remote interface to this Claude Code session. "
    + WHATSAPP_FORMAT_RULES
    + VOICE_RULES
    + WHATSAPP_RELAY_RULE
    + TOOL_NOTE_RULE
    + "Normal actions (bash, file edits, writes) execute immediately, no "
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
    "normal file tools if relevant. "
    + ATTACH_INSTRUCTIONS
    + " "
    + REACTION_INSTRUCTIONS
    + " "
    "You can look up bus and train times for GO Transit, Grand River Transit "
    "and the ION from a local copy of their published timetables, so a "
    "departure question is a local query rather than a guess or a browser. "
    + TRANSIT_INSTRUCTIONS
    + " "
    + RAIL_INSTRUCTIONS
    + transit_home_note(HOME_ADDRESS, HOME_STOP)
    + " "
    "When a ride is what is actually being asked for -- too late for a bus, "
    "too far to walk, too much to carry -- you can hand over a ride link "
    "with the trip already set up. "
    + ride_instructions(["lyft", "uber"])
    + ride_home_note(HOME_ADDRESS)
    + "\nThe user can also run that script without you: a message prefixed "
    "\"" + lanes.RIDE_PREFIX + ":\" is handed straight to it, no model "
    "involved -- `r: home to Conestoga Mall` for a Lyft, `r: uber ...` or "
    "`r: both ...` for the others, `r: where <address>` to check one, and "
    "the bare word home standing for their own address. So when all they "
    "want is one link, it is fair to answer with the line to type rather "
    "than running the script yourself; `r: help` prints the examples.\n"
    "Every other local tool has the same modelless route in: a message the "
    "user prefixes \"" + lanes.RAW_PREFIX + ":\" is a command line run as "
    "typed, against a fixed list of this machine's tools -- transit, via, "
    "waref, wadraft, ride, the mail store's mail-search and mail-show, sms, "
    "and the Drive sync -- with short aliases (`x: t next 4023`, `x: v status "
    "84`, `x: m from:anna`) and `x: help` listing them. It is the general "
    "case of \"w:\" and \"r:\": no model reads the command and none reads "
    "the output, the user does. So when what they want is one command's "
    "output verbatim rather than an answer built out of it, say the line to "
    "type instead of running it here.\n"
    "A message that is just \":help\" (nothing before the colon) is "
    "answered by the watcher itself with the list of every prefix and what "
    "it is for, so that is the line to give when the user has forgotten "
    "one rather than reciting the list from here.\n"
    "You already have Bash access to query the shared WhatsApp message "
    "database directly at " + DB_PATH + " "
    "(sqlite3, use Python's sqlite3 module -- the sqlite3 CLI binary isn't "
    "installed) -- its `messages` table has columns id, chat_jid, sender, "
    "content, timestamp, is_from_me, media_type, filename, "
    "quoted_message_id, edited_at. This is useful for looking up past "
    "messages in any chat, including this one. For debugging a watcher "
    "bot, each one logs to " + os.path.join(PROJECT_DIR, "<watcher-name>.log")
    + "; this session's is " + LOG_PATH + "."
)


# A lane's own session already knows its project; what it does not know is
# that this particular turn arrived over WhatsApp and has to read well there.
LANE_PROMPT_HEADER = (
    "This message reached you from the user's own WhatsApp self-chat: they "
    "address this project by typing \"{prefix}:\" in front of a message, and "
    "a watcher relays it here. Nothing else has changed -- this is your "
    "ordinary session, the same transcript they open in a terminal, so "
    "everything you already know about this project still applies and "
    "anything you learn now is still here next time. Only the reply's "
    "destination is different, and that is what the rest of this is about. "
)

LANE_TAG_RULE = (
    "Your reply is relayed with a tag naming this lane, so the user can see "
    "at a glance which project answered -- you do not need to add one. "
)

# Both a lane and an ordinary direct turn run with --strict-mcp-config: no
# local MCP servers and none of the account's claude.ai connectors. That is
# ~190 MB of resident memory and ~8k tokens of tool schemas off every turn.
# Nothing either one needs is lost -- the watcher itself never went through
# the whatsapp MCP (it reads the sqlite file and posts to the bridge), and
# mail and Drive have local commands -- but it has to be told where the
# replacements are, since the tools it would reach for are simply absent
# from its list.
def no_mcp_rule(where, skills_loaded=True):
    return (
    "No MCP servers are loaded " + where + " -- not the whatsapp one, and "
    "none of the claude.ai connectors (Gmail, Drive, Calendar, Wolfram and "
    "the rest). Do not plan around a tool whose name starts with mcp__; it "
    "is not there. What you would have used them for has a local command "
    "instead, and these are better anyway because they run against this "
    "machine's own copies: WhatsApp history is a sqlite file at "
    + DB_PATH + " (use Python's sqlite3 module -- the CLI binary is not "
    "installed), whose `messages` table has columns id, chat_jid, sender, "
    "content, timestamp, is_from_me, media_type, filename, "
    "quoted_message_id, edited_at. Mail -- reading, searching, sending, "
    "replying -- is the local mail store under ~/mail/bin (mail-search, "
    "mail-show, mail-send, mail-reply); see the mail-search skill. Google "
    "Drive is ~/spells/bin/gdrive_sync.py, which has search, download, sync "
    "and delete subcommands and its own OAuth credential; see the "
    "gdrive-sync skill. "
    + ("Skills are still loaded normally, so anything one of them "
       "describes is available to you. " if skills_loaded else "")
    + "If a task genuinely needs a "
    "connector with no local equivalent -- Calendar is the real one -- say "
    "so in your reply rather than improvising around it. "
    )


LANE_NO_MCP_RULE = no_mcp_rule("in this lane")

# The direct lane's own copy, plus the way out of it: one turn, asked for by
# name. A connector is worth having back now and then -- Calendar, Wolfram,
# Courtroom5 have no local stand-in -- and the cost of loading them is paid
# per turn, so it is the user's to spend when they want it.
DIRECT_NO_MCP_RULE = no_mcp_rule("on this turn", skills_loaded=False) + (
    "The user can get them back for a single turn by prefixing a message "
    "with \"" + MCP_ESCAPE_PREFIX + ":\" -- so if a task genuinely needs a "
    "connector, say which one and say that prefix, rather than working "
    "around it. "
)

# ...and what that turn is told instead. It is the exception, so it says so:
# the connectors cost memory and ~8k tokens of schemas, and the next message
# is strict again unless it asks for this too.
DIRECT_WITH_MCP_RULE = (
    "This one turn has the MCP servers loaded -- the local whatsapp one and "
    "the account's claude.ai connectors (Gmail, Drive, Calendar, Wolfram, "
    "PubMed, Courtroom5 and the rest) -- because the user prefixed their "
    "message with \"" + MCP_ESCAPE_PREFIX + ":\". Ordinary turns here run "
    "without them, so use what you were asked for and put the answer in "
    "your reply: the next message is strict again unless it carries the "
    "same prefix, and nothing of a connector's output survives except what "
    "you write down. The local commands are still the better route for "
    "anything they cover -- mail through ~/mail/bin, Drive through "
    "~/spells/bin/gdrive_sync.py, WhatsApp history through the sqlite file "
    "at " + DB_PATH + ". "
)


LANE_SUDO_RULE = (
    "Privilege escalation (sudo/su/pkexec/doas) is blocked here and cannot be "
    "approved from the chat. If a task genuinely needs one, say which command "
    "and why, and say it has to be run from a terminal -- do not try to work "
    "around the block. "
)


LANE_ASK_RULE = (
    "You cannot prompt the user mid-turn -- there is no interactive question "
    "here, and a turn held open waiting for one blocks the lane. So when a "
    "choice is genuinely the user's to make, ask it as your reply and end "
    "the turn; their next message answers it, and you keep full context "
    "across the two. Do routine judgment calls yourself rather than asking. "
    "The user can also steer a turn already running by sending another "
    "message, so a long job need not be broken up to stay correctable. "
)


# A lane's cwd is a real project the user keeps -- a repository, a case file,
# a family archive -- and a file generated there usually belongs with it: a
# chart of the case timeline is worth more filed beside the case than in a
# scratch directory the user never opens. The upload path takes any absolute
# path, so there is nothing to copy; the only thing that costs the user
# anything is not being told where it landed.
LANE_GENERATED_FILE_RULE = (
    "Files you generate -- a chart, a rendered PDF, a cropped image -- go in "
    "this project's own directory, where the project keeps that sort of "
    "thing, and you send them straight from there: ATTACH takes any absolute "
    "path, so nothing needs copying elsewhere first. If the project has no "
    "obvious place for it, make one (an out/ directory at its root) rather "
    "than scattering files at the top level. Say the path in your reply, so "
    "the user can keep it, move it or delete it without asking where it "
    "went. If something really is a throwaway and you would rather it did "
    "not land in a working tree at all, " + ATTACH_DIR + " is there for it. "
    "Every path you name as a file -- whether you upload it with ATTACH: or "
    "only point at it with a line of its own, 'FILE: /absolute/path  (what "
    "it is)' -- is written down as an offer from this lane, so either line "
    "makes it reachable later: `wadraft attach <draft> <offer>` puts it in "
    "somebody else's chat, `wadraft offers <lane> --last` finds the newest "
    "one a lane made, and `lane:<prefix>` names it wherever an offer handle "
    "goes. Use ATTACH: when the user should see the file now -- it uploads "
    "to their own chat and cannot reach anyone else's -- and FILE: when the "
    "file is only worth naming, too big or too dull to push at them."
)


# The friend watcher writes replies for other people's chats and, unless a
# 1:1 is explicitly on autopilot, sends none of them: they wait in a queue
# for the owner, and this chat is where the owner reads them. The skill
# describes the whole review flow; what the prompt has to carry is that the
# queue exists at all, because "any drafts?" names nothing the model would
# otherwise recognize as a tool.
DRAFTS_RULE = (
    "Replies the friend watcher wrote for other people's chats wait for you "
    "in a review queue -- " + os.path.join(PROJECT_DIR, "bin", "wadraft") + " lists them "
    "(`wadraft drafts`), shows one in full (`wadraft show <id>`), sends it "
    "(`wadraft send <id>`), and also carries the roster of watched chats and "
    "`wadraft who <name>`, which finds where a named person last wrote and "
    "where a reply to them should go. Use the whatsapp-drafts skill for any "
    "of that rather than working it out yourself: nothing is sent until you "
    "run send, so read the draft out in full and wait for the user's word. "
    "wadraft is the way into those conversations and not only into the "
    "queue: `wadraft read <name>` prints a chat's recent messages the way "
    "the watcher itself reads them -- the person's linked identities merged "
    "into one thread, each speaker named -- so \"what did she actually "
    "say\" is one command, not a JID lookup here and a sqlite query there. "
    "Reach for the database only for what wadraft has no subcommand for -- "
    "searching far back, a chat nobody watches -- and take the JID from "
    "`wadraft chats` or `wadraft who` when you do, rather than matching "
    "names in SQL yourself. Writing into one of those chats when there is "
    "no draft to answer is `wadraft say`, which has exactly one form -- "
    "the paragraph below. The user has the same command without you: a message they prefix "
    "\"" + lanes.WADRAFT_PREFIX + ":\" is run as a wadraft command line "
    "directly by the watcher, no model involved -- so if what they want is "
    "one command, it is fair to answer with the line to type rather than "
    "running it yourself -- `wadraft help` prints the examples, and `w: "
    "help` is how the user reads the same page without you. "
)


# Asking somebody else a question on the user's behalf. Sometimes the answer
# is in another person's head -- a date only they know, a file only they have
# -- and their own chat is the only way to it. Two flags carry the whole
# policy, and a turn that leaves either off does real damage. Without --draft
# a message written by a turn nobody is watching goes straight into somebody's
# chat over the user's name. Without --raw the note is put through that chat's
# own composing agent first, which was built for a line the user dictated in a
# hurry and is wrong for a question an agent worded on purpose: it rewrites
# the words, and a note that reads partly as an aside it refuses outright,
# printing the refusal where the asking turn never looks.
ASK_A_FRIEND_RULE = (
    "Asking one of those people a question is sometimes the only way to "
    "answer the user -- a date only that person knows, a document only they "
    "have, something the user wants put to them. You can do it, in their own "
    "chat, and the command has one form: `" + WADRAFT_BIN + " say <name> --draft "
    "--raw \"text\"`, with `--attach <offer|path>` before the text when a "
    "file goes with it. Never leave either flag off. `--draft` queues the "
    "message for the user instead of sending it, because a question going "
    "into somebody's chat under their name is theirs to send: say in your "
    "reply that it is waiting and what it says, and let them run `wadraft "
    "send`. `--raw` keeps the words you chose -- without it the note is "
    "rewritten by that chat's own composing agent, which also refuses "
    "anything that reads like an aside to it, so an omitted `--raw` is how a "
    "carefully worded question arrives in different words or never arrives "
    "at all. Their answer will not reach you this turn: it comes back later "
    "as a draft the user reads, so end the turn on having asked rather than "
    "waiting for it. `" + WADRAFT_BIN + " who <name>` is how to check the name "
    "names a watched chat before you write to it. Acknowledging something "
    "one of them said needs no words: `" + WADRAFT_BIN + " react <name> "
    "<emoji> --draft` queues a reaction on their newest message the same way "
    "(the whatsapp-reactions skill has the rest). "
)

# Every local command here is documented -- in a skill, in this prompt, or in
# its own usage line -- and each refuses a bad invocation cheaply and says
# why. Checking first therefore buys nothing and costs a call on every single
# use, which the user watches go by one tool note at a time; being wrong
# costs one call, once.
OPTIMISTIC_CLI_RULE = (
    "With the local commands -- wadraft, the transit and rail and ride "
    "scripts, the mail store, anything a skill hands you -- run the "
    "invocation you mean and read the error if one comes, rather than "
    "spending a call on `--help`, on reading the script, or on a dry run "
    "to confirm the syntax first. A wrong flag costs one extra call; "
    "checking in advance costs one on every call you ever make. Go and read "
    "the usage only after something has actually failed in a way its own "
    "error message does not explain. The same goes for a file you are about "
    "to change: edit it and let the edit fail if it does not match, instead "
    "of a survey pass first. This is about avoidable pre-flight checks only "
    "-- it does not license skipping a check the action itself calls for, "
    "like reading a draft in full before sending it, or looking at a file "
    "before overwriting it. "
)

# A direct turn runs with --disable-slash-commands. The skill listing is
# ~20k chars (~5k tokens), and Claude Code puts it in a system message after
# the first user message -- after the carried history and the new message --
# so no turn can reuse the last one's cached copy and every turn writes it
# again. Most of it is coding and desktop skills a WhatsApp chat never uses.
# The ones it does use are named here instead: this prompt is part of the
# cached system prefix, so the pointers cost next to nothing per turn, and a
# skill file is still an ordinary file the turn can read.
_USER_SKILLS = os.path.expanduser("~/.claude/skills")
DIRECT_SKILLS = (
    ("whatsapp-drafts", os.path.join(PROJECT_DIR, "skills", "whatsapp-drafts"),
     "the friend watcher's draft queue, reading and replying in other chats"),
    ("whatsapp-reactions", os.path.join(PROJECT_DIR, "skills", "whatsapp-reactions"),
     "reacting instead of replying, reaction drafts, what the user's reactions mean"),
    ("file-handoff", os.path.join(PROJECT_DIR, "skills", "file-handoff"),
     "a reply that carries a file, or a file someone sent"),
    ("photo-edit", os.path.join(PROJECT_DIR, "skills", "photo-edit"),
     "cropping, annotating or blurring a picture before it is sent"),
    ("audio-transcribe", os.path.join(PROJECT_DIR, "skills", "audio-transcribe"),
     "transcribing a recording or call, mixed languages, shrinking audio"),
    ("email-language", os.path.join(_USER_SKILLS, "email-language"),
     "writing any email or message on the user's behalf"),
    ("mail-search", os.path.join(_USER_SKILLS, "mail-search"),
     "finding, reading, sending or replying to mail"),
    ("mail-store", os.path.join(_USER_SKILLS, "mail-store"),
     "mail sync, the archive, OCR of faxes"),
    ("mail-trim", os.path.join(_USER_SKILLS, "mail-trim"),
     "deleting mail from a server -- never without its gate"),
    ("local-transit", os.path.join(_USER_SKILLS, "local-transit"),
     "buses, trains, the ION, VIA Rail, ride links"),
    ("gdrive-sync", os.path.join(_USER_SKILLS, "gdrive-sync"),
     "Google Drive search, download, sync"),
    ("sms", os.path.join(_USER_SKILLS, "sms"),
     "reading and sending text messages on the VoIP.ms numbers"),
    ("snap2pdf", os.path.join(_USER_SKILLS, "snap2pdf"),
     "phone photos of paper pages into one straightened, searchable PDF"),
    ("clean-savings", os.path.join(_USER_SKILLS, "clean-savings"),
     "what /clear would save in a session"),
    ("gedcom-pdf", os.path.join(_USER_SKILLS, "gedcom-pdf"),
     "family tree PDFs from a GEDCOM file"),
    ("rodovid-fetch", os.path.join(_USER_SKILLS, "rodovid-fetch"),
     "pages from ru.rodovid.org"),
)
DIRECT_SKILLS_RULE = (
    "Skills are not loaded on this turn, so the Skill tool will not find "
    "them. When a task matches one of these, read its SKILL.md first and "
    "follow it as you would a loaded skill:\n"
    + "".join(f"- {name}: {path}/SKILL.md -- {when}\n"
              for name, path, when in DIRECT_SKILLS)
)


def direct_system_prompt(with_mcp=False):
    """The direct lane's prompt. Only the MCP paragraph differs: the turn
    either has the connectors loaded, or has been told where the local
    replacements are."""
    return SYSTEM_PROMPT_BASE + "\n" + (
        DIRECT_WITH_MCP_RULE if with_mcp else DIRECT_NO_MCP_RULE) + DRAFTS_RULE \
        + ASK_A_FRIEND_RULE + OPTIMISTIC_CLI_RULE + DIRECT_SKILLS_RULE


def lane_system_prompt(lane):
    return (
        LANE_PROMPT_HEADER.format(prefix=lane.prefix)
        + WHATSAPP_FORMAT_RULES
        + VOICE_RULES
        + WHATSAPP_RELAY_RULE
        + TOOL_NOTE_RULE
        + LANE_TAG_RULE
        + LANE_ASK_RULE
        + LANE_NO_MCP_RULE
        + LANE_SUDO_RULE
        + ATTACH_INSTRUCTIONS
        + " "
        + REACTION_INSTRUCTIONS
        + " "
        + LANE_GENERATED_FILE_RULE
        + ASK_A_FRIEND_RULE
        + OPTIMISTIC_CLI_RULE
    )


def log(msg):
    return _log(LOG_PATH, msg)


def model_args():
    """`--model` for one `claude -p`, resolved at the moment it is spawned.

    DIRECT_MODEL is the pin; model_guard may override it with a cheaper
    model when the account's five-hour window is nearly spent (see that
    module). Resolved per spawn rather than once at import so the switch
    needs no restart and never lands on a turn already in flight -- the
    model a conversation is answered with is fixed for the whole of it.
    """
    model = model_guard.model_for(DIRECT_MODEL)
    if model and model != DIRECT_MODEL:
        log(f"model_guard: 5h window hot, this turn runs on {model} "
            f"instead of {DIRECT_MODEL or 'the CLI default'}")
    return ["--model", model] if model else []


def send_reply(text, media_path=None, gif=False, reply_to_message_id=None,
               prefix=REPLY_PREFIX):
    return _send_reply(
        CHAT_JID, prefix, text, media_path=media_path, gif=gif,
        reply_to_message_id=reply_to_message_id,
    )


def load_state():
    # `last_deleted_ts` present in defaults tells wa_watcher_common to derive
    # an initial deleted_at watermark (mirroring last_timestamp) instead of
    # replaying every historical deletion on a fresh install.
    state = _load_state(
        STATE_PATH, CHAT_JID,
        {"pending_sudo_confirmation": False, "last_deleted_ts": None},
        LOG_PATH,
    )
    # Backward compat: a state file from before this change may have
    # `session_id` (no longer used -- every turn is a fresh `claude -p` call
    # now) and no `history` at all. Degrade gracefully instead of crashing:
    # drop the former, default the latter to an empty log.
    state.pop("session_id", None)
    state.setdefault("history", [])
    # Which lane an unprefixed message belongs to. Typing "vz:" once
    # sticks, so a follow-up question is just a follow-up question.
    state.setdefault("last_lane", lanes.DIRECT_PREFIX)
    # Which lane each answer came from, and what the chat's newest timestamp
    # was once it landed -- see mark_reply_posted.
    state.setdefault("posted", [])
    return state


def process_deleted_messages(state):
    """Poll for messages that were deleted (WhatsApp "delete for everyone")
    since the last time we checked, and if we ever answered one, revoke our
    own reply too -- see fetch_ai_replies_for_question/revoke_message in
    wa_watcher_common.py. Plural, because a deleted voice note has two of
    ours hanging off it: the echoed transcript and the answer."""
    deleted_rows = fetch_deleted_messages(CHAT_JID, state["last_deleted_ts"])
    for msg_id, content, ts, is_from_me, chat_jid, deleted_at in deleted_rows:
        for reply_id in fetch_ai_replies_for_question(CHAT_JID, msg_id):
            try:
                result = revoke_message(CHAT_JID, reply_id)
                log(f"Deleted message [{msg_id}] had our reply [{reply_id}] -- revoked it -> {result}")
            except Exception as e:
                log(f"Deleted message [{msg_id}] had our reply [{reply_id}], but revoking it failed: {e}")
        state["last_deleted_ts"] = deleted_at
        save_state(state)


def save_state(state):
    _save_state(STATE_PATH, state)


def render_turns(history):
    """Plain user/assistant text for each past turn -- no tool calls, no tool
    output, just what was actually said. This is the whole point: it's the
    cheap stand-in for a resumed session's full transcript."""
    lines = []
    for turn in history:
        lines.append(f"User: {turn['user']}")
        lines.append(f"Assistant: {turn['assistant']}")
    return "\n".join(lines)


def format_history_for_prompt(history):
    """Render past turns with a header/footer so the model can tell them
    apart from the actual new message that follows -- returns "" if there's
    no history yet, so callers can just prepend the result unconditionally."""
    rendered = render_turns(history)
    if not rendered:
        return ""
    return (
        "Earlier turns in this conversation, carried forward as plain text "
        "context only -- they're already handled, don't redo anything from "
        "them:\n" + rendered + "\n\n---\nNew message:\n"
    )


def clear_history(state, preview=False):
    """":clear" -- drop the carried history and say what that saves.

    The figures come first, from the history about to go (context_savings);
    an estimate that fails costs the figures and never the clear itself.
    ":clear?" stops after the figures.
    """
    history = state.get("history") or []
    carried = format_history_for_prompt(history) + (state.get("summary") or "")
    try:
        figures = context_savings.project(
            carried, history, state.get("turn_count", 0), SUMMARY_TURNS,
            direct_dir=str(lanes.transcript_dir(PROJECT_DIR)))
        text = context_savings.render(figures, cleared=not preview)
    except Exception as e:                            # noqa: BLE001
        log(f"Clear: no estimate: {e}")
        text = (f"{'Would clear' if preview else 'Cleared'} {len(history)} "
                f"turns; the saving could not be estimated ({e}).")
    if not preview:
        state["history"] = []
        state["summary"] = None
        state["turn_count"] = 0
    return text


# The Claude Code estimator (~/spells/bin/clean_savings.py): a lane is a
# resident Claude Code session, so what /clear would save there is the same
# question the ":clean?" prompt hook answers in a terminal.
CLEAN_SAVINGS = os.path.expanduser(
    os.environ.get("WHATSAPP_CLEAN_SAVINGS", "~/spells/bin/clean_savings.py"))


def lane_clean_report(lane):
    """":clear?" with a project lane sticky: what /clear would save in that
    lane's session, from clean_savings.py, fed the account's last window
    readings (usage_budget) in the shape the status line hands it."""
    limits = {"rate_limits": {}}
    for key, _secs in usage_budget.WINDOWS:
        r = usage_budget.window_reading(key)
        if r["utilization_raw"] is not None and r["resets_at"]:
            limits["rate_limits"][key] = {
                "used_percentage": r["utilization_raw"] * 100,
                "resets_at": r["resets_at"]}
    if not lane.started:
        return f"{lane.tag} has no session yet, so nothing to clear."
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
            json.dump(limits, f)
            f.flush()
            result = subprocess.run(
                [sys.executable, CLEAN_SAVINGS, "--transcript",
                 str(lane.transcript), "--limits", f.name],
                capture_output=True, text=True, timeout=60)
        text = result.stdout.strip() or result.stderr.strip()[-300:]
    except Exception as e:                            # noqa: BLE001
        text = f"no estimate ({e})"
    return f"{lane.tag} {text}"


def summarize_session(state):
    """Build a carry-forward summary straight from the lightweight text-only
    history (state["history"]) via a fresh one-off `claude -p` call -- no
    session to resume, so this doesn't pay to replay any tool-call transcript
    either (which resuming the retiring session for this would have)."""
    history = state.get("history") or []
    if not history:
        return None
    prompt = SUMMARIZE_PROMPT.format(history=render_turns(history))
    args = [
        "claude", "-p",
        "--disallowedTools", "Bash Edit Write NotebookEdit",
    ] + model_args()
    try:
        result = subprocess.run(args, input=prompt, capture_output=True,
                                text=True, timeout=120)
        if result.returncode != 0:
            # The CLI reports some failures -- a hit rate limit above all --
            # on stdout rather than stderr, so falling back to it keeps those
            # from logging as a bare "failed:" with nothing after it.
            detail = (result.stderr.strip() or result.stdout.strip()
                      or f"exit {result.returncode}, no output")
            log(f"Session summarization failed: {detail[:300]}")
            return None
        return result.stdout.strip() or None
    except Exception as e:
        log(f"Session summarization error: {e}")
        return None


def run_claude(message, state, allow_sudo_this_turn, on_progress,
               with_mcp=False, interjections=None):
    """One direct turn, driven over the CLI's stream-json stdin.

    `interjections` is an optional callable polled while the turn runs;
    whatever it returns is pushed into this same turn as another user
    message, the way a lane's resident already takes one -- so a second
    message sent while the first is still being answered steers it instead
    of queueing behind it. An argv prompt is written once and cannot do
    that; stdin stays open for as long as the turn does. It also keeps the
    prompt, which is this whole conversation, out of `ps`.
    """
    if state.get("summary"):
        message = (
            f"(Context was reset earlier to save tokens. Summary of the "
            f"conversation before the reset: {state['summary']})\n\n{message}"
        )
        state["summary"] = None

    full_message = format_history_for_prompt(state.get("history") or []) + message

    args = [
        "claude", "-p",
        "--input-format", "stream-json",
        "--permission-mode", "bypassPermissions",
        "--output-format", "stream-json",
        "--verbose",
        # The skill listing is rewritten to cache on every turn; the ones
        # this chat uses are pointed at in DIRECT_SKILLS_RULE instead.
        "--disable-slash-commands",
    ] + model_args()
    if not with_mcp:
        # No MCP unless this turn asked for it: the whatsapp server and the
        # claude.ai connectors together are ~190 MB of resident memory while
        # a turn runs and ~8k tokens of tool schemas in every prompt, and
        # this watcher calls none of them -- it reads the message database
        # itself and posts to the bridge over HTTP.
        args.append("--strict-mcp-config")
    if not allow_sudo_this_turn:
        args += ["--disallowedTools", SUDO_DISALLOWED_TOOLS]
    # No -r/--session-id: every turn is a fresh, stateless `claude -p`
    # invocation. Only this turn's own internal tool-use loop (whatever it
    # does to answer `message`) runs inside it -- none of that carries into
    # the next turn's context, only the plain-text history above does.

    report_tool = tool_reporter(on_progress)
    final_text = None
    last_text = None
    cost_usd = None
    rate_info = None
    # Which model the CLI actually resolved to. model_args() names an alias at
    # most, and may name nothing at all, so the id in the stream is the only
    # place the answer is written down.
    model_id = None

    def with_rate(text):
        """This turn's text and its usage footer, kept apart.

        The footer is only ever appended to the message that goes out. It
        must not reach state["history"]: a stored footer is stale by the
        next turn, and the model, reading it as its own past output, copies
        it into the new answer -- which then gets the live one appended
        under it, and the reply ends in two footers. One that already got
        in teaches the model the shape, so the text is stripped of a
        self-written footer as well -- otherwise the loop feeds itself.
        """
        return strip_rate_footer(text), rate_limit_note(rate_info, always=True,
                                                        model=model_id)

    # Binary pipes, unbuffered, for the same reason the lane runner uses
    # them: the loop waits on select(), which cannot see bytes a text
    # wrapper has already swallowed into a buffer of its own.
    with system_prompt_file(direct_system_prompt(with_mcp)) as sysprompt_args:
        proc = subprocess.Popen(args + sysprompt_args, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                bufsize=0)
        stdin_open = True

        def send(text):
            """Put one user message on the running turn's stdin."""
            proc.stdin.write((user_message_json(text) + "\n").encode())
            proc.stdin.flush()

        def close_stdin():
            nonlocal stdin_open
            if stdin_open:
                stdin_open = False
                try:
                    proc.stdin.close()
                except OSError:
                    pass

        send(full_message)
        deadline = time.time() + CLAUDE_TIMEOUT
        # Polled from the start, not after the first gap: two messages sent a
        # second apart should land in one turn rather than queue, which is
        # what sending the second one meant.
        next_poll = time.time()
        readers = [PipeReader(proc.stdout, "out"), PipeReader(proc.stderr, "err")]
        stderr_tail = []
        try:
            while True:
                if interjections is not None and stdin_open and time.time() >= next_poll:
                    next_poll = time.time() + INTERJECT_SECONDS
                    try:
                        extra = interjections()
                    except Exception as e:  # a poll failure must not end the turn
                        log(f"interjection poll failed: {e}")
                        extra = []
                    for more in extra:
                        try:
                            send(more)
                        except OSError as e:
                            log(f"interjection not delivered: {e}")
                            break
                        log(f"interjected mid-turn: {more[:120]}")
                        deadline = max(deadline, time.time() + CLAUDE_TIMEOUT)
                if time.time() > deadline:
                    proc.kill()
                    if last_text:
                        return with_rate(
                            f"{last_text}\n\n(turn exceeded {CLAUDE_TIMEOUT}s and was "
                            f"stopped there -- above is the last partial output; "
                            f"this exchange is still recorded in history for the next message)"
                        )
                    return with_rate(
                        f"(turn exceeded {CLAUDE_TIMEOUT}s and was stopped before "
                        f"producing any reply text -- this exchange is still recorded "
                        f"in history for the next message)"
                    )
                live = [r for r in readers if not r.eof]
                if not live:
                    break
                ready = select.select([r.fd for r in live], [], [], POLL_TICK)[0]
                lines = []
                for reader in live:
                    if reader.fd in ready:
                        got = reader.read()
                        if reader.tag == "err":
                            stderr_tail = (stderr_tail + got)[-40:]
                        else:
                            lines += got
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue

                    etype = event.get("type")
                    if etype == "system" and event.get("subtype") == "init":
                        model_id = event.get("model") or model_id
                    elif etype == "assistant":
                        model_id = event.get("message", {}).get("model") or model_id
                        for item in event.get("message", {}).get("content", []):
                            if item.get("type") == "tool_use":
                                report_tool(item)
                            elif item.get("type") == "text" and item.get("text", "").strip():
                                last_text = item["text"].strip()
                    elif etype == "rate_limit_event":
                        # The account's own usage, already on the wire before every
                        # result -- the same pair of numbers the status line shows,
                        # which a plain shell has no way to ask for.
                        rate_info = event.get("rate_limit_info")
                        # Published for the friend watcher's per-chat budget
                        # (usage_budget.py): a one-shot `claude -p` turn is
                        # never told the account's utilization, so the only
                        # place it can read one is a stream-json turn like
                        # this one writing it down.
                        usage_budget.note_windows(rate_info)
                    elif etype == "result":
                        # A stream-json turn does not end at its result: the
                        # process sits waiting for more input, so stdin is
                        # closed here to let it go. An interjection written in
                        # the gap just before this arrived is answered by a
                        # second result, which is kept too rather than dropped
                        # -- hence the join instead of an assignment.
                        text = (event.get("result") or "").strip()
                        final_text = f"{final_text}\n\n{text}" if final_text else text
                        cost_usd = (cost_usd or 0) + (event.get("total_cost_usd") or 0)
                        close_stdin()
        finally:
            close_stdin()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    if cost_usd:
        log(f"turn cost: ${cost_usd:.4f}")
    if model_id:
        log(f"answered by {model_label(model_id)} ({model_id})")
    rate_summary = rate_limit_summary(rate_info)
    if rate_summary:
        log(f"rate limits: {rate_summary}")

    if proc.returncode != 0 and not final_text:
        stderr = "\n".join(stderr_tail).strip()
        log(f"claude -p failed (sudo_allowed={allow_sudo_this_turn}): {stderr[:500]}")
        auth_alert.report_failure_from_watcher(stderr)
        return f"(error running claude: {stderr[:200]})", None
    # The reply text is checked too, not just a non-zero exit. On 2026-09-06
    # the CLI exited cleanly and returned "Failed to authenticate: OAuth
    # session expired and could not be refreshed" AS the answer, which this
    # watcher then relayed to WhatsApp as though it were one -- so the only
    # place the failure was visible was the text we were about to send.
    if final_text:
        auth_alert.report_failure_from_watcher(final_text)
    return with_rate(final_text or "(no response)")


def split_mcp_escape(text):
    """(True, rest) when this message asked for its MCP servers back.

    Same shape as a lane prefix and checked before one, but it is not a lane
    and does not stick: it says something about this turn only. Anything else
    -- a bare URL, a "note:" -- is returned untouched, as split_prefix does.
    """
    head, sep, rest = (text or "").partition(":")
    if sep and head.strip().lower() == MCP_ESCAPE_PREFIX:
        return True, rest.strip()
    return False, (text or "")


def run_wadraft(body, on_progress=None):
    """One turn on the wadraft lane: the message after "w:" *is* the argv.

    No model runs here and nothing is sent to one -- this is the review desk
    reached directly, which is the whole point of the prefix. An unparsable
    or unknown command is not caught in advance either: wadraft's own
    argparse prints the usage, and that usage is a better answer than
    anything this function could write about it.

    The text comes back fenced because WhatsApp would otherwise read the
    underscores in a JID and the asterisks in a listing as markup and eat
    them.
    """
    text = (body or "").strip()
    # A bare "w:" is the question the queue is usually asked.
    if not text:
        text = "drafts"
    try:
        argv = shlex.split(text)
    except ValueError:
        # An odd number of quotes. Falling back to a plain split is better
        # than an error about quoting: the command still runs, just with the
        # quote characters in it, and wadraft says what it made of them.
        argv = text.split()
    if not argv:
        argv = ["drafts"]
    if on_progress and argv[0] in WADRAFT_SLOW:
        on_progress(f"running wadraft {argv[0]} -- it runs a model turn of its own, so give it a minute")
    try:
        proc = subprocess.run([sys.executable, WADRAFT_BIN] + argv,
                              cwd=PROJECT_DIR, capture_output=True, text=True,
                              timeout=WADRAFT_TIMEOUT)
    except subprocess.TimeoutExpired:
        return f"(wadraft {argv[0]} is still running after {WADRAFT_TIMEOUT}s -- gave up waiting)"
    except Exception as e:
        return f"(could not run wadraft: {e})"
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    # die() prints to stdout and exits 1, argparse prints to stderr and exits
    # 2, so both streams matter and neither alone is "the error".
    text = "\n\n".join(part for part in (out, err) if part) or "(no output)"
    return "```\n" + trim_output(text, argv[0]) + "\n```"


def saved_attachment(msg_id, media_type):
    """Download a file sent with a "w:" command and return " --attach <path>".

    A file attached to a wadraft command is only ever meant as its argument,
    so it is appended to the command line rather than described: a photo to
    forward is a path, not a sentence about what is in the photo.
    """
    try:
        dl = download_media(msg_id, CHAT_JID)
    except Exception as e:
        log(f"wadraft lane: download of {media_type} failed: {e}")
        return ""
    if not dl.get("success"):
        log(f"wadraft lane: download of {media_type} failed: {dl.get('message')}")
        return ""
    return f" --attach {shlex.quote(dl['path'])}"


def trim_output(text, command):
    """Cut long wadraft output down to one readable message.

    Which end survives is a fact about the command: `read` and `held` are
    chronological, so the newest lines are at the bottom and the top is what
    to drop; everything else leads with what matters.
    """
    if len(text) <= WADRAFT_MAX_CHARS:
        return text
    if command in WADRAFT_TAIL_COMMANDS:
        cut = text[-WADRAFT_MAX_CHARS:]
        return f"(... {len(text) - len(cut)} characters above this trimmed)\n" + cut
    cut = text[:WADRAFT_MAX_CHARS]
    return cut + f"\n(... {len(text) - len(cut)} more characters trimmed)"


def lane_tag(key, lane):
    """The tag a reply from this lane carries, "" for the direct one.

    The direct lane is the chat's default and already wears "[claude] ", so
    tagging it too would only add noise -- but every other lane has to say
    which one answered, wadraft included, because that is what makes the
    drift check below legible to the person reading it.
    """
    if lane is not None:
        return f"{lane.tag} "
    if key in (lanes.WADRAFT_PREFIX, lanes.RIDE_PREFIX, lanes.RAW_PREFIX):
        return f"[{key}] "
    return ""


def mark_reply_posted(state, key):
    """Record which lane spoke last, and what the chat looked like after it.

    The watermark is the whole chat's newest timestamp at this instant, so a
    message that arrives later can be told from one that was already typed
    when this reply landed. That distinction is the one route() needs: a
    message typed *after* seeing a [d] answer means it, even if stickiness
    says otherwise.
    """
    marks = state.setdefault("posted", [])
    marks.append({"lane": key, "ts": fetch_latest_timestamp(CHAT_JID)})
    del marks[:-POSTED_MARKS]


def last_lane_seen(state, ts):
    """Which lane's output was the last thing in the chat when `ts` was typed.

    None when nothing was: a fresh state file, or a message from before the
    first reply this watcher ever posted.
    """
    seen = None
    for mark in state.get("posted", []):
        if str(mark.get("ts") or "") < str(ts):
            seen = mark.get("lane")
    return seen


def route(content, state, lane_table, ts=None):
    """Decide which lane a message belongs to: (key, body, lane).

    An explicit "vz:" both routes this message and sticks, so the follow-up
    questions that make up most of a conversation need no prefix at all.
    Anything unaddressed goes wherever the last one did -- and keeps its text
    verbatim, because "https://example.com" and "note: buy milk" are not
    lanes and must not be silently beheaded. `lane` is None for the direct
    lane, which has no directory and no session of its own, and for the
    wadraft lane, which has no model.

    Stickiness has one blind spot, and (None, text, None) is this function
    refusing to guess in it. Turns are answered in the order they were sent,
    not in the order they finished, so a slow [d] turn can post its answer
    after a "w:" message has already been typed. The person then writes the
    next thing while looking at a [d] answer, and the sticky lane -- w --
    is not the one they are talking to. Whenever the last output they saw
    came from a different lane than the one stickiness points at, the answer
    is a prefix, not a guess.
    """
    key, body = lanes.split_prefix(content or "", lane_table)
    if key in (lanes.HELP_PREFIX, lanes.CLEAR_PREFIX):
        # Asking what the prefixes are is not addressing any of them, so the
        # sticky lane is left exactly as it was and the answer is not marked
        # as a lane's output either (see the main loop).
        return key, body, None
    if key is None:
        sticky = state.get("last_lane", lanes.DIRECT_PREFIX)
        if ts is not None and (last_lane_seen(state, ts) or sticky) != sticky:
            return None, (content or ""), None
        key, body = sticky, (content or "")
    state["last_lane"] = key
    return key, body, lane_table.get(key)


def which_lane_note(state, lane_table, ts):
    """What to say instead of guessing. Costs no turn and no tokens."""
    seen = last_lane_seen(state, ts) or lanes.DIRECT_PREFIX
    sticky = state.get("last_lane", lanes.DIRECT_PREFIX)
    return (f"Which lane? The last answer here came from [{seen}], but your "
            f"last addressed message went to [{sticky}] -- so I am not "
            f"guessing where this one belongs. Put a prefix on it: "
            f"{lanes.prefix_menu(lane_table)} -- or \":help\" for what "
            f"each one is.")


def media_note(msg_id, media_type, filename, timeout=None, lane=None):
    """The bracketed stand-in that puts an attached file into a prompt.

    Downloads the file and describes it, so what reaches Claude is a
    sentence plus a path rather than an opaque id. `timeout` is short on
    the interjection path: describing a photo spawns a whole `claude -p`,
    and that call runs between two reads of a resident's pipe, so a slow
    one delays the progress notes of the turn it is trying to steer.

    `lane` is whose message this is, and for a voice note it decides the
    vocabulary whisper is told to expect: a lane's own .whisper-vocab plus
    the shared list (see wa_watcher_common.whisper_vocab). Every note here
    is dictated by the owner to a project he has a directory for, so the
    words are knowable in advance -- without them the small model writes
    each unfamiliar acronym as the nearest word it does know.
    """
    try:
        dl = download_media(msg_id, CHAT_JID)
        if not dl.get("success"):
            return (f"[User attached a {media_type} file but download "
                    f"failed: {dl.get('message')}]")
        desc = describe_media(msg_id, dl["path"], media_type, LOG_PATH,
                              timeout=timeout,
                              vocab=whisper_vocab(lane.dir if lane else None))
        if desc:
            return (f"[User attached a {media_type} file "
                    f"({filename or 'unnamed'}): {desc} -- saved locally at "
                    f"{dl['path']} if you need to look yourself for more detail]")
        return (f"[User attached a {media_type} file "
                f"({filename or 'unnamed'}), saved locally at: {dl['path']}]")
    except Exception as e:
        return f"[User attached a {media_type} file but download failed: {e}]"


def echo_transcript(msg_id, media_type, filename, tag,
                    lane=None, timeout=None):
    """Put a voice note's words in the chat, under the lane they went to.

    A voice message reaches the database with empty `content`, so Whisper's
    text is the only written record of it anywhere -- and until now that
    record existed only inside the prompt the lane was handed, which the
    owner never sees. So the words are echoed as the note is read, tagged
    like any other message from that lane ("[o] " for a project, nothing for
    the direct one): dictating at a project and reading back what the project
    heard belong in the same thread, and a misheard word is then visible next
    to the answer it produced rather than only in the log.

    Deliberately ahead of the turn rather than inside it. Whisper runs
    locally and spends no account tokens, its result is cached by message id,
    and the echo is wanted even where no answer follows -- a lane that is
    held, a turn that dies, a note whose transcript is mush. The turn that
    does run reads the same text back out of the cache for nothing (see
    media_note).

    Returns the words, or "" when there are none to be had.
    """
    if not TRANSCRIPTS or media_type != "audio":
        return ""
    try:
        dl = download_media(msg_id, CHAT_JID)
        if not dl.get("success"):
            log(f"Could not fetch the voice note [{msg_id}]: {dl.get('message')}")
            return ""
        desc = describe_media(msg_id, dl["path"], media_type, LOG_PATH,
                              timeout=timeout,
                              vocab=whisper_vocab(lane.dir if lane else None))
    except Exception as e:
        log(f"Could not transcribe the voice note [{msg_id}]: {e}")
        return ""
    text = transcript_text(desc)
    if not text:
        return ""
    # The lane's tag rides after the mark, not before it: "[o] " at the start
    # would address the lane, and no "[claude] " -- the words are the owner's.
    body = voice_echo(text, TRANSCRIPT_LIMIT, label=tag)
    log(f"Transcript [{msg_id}] ({filename or 'unnamed'}) -> "
        f"{tag.strip() or lanes.DIRECT_PREFIX}: {' '.join(text.split())[:200]}")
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
        # Quoting the recording, so the words sit under the audio they came
        # from however many lanes have spoken since.
        send_reply(body, reply_to_message_id=msg_id, prefix="")
    except Exception as e:
        log(f"Could not echo the transcript of [{msg_id}]: {e}")
    return text


def collect_interjections(key, state, lane_table, answered):
    """Messages that landed in the chat while lane `key` was mid-turn.

    Returns their text, oldest first, and records their ids in `answered` so
    the main loop skips them rather than running each a second time as a turn
    of its own. One kind is deliberately left in the database for that loop
    to pick up normally: a message addressed to a *different* lane, which has
    nothing to do with the turn running.

    A photo can steer a turn too -- "no, this one instead" is most of what an
    attachment mid-turn ever means -- so media is downloaded and described
    here like anywhere else, just on a shorter leash (see media_note).
    """
    extra = []
    for row in fetch_new_messages(CHAT_JID, state["last_timestamp"]):
        msg_id, content, _ts, _is_from_me, media_type, filename, _quoted = row
        if msg_id in answered:
            continue
        if is_relayed_audio(CHAT_JID, media_type, _quoted):
            # Left for the main loop, which echoes it without a turn.
            continue
        text = (content or "").strip()
        # Our own progress notes are messages in this chat too, and feeding
        # one back would be a loop.
        if text.startswith(OWN_PREFIXES):
            continue
        if not text and not media_type:
            continue
        lane_key, body = lanes.split_prefix(text, lane_table)
        if lane_key is not None and lane_key != key:
            continue
        # Unaddressed text is sticky, so it belongs to this lane -- and keeps
        # its own text, for the same reason route() leaves it verbatim.
        body = body if lane_key == key else text
        if media_type:
            echo_transcript(msg_id, media_type, filename,
                            lane_tag(key, lane_table.get(key)),
                            lane=lane_table.get(key),
                            timeout=INTERJECT_MEDIA_TIMEOUT)
            note = media_note(msg_id, media_type, filename,
                              timeout=INTERJECT_MEDIA_TIMEOUT,
                              lane=lane_table.get(key))
            body = f"{note}\n{body}".strip()
        answered.add(msg_id)
        extra.append(body)
    return extra


def lane_pending_prompt(lane, prompt):
    """`prompt`, with whatever the lane's pinned chats have said appended.

    A lane pinned to somebody's chat (friends.FriendChat.lane) reads the case
    file; this is the other direction, the person's own new messages reaching
    the project -- pulled now, when the user is here to work the case, rather
    than pushed as they arrived with nobody to judge them. lane_notes explains
    the bargain; what matters here is that it is appended as its own labelled
    block and never merged into the request, and that failing to read it costs
    the block and not the turn.
    """
    try:
        roster = friends.load_roster()
        items = lane_notes.pending(lane, roster)
        if not items:
            return prompt
        block = lane_notes.pending_block(lane, roster, items)
    except Exception as e:
        log(f"[{lane.prefix}] pending chat not pulled: {e}")
        return prompt
    if not block:
        return prompt
    carried = ", ".join(f"{item['label']} {item['count']}" for item in items)
    log(f"[{lane.prefix}] carrying new messages: {carried}")
    return f"{prompt}\n\n{block}"


# A turn says nothing between its progress notes, and one step -- a long
# command, a transcription, the model thinking -- can run for many minutes,
# which reads as a hang. After this long with no note, the turn says it is
# still going.
HEARTBEAT_SECONDS = 180


class Heartbeat:
    """Sends "still working (N min)" while a turn has been quiet too long.

    Every progress note goes through note(), which restarts the quiet
    period, so a turn busy with tool calls never gets one; only a gap of
    HEARTBEAT_SECONDS with nothing sent does. Used as a context manager
    around the turn: the thread starts on entry and is gone on exit,
    however the turn ends.
    """

    def __init__(self, send, every=HEARTBEAT_SECONDS, poll=5,
                 clock=time.monotonic):
        self.send, self.every, self.poll, self.clock = send, every, poll, clock
        self.started = self.last = clock()
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.thread = None

    def note(self, text):
        with self.lock:
            self.last = self.clock()
            self.send(text)

    def beat(self):
        """Send the heartbeat if the turn has been quiet long enough."""
        with self.lock:
            now = self.clock()
            if now - self.last < self.every:
                return False
            self.last = now
            minutes = int((now - self.started) // 60)
            self.send(f"still working ({minutes} min)")
            return True

    def _run(self):
        while not self.done.wait(self.poll):
            try:
                self.beat()
            except Exception as e:  # a failed send must not kill the turn
                log(f"Heartbeat failed: {e}")

    def __enter__(self):
        self.started = self.last = self.clock()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.done.set()
        self.thread.join(timeout=self.poll + 1)
        return False


def run_lane(runner, lane, message, on_progress, interjections=None):
    """One turn on a project lane, answered by its resident process.

    Unlike run_claude this carries no history of its own: the lane is a real
    session, so everything said before is already in it. Nothing about the
    turn is recorded back in state either -- the transcript is the record.
    """
    on_tool = tool_reporter(on_progress)

    try:
        reply = runner.ask(lane, message, on_tool, interjections)
    except lane_runner.LaneHeld:
        # Deliberately not queued: the turn would run against a transcript
        # someone is typing into, and the fork is silent when it happens.
        return (f"(this lane is open in a terminal right now -- answering "
                f"here would fork its transcript, so quit that session and "
                f"resend)")
    except Exception as e:
        log(f"[{lane.prefix}] lane turn failed: {e}")
        return f"(error on lane {lane.prefix}: {e})"
    auth_alert.report_failure_from_watcher(reply)
    return reply


def record_lane_offers(key, reply_text, attach_path=None, log=log,
                       offers_file=None):
    """Write down every file a turn named, and return the note about them.

    Two lines name a file and both are offers. `FILE:` points at one without
    moving it; `ATTACH:` uploads it to the owner's own chat. Which one the
    agent wrote says where the file is going *now*, not that it may never go
    anywhere else -- so both land in the register, and `wadraft offers
    <lane>` answers whichever the agent happened to pick. The register is
    the only thing a lane and a chat share: a lane agent cannot reach a
    chat, so naming the file is all it can do, and `wadraft attach` is the
    owner's separate step that puts it in front of somebody.

    The note is for the reply: the path is already in the text, but
    `wadraft attach` wants the handle, and nobody can type `lane:vz` without
    being told something was registered at all.
    """
    found = list(file_offers.parse(reply_text))
    if attach_path:
        found.append((attach_path, "attached to your chat"))
    note = ""
    for path, said in found:
        try:
            rec = file_offers.offer(path, file_offers.lane_byline(key), key,
                                    f"the {key} lane", said,
                                    offers_file=offers_file)
        except Exception as e:
            log(f"Could not record the offered file {path}: {e}")
            continue
        note += f"\n```\noffered: {rec['id']}  {rec['name']}\n```"
    return note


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
                desc = describe_media(_id, dl["path"], media_type, LOG_PATH,
                                      vocab=whisper_vocab())
                if desc:
                    note += f" (attached {media_type} file: {desc})"
                else:
                    note += f" (attached {media_type} file, saved locally at: {dl['path']})"
            else:
                note += f" (attached {media_type} file, download failed: {dl.get('message')})"
        except Exception as e:
            note += f" (attached {media_type} file, download failed: {e})"
    return note + "]\n"


class _NothingToSend(Exception):
    """A turn whose whole answer was a REACT: line."""


# What the user's own reactions in this chat mean. A thumbs-up or a check on
# the "Reply GO" question is a GO; a thumbs-up on a reply that reports a
# draft made or changed -- a friend-watcher notice, a lane's "queued as d7",
# a wadraft result -- sends the latest waiting version of it (see
# reported_draft); a reaction on a reply that asked something is an
# answer and gets a turn; anything else is an acknowledgement, carried into
# that lane's next prompt so the model knows it landed, and costs no turn.
GO_REACTIONS = ("\U0001f44d", "✅", "\U0001f44c")
SEND_REACTIONS = ("\U0001f44d",)
DONE_REACTION = "✅"
NOTICE_SEND_RE = re.compile(r"send it with: wadraft send (\S+)")
DRAFT_ID_RE = re.compile(r"(?<![\w/.-])(d\d+)\b")
# A reply reports a draft when that draft was made or changed in the hour
# before the reply went out -- the length of a long turn. A reply naming an
# old draft in passing ("d378 is still waiting") is not a report, and a 👍
# on it is only an acknowledgement.
DRAFT_REPORT_WINDOW = 3600
DRAFT_REPORT_SLACK = 120
REACTION_EXCERPT = 300


def apply_reaction(reply_text, msg_id, chat_jid=None):
    """Act on a REACT: line in a reply: put the emoji on msg_id and return
    the text that is left, which may be nothing at all."""
    emoji, rest = extract_reaction(reply_text)
    if emoji is None:
        return reply_text
    try:
        react_to(chat_jid or CHAT_JID, msg_id, emoji)
        log(f"Reacted {emoji} to [{msg_id}]")
    except Exception as e:
        log(f"Failed to react {emoji} to [{msg_id}]: {e}")
        # The acknowledgement still has to arrive somehow.
        return rest or emoji
    return rest


def strip_emoji_variation(emoji):
    """WhatsApp sends some emoji with a trailing variation selector (and
    skin-tone modifiers on a thumbs-up); compare on the base character."""
    base = (emoji or "").replace("️", "")
    return "".join(c for c in base if not "\U0001f3fb" <= c <= "\U0001f3ff")


def reply_lane(text, lane_table):
    """Which lane wrote one of our replies: (key, lane), from its tag."""
    body = (text or "")[len(REPLY_PREFIX):] if (text or "").startswith(
        REPLY_PREFIX) else (text or "")
    for key, lane in lane_table.items():
        if body.startswith(lane.tag + " "):
            return key, lane
    for key in (lanes.WADRAFT_PREFIX, lanes.RIDE_PREFIX, lanes.RAW_PREFIX):
        if body.startswith(f"[{key}] "):
            return key, None
    return lanes.DIRECT_PREFIX, None


def asks_something(text):
    """Whether a reply ends on a question to the user: its last paragraph
    ends with "?" or starts with "Reply ..."."""
    paras = [p.strip() for p in strip_rate_footer(text or "").split("\n\n")
             if p.strip()]
    if not paras:
        return False
    last = paras[-1]
    return last.rstrip("*_ ").endswith("?") or last.lower().startswith("reply ")


def excerpt(text, limit=REACTION_EXCERPT):
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[:limit - 1] + "…"


def take_reaction_notes(state, key):
    """The acknowledgements carried for this lane since its last turn, as a
    line to put in front of its next prompt -- and forgotten once taken."""
    notes = state.get("reaction_notes", {}).pop(key, None)
    if not notes:
        return ""
    return ("(Since your last reply the user reacted: "
            + "; ".join(notes) + ")\n")


def _epoch(stamp):
    """Seconds since the epoch for a store or drafts timestamp, or None.
    Both are UTC ISO text; the bridge's carries nanoseconds."""
    if not stamp:
        return None
    m = re.match(r"(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d:\d\d)", str(stamp))
    if not m:
        return None
    return calendar.timegm(time.strptime(f"{m.group(1)} {m.group(2)}",
                                         "%Y-%m-%d %H:%M:%S"))


def reported_draft(text, posted, records=None):
    """The draft a 👍 on this reply should send: (id, None) or (None, why).

    `posted` is when the reply went out. Only drafts the reply reports --
    named in it, and made or changed within DRAFT_REPORT_WINDOW before it --
    count; (None, None) means it reports none, and the reaction is read the
    ordinary way. Of those, the latest waiting version wins: a reported
    draft still pending, or, for one since dropped (redrafted, replaced),
    the newest pending draft for the same chat made after it. So a thumbs-up
    on an old notice sends what replaced it, never the dropped words."""
    ids = list(dict.fromkeys(DRAFT_ID_RE.findall(text or "")))
    if not ids:
        return None, None
    records = drafts.load() if records is None else records
    by_id = {r.get("id"): r for r in records}
    posted = _epoch(posted)

    def reported(r):
        if posted is None:
            return False
        for field in ("created", "updated"):
            t = _epoch(r.get(field))
            if (t is not None and posted - DRAFT_REPORT_WINDOW <= t
                    <= posted + DRAFT_REPORT_SLACK):
                return True
        return False

    def seq(r):
        return int(r["id"][1:])

    named = [by_id[i] for i in ids if i in by_id and reported(by_id[i])]
    if not named:
        return None, None
    waiting = []
    for r in named:
        if r.get("status") == drafts.PENDING:
            waiting.append(r)
        elif r.get("status") == drafts.DROPPED:
            waiting += [o for o in records
                        if o.get("status") == drafts.PENDING
                        and o.get("chat_jid") == r.get("chat_jid")
                        and seq(o) > seq(r)]
    if waiting:
        return max(waiting, key=seq)["id"], None
    # A 👍 on "I sent d7" is just an acknowledgement; only a draft dropped
    # with nothing after it is worth a word.
    gone = [r for r in named if r.get("status") != drafts.SENT]
    if not gone:
        return None, None
    return None, "; ".join(
        f"{r['id']} was {r.get('status', 'gone')}, with nothing after it"
        for r in gone)


def send_draft_by_reaction(draft_id, notice_id):
    """A thumbs-up on a draft notice: `wadraft send <id>`, no model. Success
    is a check mark on the notice; failure is wadraft's own words."""
    try:
        proc = subprocess.run([sys.executable, WADRAFT_BIN, "send", draft_id],
                              cwd=PROJECT_DIR, capture_output=True, text=True,
                              timeout=WADRAFT_TIMEOUT)
        ok = proc.returncode == 0
        out = "\n\n".join(part for part in (proc.stdout.strip(),
                                             proc.stderr.strip()) if part)
    except Exception as e:
        ok, out = False, f"could not run wadraft send {draft_id}: {e}"
    if ok:
        try:
            react_to(CHAT_JID, notice_id, DONE_REACTION)
            log(f"Draft {draft_id} sent by reaction")
            return
        except Exception as e:
            log(f"Draft {draft_id} sent, but the check mark failed: {e}")
    try:
        send_reply(f"[w] ```\n{out or '(no output)'}\n```",
                   reply_to_message_id=notice_id)
    except Exception as e:
        log(f"Failed to post the wadraft send result: {e}")


def run_reaction_turn(state, runner, key, lane, prompt, target_id,
                      allow_sudo=False):
    """A turn started by a reaction rather than a message: the reaction is
    the prompt, and the answer quotes the message that was reacted to."""
    tag = lane_tag(key, lane)

    def send_progress(note):
        try:
            send_reply(tag + note)
        except Exception as e:
            log(f"Failed to send progress note: {e}")

    heartbeat = Heartbeat(send_progress)
    with heartbeat:
        if lane is not None:
            rate_note = None
            reply = run_lane(runner, lane, lane_pending_prompt(lane, prompt),
                             heartbeat.note)
        else:
            reply, rate_note = run_claude(prompt, state, allow_sudo,
                                          heartbeat.note)
    attach_path, attach_gif, reply_text = extract_attachment(reply, log)
    reply_text = apply_reaction(reply_text, target_id)
    if key == lanes.DIRECT_PREFIX:
        state["pending_sudo_confirmation"] = (
            "reply go to allow this command" in reply_text.lower())
        state.setdefault("history", []).append(
            {"user": prompt, "assistant": reply_text})
        state["turn_count"] = state.get("turn_count", 0) + 1
    if reply_text or attach_path:
        sent_text = (f"{reply_text}\n\n{rate_note}" if rate_note
                     else reply_text)
        try:
            send_reply(tag + sent_text, media_path=attach_path,
                       gif=attach_gif, reply_to_message_id=target_id)
        except Exception as e:
            log(f"Failed to send reaction-turn reply: {e}")
    log(f"[{key} reaction turn sudo_allowed={allow_sudo}] {reply_text[:200]}")
    mark_reply_posted(state, key)


def process_reactions(state, runner):
    """Read the user's reactions in this chat on our own messages and act on
    them -- see GO_REACTIONS above for what each one means. Our own
    reactions (by_bridge) and removals are only stepped over."""
    for r in fetch_reactions(CHAT_JID, state.get("reaction_rowid", 0)):
        state["reaction_rowid"] = r["rowid"]
        save_state(state)
        target = r.get("target_content") or ""
        if (r["by_bridge"] or not r["is_from_me"] or not r["emoji"]
                or not target.startswith(REPLY_PREFIX)):
            continue
        emoji = r["emoji"]
        base = strip_emoji_variation(emoji)
        target_id = r["message_id"]
        log(f"User reacted {emoji} to [{target_id}]: {target[:120]}")
        sent = NOTICE_SEND_RE.search(target)
        report, why = (None, None)
        if base in SEND_REACTIONS:
            try:
                report, why = reported_draft(target, r.get("target_timestamp"))
            except Exception as e:
                log(f"Could not read the drafts for a reaction: {e}")
            if why:
                # Dropped with nothing after it: an acknowledgement, logged.
                log(f"Thumbs-up on a draft report, nothing waiting: {why}")
        if (base in GO_REACTIONS and state.get("pending_sudo_confirmation")
                and "reply go to allow this command" in target.lower()):
            state["pending_sudo_confirmation"] = False
            run_reaction_turn(state, runner, lanes.DIRECT_PREFIX, None,
                              f"GO (reacted {emoji} to your question)",
                              target_id, allow_sudo=True)
        elif report:
            send_draft_by_reaction(report, target_id)
        elif sent and base in SEND_REACTIONS:
            # A notice whose draft is gone: wadraft says why.
            send_draft_by_reaction(sent.group(1), target_id)
        elif sent:
            # Any other emoji on a draft notice means nothing to anyone.
            pass
        else:
            lane_table = lanes.load_lanes()
            key, lane = reply_lane(target, lane_table)
            said = f'{emoji} to your message: "{excerpt(target[len(REPLY_PREFIX):])}"'
            if key not in (lanes.WADRAFT_PREFIX, lanes.RIDE_PREFIX,
                           lanes.RAW_PREFIX) and asks_something(target):
                run_reaction_turn(state, runner, key, lane,
                                  take_reaction_notes(state, key)
                                  + f"(reacted {said})", target_id)
            elif key not in (lanes.WADRAFT_PREFIX, lanes.RIDE_PREFIX,
                             lanes.RAW_PREFIX):
                state.setdefault("reaction_notes", {}).setdefault(
                    key, []).append(said)
                del state["reaction_notes"][key][:-5]
        save_state(state)


def send_startup_greeting(timeout=60, interval=3):
    """Say hello once the bridge is reachable.

    On a cold boot the watcher usually wins the race against the bridge, so
    the first send fails with "Connection refused" and the greeting is lost.
    Keep retrying for up to `timeout` seconds instead of dropping it."""
    deadline = time.time() + timeout
    attempt = 0
    while True:
        attempt += 1
        try:
            send_reply("sup?")
            if attempt > 1:
                log(f"Startup greeting sent after {attempt} attempts")
            return True
        except Exception as e:
            if time.time() + interval >= deadline:
                log(f"Failed to send startup greeting after {attempt} attempts: {e}")
                return False
            if attempt == 1:
                log(f"Startup greeting failed ({e}); retrying until bridge is up")
            time.sleep(interval)


def main():
    state = load_state()
    state.setdefault("last_deleted_ts", state["last_timestamp"])
    # No backlog: reactions from before the first start are history.
    state.setdefault("reaction_rowid", latest_reaction_rowid())
    runner = lane_runner.LaneRunner(lane_system_prompt, log)
    wake_event = start_wake_listener(WAKE_PORT, LOG_PATH)
    # Ids already spoken for: fed into a lane turn that was running when they
    # arrived. They are still in the database and still ahead of the cursor,
    # so the next fetch hands them back -- this is how the loop knows they
    # have had their answer already.
    answered = set()
    log("Direct Claude session watcher started, polling every %ds (or immediately on webhook wake)" % POLL_SECONDS)
    send_startup_greeting()
    while True:
        try:
            rows = fetch_new_messages(CHAT_JID, state["last_timestamp"])

            for msg_id, content, ts, _is_from_me, media_type, filename, quoted_message_id in rows:
                if msg_id in answered:
                    # Answered mid-turn. Only the cursor is left to move, and
                    # moving it here rather than in the poll keeps the order
                    # intact: anything the poll declined to take -- a message
                    # for another lane -- sits in front of this one and is
                    # still run first.
                    answered.discard(msg_id)
                    state["last_timestamp"] = ts
                    save_state(state)
                    continue

                if is_relayed_audio(CHAT_JID, media_type, quoted_message_id):
                    # A voicemail recording voipmail_router.py posted here,
                    # not something said to this session, so it gets no
                    # turn. Under the service's own transcript it needs no
                    # echo either; when the mail had none, whisper's is the
                    # only record of the words.
                    if relay_untranscribed(CHAT_JID, media_type,
                                           quoted_message_id):
                        echo_transcript(msg_id, media_type, filename, "")
                    state["last_timestamp"] = ts
                    save_state(state)
                    continue

                has_text = bool(content and content.strip())
                is_own_reply = has_text and content.startswith(OWN_PREFIXES)
                has_media = bool(media_type)

                if (has_text or has_media) and not is_own_reply:
                    # Re-read the map every message so adding a lane
                    # takes hold without restarting the watcher.
                    lane_table = lanes.load_lanes()
                    with_mcp, content = split_mcp_escape(content)
                    key, body, lane = route(content, state, lane_table, ts)
                    if key is None:
                        # Not answered, not guessed at, and not a turn: see
                        # route(). The nudge is deliberately not marked as a
                        # lane's answer, so the next unprefixed message is
                        # declined for the same reason rather than reading
                        # this one as the lane that spoke last.
                        note = which_lane_note(state, lane_table, ts)
                        try:
                            send_reply(note, reply_to_message_id=msg_id)
                        except Exception as e:
                            log(f"Failed to send lane prompt: {e}")
                        log(f"New message [{msg_id}] -> unrouted: {note}")
                        state["last_timestamp"] = ts
                        save_state(state)
                        continue
                    if key == lanes.HELP_PREFIX:
                        # Costs no turn and no tokens, and leaves no trace:
                        # not a lane's answer, so the next unprefixed
                        # message is still read against whatever lane
                        # actually spoke last.
                        try:
                            send_reply(prefix_help(lane_table),
                                       reply_to_message_id=msg_id)
                        except Exception as e:
                            log(f"Failed to send prefix help: {e}")
                        log(f"New message [{msg_id}] -> prefix help")
                        state["last_timestamp"] = ts
                        save_state(state)
                        continue
                    if key == lanes.CLEAR_PREFIX:
                        # No turn, so nothing here is spent on the model;
                        # like ":help" it leaves the sticky lane alone.
                        preview = body in lanes.CLEAR_PREVIEW_WORDS
                        sticky = lane_table.get(state.get("last_lane"))
                        if preview and sticky is not None:
                            text = lane_clean_report(sticky)
                        else:
                            text = clear_history(state, preview=preview)
                        state["last_timestamp"] = ts
                        save_state(state)
                        try:
                            send_reply(text, reply_to_message_id=msg_id)
                        except Exception as e:
                            log(f"Failed to send clear report: {e}")
                        log(f"New message [{msg_id}] -> clear "
                            f"(preview={preview}): {text[:200]}")
                        continue
                    if with_mcp and lane is not None:
                        # A lane's resident was started strict and cannot
                        # be talked out of it mid-life, so an escaped turn is
                        # answered here instead. The answer then lives in the
                        # direct history, so the stickiness follows it: a
                        # follow-up question belongs where the answer is.
                        key, lane = lanes.DIRECT_PREFIX, None
                        state["last_lane"] = key
                    tag = lane_tag(key, lane)
                    if has_media:
                        # Before the lane sees anything: every lane gets the
                        # echo, including the ones that describe nothing,
                        # because a transcript costs no tokens and dictating
                        # at "x:" still deserves a record of what was heard.
                        echo_transcript(msg_id, media_type, filename, tag,
                                        lane=lane)

                    if key == lanes.WADRAFT_PREFIX:
                        # Nothing here reads a description, so nothing pays
                        # for one: an attachment is downloaded and its path
                        # handed back, which is what `--attach` wants anyway.
                        if has_media:
                            body += saved_attachment(msg_id, media_type)
                        prompt = body
                    elif key == lanes.RIDE_PREFIX:
                        # Two addresses and nothing else. A photo attached to
                        # one is not an argument to anything, so it is not
                        # described either -- that would spend a model call
                        # on the one lane whose point is not spending one.
                        prompt = body
                    elif key == lanes.RAW_PREFIX:
                        # A command line and nothing else, for the same
                        # reason: no description, no quoted context, nothing
                        # that would cost a model call on the lane whose
                        # point is not spending one.
                        prompt = body
                    else:
                        prompt = take_reaction_notes(state, key) + body
                        quoted_note = resolve_quoted_message(quoted_message_id)
                        if quoted_note:
                            prompt = f"{quoted_note}{prompt}".strip()
                        if has_media:
                            note = media_note(msg_id, media_type, filename,
                                              lane=lane)
                            prompt = f"{note}\n{prompt}".strip()

                    log(f"New message [{msg_id}] -> {key}"
                        f"{' +mcp' if with_mcp else ''}: {prompt[:200]}")

                    allow_sudo = bool(state.get("pending_sudo_confirmation")) and content and AFFIRMATIVE_RE.match(content)
                    state["pending_sudo_confirmation"] = False

                    def send_progress(note, _msg_id=msg_id, _tag=tag):
                        try:
                            send_reply(_tag + note)
                            log(f"  [{_msg_id}] {note}")
                        except Exception as e:
                            log(f"Failed to send progress note: {e}")

                    heartbeat = Heartbeat(send_progress)
                    on_progress = heartbeat.note

                    answered.add(msg_id)
                    # What the turn picked up after it started. Kept because
                    # the direct history has to record the whole question
                    # that was answered, not just the part of it that
                    # happened to arrive first.
                    picked_up = []

                    def interjections(_key=key, _table=lane_table):
                        extra = collect_interjections(_key, state, _table,
                                                      answered)
                        if extra:
                            picked_up.extend(extra)
                            on_progress("picked that up mid-turn"
                                        if len(extra) == 1 else
                                        f"picked up {len(extra)} more mid-turn")
                        return extra

                    with heartbeat:
                        if key == lanes.WADRAFT_PREFIX:
                            # Straight to the CLI: no session, no history, no
                            # rate footer, because nothing was spent on a model.
                            rate_note = None
                            reply = run_wadraft(body, on_progress)
                        elif key == lanes.RIDE_PREFIX:
                            # Same bargain, and the same reason for no footer.
                            rate_note = None
                            reply = run_ride(body)
                        elif key == lanes.RAW_PREFIX:
                            # Same bargain again: a local tool's own output, and
                            # no footer because no model was spent on it.
                            rate_note = None
                            reply = run_raw(body, on_progress)
                        elif lane is not None:
                            # A lane's footer is added by the runner itself,
                            # after its session has produced the text, so none of
                            # it reaches the session either way.
                            rate_note = None
                            reply = run_lane(runner, lane,
                                             lane_pending_prompt(lane, prompt),
                                             on_progress, interjections)
                        else:
                            reply, rate_note = run_claude(
                                prompt, state, allow_sudo, on_progress,
                                with_mcp=with_mcp, interjections=interjections)
                    # Its own id was only in there to keep the poll from
                    # feeding the turn its own question; the cursor moves
                    # past it below, so nothing needs to remember it.
                    answered.discard(msg_id)
                    attach_path, attach_gif, reply_text = extract_attachment(reply, log)
                    reply_text = apply_reaction(reply_text, msg_id)
                    offer_note = record_lane_offers(key, reply_text, attach_path, log)

                    if key == lanes.DIRECT_PREFIX:
                        state["pending_sudo_confirmation"] = (
                            "reply go to allow this command" in reply_text.lower()
                        )
                        # Record this turn in the lightweight, text-only history
                        # used for cross-turn context -- just what was said, none
                        # of the tool calls/output that happened along the way.
                        state.setdefault("history", []).append(
                            {"user": "\n\n".join([prompt] + picked_up),
                             "assistant": reply_text}
                        )

                    # The footer goes on the message only, after the
                    # history above has already stored the reply without it.
                    sent_text = (f"{reply_text}\n\n{rate_note}"
                                 if rate_note else reply_text) + offer_note
                    try:
                        if not (reply_text or attach_path or offer_note):
                            # A reaction was the whole answer.
                            raise _NothingToSend()
                        result = send_reply(
                            tag + sent_text, media_path=attach_path, gif=attach_gif,
                            reply_to_message_id=msg_id,
                        )
                        log(f"[{key} sudo_allowed={allow_sudo}] Replied: "
                            f"{reply_text[:200]} attach={attach_path} -> {result}")
                    except _NothingToSend:
                        log(f"[{key}] Reacted only, no text sent")
                    except Exception as e:
                        log(f"Failed to send reply: {e}")
                    mark_reply_posted(state, key)

                    # A lane needs none of what follows: its own session
                    # holds the history and compacts it (see lane_runner),
                    # so there is nothing here to bound. Neither does the
                    # wadraft lane, which has no history at all.
                    if key != lanes.DIRECT_PREFIX:
                        state["last_timestamp"] = ts
                        save_state(state)
                        continue

                    state["turn_count"] = state.get("turn_count", 0) + 1
                    if state["turn_count"] >= SUMMARY_TURNS:
                        summary = summarize_session(state)
                        if summary:
                            state["summary"] = summary
                            log(f"History reset after {state['turn_count']} turns, summary: {summary[:200]}")
                            state["history"] = []
                            state["turn_count"] = 0
                        elif state["turn_count"] >= SUMMARY_HARD_LIMIT:
                            log(f"History reset after {state['turn_count']} turns "
                                f"(summarization still failing at hard limit, no carry-over)")
                            state["history"] = []
                            state["turn_count"] = 0
                        else:
                            # Failures here are usually transient (the one-off
                            # call hit the same rate limit the turn did), so
                            # keep the history and retry on the next turn
                            # instead of dropping the context for good.
                            log(f"Summarization failed at {state['turn_count']} turns; "
                                f"keeping history, retrying next turn")

                state["last_timestamp"] = ts
                save_state(state)

            process_deleted_messages(state)
            process_reactions(state, runner)
            runner.reap_idle()
        except Exception as e:
            log(f"Watcher loop error: {e}")

        wake_event.wait(timeout=POLL_SECONDS)
        wake_event.clear()


if __name__ == "__main__":
    main()
