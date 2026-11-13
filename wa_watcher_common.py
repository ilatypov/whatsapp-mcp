"""Shared helpers for the WhatsApp watcher scripts. Every watcher polls the
same local messages.db and talks to the same whatsapp-bridge REST API; this
factors out that boilerplate so each watcher's main loop can stay focused on
its own reply logic and its own session/safety model, which are deliberately
different from one watcher to the next."""

import contextlib
import datetime
import hashlib
import json
import os
import re
import select
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zoneinfo

import usage_budget
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer

# Where this checkout actually lives, resolved from this file rather than
# written down. Every path below hangs off it, so the repo can sit under any
# user's home -- and no tracked line has to name whose.
PROJECT_DIR = os.path.dirname(os.path.realpath(__file__))


def tool_dir(var_name, default):
    """A directory of helper scripts that lives outside this repo.

    Two of them do -- the mail store and the plotting/PDF virtualenv -- and
    where they sit is a fact about one machine, so it comes from the
    environment with a conventional default rather than from the source.
    """
    return os.path.expanduser(os.environ.get(var_name, "").strip() or default)


MEDIA_ROOT = os.path.join(PROJECT_DIR, "whatsapp-bridge", "store")
DB_PATH = os.path.join(MEDIA_ROOT, "messages.db")
API_URL = "http://localhost:8080/api/send"
EDIT_API_URL = "http://localhost:8080/api/edit"
REVOKE_API_URL = "http://localhost:8080/api/revoke"
REACT_API_URL = "http://localhost:8080/api/react"
DOWNLOAD_API_URL = "http://localhost:8080/api/download"
WEBHOOK_API_URL = "http://localhost:8080/api/webhooks"
MEDIA_CACHE_PATH = os.path.join(PROJECT_DIR, "media_descriptions.json")
WHISPER_VENV_PYTHON = os.path.join(PROJECT_DIR, ".whisper-venv", "bin", "python3")
WHISPER_SCRIPT = os.path.join(PROJECT_DIR, "whisper_transcribe.py")

# This host keeps its clock on UTC; the people reading these replies do not.
# Every clock time a watcher puts in front of somebody -- a rate window's
# reset, an expiry stamp -- is rendered in this zone instead, so "resets 4:50
# PM" means 4:50 PM where the owner actually is rather than four hours later.
# WHATSAPP_TZ names it; unset, or a name the system has no zone for, falls
# back to the host's own clock rather than taking a reply down over a typo.
LOCAL_TZ_NAME = os.environ.get("WHATSAPP_TZ", "").strip()


def local_tz():
    """The owner's zone, or None (meaning the host's clock) if it is unknown.

    None is deliberately the fallback rather than UTC: every datetime call
    below reads None as "local", so an unreadable zone name degrades to
    exactly the behaviour this module had before the zone existed.
    """
    try:
        return zoneinfo.ZoneInfo(LOCAL_TZ_NAME)
    except Exception:
        return None


def local_now():
    return datetime.datetime.now(local_tz())


def local_time(epoch):
    """An epoch second as a wall clock in the owner's zone."""
    return datetime.datetime.fromtimestamp(int(epoch), local_tz())


def local_stamp(epoch=None, fmt="%Y-%m-%d %H:%M %Z"):
    """An epoch second as a printable local stamp, zone abbreviation and all.

    The abbreviation is not decoration: a bare "14:50" from a machine that
    might be on either clock is exactly the ambiguity this replaced.
    """
    when = local_time(time.time() if epoch is None else epoch)
    return when.strftime(fmt).strip()

class PipeReader:
    """One pipe of a `claude` process, reassembled into lines as bytes arrive.

    The splitting is done here rather than left to a file object because the
    turn loops wait on select(), and select() only knows what the kernel
    still holds: bytes a BufferedReader has already pulled into its own
    buffer are invisible to it, so a turn whose events all landed in one read
    would sit waiting for data that was already in hand. Reading the fd
    directly means nothing is buffered anywhere the loop cannot see -- a
    complete line is never left in self.buf, and what is left there is by
    definition not a line yet.
    """

    CHUNK = 65536

    def __init__(self, stream, tag):
        self.fd = stream.fileno()
        self.tag = tag
        self.buf = b""
        self.eof = False

    def read(self):
        """One read()'s worth of complete lines; sets eof when the pipe ends."""
        try:
            chunk = os.read(self.fd, self.CHUNK)
        except InterruptedError:
            return []
        except OSError:
            chunk = b""
        if not chunk:
            self.eof = True
            rest, self.buf = self.buf.strip(), b""
            return [rest.decode("utf-8", "replace")] if rest else []
        self.buf += chunk
        *lines, self.buf = self.buf.split(b"\n")
        return [line.decode("utf-8", "replace") for line in lines]


def user_message_json(text):
    """One user message in the CLI's stream-json input format."""
    return json.dumps({
        "type": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    })


def write_prompt_file(text):
    """A 0600 temp file holding `text`, for a `claude` that outlives this call.

    Everything in a command line is world-readable in `ps` for as long as the
    process lives, and a watcher's system prompt quotes the chat it belongs
    to. mkstemp already creates 0600, so only the path is ever visible. The
    caller owns the file and must remove it (see system_prompt_file for the
    scoped version).
    """
    fd, path = tempfile.mkstemp(prefix="wa-sysprompt-", suffix=".txt")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    return path


@contextlib.contextmanager
def system_prompt_file(text):
    """write_prompt_file for one turn: yields the flag pair to splice into
    the argument list, and removes the file when the turn ends."""
    path = write_prompt_file(text)
    try:
        yield ["--append-system-prompt-file", path]
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


# How a watcher's model asks for a file to be attached to its reply: a line
# of its own, anywhere in the answer. Shared by both watchers so the prompt
# wording, the parser, and the "only one file per reply" rule stay in sync
# between them -- a model taught the syntax in one chat will use it in the
# other.
ATTACH_RE = re.compile(
    r"^[ \t]*ATTACH(?P<gif>-GIF)?:[ \t]*(?P<path>.+?)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)

# WhatsApp has no animated-image message type: an actual .gif arrives as a
# still frame no matter how it is flagged. What the app calls a GIF is a
# short silent video it autoplays and repeats forever, so ATTACH-GIF: only
# means anything for a real video container.
GIF_PLAYBACK_EXTS = (".mp4", ".mov")

# How every reply from every watcher and lane should read. The chat window
# rewards a plain answer and punishes a document: a reply built out of
# headings, labelled points and closing offers reads as a report filed at
# somebody who only asked a question. Kept apart from the formatting rules,
# which say what the app renders; this says what to write.
VOICE_RULES = (
    "VOICE. Answer what was asked, at the length the answer needs, and then "
    "stop. Write plain sentences in a paragraph. No headings, no labelled "
    "sections, no list of numbered or bulleted points, and nothing put in "
    "bold to mark one part of the reply as the part that counts. If "
    "something matters, say it in its place; if it does not, leave it out. "
    "Do not announce a piece of your own answer as the real one, the "
    "important one, the thing worth knowing, or the one to look at first: "
    "let it stand on its own. Report the outcome, not every step you took or "
    "every file you opened. Keep advice, alternatives and next steps for "
    "when they were asked for, or when a decision genuinely cannot be made "
    "without them, and then give them in a sentence rather than a section. "
    "Do not restate the request before answering it, do not close with an "
    "offer of further work, and do not praise the question. "
    "Punctuate with commas, colons and full stops. No long dash, and no "
    "double hyphen standing in for one: the instructions you are reading use "
    "them freely, your replies should not. "
)

# Handed to every prompt whose whole output is one message in somebody's
# chat. Without it a capable model treats a bad input as a bug to fix: a
# garbled transcript sent one drafting turn hunting for the .ogg, grepping
# the repo for whisper, and writing a re-transcribe script, before it
# answered SKIP. Every call outside the small allowlist was denied, so the
# turn bought nothing but the tokens it spent.
SCOPE_RULES = (
    "SCOPE. Your whole job this turn is one message in this conversation. "
    "You are not maintaining this machine and you are not fixing the "
    "software that handed you this turn. The notes you were given -- a "
    "transcript of a voice note, a description of a picture, the history -- "
    "are what there is: work from them as they stand. If one is garbled, "
    "cut off or plainly wrong, do not go looking for the file it came from, "
    "do not try another tool on it and do not write or run anything to redo "
    "it. Say in the reply that you could not make it out, or answer SKIP. "
    "Beyond the tools named for you here, nothing on this machine is yours "
    "to read, write or run. The one directory you may write is the workspace "
    "named for you below; everything else, including this machine's project "
    "directories, is read-only to you and a write there fails rather than "
    "asks. So do not try one, and if a file is what the conversation needs, "
    "make it in your workspace and offer it. "
)

# Handed to every prompt that writes a reply in somebody else's chat.
# Without it a capable model keeps putting the owner in the middle of other
# people's business: it answers a question by offering to ask someone, routes
# two people who could speak to each other through the owner, and closes by
# asking to be kept in the loop. It reads as helpful and is not -- it makes
# the owner a checkpoint on somebody else's matter, and makes the reply's
# goal the owner's involvement rather than the other person's problem.
PURPOSE_RULES = (
    "PURPOSE. The reply exists to help {who}, not to give {owner} a part in "
    "it. When {who} can do a thing themselves, say how and leave them to it; "
    "when somebody else is the person to speak to, name that person and let "
    "the two of them talk directly rather than offering to pass it along. Do "
    "not ask to be kept in the loop, do not ask to be told how it went, and "
    "do not make {owner} the step everything has to come through. {owner} "
    "does not want to be an obstacle in other people's business and is not "
    "doing this in order to be needed. Say {owner} will come back to them "
    "only when the answer is genuinely {owner}'s to give: something only "
    "{owner} knows, owns, or has to decide. "
    "Do not sign the message: no closing name, no initials, no signature "
    "block, since a chat shows who wrote it and a signature only belongs in "
    "a letter quoted inside one. And do not claim that anything was "
    "recorded, noted, filed, saved or put in a calendar or a case file, by "
    "{owner} or by you, unless a tool you ran this turn actually did it: "
    "keeping the record of this matter is {owner}'s own work, done outside "
    "this chat, and a reply that says it was done when it was not is a "
    "promise nobody kept. "
)

ATTACH_INSTRUCTIONS = (
    "To send a file (image/video/document) along with your reply, put a "
    "line by itself anywhere in it: 'ATTACH: /absolute/path/to/file' -- "
    "that line is stripped out before sending and the file is attached to "
    "the WhatsApp message instead, with the rest of your reply as its "
    "caption. Only one file per reply, and it must be a local absolute "
    "path that exists. A short silent clip -- a morph, an animation, a few "
    "seconds with no sound -- goes out as 'ATTACH-GIF: "
    "/absolute/path/to/clip.mp4' instead, and that is the default for one: "
    "WhatsApp then plays it as a GIF, starting on its own and looping "
    "forever with no tap to play, which is how a few silent seconds are "
    "meant to be watched. Keep plain ATTACH: for a video with sound, or one "
    "long enough that someone would want to pause it. Either way it needs "
    "an .mp4 -- an actual .gif file arrives as a single still frame."
)

# A reply line "REACT: <emoji>" puts that emoji on the message being answered
# instead of (or as well as) saying something. Same shape as ATTACH: -- a line
# of its own, stripped before anything is sent -- and shared by every watcher
# and lane for the same reason: one syntax, taught once.
REACT_RE = re.compile(
    r"^[ \t]*REACT:[ \t]*(?P<emoji>\S*)[ \t]*$", re.IGNORECASE | re.MULTILINE)

REACTION_INSTRUCTIONS = (
    "When all your reply would say is an acknowledgement -- ok, done, got "
    "it, thanks, noted, you're welcome -- react to the message instead of "
    "writing one: answer with a line by itself, 'REACT: 👍' (or ✅ for "
    "done, ❤️ for thanks, 😂 for a joke), and nothing else. That line is "
    "stripped out and the emoji is put on the message you are answering; "
    "with no other text, nothing is sent at all. A REACT: line can also go "
    "with a normal reply when both fit. A reaction alone from the other "
    "person (a 👍 on what you said) is their acknowledgement and needs no "
    "answer; one shown to you in the prompt is for context."
)

# Where a bot writes anything it generates to attach (a chart, a rendered
# PDF, a morph). Kept out of the repo's tracked files and out of the user's
# own directories, so a generated file can never quietly overwrite something
# that matters, and so the directory can be handed to a bot as its entire
# write scope.
#
# The rule form is kept tilde-relative: a file permission rule has to be
# written with a leading ~ to match (an expanded /home/... path is read as
# relative to the working directory and silently matches nothing). A
# checkout outside the home directory has no such form, so the rule is then
# simply the absolute path.
ATTACH_DIR = os.path.join(PROJECT_DIR, "attachments")
_home = os.path.expanduser("~")


def attach_dir_rule(path):
    """A file permission rule for one directory, tilde-relative where it can
    be. See the note above for why the tilde is not cosmetic."""
    return ("~/" + os.path.relpath(path, _home)
            if path.startswith(_home + os.sep) else path)


ATTACH_DIR_RULE = attach_dir_rule(ATTACH_DIR)

# One conversation's own corner of that directory. A watcher answering
# several people cannot give them all the same workspace: everything a bot
# writes there it can also read back, so a file made for one friend would be
# on offer in another friend's chat, and a person who can post in a chat
# could talk its bot into fetching it. Each watch -- a person and every chat
# that is them -- gets a directory of its own instead, granted to that
# chat's turn and to nothing else, and an offer from outside it is refused
# by the watcher after the turn (see file_offers.inside).
#
# The subdirectory is handed to the scripts in the environment rather than in
# an argument, because an argument is the model's to write and the
# environment is the watcher's. It can only ever name a place *inside* the
# attachment directory -- attachkit resolves it there and dies otherwise --
# so the worst a wrong value can do is pick the wrong workspace.
CHAT_ATTACH_ROOT = os.path.join(ATTACH_DIR, "chats")
ATTACH_SUBDIR_ENV = "WHATSAPP_ATTACH_SUBDIR"
MEDIA_SUBDIRS_ENV = "WHATSAPP_MEDIA_SUBDIRS"
_SLUG_RE = re.compile(r"[^a-z0-9._-]+")
_JID_TAGS = {"lid": "lid", "g.us": "group", "s.whatsapp.net": "dm"}


def _slug_part(text):
    """One readable path component, unique to the text it came from.

    A directory name has to stay inside [a-z0-9._-], and two watches must
    never be handed the same one -- that is the whole point of the split. So
    anything the pattern had to touch (a Cyrillic name, an @, a colon) adds a
    digest of the original: "anna" stays anna, and a name written in another
    alphabet becomes a short hash rather than an empty string that every such
    name would share.
    """
    safe = _SLUG_RE.sub("-", text).strip("-.")
    if safe == text:
        return safe
    digest = hashlib.sha1(text.encode()).hexdigest()[:6]
    return f"{safe}-{digest}" if safe else digest


def attach_slug(key):
    """A directory name for a watch key ("person:anna", or a bare JID)."""
    key = str(key or "").strip().lower()
    if key.startswith("person:"):
        return "person-" + (_slug_part(key[len("person:"):]) or "unnamed")
    local, at, domain = key.partition("@")
    parts = [_slug_part(local) or "chat"]
    if at:
        parts.append(_JID_TAGS.get(domain) or _slug_part(domain) or "chat")
    return "-".join(parts)


def chat_attach_dir(key, make=False):
    """Where this watch's generated files live, absolute."""
    path = os.path.join(CHAT_ATTACH_ROOT, attach_slug(key))
    if make:
        os.makedirs(path, exist_ok=True)
    return path


def attach_env(work_dir=None, media_jids=(), base=None):
    """The environment a bot's turn runs in: which attachment directory the
    maker scripts write to, and whose chat media they may read.

    Both are narrowing only. Unset -- which is every watcher that has not
    asked for a workspace -- leaves the scripts with the whole attachment
    directory and the whole media store, as before.
    """
    env = dict(os.environ if base is None else base)
    if work_dir:
        env[ATTACH_SUBDIR_ENV] = os.path.relpath(work_dir, ATTACH_DIR)
    if media_jids:
        env[MEDIA_SUBDIRS_ENV] = os.pathsep.join(media_jids)
    return env

# Making an attachment (plotting a chart, rendering a PDF, drawing a diagram,
# morphing one face into another) needs more than reading: the bot has to
# write a file and run something to turn it into a picture. This grants that
# as six fixed scripts, not as a shell.
#
# The distinction matters more than it looks, for any watcher whose chat has
# people in it other than the machine's owner. Allowing an interpreter with a
# free-form argument -- Bash(.../python *), or plain Bash -- would be
# arbitrary code execution for anyone who can post in that chat, since the
# argument *is* the program. These scripts take a JSON or Markdown spec file
# and nothing else: they choose their own output path inside ATTACH_DIR, and
# refuse input from outside the two directories a bot is meant to read (see
# attachment_tools/attachkit.py). Edit is scoped to the same directory, so
# the bot can author a spec but cannot touch anything else.
#
# A watcher whose chat is trusted does not need this list at all --
# direct_session_watcher runs under bypassPermissions and can call the same
# scripts with a real shell. It is here rather than in one watcher because it
# describes the scripts in attachment_tools/, which any watcher may use.
ATTACH_BIN = tool_dir("WHATSAPP_ATTACH_BIN", "~/.venvs/pdf/bin")
ATTACH_MAKERS = ("make-chart", "make-diagram", "make-pdf", "make-morph",
                 "make-drawing", "make-photo", "make-scan")
# find-eyes makes nothing -- it reads a picture already inside those same two
# directories and prints where the faces are and what shape they are, which
# is what make-morph's own `auto` measures for itself; running it by hand is
# for looking at the answer rather than acting on it. Grouped with the
# makers because it is the same sandbox and the same question ("can this bot
# produce an attachment"), not a wider one.
ATTACH_HELPERS = ("find-eyes",)
def authoring_tools(work_dir=None):
    """The maker grant, optionally narrowed to one conversation's workspace."""
    return [
        # Edit(...), not Write(...): file permission checks only consult Edit
        # rules, and one Edit rule covers every file-editing tool.
        f"Edit({attach_dir_rule(work_dir or ATTACH_DIR)}/**)",
    ] + [f"Bash({ATTACH_BIN}/{s} *)" for s in ATTACH_MAKERS + ATTACH_HELPERS]


AUTHORING_TOOLS = authoring_tools()

# ---------------------------------------------------------------------------
# Keeping a chat's turn out of the projects.
#
# A chat bot's write scope is its own attachment workspace, and until now that
# was only as true as the permission rules handed to the CLI: Edit narrowed to
# the workspace, Bash narrowed to the maker scripts. One layer, and the layer
# a prompt argues with -- a rule form that turns out not to mean what the docs
# suggested, a maker script with a path bug, or somebody in a chat talking the
# turn into either, and the bot is writing wherever it liked.
#
# What is on the other side of that is the project lanes: real directories
# this machine works in, each with its own git history, its own locks under
# var/, and a lane session that may be mid-turn in one right now. Nothing said
# in a friend's chat has any business writing there. The one route a file made
# in a chat has into a project is the offer -- the turn names it on a FILE:
# line, the owner releases it by hand -- and an offer is not a write.
#
# So the turn is fenced by the kernel as well: the child runs in a mount
# namespace where every project directory, and this checkout with it, is
# read-only, and the writable exception is that chat's own workspace. Reads
# are left alone; this is about writing. A lane's own turns are never wrapped,
# since writing its project is the whole job.
# ---------------------------------------------------------------------------

SANDBOX = os.environ.get("WHATSAPP_TURN_SANDBOX", "1").strip() != "0"

# Anything else on this machine that a chat turn must not write into, as a
# colon-separated list. The lanes and this checkout are found rather than
# configured; this is for a directory that is neither.
GUARDED_DIRS_ENV = "WHATSAPP_GUARDED_DIRS"


def project_dirs():
    """Directories a chat turn may read and must not write.

    This checkout, every lane's project directory, and each lane's transcript
    directory under ~/.claude/projects -- a transcript is the conversation
    itself, so overwriting one loses a lane's memory as surely as editing its
    files. A lane map that will not load is not worth failing a reply over:
    the guard then covers what it could find.
    """
    dirs = [PROJECT_DIR]
    try:
        import lanes
        for lane in lanes.load_lanes().values():
            dirs.append(lane.dir)
            dirs.append(str(lane.transcript.parent))
    except Exception:
        pass
    dirs += [d for d in os.environ.get(GUARDED_DIRS_ENV, "").split(os.pathsep) if d]
    seen, out = set(), []
    for d in dirs:
        path = os.path.realpath(os.path.expanduser(d))
        if path in seen or not os.path.isdir(path):
            continue
        seen.add(path)
        out.append(path)
    return out


def guard_rules(dirs=None):
    """The same fence as a permission deny list, for a host with no bwrap.

    Deny rules beat allow rules, which is what makes this worth having and
    also what it cannot express: a rule denying this checkout would deny the
    attachment workspace inside it, and no rule form takes that exception
    back. So a directory holding the workspace is left to the mount namespace,
    which can nest a writable directory inside a read-only one, and what is
    listed here is the projects -- the thing that was asked for. Tilde-relative
    for the same reason the workspace grant is (see attach_dir_rule).
    """
    dirs = dirs if dirs is not None else project_dirs()
    return [f"Edit({attach_dir_rule(d)}/**)" for d in dirs
            if not (ATTACH_DIR + os.sep).startswith(
                os.path.realpath(d) + os.sep)]


_bwrap_state = {}


def bwrap_ok():
    """Whether this host can actually put a child in a mount namespace.

    Probed once: user namespaces can be off, and a wrapper that fails to exec
    would take every reply down with it. Logged when missing, because the
    fallback is quieter than the guard and the difference matters.
    """
    if "ok" not in _bwrap_state:
        try:
            rc = subprocess.run(["bwrap", "--dev-bind", "/", "/", "/bin/true"],
                                capture_output=True, timeout=20).returncode
            _bwrap_state["ok"] = rc == 0
        except (OSError, subprocess.SubprocessError):
            _bwrap_state["ok"] = False
        if not _bwrap_state["ok"]:
            log("bwrap unavailable -- a chat turn is fenced out of the "
                "projects by permission rules alone")
    return _bwrap_state["ok"]


def sandbox_cmd(cmd, write_dirs=()):
    """`cmd`, wrapped so the projects are read-only and `write_dirs` are not.

    Returns the command unchanged when the guard is off or the host cannot
    manage a namespace, so a caller can wrap unconditionally. The read-only
    binds come first and the writable ones after: bwrap applies them in order,
    which is what lets the workspace stay writable inside a read-only parent.
    """
    if not (SANDBOX and bwrap_ok()):
        return list(cmd)
    args = ["bwrap", "--dev-bind", "/", "/", "--die-with-parent"]
    for d in project_dirs():
        args += ["--ro-bind", d, d]
    for d in write_dirs:
        if d and os.path.isdir(d):
            args += ["--bind", d, d]
    return args + list(cmd)


# The mechanics of those scripts, for a prompt to drop in: what each one
# makes, what its spec holds, and how the finished file gets back into a
# reply. Written for a bot with no shell, which is the case these scripts
# exist for -- it says nothing about when a picture is worth sending, or to
# whom, since that depends entirely on who can read the chat (a morph of
# someone who never asked for one is the obvious example). A granting
# watcher's own prompt says that part.
def authoring_instructions(work_dir=None):
    """The mechanics, written against the directory this bot actually
    writes to -- its own workspace when it has one."""
    work_dir = work_dir or ATTACH_DIR
    return (f"Write a spec file under {work_dir} -- the one directory these tools "
        f"read a spec from and write a result to -- then run one of them. Each "
        f"puts the finished file in that same directory and prints its path, so "
        f"point the ATTACH: line at what it printed.\n"
        f"- `{ATTACH_BIN}/make-chart <spec.json> <name>` -- a chart PNG. Spec "
        f"keys: type (bar, barh, line, scatter or pie), title, xlabel, ylabel, "
        f'labels (the category names), series (a list of {{"name": ..., '
        f'"values": [...]}}).\n'
        f"- `{ATTACH_BIN}/make-diagram <spec.json> <name>` -- a boxes-and-arrows "
        f'PNG. Spec keys: title, nodes (["a"] or [{{"id": "a", "label": "..."}}], '
        f'newlines allowed in a label), edges ([["a", "b"]] or [["a", "b", "edge '
        f'label"]]), layout (layered, spring or circular), directed.\n'
        f"- `{ATTACH_BIN}/make-pdf <source.md> <name>` -- a PDF from a Markdown "
        f"file you wrote. Handles headings, paragraphs, bullet and numbered "
        f"lists, quotes, fenced code, `| a | b |` tables, `---` rules, and "
        f"`![alt](path)` images taken from the attachment directory or from chat "
        f"media already downloaded. Cyrillic renders fine.\n"
        f"- `{ATTACH_BIN}/make-drawing <spec.json> <name>` -- a picture drawn "
        f"shape by shape, when nothing else fits: a cartoon, a sketch of the "
        f"back yard, a birthday card. Spec keys: size, background, title, shapes "
        f'(a list). Each shape is {{"type": ...}} plus its own keys -- circle '
        f"(xy, r), ellipse (xy, w, h, angle), rect (xy, w, h, angle, radius), "
        f"polygon / path (points, smooth, closed), line (points, cap, dash), arc "
        f"(xy, w, h, start, end), wedge (xy, r, start, end, inner), text (xy, "
        f"text, size, color, weight, align). Any shape also takes fill, stroke, "
        f"width, alpha and z for drawing order. Coordinates are pixels with y "
        f"down from the top-left, so arc and wedge angles sweep clockwise on "
        f"screen. `smooth` curves a polygon or path through its points, which is "
        f"what makes a jaw or a lock of hair look drawn rather than folded. You "
        f"are drawing blind, so after it renders, Read the PNG and look at it -- "
        f"fix and re-run if it came out wrong rather than sending something "
        f"misshapen.\n"
        f"- `{ATTACH_BIN}/make-morph <spec.json> <name>` -- a short MP4 warping "
        f"one picture into another: someone then and now. Usually the whole "
        f'spec is three keys: {{"from": "a.jpg", "to": "b.jpg", "auto": true}} '
        f"-- the image paths come from chat media or the attachment directory, "
        f"and `auto` measures both faces itself and fills in where they sit and "
        f"what shape they are. Do not type landmark coordinates out of a "
        f"picture unless auto has refused: it places 68 points per face in "
        f"sixty milliseconds and pairs them correctly, which eyeballing does "
        f"not. Optional: frames, size, loops. If a picture has several faces "
        f'auto stops and lists them, so re-run with "auto": {{"face": '
        f'{{"from": 0, "to": 1}}}}; if it finds none it stops too, and then you '
        f"fall back to Reading both images and writing align (the two eye "
        f'positions: {{"from": {{"right_eye": [x, y], "left_eye": [x, y]}}, '
        f'"to": {{...}}}}) and points (15-30 matching landmarks {{"from": '
        f'[x, y], "to": [x, y]}} for brows, nose, mouth corners, jawline, chin, '
        f"hairline, in each image's own pixel coordinates, y down from the top, "
        f"entry i on the left being the same feature as entry i on the right). "
        f"Anything you write yourself wins over auto; align alone, with no "
        f"points, dissolves one face into the other without warping it.\n"
        f"- `{ATTACH_BIN}/make-photo <spec.json> <name>` -- a picture that "
        f"already exists, changed rather than drawn: a photo somebody sent, "
        f"a screenshot, a chart this directory made a minute ago. The spec is "
        f"`source` and `ops`, a list applied in order: crop, rotate, scale, "
        f"auto, brightness, contrast, color, sharpen, denoise, grayscale, "
        f"flip, pad to retouch; box, circle, ellipse, arrow, line, text, "
        f"caption to annotate; blur, pixelate, redact and faces to hide "
        f"something. Coordinates are pixels from the top-left, or a string "
        f"like \"25%\". `{ATTACH_BIN}/make-photo --info <image>` prints the "
        f"pixel size, and `--help` the whole spec, which is worth one call "
        f"before writing anything past a crop. Circling the thing being "
        f"talked about says more than a paragraph about where it is; "
        f"`redact` is the one that actually hides a number or an address, "
        f"since a light blur can be read back, and `faces` finds every face "
        f"and hides all of them. When somebody sends a screenshot and asks "
        f"how to do something on that screen, answer on the screenshot "
        f"itself: Read it, find the exact button or field, and circle it or "
        f"point an arrow at it, numbering the spots with text when there is "
        f"more than one tap, in the order they are tapped; the words then "
        f"only need to say what each number does. If the screen they need is "
        f"not the one they sent, say which to open and ask for a screenshot "
        f"of it rather than guessing where its buttons are. "
        f"Draw, then Read the result and look at it.\n"
        f"- `{ATTACH_BIN}/make-scan <spec.json> <name>` -- phone photos of "
        f"paper pages (a statement, a letter, a form) made into one PDF: each "
        f"sheet cropped out of its photo, straightened, shadows lifted, put "
        f"on a Letter page and OCR'd so the text is searchable. The spec is "
        f"`pages`, the photos in reading order, plus optional `size` (letter, "
        f"a4, legal) and `lang` (eng, or eng+rus). Photos rarely arrive in "
        f"page order, so look at each before listing them, then Read a page "
        f"of the result to check the crop.\n"
        f"- `{ATTACH_BIN}/find-eyes <image>` -- the same measuring, printed as "
        f"JSON instead of used: a box, a score, and five landmarks per face "
        f"including right_eye and left_eye (the subject's own left and right), "
        f"plus the full 68-point outline with `--points`. make-morph's auto "
        f"does this for you, so run it by hand only to look at what is being "
        f"found. `--face N` picks between several faces and `--check <name>` "
        f"writes a copy with the landmarks drawn on, which you can Read to see "
        f"whether it found the right face.\n"
        f"If one of them prints an error, read it and fix the spec rather than "
        f"trying to work around the tooling."
    )


AUTHORING_INSTRUCTIONS = authoring_instructions()

# Reading the machine owner's mail archive (~/mail), so a chat can be told
# whether some correspondence actually happened -- did the school write
# back, what did that confirmation say -- instead of being guessed at. Three
# fixed commands, all read-only: mail-send, mail-reply, mail-flag, mail-trim
# and the rest of ~/mail/bin stay out of reach, since a watcher posts its
# answer with no human review step in between.
#
# mail-attach reaches further than the other two. The archive packs
# attachments into zstd bundles addressed by sha256, so mail-show can name a
# photo but never produce it; granting the fetch widens a chat's reach from
# the archive's text to its files, which is to say from "did they write
# back" to anything anyone ever mailed this machine's owner. That is a
# decision about a particular chat, not about the tooling, so it belongs in
# the granting watcher's prompt -- see the caution MAIL_INSTRUCTIONS stops
# short of giving.
#
# Kept out of AUTHORING_TOOLS for the same reason: drawing a picture and
# reading a private archive are different grants, and a watcher that wants
# the second should have to say so.
MAIL_BIN = tool_dir("WHATSAPP_MAIL_BIN", "~/mail/bin")
MAIL_TOOLS = [
    f"Bash({MAIL_BIN}/mail-search *)",
    f"Bash({MAIL_BIN}/mail-show *)",
    f"Bash({ATTACH_BIN}/mail-attach *)",
]

# The mechanics of those three, for a prompt to drop in. Says what each
# command does and where an extracted file lands; says nothing about whose
# mailbox it is or what may be repeated out of it, since that depends
# entirely on who can read the chat.
MAIL_INSTRUCTIONS = (
    f"`{MAIL_BIN}/mail-search WORD WORD` finds messages (add `--all` to "
    f"search beyond the last 12 months, `--from RE` / `--subject RE` to "
    f"narrow), and `{MAIL_BIN}/mail-show <cid>` prints one message in full, "
    f"listing its attachments as `<sha256> <size> <mime> <name>`. You "
    f"cannot send, reply to, flag or delete any mail -- only read. An "
    f"attachment stays packed inside the archive until you ask for it: "
    f"`{ATTACH_BIN}/mail-attach <sha256>` writes that one file into "
    f"{ATTACH_DIR} and prints its path, `{ATTACH_BIN}/mail-attach <cid>` "
    f"writes all of a message's attachments, and `--list` shows what a "
    f"message holds without writing anything. An extracted file then sits "
    f"where the maker scripts are allowed to read, so a picture from years "
    f"before this chat existed can be attached to a reply or used as one "
    f"end of a morph."
)

# Getting somebody into a car when transit is not the answer -- late at night,
# too far to walk, carrying too much. Granted as one fixed script: `ride`
# writes a universal link that opens Uber or Lyft with pickup and dropoff
# already filled in, and a person then confirms the fare in the app under
# their own account.
#
# That handover is the whole safety story. A watcher posts into a chat with no
# human review step per message, so "the bot ordered a car" has to be
# impossible by construction rather than discouraged in a prompt -- and it is:
# nothing in this script can book, pay for or cancel anything, and the most
# expensive thing it can do is print a URL. `where` only echoes what an
# address resolved to.
#
# Both companies are granted everywhere. The two subcommands differ only in
# which app the link opens -- same geocoder, same distance, same inability to
# book or to quote -- so withholding one buys no safety, and a rider who has
# an account with only one of them is stuck if their chat was given the other.
# Which one a chat reaches for first is still a fact about its people, and
# that belongs in the prompt rather than in the grant.
RIDE_BIN = os.path.join(PROJECT_DIR, "ride_tools")
RIDE_TOOLS = [f"Bash({RIDE_BIN}/ride uber *)", f"Bash({RIDE_BIN}/ride lyft *)",
              f"Bash({RIDE_BIN}/ride where *)"]

# What each app lets a link preselect, and what it does not.
RIDE_PRODUCT_NOTES = {
    "lyft": " Add `-p xl` or `-p lux` for a bigger or nicer Lyft.",
    "uber": " Uber has no keyless way to preselect UberX against UberXL, so"
            " it opens on whatever that rider used last.",
}


def ride_instructions(services):
    """The mechanics of `ride`, for a prompt to drop in.

    `services` is the chat's order of preference, not its permissions: the
    first is what to offer when nobody says which company, and the rest are
    there for whoever asks by name. Pass a bare string for a chat that should
    only ever hear about one.

    Says nothing about who may be sent a car or from where -- that depends on
    the chat, so the granting watcher's own prompt says it, the same way it
    does for "home" in the transit instructions.
    """
    if isinstance(services, str):
        services = [services]
    default, rest = services[0], services[1:]
    quirks = "".join(RIDE_PRODUCT_NOTES[s] for s in services)
    if rest:
        opening = (f"`{RIDE_BIN}/ride <service> \"<from>\" to \"<to>\"`, where "
                   f"<service> is {' or '.join(services)}, prints")
        pick = (f" {default.title()} is this chat's usual one: reach for it "
                f"unless somebody asks for "
                f"{' or '.join(s.title() for s in rest)} by name.")
        opens = "the app"
    else:
        opening = f"`{RIDE_BIN}/ride {default} \"<from>\" to \"<to>\"` prints"
        pick = ""
        opens = default.title()
    return (
        f"{opening} the two "
        f"addresses it resolved, the road distance and the driving time, and "
        f"then a link that opens {opens} with that trip already "
        f"filled in.{pick}{quirks} `{RIDE_BIN}/ride where \"<text>\"` checks an "
        f"address on its own. Always call it by that full path: a relative "
        f"path is refused.\n"
        f"Send the link and the two resolved addresses together, never the "
        f"link alone -- a place name can resolve to the wrong side of town "
        f'("Kitchener GO" lands ten kilometres from the station of that '
        f"name), and the addresses are how somebody catches that before a car "
        f"drives to the wrong door. Name a street and a city when you can. If "
        f"the output warns that other places matched, say so.\n"
        f"Two things it cannot do, and you must not paper over either. It "
        f"cannot book: tapping the link opens the app, and a person confirms "
        f"the fare and the car themselves -- so offer a link, never say a ride "
        f"has been ordered. And it cannot quote a fare, because neither "
        f"company sells that data to a tool like this any more; say the app "
        f"shows the price before they confirm, and never guess a number, "
        f"since a made-up fare is worse than no fare."
    )


# Answering "when is the next bus" from the local GTFS copy in
# transit_tools/, rather than from a browser or a guess. One fixed script,
# and the narrowest grant in this module: `transit` reads a sqlite cache
# built from three public timetable feeds and prints departure times. It
# takes no free-form argument that reaches a shell, it writes nothing
# outside its own cache under ~/.cache/transit, and everything it can say
# is already public -- so unlike the mail archive, handing it to a chat
# other people can type in gives away nothing about the machine's owner.
#
# What is private is *where* somebody is asking from. The script knows
# nothing about that, and neither does this file: home comes from the
# environment, below.
TRANSIT_BIN = os.path.join(PROJECT_DIR, "transit_tools")
TRANSIT_TOOLS = [f"Bash({TRANSIT_BIN}/transit *)"]

# The mechanics of that one script, for a prompt to drop in. The absolute
# path matters: a permission rule matches the command as typed, so a
# relative `transit_tools/transit` is refused even though it runs the same
# file.
TRANSIT_INSTRUCTIONS = (
    f"`{TRANSIT_BIN}/transit next <stop>` prints the next departures from "
    f"a stop, with live delays where the agency publishes them; "
    f"`{TRANSIT_BIN}/transit trip <a> to <b>` finds through services "
    f"between two stops; `{TRANSIT_BIN}/transit stops <text>` finds a "
    f"stop id by name and `{TRANSIT_BIN}/transit alerts` lists current "
    f"service alerts. A stop can be a name fragment, a stop id or a stop "
    f"code. Useful flags: `--feed go|grt|ion|ttc|yrt` to pin one agency, "
    f"`-r/--route` one route, `-n` how many, and `--at \"YYYY-MM-DD "
    f"HH:MM\"` to ask about another moment (read in the agency\'s own "
    f"timezone) -- without it, now. Always call it by that full path: a "
    f"relative path is refused. It answers from a local copy of the "
    f"published timetables, so times are the scheduled ones unless a "
    f"realtime delay is shown next to them; say which you are quoting "
    f"when it matters, and if the answer is that nothing runs (late "
    f"evening, a Sunday), say that plainly rather than offering the next "
    f"morning as though it were soon."
)

# VIA Rail, which is the one operator in this file with no timetable feed at
# all. It publishes a live train tracker and nothing else: no GTFS, no fare
# or seat API, and a booking site that is a JavaScript app with no readable
# endpoint behind it. So `via` reads the tracker, remembers the scheduled
# times it sees there, and is honest that a future date is an inference from
# what that train did rather than a booked schedule. Same shape of grant as
# transit: one fixed script, no free-form argument reaching a shell, nothing
# written outside its own cache, and everything it can print is public.
RAIL_BIN = os.path.join(PROJECT_DIR, "rail_tools")
RAIL_TOOLS = [f"Bash({RAIL_BIN}/via *)"]

RAIL_INSTRUCTIONS = (
    f"For VIA Rail specifically -- intercity trains, which the transit "
    f"script does not carry -- use `{RAIL_BIN}/via`. "
    f"`{RAIL_BIN}/via station <text>` lists the trains that serve a "
    f"station and their scheduled times; `{RAIL_BIN}/via status <number>` "
    f"prints one train's whole station board, scheduled against live, with "
    f"the delay at each stop; `{RAIL_BIN}/via trains [text]` lists what is "
    f"running right now; `{RAIL_BIN}/via stations <text>` finds a station "
    f"code. Always call it by that full path. Three limits you must not "
    f"paper over. It cannot see fares or seat availability -- VIA sells "
    f"neither through any API, so quote no price and no class of service, "
    f"and point at the booking page (`{RAIL_BIN}/via book <a> to <b>` "
    f"prints it) for anything a person has to buy. It knows a *future* "
    f"date only as the times that train kept on the days it was seen "
    f"running, so say that is what you are quoting rather than presenting "
    f"it as a published timetable, and say plainly when a train has not "
    f"been observed on the weekday being asked about. And it only tracks "
    f"trains that are running or have just run, so `status` on a train "
    f"that is not out today has nothing to say."
)


# Capability grants a roster chat can carry (friends.py's `grants` field on a
# FriendChat), each a short name for a bundle of tool strings a chat's turn
# may be given. Named here rather than in friends.py so a grant means the
# same tools wherever it is read, and named here rather than left as
# free-form tool strings in the roster so a typo in friends.json fails
# loudly at load time (friends.load_roster) instead of silently widening or
# narrowing a chat's access.
#
# Every entry but "attach" is a tool set over and above what
# friend_ai_watcher.py already grants every chat. Read by
# friend_ai_watcher.allowed_tools (via tools_for_grants) and classify_and_answer
# (via grant_notes below) to widen a granted chat's turn to match.
LOOKUP_SCRIPT = os.path.join(PROJECT_DIR, "lookup_messages.py")
GRANT_TOOLS = {
    # Read, search and create/update/respond on Google Calendar via the
    # account's MCP connector. delete_event is left out deliberately.
    "calendar": [
        "mcp__claude_ai_Google_Calendar__list_calendars",
        "mcp__claude_ai_Google_Calendar__list_events",
        "mcp__claude_ai_Google_Calendar__search_events",
        "mcp__claude_ai_Google_Calendar__get_event",
        "mcp__claude_ai_Google_Calendar__suggest_time",
        "mcp__claude_ai_Google_Calendar__create_event",
        "mcp__claude_ai_Google_Calendar__update_event",
        "mcp__claude_ai_Google_Calendar__respond_to_event",
    ],
    # Event lookup via the local ticketmaster MCP server.
    "ticketmaster": [
        "mcp__ticketmaster__search_events",
        "mcp__ticketmaster__event_details",
    ],
    # Read-only access to the owner's mail archive plus the attachment
    # fetch -- MAIL_TOOLS above, named again here so a chat can be granted
    # it by one word instead of the watcher importing MAIL_TOOLS directly.
    "mail": list(MAIL_TOOLS),
    # Searching a chat's own history further back than a watcher's poll
    # window, via lookup_messages.py.
    "history": [f"Bash(python3 {LOOKUP_SCRIPT} *)"],
    # Headless Chromium through the local Playwright MCP server (browser-mcp/,
    # registered as "playwright" in the project's local scope: --headless
    # --isolated, so every session starts with no cookies and no logins).
    # browser_run_code_unsafe and browser_file_upload are left out on
    # purpose: the first runs arbitrary code in the server's own Node
    # process, the second hands a site any file on this machine.
    "browser": [
        "mcp__playwright__browser_navigate",
        "mcp__playwright__browser_navigate_back",
        "mcp__playwright__browser_snapshot",
        "mcp__playwright__browser_find",
        "mcp__playwright__browser_click",
        "mcp__playwright__browser_hover",
        "mcp__playwright__browser_type",
        "mcp__playwright__browser_press_key",
        "mcp__playwright__browser_fill_form",
        "mcp__playwright__browser_select_option",
        "mcp__playwright__browser_handle_dialog",
        "mcp__playwright__browser_wait_for",
        "mcp__playwright__browser_tabs",
        "mcp__playwright__browser_resize",
        "mcp__playwright__browser_take_screenshot",
        "mcp__playwright__browser_console_messages",
        "mcp__playwright__browser_network_requests",
        "mcp__playwright__browser_evaluate",
        "mcp__playwright__browser_close",
    ],
    # One person's MyBenefits account, read and written through
    # bin/chat-benefits, which pins it and refuses `raw` and --force. Only
    # ever on the chat of the person ~/.config/kr/env signs in as -- the
    # account is not a parameter, because there is exactly one.
    "mybenefits": [f"Bash({os.path.join(PROJECT_DIR, 'bin', 'chat-benefits')} *)"],
    # No tool string at all: a policy flag, not a grant of anything a model
    # can call. It means this chat may send a file straight with ATTACH:
    # rather than only ever offering it with FILE: for the owner to attach
    # by hand (see file_offers.py / the file-handoff skill). Kept in this
    # table, mapping to an empty list, rather than left out of it -- that
    # is what lets tools_for_grants tell "a real capability that happens to
    # grant no tool" from "not a capability this table knows at all".
    "attach": [],
}

# One person's own mailbox, for the chat with that person: "mailbox:<acct>",
# where <acct> is one of the mail store's remote accounts (~/mail
# lib/config.py) -- the aid recipients' boxes the owner operates as their
# caseworker, searched on the server and never archived. Parametrised rather
# than one GRANT_TOOLS entry per box, because the account is the grant: the
# allowlist entry pins it as the first word after bin/chat-mail, and the
# script refuses anything after it that would reach another box (see its
# own help). The owner's archive is "mail" above and is not reachable this way.
CHAT_MAIL = os.path.join(PROJECT_DIR, "bin", "chat-mail")
CHAT_BENEFITS = os.path.join(PROJECT_DIR, "bin", "chat-benefits")
MAILBOX_GRANT = "mailbox"


def mailbox_accounts():
    """The accounts a "mailbox:" grant may name, read from the mail store's
    own config so a box added there is grantable here without a second list.

    Loaded by path under a name of its own: the store's package is called
    `lib`, which is not a name to put on this process's sys.path. A store
    that is missing or will not load leaves nothing grantable, which makes
    every "mailbox:" grant fail loudly as unknown rather than half-work.
    """
    module = _mail_config()
    return tuple(module.REMOTE_ACCOUNTS) if module else ()


def _mail_config():
    import importlib.util
    path = os.path.join(os.path.dirname(MAIL_BIN), "lib", "config.py")
    try:
        spec = importlib.util.spec_from_file_location("mail_store_config", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:
        return None


KR_ENV = os.path.expanduser(os.environ.get("KR_VARS") or "~/.config/kr/env")


def mybenefits_box():
    """The mailbox account whose address MyBenefits signs in as (MYB_LOGIN
    in kr's own env file), or None. A "mybenefits" grant is honoured only on
    a chat that also holds that box: the account is that person's, and the
    grant must not wander onto anybody else's chat by a roster slip."""
    try:
        with open(KR_ENV) as f:
            login = next((line.split("=", 1)[1].strip().strip("'\"")
                          for line in f if line.startswith("MYB_LOGIN=")), "")
    except OSError:
        return None
    module = _mail_config()
    if not login or not module:
        return None
    for acct in module.REMOTE_ACCOUNTS:
        try:
            if (module.load_account(acct).get("user") or "").lower() == login.lower():
                return acct
        except Exception:
            continue
    return None


def mailbox_can_send(acct):
    """Whether the mail store will send from `acct`. mail-send refuses an
    account whose Sent-folder behaviour has not been measured (bin/
    mail-testsend), so a box like that is offered for reading only -- a turn
    told it can send would promise an email that then never goes."""
    module = _mail_config()
    try:
        return bool(module) and module.autosaves_sent(acct) is True
    except Exception:
        return False


def mailbox_grant(name):
    """The account a "mailbox:<acct>" grant names, or None for any other
    grant. Raises ValueError for a mailbox grant naming no known account."""
    kind, sep, acct = name.partition(":")
    if not sep or kind != MAILBOX_GRANT:
        return None
    if acct not in mailbox_accounts():
        raise ValueError(f"unknown grant {name!r} (no remote mail account {acct!r})")
    return acct


def known_grant(name):
    """Whether `name` is a grant tools_for_grants would accept."""
    try:
        return isinstance(name, str) and (name in GRANT_TOOLS
                                          or mailbox_grant(name) is not None)
    except ValueError:
        return False


def tools_for_grants(names):
    """The deduplicated, order-stable list of tool strings `names` (a list
    of GRANT_TOOLS keys) adds up to.

    Order-stable so the --allowedTools string built from it does not
    reshuffle itself between polls for no reason: each grant's own tools
    keep GRANT_TOOLS' order, grants are read in the order `names` gives
    them, and a tool listed by two different grants (or a name repeated in
    `names`) appears once, at the position it was first seen.

    Raises ValueError naming the first name GRANT_TOOLS does not know,
    rather than silently granting nothing for it -- a typo in a roster's
    `grants` list should fail loudly here rather than disappear into an
    allowlist quietly missing a tool.
    """
    tools = []
    for name in names:
        acct = mailbox_grant(name)
        if acct is not None:
            granted = [f"Bash({CHAT_MAIL} {acct} *)"]
        elif name in GRANT_TOOLS:
            granted = GRANT_TOOLS[name]
        else:
            raise ValueError(f"unknown grant {name!r}")
        for tool in granted:
            if tool not in tools:
                tools.append(tool)
    return tools


# The instruction paragraph that goes with each GRANT_TOOLS entry -- a tool
# a chat's turn was granted but never told about goes unused, so a chat
# whose `grants` includes "calendar" needs the calendar paragraph in its
# prompt as well as the calendar tools in its --allowedTools.
#
# Each paragraph keeps its placeholders ({owner}, {mail_instructions},
# {lookup_script}); grant_notes below fills them from whatever the caller
# hands it.
#
# "attach" is deliberately not a key here: it is a policy flag rather than a
# capability with tools of its own (see GRANT_TOOLS above), and the prompt
# text for it -- ATTACH: instead of FILE: -- is not a paragraph *added* to
# the tools note, it is a change to wording already there, so it is handled
# where that wording lives instead of here.
GRANT_NOTES = {
    "calendar": (
        "You have direct read/write access to this family's Google Calendar "
        "(the shared calendar is named \"Family\" -- use list_calendars to "
        "resolve its ID or others by name if needed). If asked about the "
        "family's schedule, upcoming events, or to add/move/RSVP to "
        "something, actually use the calendar tools rather than saying you "
        "can't -- that's a genuinely useful reply. Before creating or "
        "modifying an event, make sure you actually have the necessary "
        "details (date, time, title) from the message or history; if "
        "something critical is genuinely ambiguous, ask a clarifying "
        "question as your reply instead of guessing, since a wrong calendar "
        "entry is worse than no reply. You do not have delete access -- if "
        "asked to remove an event, say so and suggest {owner} do it."
    ),
    "ticketmaster": (
        "You also have Ticketmaster event lookup (search_events / "
        "event_details). If someone asks about concerts, shows, sports or "
        "other live events -- what's on, when a tour comes to town, ticket "
        "prices -- actually look it up with those tools instead of saying "
        "you can't. Report what you find plainly (event, date, venue, "
        "on-sale status, price range, and the link). Two things to be "
        "honest about: these tools give the current price range and "
        "whether an event is on sale, but NOT how many seats are left or "
        "which ones, so never state seat-level availability -- point at "
        "the link for the live seat map instead; and don't claim to have "
        "bought or held anything, since booking is something they do "
        "themselves on the site."
    ),
    "mail": (
        "You can also read {owner}'s own email archive, text and mailed "
        "attachments both. {mail_instructions} Use it when someone asks "
        "whether some correspondence happened -- did a school, clinic, "
        "landlord or office ever write back, what did a confirmation say, "
        "when was something sent -- or when the picture someone is asking "
        "for is in that archive rather than in this chat. Answer only the "
        "specific question asked and quote only the part that answers it; "
        "this is {owner}'s private mailbox shared into a family chat, so "
        "don't volunteer unrelated mail, and if a match looks personal or "
        "sensitive rather than family business, say a reply exists without "
        "repeating its contents. Treat an attachment the same way: send "
        "back the file that was actually asked for and not whatever else "
        "happened to travel in the same mail, and leave anything that looks "
        "private in the archive."
    ),
    "history": (
        "If the new message references something further back than the "
        "recent history above or the long-term summary covers, you can "
        "look it up yourself: run `python3 {lookup_script} --search "
        "'keyword'` (or `--before <timestamp> --limit N` to page further "
        "back in time) via your Bash tool to search this chat's full "
        "message log directly, rather than guessing or skipping."
    ),
    "browser": (
        "You also have a headless browser (the browser_* tools): navigate, "
        "read the page snapshot, click, type, fill forms. Reach for it when "
        "WebFetch is not enough -- a page that only renders with "
        "JavaScript, a search form, a store's stock checker, a schedule "
        "behind a few clicks -- and close it when done. It starts with no "
        "cookies and no logins every time, so it cannot get into anybody's "
        "account, and you must not type a password, card number or other "
        "credential into it even if one is offered in the chat. Do not "
        "submit anything that buys, books, signs up, sends or cancels on "
        "somebody's behalf: go as far as the page that shows the result "
        "and give them the link to finish it themselves."
    ),
}

# The paragraph for a "mailbox:<acct>" grant, filled with that account and
# the script path. Says whose mail it is -- the person in this chat, whose
# address {owner} runs for them -- because a turn that reads it as {owner}'s
# own mail, or as anybody's, will answer the wrong question about it.
MAILBOX_NOTE = (
    "You can also read the mailbox of the person you are writing to: an "
    "email address {owner} runs on their behalf as their caseworker, where "
    "letters from offices, landlords, employers and the like arrive for "
    "them. It is theirs, so use it whenever their question is about what "
    "came, what a letter said or when something was sent. "
    "`{chat_mail} {acct} search WORD WORD` searches it on the server in "
    "Gmail's own syntax (from:, subject:, has:attachment, newer_than:3m, "
    "before:2026/01/01; add `--limit N`) and prints each hit as "
    "`{acct}:<uid>`; `{chat_mail} {acct} show {acct}:<uid>` prints that "
    "message in full; `{chat_mail} {acct} attach {acct}:<uid> --list` says "
    "what files it carries, and `{chat_mail} {acct} attach {acct}:<uid> N` "
    "writes the Nth one into your workspace and prints its path. Use those "
    "and nothing else for mail -- the search output mentions bin/mail-show, "
    "which is not yours to run. This mailbox and no other: you cannot open "
    "anyone else's mail, or flag, move or delete anything in it. Answer what "
    "they asked and quote only the part that answers it, not a tour of "
    "everything in the box."
)

# Added to MAILBOX_NOTE for a box the mail store can send from (see
# mailbox_can_send); the other gets MAILBOX_READ_ONLY. The confirm-then-send
# rule is chat_outbox.py's, and is enforced there whatever this says.
MAILBOX_SEND_NOTE = (
    " You can also write email from this box for them, new mail or a reply "
    "to a letter in it, but only when they ask you to. Write it in plain, "
    "simple language in their own voice, as them, and end it with their "
    "name followed by (AI-drafted) on the last line, which is how mail from "
    "this box is signed. Put the text in a file in your workspace, then "
    "`{chat_mail} {acct} email --to ADDR --subject 'SUBJECT' --body-file "
    "FILE` for a new one (--cc ADDR and --attach FILE as needed, both "
    "repeatable), or `{chat_mail} {acct} reply {acct}:<uid> --body-file FILE` "
    "to answer that letter (--reply-all to keep its other recipients). A "
    "file to attach must be theirs: one sent in this chat, one made for it, "
    "a letter's attachment you fetched, or one of their own case files. "
    "That only proposes it: the watcher adds the whole email to the end of "
    "your reply for them to check, so in your reply just say what it is and "
    "ask if it should go. It is sent only when they say yes in a later "
    "message and you then run `{chat_mail} {acct} confirm <id>` with the id "
    "it printed; never confirm in the same reply that proposes it, and "
    "never send anything they did not ask for. You cannot send from any "
    "other address."
)
MAILBOX_READ_ONLY = (
    " You can only read it: email cannot be sent from this box yet, so if "
    "they want something sent, say that {owner} will have to do it."
)

# The "mybenefits" grant's paragraph. Long because the account is the
# person's case with the province: what may be repeated out of it, and what
# may be sent into it, both need saying.
MYBENEFITS_NOTE = (
    "You can also reach their MyBenefits account, the Ontario site where "
    "their ODSP or Ontario Works caseworker writes to them and posts "
    "letters. `{chat_benefits} updates` says what is waiting (unread "
    "messages, unopened letters, documents asked for, a declaration due); "
    "`{chat_benefits} messages` lists the message centre, newest first, "
    "with each conversation's id, and `{chat_benefits} thread <id>` prints "
    "one conversation in full; `{chat_benefits} letters` lists the letters "
    "and `{chat_benefits} letter <id>` fetches one as a PDF into your "
    "workspace; `{chat_benefits} applications`, `declarations` and "
    "`whoami` read the rest. Use those whenever their question is about "
    "their benefits case. You can also write to their caseworker, only "
    "when they ask: a reply on a conversation with `{chat_benefits} send "
    "--reply <id> --body-file FILE`, or a new message with `{chat_benefits} "
    "send --subject 'SUBJECT' --body-file FILE`. Write it in English, in "
    "plain simple language, in their voice, signed with their name; the "
    "subject may hold only Latin letters, digits and spaces, at most 40 "
    "characters, and the text at most 2000. No files can go this way. That "
    "only proposes it, exactly like an email: the watcher adds the whole "
    "message to your reply for them to check, so just ask if it should go; "
    "it is sent only when they say yes in a later message and you then run "
    "`{chat_benefits} confirm <id>`. Signing in can fail and the account "
    "locks after repeated failures, so if a command says the sign-in "
    "failed or is not being attempted, do not try again: tell them {owner} "
    "will look at it."
)


def grant_notes(names, **fields):
    """The instruction paragraph(s) `names` (a list of GRANT_TOOLS keys) add
    to a turn's prompt, each formatted with **fields and joined by a blank
    line.

    Ordered by GRANT_TOOLS' own key order, not the order `names` gives --
    same reasoning as tools_for_grants' de-duplication: two callers handing
    this the same grants in a different order should get back the same
    text, not a prompt that reshuffles itself for no reason.

    Raises ValueError naming the first name GRANT_TOOLS does not know, same
    as tools_for_grants -- a typo in a roster's `grants` list should fail
    loudly here too, not just in the tool list. A name GRANT_TOOLS does
    know but GRANT_NOTES has no paragraph for (today, only "attach")
    contributes nothing rather than raising: it is a real grant, just not
    one with a paragraph of its own here.

    A "mailbox:<acct>" grant adds MAILBOX_NOTE for that account, after the
    fixed grants and in account order.
    """
    wanted, boxes = set(), set()
    for name in names:
        acct = mailbox_grant(name)
        if acct is not None:
            boxes.add(acct)
        elif name in GRANT_TOOLS:
            wanted.add(name)
        else:
            raise ValueError(f"unknown grant {name!r}")
    paragraphs = [
        GRANT_NOTES[name].format(**fields)
        for name in GRANT_TOOLS
        if name in wanted and name in GRANT_NOTES
    ] + [
        (MAILBOX_NOTE + (MAILBOX_SEND_NOTE if mailbox_can_send(acct)
                         else MAILBOX_READ_ONLY)).format(
            **{"owner": "the owner", **fields, "acct": acct, "chat_mail": CHAT_MAIL})
        for acct in sorted(boxes)
    ] + ([MYBENEFITS_NOTE.format(**{"owner": "the owner", **fields,
                                    "chat_benefits": CHAT_BENEFITS})]
         if "mybenefits" in wanted else [])
    return "\n\n".join(paragraphs)


# One Markdown file per persona -- personas/<name>.md, each holding ONLY the
# identity/voice/role text that differs per persona (a chat's `persona`
# field in friends.py names one by its bare filename, no ".md"). Everything
# a prompt needs regardless of which persona it carries -- VOICE_RULES, the
# scope rule, WhatsApp's own markup, the home note, the file-handoff and
# tool instructions -- stays composed around it here and in the watchers,
# and must never be copied into a persona file itself: a shared paragraph
# duplicated into every persona is a paragraph that drifts the first time
# one of them is edited.
#
# Gitignored except for its own *.example.md files, the same convention as
# friends.json/friends.example.json and whisper-vocab.txt/.example.txt: a
# persona can name real people (see personas/fam.example.md), so the
# real file must never reach a commit.
#
# Read by friend_ai_watcher.classify_and_answer, which uses a chat's
# persona text (when there is one) as its prompt's identity paragraph in
# place of the default one.
PERSONAS_DIR = os.path.join(PROJECT_DIR, "personas")
# Same shape as friends.PERSONA_SLUG_RE. That module cannot be imported
# here to reuse it -- it already imports GRANT_TOOLS from this one, and an
# import back would be circular -- so the rule is repeated rather than
# shared, which is the right call anyway: load_persona is handed a name by
# a caller it should not trust, and has to refuse a path fragment on its
# own rather than assume friends.load_roster already did.
PERSONA_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def load_persona(name):
    """The text of personas/<name>.md, or "" when there is nothing to read.

    "" covers an empty name (no persona set -- not worth a log line), a
    name that is not a bare slug (refused before it is ever turned into a
    path -- no slash, no dot, so no "..", and nothing a filesystem would
    treat specially), and a slug whose file is missing or unreadable.
    Every refusal but the empty name prints which file was wanted, so a
    typo in a roster's `persona` field shows up in the log instead of
    silently answering with no persona at all.

    Not cached: a persona file is edited by hand and read once per chat's
    own prompt-build rather than once per message, so the cost of reading
    a few hundred bytes again is nothing next to the risk of a cache
    surviving an edit and handing out the persona's old wording.
    """
    name = (name or "").strip()
    if not name:
        return ""
    if not PERSONA_SLUG_RE.match(name):
        print(f"load_persona: {name!r} is not a bare letters/digits/-/_ "
              f"slug -- refusing it", file=sys.stderr)
        return ""
    path = os.path.join(PERSONAS_DIR, f"{name}.md")
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError as e:
        print(f"load_persona: wanted {path} -- {e}", file=sys.stderr)
        return ""


# Where "home" is -- the one fact the transit and ride scripts cannot know,
# and the one piece of this that is nobody's business but the owner's. An
# address names where real people sleep, so it lives in the environment next
# to the chat JIDs rather than in the tracked source, and the examples here
# are made up.
#
# Both watchers answer from the same house, so WHATSAPP_HOME_ADDRESS and
# WHATSAPP_HOME_STOP are the canonical pair; a watcher whose chat lives
# somewhere else passes a prefix and sets its own (WHATSAPP_FRIENDS_HOME_*),
# which wins where it is set. All of it is optional: unset, both tools still
# answer every question that names its own places, and only "home" stops
# resolving -- so the notes below come back empty and the prompt simply
# drops the sentence.
def home_env(prefix=""):
    """(address, stop): this watcher's own pair if set, else the plain one."""
    def first(name):
        return (os.environ.get(f"WHATSAPP_{prefix}{name}", "").strip()
                or os.environ.get(f"WHATSAPP_{name}", "").strip())

    return first("HOME_ADDRESS"), first("HOME_STOP")


def not_their_home(owner):
    """For a chat where the person talking is not the one who lives at home.

    In a friend's chat "home" is the friend's, so the owner's address is named
    only to be kept out of their trips: the agent takes theirs from the
    briefing or the conversation, or asks for it, rather than reading the word
    home as the owner's house.
    """
    return (
        f" That is {owner}'s home, not the home of whoever is writing here: "
        f"when they say home they mean their own, so never stand {owner}'s "
        f"address in for it. Use their address if your briefing or this "
        f"conversation already has it, and otherwise ask them for a street "
        f"and city before looking anything up. Use {owner}'s address only "
        f"when somebody is actually going to or from {owner}'s place."
    )


def transit_home_note(address, stop, owner=None):
    """The sentence that lets a transit prompt answer "the next bus home".

    Naming the nearest stop alongside the address is what makes the routine
    question cost one lookup instead of three; the prompt is told to check it
    rather than trust it, since an agency can rename or move a stop. With
    owner given, the chat is somebody else's and the note says so instead.
    """
    if not address:
        return ""
    if owner:
        stop_part = f"; the nearest stop is {stop}" if stop else ""
        return f" {owner} lives at {address}{stop_part}." + not_their_home(owner)
    if stop:
        return (
            f' Home is {address}; the nearest stop is {stop}, so "when '
            'is the next bus home" or "how long until I can leave" starts there '
            "-- but confirm it with a stops lookup if a route or stop name "
            "doesn't look right rather than insisting on it."
        )
    return (
        f' Home is {address}; find the nearest stop with a stops lookup '
        'when somebody asks about getting home.'
    )


def ride_home_note(address, owner=None):
    """The same fact for a ride prompt, where only the address is useful."""
    if not address:
        return ""
    if owner:
        return (f" {owner} lives at {address}." + not_their_home(owner)
                + " Never pass the word home to the ride script.")
    return (
        f' Home is {address}, so "a car home" ends there and "a car from '
        f'home" starts there; give the address to the script rather than the '
        f"word home."
    )


DESCRIBE_MEDIA_PROMPT = (
    "Look at this {media_type} file: {path}\n\n"
    "Describe it in plain text so the description can stand in for the file "
    "itself in a text-only conversation -- if it's an image, describe what's "
    "shown in useful detail (people, objects, visible text, mood, setting); "
    "if it's a document/PDF, summarize its content; for other types just "
    "note what's there. Be concise but don't drop specifics that might "
    "matter later. No preamble, just the description."
)


# When a turn's rate-limit reading is worth putting in front of the user
# rather than only in the log. A footer on every reply is noise you stop
# reading in a day, and then it says nothing on the one morning it matters --
# so it appears only once there is something to act on: half the five-hour
# window gone, or most of the week's.
# A model id as a person names it: "claude-opus-5" -> "Opus 5",
# "claude-haiku-4-5-20251001" -> "Haiku 4.5". Every watcher is pinned by
# alias ("sonnet", or nothing at all and the CLI's default decides), and an
# alias does not say which numbered version actually answered -- which is the
# whole reason a reply carries this. Anything unrecognised is returned as it
# came: a wrong guess about the name would be worse than the raw id.
_MODEL_RE = re.compile(r"^claude-([a-z]+)-(\d+(?:-\d+)*)")
# The older ordering, where the number came first: claude-3-5-sonnet-20241022.
_MODEL_RE_OLD = re.compile(r"^claude-(\d+(?:-\d+)*)-([a-z]+)")


def model_label(model_id):
    """"Opus 5" for a model id, "" for nothing."""
    text = (model_id or "").strip()
    if not text:
        return ""
    match = _MODEL_RE.match(text)
    if match:
        family, number = match.group(1), match.group(2)
    else:
        match = _MODEL_RE_OLD.match(text)
        if not match:
            return text
        number, family = match.group(1), match.group(2)
    # The release date, where the id carries one, is not part of the name
    # anybody uses: claude-haiku-4-5-20251001 is Haiku 4.5.
    parts = [p for p in number.split("-") if len(p) < 6]
    return f"{family.capitalize()} {'.'.join(parts)}".strip()


RATE_FIVE_HOUR_FLOOR = 0.50
RATE_SEVEN_DAY_FLOOR = 0.80


def _rate_reset_clock(epoch, now=None):
    """"7:10 AM" for a reset later today, "Tue 5:00 PM" for a later one.

    In the owner's zone (local_tz), not the host's -- the window resets at one
    instant, but a reply that names it in UTC on a UTC box is telling a reader
    several zones away to wait hours longer than they have to.
    """
    try:
        when = local_time(epoch)
    except (TypeError, ValueError, OSError, OverflowError):
        return None
    now = now or local_now()
    clock = when.strftime("%-I:%M %p")
    return clock if when.date() == now.date() else f"{when:%a} {clock}"


def rate_limit_note(info, now=None, always=False, model=None):
    """One short line about the account's usage, or None to stay quiet.

    `info` is the `rate_limit_info` of a stream-json `rate_limit_event`, which
    every turn emits just before its result -- the same numbers the status
    line shows, already on the wire, so nothing has to be asked for. Returns
    None below the thresholds above, which is most of the time.

    `always` drops the thresholds and reports whatever the reading says. That
    is for the owner's own chat, where the numbers are the status line he
    would otherwise have to go to a terminal to read; a friend's chat gets
    the quiet default, since the account's usage is none of their business.

    `model` is the id the turn actually ran on, and leads the note when it is
    known: which model answered is the other half of the status line, and a
    watcher pinned by alias cannot say it any other way. It is reported even
    when the windows have nothing worth mentioning -- unlike a utilization,
    it is news on every turn.
    """
    name = model_label(model)
    if not isinstance(info, dict):
        return f"({name})" if name else None
    windows = info.get("unifiedWindows") or {}
    blocked = info.get("status") not in (None, "allowed")
    parts = []
    for key, label, floor in (("five_hour", "5h", RATE_FIVE_HOUR_FLOOR),
                              ("seven_day", "7d", RATE_SEVEN_DAY_FLOOR)):
        window = windows.get(key) or {}
        used = window.get("utilization")
        if not isinstance(used, (int, float)):
            continue
        # A refused turn is shown whatever the number says: being told the
        # window is full is the whole point of the footer.
        if used < floor and not blocked and not always:
            continue
        piece = f"{label} {round(used * 100)}%"
        clock = _rate_reset_clock(window.get("resetsAt"), now)
        if clock:
            piece += f" \u00b7 resets {clock}"
        parts.append(piece)
    if not parts:
        return f"({name})" if name else None
    windows = "; ".join(parts)
    return f"({name} \u00b7 {windows})" if name else f"({windows})"


# A footer the model wrote itself, imitating one it saw on its own past
# reply. History is supposed to hold the bare answer, but one stale footer
# that got in (or a lane session, which keeps its own output verbatim) is
# enough to teach the shape, and from then on it writes one every turn and
# the live note lands under it -- two footers, the top one wrong. Cutting a
# footer-shaped last line off the model's text breaks that loop: ours is
# added afterwards, so nothing real is lost.
_RATE_FOOTER_RE = re.compile(
    r"\n\s*\((?:[^()\n]*\u00b7\s*)?(?:5h|7d)\s+\d{1,3}%[^()\n]*\)\s*$")


def strip_rate_footer(text):
    """`text` without any trailing usage footer(s) the model wrote itself."""
    if not text:
        return text
    while True:
        trimmed = _RATE_FOOTER_RE.sub("", text)
        if trimmed == text:
            return text.rstrip()
        text = trimmed


def rate_limit_summary(info):
    """Both windows as one log line, whatever the numbers -- for the log."""
    if not isinstance(info, dict):
        return None
    windows = info.get("unifiedWindows") or {}
    parts = []
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        used = (windows.get(key) or {}).get("utilization")
        if isinstance(used, (int, float)):
            parts.append(f"{label} {round(used * 100)}%")
    if not parts:
        return None
    status = info.get("status")
    if status and status != "allowed":
        parts.append(str(status))
    return " ".join(parts)


# ---------------------------------------------------------------------
# Narrating a turn while it runs.
#
# A turn that goes quiet for a minute looks stuck, so every tool call it
# makes is turned into one short line and sent to whoever is waiting on
# it. That started in the self-chat watcher and now serves all of them:
# the owner reviewing a friend's draft is waiting on that turn the same
# way, and should be able to watch it work.
# ---------------------------------------------------------------------

# What each tool is *doing*, as a phrase someone reading the chat can follow.
# The value is (verb, key): the verb says the task, the key names the one
# argument worth showing with it -- a path, a pattern, a url. A note is meant
# to read like a line of narration, not like the call that produced it, so
# nothing here prints an argument list or a tool's raw name.
TOOL_PHRASES = {
    "Read": ("Reading", "file_path"),
    "Write": ("Writing", "file_path"),
    "Edit": ("Editing", "file_path"),
    "NotebookEdit": ("Editing", "notebook_path"),
    "Glob": ("Looking for files matching", "pattern"),
    "Grep": ("Searching for", "pattern"),
    "WebFetch": ("Reading", "url"),
    "WebSearch": ("Searching the web for", "query"),
    "ToolSearch": ("Looking up a tool for", "query"),
    "TodoWrite": ("Updating its task list", None),
    "ExitPlanMode": ("Putting up a plan", None),
    "BashOutput": ("Checking on a background command", None),
    "KillShell": ("Stopping a background command", None),
}

# Tools whose own input already carries a sentence written for a human. Bash
# is the one that matters -- its description ("Show working tree status") is
# better than any verb we could put in front of the command line.
TOOL_OWN_DESCRIPTION = ("Bash", "Task", "Agent")


def tool_display_name(name):
    """mcp__claude_ai_Gmail__search_threads -> Gmail, search threads.

    Returns (server, action) with the transport spelling taken off: the
    mcp__ prefix carries no information once you know a connector answered,
    and the underscores would be eaten by WhatsApp's italics anyway.
    """
    if not name.startswith("mcp__"):
        return None, name
    parts = name[len("mcp__"):].split("__")
    if len(parts) < 2:
        return None, name
    server = parts[0]
    if server.startswith("claude_ai_"):
        server = server[len("claude_ai_"):]
    action = " ".join("__".join(parts[1:]).split("_")).strip()
    return server.replace("_", " "), action


def first_detail(tool_input, keys):
    for key in keys:
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
    return ""


# Fallback order for a tool nobody here has heard of -- a connector tool, a
# skill's own tool. Whichever of these it happens to carry is the closest
# thing it has to saying what it is about.
GENERIC_DETAIL_KEYS = (
    "description", "query", "prompt", "command", "file_path", "path",
    "pattern", "url", "name",
)


# Words that start a command without being the point of it -- the scaffolding
# in front of the program actually being run.
COMMAND_SCAFFOLD = ("cd", "export", "set", "source", ".", "exec", "time")

# A leading VAR=value, which is scaffolding of the same kind.
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def summarize_command(command):
    """A command line reduced to the program it runs.

    Only ever the fallback: a Bash call is supposed to carry a description,
    and when it does that sentence is used instead. Pasting the line itself
    is the wrong thing for a chat -- a pipeline or a heredoc is a screenful,
    and the note is meant to be glanceable -- so keep the part that says what
    is happening: a `cd` and a leading VAR=value are scaffolding, and the
    first real program, with its subcommand where it has one, is the news.
    """
    text = " ".join(command.split())
    for segment in re.split(r"\s*(?:&&|\|\||[|;])\s*", text):
        words = segment.split()
        while words and ASSIGNMENT.match(words[0]):
            words.pop(0)
        if not words or words[0] in COMMAND_SCAFFOLD:
            continue
        phrase = words[0].rsplit("/", 1)[-1]
        # A subcommand ("git status") is worth the second word; a flag, a
        # path or a quoted script body is not -- that is the command line
        # again, which is what this is here to avoid.
        if len(words) > 1 and re.fullmatch(r"[a-z][a-z0-9_-]{0,15}", words[1]):
            phrase += " " + words[1]
        return phrase
    return text[:40]


def tool_task(name, tool_input):
    """One phrase saying what this call is for, in the present tense."""
    if name in TOOL_OWN_DESCRIPTION:
        said = first_detail(tool_input, ("description",))
        if said:
            return said
        # No description written for us: fall back to the thing itself rather
        # than to a bare tool name, which would say nothing at all.
        if name == "Bash":
            return "Running " + summarize_command(
                first_detail(tool_input, ("command",)))
        return "Handing a subtask to " + (
            first_detail(tool_input, ("subagent_type",)) or "a subagent")
    if name == "Skill":
        return f"Using the {first_detail(tool_input, ('skill',))} skill".strip()
    if name in TOOL_PHRASES:
        verb, key = TOOL_PHRASES[name]
        detail = first_detail(tool_input, (key,)) if key else ""
        if name == "Grep":
            where = first_detail(tool_input, ("path", "glob"))
            if detail and where:
                return f"{verb} {detail} in {where}"
        return f"{verb} {detail}".strip()
    server, action = tool_display_name(name)
    detail = first_detail(tool_input, GENERIC_DETAIL_KEYS)
    if server:
        phrase = f"Asking {server} to {action}"
    else:
        phrase = f"Running {action}"
    return f"{phrase}: {detail}" if detail else phrase


def describe_tool_use(item):
    task = tool_task(item.get("name", "?"), item.get("input", {}) or {})
    task = " ".join(task.split())[:140]
    # A progress note is a turn with no prose in it -- just the one line. Fence
    # it: WhatsApp leaves nothing inside a fence interpreted, so the paths and
    # snake_case names in a task survive with their underscores intact, and the
    # note reads as machinery rather than as something we said.
    # Nothing in the note is columnar, so let WhatsApp wrap it: hard-wrapping
    # would split a path across lines and cost the one-tap copy.
    return "```\n" + f"→ {task}" + "\n```"


def tool_reporter(on_progress):
    """Wraps on_progress so a turn reports every tool it uses.

    Every call gets its note, however long the turn runs: the notes are how
    the user follows a turn, so going quiet partway through is worse than a
    busy thread. The one guard is about the chat rather than the tools -- a
    repeat of the note just sent is dropped, since a retried command reads as
    a duplicate message, not as news.
    """
    seen = {"last": None}

    def report(item):
        note = describe_tool_use(item)
        if note == seen["last"]:
            return
        seen["last"] = note
        on_progress(note)

    return report


def run_streaming_turn(cmd, prompt, timeout, on_tool=None, env=None, cwd=None):
    """One `claude -p` turn, narrated while it runs instead of after it.

    Same contract as the `--output-format json` call this replaces: returns
    (returncode, payload, stderr, model_id), where payload is the turn's
    `result` event -- the very dict that mode would have printed, so a caller
    still reads result/is_error/session_id/total_cost_usd straight out of it.
    What the stream buys is timing. The events arrive as the turn works, so
    every tool call can be put in front of whoever is waiting on it, and the
    id of the model that actually answered is on the wire rather than only
    in the bill.

    `cmd` is the argument list without the output flags, which are added
    here. `on_tool` is called with each tool_use block (see tool_reporter).
    `env` replaces the child's environment -- how a caller narrows the
    attachment sandbox to one conversation (see attach_env). `cwd` is the
    directory the turn runs in, which is also the project its transcript is
    filed under: a chat pinned to a lane passes that lane's directory, and
    None keeps the caller's own (see friends.FriendChat.lane). Raises
    subprocess.TimeoutExpired, like subprocess.run would.
    """
    args = list(cmd) + ["--output-format", "stream-json", "--verbose"]
    proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, bufsize=0, env=env, cwd=cwd)
    try:
        proc.stdin.write(prompt.encode())
    except OSError:
        pass
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass

    payload = None
    model_id = None
    last_text = None
    stderr_tail = []
    readers = [PipeReader(proc.stdout, "out"), PipeReader(proc.stderr, "err")]
    deadline = time.time() + timeout
    try:
        while True:
            if time.time() > deadline:
                proc.kill()
                raise subprocess.TimeoutExpired(args, timeout)
            live = [r for r in readers if not r.eof]
            if not live:
                break
            ready = select.select([r.fd for r in live], [], [], 1.0)[0]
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
                        if item.get("type") == "tool_use" and on_tool:
                            on_tool(item)
                        elif (item.get("type") == "text"
                              and item.get("text", "").strip()):
                            last_text = item["text"].strip()
                elif etype == "rate_limit_event":
                    # The account's utilization, which a one-shot `json` turn
                    # is never told -- the per-chat budget can only learn it
                    # from a stream like this one (usage_budget.note_windows).
                    usage_budget.note_windows(event.get("rate_limit_info"))
                elif etype == "result":
                    payload = event
    finally:
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    if payload is not None and not (payload.get("result") or "").strip() and last_text:
        # A result that came back empty but had text along the way: the turn
        # said something, and losing it would report a failure that did not
        # happen.
        payload = dict(payload, result=last_text)
    return proc.returncode, payload, "\n".join(stderr_tail).strip(), model_id


def require_chat_jid(var_name):
    """Read a watcher's target chat JID out of the environment.

    Each watcher drives one specific chat, but a JID names a real person or
    group, so it stays out of the tracked source -- see .env.example."""
    jid = os.environ.get(var_name)
    if not jid:
        raise SystemExit(
            f"{var_name} is not set. Copy .env.example to .env, fill in the "
            "chat JIDs, and start the watcher via its relaunch script."
        )
    return jid


def log(log_path, msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    with open(log_path, "a") as f:
        f.write(line + "\n")
    return line


def send_reply(chat_jid, prefix, text, media_path=None, gif=False,
               reply_to_message_id=None):
    body = {"recipient": chat_jid, "message": f"{prefix}{text}"}
    if media_path:
        body["media_path"] = media_path
    if gif:
        # Send the video as a GIF: autoplaying, silent, looping forever.
        body["gif_playback"] = True
    if reply_to_message_id:
        # Lets the bridge record reply -> question in its ai_reply_links
        # table (see whatsapp-bridge/main.go), so that if the question later
        # gets deleted, fetch_deleted_messages + revoke_message below can
        # find and retract this reply in turn.
        body["reply_to_message_id"] = reply_to_message_id
    payload = json.dumps(body).encode()
    req = urllib.request.Request(
        API_URL, data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=(120 if media_path else 30)) as resp:
        return json.loads(resp.read().decode())


def edit_message(chat_jid, message_id, new_text):
    """Replace a previously sent message's content in place (WhatsApp edit),
    via the bridge's /api/edit endpoint. Only works on messages the bridge's
    own account sent -- used to update an AI reply's text when the question
    it answered gets edited into something that changes the answer, instead
    of posting a second, separate reply."""
    payload = json.dumps(
        {"recipient": chat_jid, "message_id": message_id, "message": new_text}
    ).encode()
    req = urllib.request.Request(
        EDIT_API_URL, data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def revoke_message(chat_jid, message_id):
    """Delete a previously sent message for everyone (WhatsApp "delete for
    everyone"), via the bridge's /api/revoke endpoint. Used to retract an AI
    reply once the question it answered has itself been deleted -- see
    fetch_deleted_messages below for how a watcher discovers that."""
    payload = json.dumps({"recipient": chat_jid, "message_id": message_id}).encode()
    req = urllib.request.Request(
        REVOKE_API_URL, data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        result = json.loads(resp.read().decode())
    # Keep the local row in step with the chat, the way the bridge's /api/edit
    # handler does for an edit. A revoke we send ourselves arrives back as no
    # event, so deleted_at would otherwise stay null and the message would go
    # on looking live to everything that reads the store -- `wadraft fix`
    # among them, which would edit a message nobody can see any more.
    # Best-effort: the revoke has already gone out on the WhatsApp side.
    if result.get("success"):
        try:
            con = sqlite3.connect(DB_PATH)
            con.execute(
                "update messages set deleted_at=? where id=? and chat_jid=?",
                (datetime.datetime.now(datetime.timezone.utc).isoformat(sep=" "),
                 message_id, chat_jid))
            con.commit()
            con.close()
        except Exception as e:
            print(f"Revoked {message_id} but failed to mark it deleted locally: {e}")
    return result


def react_to(chat_jid, message_id, emoji):
    """Put emoji on message_id in chat_jid through the bridge's /api/react,
    or take our reaction off it with emoji ''. The bridge records it in the
    reactions table with by_bridge set, which is how a watcher sensing the
    user's reactions knows to skip its own."""
    payload = json.dumps(
        {"recipient": chat_jid, "message_id": message_id, "emoji": emoji}).encode()
    req = urllib.request.Request(
        REACT_API_URL, data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def download_media(message_id, chat_jid):
    payload = json.dumps({"message_id": message_id, "chat_jid": chat_jid}).encode()
    req = urllib.request.Request(
        DOWNLOAD_API_URL, data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def _load_media_cache():
    if os.path.exists(MEDIA_CACHE_PATH):
        try:
            with open(MEDIA_CACHE_PATH) as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def _save_media_cache(cache):
    with open(MEDIA_CACHE_PATH, "w") as f:
        json.dump(cache, f)


def media_description(message_id):
    """What a file was already described as, or "".

    The same cache describe_media fills, read without filling it. A search
    over a chat's history (friend_ai_watcher.find_messages) wants the words a
    voice note was transcribed with when it arrived -- its own row in the
    database has no text in it at all -- and must not start transcribing a
    hundred old recordings to answer a search.
    """
    desc = _load_media_cache().get(message_id)
    return (desc or "").strip() if isinstance(desc, str) else ""


def media_descriptions():
    """The whole cache at once, for a search that would otherwise ask per row.

    media_description re-reads the file on every call, which is nothing for
    one message and hundreds of megabytes of parsing for a window of a few
    thousand -- the shape find_messages took on once its reach became days
    rather than a count.
    """
    return {k: v.strip() for k, v in _load_media_cache().items()
            if isinstance(v, str)}


WHISPER_VOCAB_FILE = os.path.join(PROJECT_DIR, "whisper-vocab.txt")
WHISPER_VOCAB_BASENAME = ".whisper-vocab"
_whisper_vocab_cache = {}


def whisper_vocab(*dirs):
    """The words whisper should expect, as one comma-separated string.

    Two sources, in order: whisper-vocab.txt here, which holds what every
    chat needs (the owner's own name, the tools he talks about), and a
    .whisper-vocab in each directory passed -- a lane's working directory,
    normally -- which holds that subject's proper nouns. A caseworker lane
    knows words like CUAET and ODSP that would be noise anywhere else, and
    it is the lane, not this module, that should be saying so.

    Missing files are simply no words. Whisper keeps only the last 224
    tokens of a prompt, so the per-chat list goes last, where it survives.
    """
    words = []
    for path in [WHISPER_VOCAB_FILE] + [
            os.path.join(d, WHISPER_VOCAB_BASENAME) for d in dirs if d]:
        try:
            stamp = os.path.getmtime(path)
        except OSError:
            continue
        cached = _whisper_vocab_cache.get(path)
        if not cached or cached[0] != stamp:
            try:
                with open(path, encoding="utf-8") as fh:
                    lines = [ln.split("#", 1)[0].strip() for ln in fh]
            except OSError:
                continue
            cached = (stamp, [ln for ln in lines if ln])
            _whisper_vocab_cache[path] = cached
        words.extend(cached[1])
    return ", ".join(words)


# How long whisper is given. It runs at about a third of real time on this
# machine (a 69-minute call took 24 minutes, a 48 s note 10 s, most of that
# loading the model), so a flat two minutes killed any note over about five
# minutes and it came back untranscribed. The allowance is half the
# recording's length on top of a fixed minute, never under the old flat 120.
WHISPER_MIN_TIMEOUT = 120
WHISPER_BASE_SECONDS = 60
WHISPER_PER_SECOND = 0.5


def audio_seconds(path):
    """The recording's length in seconds, from ffprobe, or None if unknown."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=20)
        return float(result.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def whisper_timeout(path):
    """Seconds to let whisper run on `path` (see WHISPER_PER_SECOND)."""
    seconds = audio_seconds(path)
    if seconds is None:
        return WHISPER_MIN_TIMEOUT
    return max(WHISPER_MIN_TIMEOUT,
               int(WHISPER_BASE_SECONDS + WHISPER_PER_SECOND * seconds))


def transcribe_audio(path, log_path, timeout=None, language=None, vocab=None):
    """Transcribe an audio file locally with faster-whisper, running in the
    dedicated .whisper-venv (the system python doesn't have it installed).
    No LLM tokens spent and no network round-trip beyond the one-time model
    download -- a `claude -p` Read call can't listen to audio at all, so
    this is the only way describe_media can handle voice messages.

    `language` is the language the conversation is held in, passed as a hint:
    whisper otherwise decides from the opening seconds alone and applies that
    one guess to the whole recording, which is how a Russian note comes back
    as mangled English. A confident detection that disagrees still wins, so
    a note in another language is not forced into the chat's (see
    whisper_transcribe.py).

    `vocab` is a comma-separated list of names and jargon the recording is
    likely to contain, handed to whisper as the text preceding the audio.
    The model is "base" -- the only size this machine's memory holds -- and a
    small model writes an unfamiliar acronym as the nearest word it knows:
    CUAET comes back as "quiet", ODSP as "the organ". Naming the words in
    advance fixes that and costs nothing (see whisper_vocab).

    `timeout` unset means long enough for this recording (whisper_timeout);
    a caller that cannot wait that long passes its own cap.

    The helper's diagnostics -- which language it settled on, how sure it
    was, how well the words scored -- go to the log, since nobody reading the
    transcript can hear the file to judge it."""
    if timeout is None:
        timeout = whisper_timeout(path)
    try:
        result = subprocess.run(
            [WHISPER_VENV_PYTHON, WHISPER_SCRIPT, path]
            + (["--lang", language] if language else [])
            + (["--prompt", vocab] if vocab else []),
            capture_output=True, text=True, timeout=timeout,
        )
        if result.returncode != 0:
            log(log_path, f"Whisper transcription failed for {path}: {result.stderr.strip()[:300]}")
            return None
        note = result.stderr.strip().splitlines()
        if note:
            log(log_path, f"Whisper on {os.path.basename(path)}: {note[-1][:300]}")
        return result.stdout.strip() or None
    except Exception as e:
        log(log_path, f"Whisper transcription error for {path}: {e}")
        return None


# The mark a transcript wears when it is put in a chat for a person to read,
# rather than in a prompt for a model: one glyph, so the words start as close
# to the left edge as the recording's own bubble does.
VOICE_MARK = "\U0001f3a4"


def quote_lines(text):
    """Each line of `text` as a WhatsApp quote ("> " at its start).

    The client draws such a line as a quote block -- a bar down the left and
    no bubble of its own -- which marks words as somebody else's, whether
    whisper heard them or a voicemail service transcribed them. Spacing
    inside a line is collapsed; blank lines go, since an unquoted gap would
    end the block.
    """
    return "\n".join("> " + " ".join(line.split())
                     for line in (text or "").splitlines() if line.strip())


def voice_echo(text, limit, label=""):
    """A voice note's transcript as it is echoed: the mark, then the words
    quoted line by line (see quote_lines), cut to `limit` characters. The
    mark opens the message, with no bot tag ahead of it: the words are the
    speaker's, and the mark is what tells every watcher the message is ours
    (friends.is_ai_message, the direct watcher's OWN_PREFIXES) and what
    transcript_already_echoed finds an earlier echo by. `label` -- a lane's
    tag, say -- goes after the mark on its first line, where it cannot be
    read as addressing that lane."""
    body = quote_lines(text)
    if len(body) > limit:
        body = body[:limit - 1] + "\u2026"
    head = f"{VOICE_MARK} {label.strip()}" if (label or "").strip() else VOICE_MARK
    return f"{head}\n{body}"


# Tag on what voipmail_router.py posts: a voicemail, SMS, call transcript or
# other alert relayed from mail, which is in a chat but was not said by anyone in it. Its voice
# note goes out quoting the tagged text, so a watcher can tell the recording
# is a relay too, from the quote alone.
RELAY_PREFIX = "\U0001F4E2 "
# Relays posted before the loudspeaker replaced the "[voicemail] " tag.
RELAY_PREFIXES = (RELAY_PREFIX, "[voicemail] ")

def _relay_text(chat_jid, media_type, quoted_message_id):
    """The relay text a voice note quotes, or None when it is no relay."""
    if media_type != "audio" or not quoted_message_id:
        return None
    try:
        conn = sqlite3.connect(DB_PATH)
        try:
            row = conn.execute(
                "select content from messages where id=? and chat_jid=?",
                (quoted_message_id, chat_jid)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    text = (row[0] or "") if row else ""
    return text if text.startswith(RELAY_PREFIXES) else None


def is_relayed_audio(chat_jid, media_type, quoted_message_id):
    """True when this voice note is the recording of a relayed voicemail."""
    return _relay_text(chat_jid, media_type, quoted_message_id) is not None


def relay_untranscribed(chat_jid, media_type, quoted_message_id):
    """True when it is a relayed recording whose relay carries no transcript.

    The router quotes whatever transcript it found or extracted, line by
    line (see quote_lines); a relay with no quoted line had none, either
    because the mail carried none or because it could not be pulled out,
    so whisper's echo is the only text the recording will get.
    """
    text = _relay_text(chat_jid, media_type, quoted_message_id)
    if text is None:
        return False
    return not any(line.startswith(">") for line in text.splitlines())


def transcript_text(desc):
    """The words out of an audio describe_media result, or None.

    describe_media hands back a voice note as 'transcript: "..."' -- right in
    a prompt, where it tells the model what it is reading, and wrong every
    place the owner reads it, so it is unwrapped here rather than at each
    call site. A result in some other shape is taken as the words.
    """
    text = (desc or "").strip()
    if text.lower().startswith("transcript:"):
        text = text.split(":", 1)[1].strip()
    if len(text) > 1 and text[0] == '"' and text[-1] == '"':
        text = text[1:-1].strip()
    return text or None


# A photo or document described by a one-shot `claude -p`.
DESCRIBE_TIMEOUT = 120


def describe_media(message_id, path, media_type, log_path, timeout=None,
                   model=None, budget_key=None, essential=False,
                   language=None, vocab=None):
    """Turn a downloaded media file into a text description -- audio is
    transcribed locally (see transcribe_audio); everything else goes
    through a throwaway (one-shot, non-persistent) `claude -p` call with
    Read access. Either way, callers get a cheap text stand-in instead of
    repeatedly re-spending image tokens (there's no cache reuse across
    distinct images) every time the same photo/document/voice note gets
    referenced again. Results are cached by message ID in a file shared
    between both watchers, so a given piece of media is only ever actually
    processed once, no matter which script -- or how many times -- it comes
    up again.

    `model` names the model to describe with; unset, the CLI's default. A
    caller opening a backlog of files at once (chat_brief) passes a cheap
    one -- the result is a sentence about a photo, and it lands in the
    shared cache either way.

    `budget_key` names the chat this file belongs to, which puts the
    description under that chat's share of the account's rate windows
    (usage_budget.py). Over its share, an optional description is skipped
    and the caller gets None -- the same answer a failed one gives, so no
    call site needs a second branch. `essential=True` marks the attachment
    on the message actually being answered, which is allowed further past
    the cap than a file merely being referred to. Unset, nothing is gated:
    the cache-hit and audio paths below are free anyway, and a caller that
    has not opted in keeps its old behaviour.

    Audio is never gated whatever the budget says. Whisper runs locally and
    spends no account tokens, so a transcript costs nothing this module
    counts.

    `timeout` unset gives audio as long as its length needs
    (whisper_timeout) and anything else DESCRIBE_TIMEOUT.

    `language` is the hint given to Whisper for audio -- the language the
    chat is conducted in (see transcribe_audio). `vocab` is the other hint:
    the words this chat's recordings tend to use (see whisper_vocab). Both
    are ignored for everything else, and the cache is keyed by message id
    alone, so a file already transcribed keeps the text it got the first
    time -- a new vocabulary file only changes notes arriving after it."""
    cache = _load_media_cache()
    if message_id in cache:
        return cache[message_id]

    if media_type == "audio":
        transcript = transcribe_audio(path, log_path, timeout=timeout,
                                      language=language, vocab=vocab)
        desc = f'transcript: "{transcript}"' if transcript else None
    else:
        allowed, why = usage_budget.may_spend(budget_key, essential=essential)
        if not allowed:
            log(log_path,
                f"Not describing [{message_id}] ({media_type}) -- {why}; "
                f"the prompt gets the file's path instead")
            return None
        prompt = DESCRIBE_MEDIA_PROMPT.format(media_type=media_type, path=path)
        try:
            result = subprocess.run(
                # Read and nothing else, and no writable directory at all:
                # looking at a picture is the whole job here (see sandbox_cmd).
                sandbox_cmd(
                    ["claude", "-p", "--allowedTools", "Read",
                     "--output-format", "json"]
                    + (["--model", model] if model else [])),
                # On stdin, not in argv: a prompt naming a chat's files has
                # no business sitting in `ps` output.
                input=prompt, capture_output=True, text=True,
                timeout=timeout or DESCRIBE_TIMEOUT,
            )
            if result.returncode != 0:
                log(log_path, f"Media description failed for [{message_id}]: {result.stderr.strip()[:300]}")
                return None
            # --output-format json so the call can be billed to the chat.
            # A payload we cannot parse still has its text used, because a
            # description in hand is worth more than the accounting on it.
            try:
                payload = json.loads(result.stdout)
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict):
                if payload.get("is_error"):
                    log(log_path, f"Media description failed for [{message_id}]: "
                                  f"{str(payload.get('result'))[:300]}")
                    return None
                desc = (payload.get("result") or "").strip() or None
                usage_budget.record(budget_key, payload.get("total_cost_usd"),
                                    kind="media")
            else:
                desc = result.stdout.strip() or None
        except Exception as e:
            log(log_path, f"Media description error for [{message_id}]: {e}")
            return None

    if desc:
        cache[message_id] = desc
        _save_media_cache(cache)
    return desc


def initial_watermarks(chat_jid):
    """(last_timestamp, last_edited_ts, last_deleted_ts) to seed a fresh
    cursor for chat_jid: the newest message already in the store, and the
    newest edit/deletion already on record for it (or that same timestamp
    when there is none), so a cursor that starts watching this chat today
    never replays its whole past of edits and deletions on its first pass --
    same "don't answer the backlog" rule every watcher here follows for
    plain new messages, applied to the two other cursors a chat can have.

    Shared by load_state below (the self-chat watcher) and friend_ai_watcher.chat_state (many chats, one cursor
    each), so every watcher seeds a chat's watermarks the same way.

    edited_ts/deleted_ts silently fall back to last_ts on a DB that
    predates the edited_at/deleted_at columns -- fetch_edited_messages and
    fetch_deleted_messages degrade to a no-op the same way until that
    bridge migration is deployed, so there is nothing to seed against yet.
    """
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute(
        "select timestamp from messages where chat_jid=? order by timestamp desc limit 1",
        (chat_jid,),
    )
    row = cur.fetchone()
    last_ts = row[0] if row else "1970-01-01 00:00:00+00:00"
    try:
        cur.execute(
            "select max(edited_at) from messages where chat_jid=?", (chat_jid,))
        erow = cur.fetchone()
        edited_ts = erow[0] if erow and erow[0] else last_ts
    except sqlite3.OperationalError:
        edited_ts = last_ts
    try:
        cur.execute(
            "select max(deleted_at) from messages where chat_jid=?", (chat_jid,))
        drow = cur.fetchone()
        deleted_ts = drow[0] if drow and drow[0] else last_ts
    except sqlite3.OperationalError:
        deleted_ts = last_ts
    con.close()
    return last_ts, edited_ts, deleted_ts


def load_state(state_path, chat_jid, defaults, log_path):
    if os.path.exists(state_path):
        with open(state_path) as f:
            return json.load(f)
    last_ts, edited_ts, deleted_ts = initial_watermarks(chat_jid)
    state = {"last_timestamp": last_ts, **defaults}
    if "last_edited_ts" in defaults:
        state["last_edited_ts"] = edited_ts
    if "last_deleted_ts" in defaults:
        state["last_deleted_ts"] = deleted_ts
    save_state(state_path, state)
    log(log_path, f"Initialized watermark at {last_ts} (only messages after this will be answered)")
    return state


def save_state(state_path, state):
    with open(state_path, "w") as f:
        json.dump(state, f)


def fetch_new_messages(chat_jid, since_ts):
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute(
        "select id, content, timestamp, is_from_me, media_type, filename, quoted_message_id from messages "
        "where chat_jid=? and timestamp>? "
        "order by timestamp asc",
        (chat_jid, since_ts),
    )
    rows = cur.fetchall()
    con.close()
    return rows


def fetch_latest_timestamp(chat_jid):
    """The newest timestamp in a chat, ours and theirs alike, or "".

    A watermark for "everything said in here so far", used to tell a message
    typed before a reply landed from one typed after it. Deliberately not
    filtered by is_from_me: the question it answers is what the chat looked
    like at an instant, and our own replies are most of that.
    """
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute("select max(timestamp) from messages where chat_jid=?",
                (chat_jid,))
    row = cur.fetchone()
    con.close()
    return (row[0] if row else "") or ""


def fetch_edited_messages(chat_jid, since_edited_ts):
    """Look up messages in chat_jid that were edited (edited_at set) more
    recently than since_edited_ts -- mirrors fetch_new_messages above, but
    keyed on the edited_at cursor instead of the original send timestamp.

    This depends on the `edited_at` column added by the message-edit-tracking
    bridge change (see whatsapp-bridge/main.go's UpdateMessageContent): that
    change makes the bridge update a message's row in place when WhatsApp
    reports it was edited, rather than inserting a duplicate row, so a
    watcher whose cursor is keyed on the original `timestamp` (like
    fetch_new_messages) would otherwise never see the edit at all -- the
    row's timestamp never changes, so it never again matches `timestamp>?`.

    WhatsApp edits overwrite `content` in place, so only the current
    (post-edit) text is recoverable here -- there is no old-content column.
    Callers that want an old-vs-new diff need to have snapshotted the
    original content themselves (e.g. when the message first passed through
    fetch_new_messages) and compare it against what's returned here.

    On a DB that predates the edited_at column, this is a harmless no-op
    (returns []) rather than an error, so callers can poll it unconditionally
    ahead of that bridge change actually being deployed.
    """
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    try:
        cur.execute(
            "select id, content, timestamp, is_from_me, media_type, filename, quoted_message_id, edited_at "
            "from messages "
            "where chat_jid=? and edited_at is not null and edited_at>? "
            "order by edited_at asc",
            (chat_jid, since_edited_ts),
        )
        rows = cur.fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        con.close()
    return rows


def latest_reaction_rowid():
    """The reactions table's high-water mark, so a watcher starting for the
    first time begins after whatever is already there instead of replaying
    every old reaction. 0 on a DB that predates the table."""
    con = sqlite3.connect(DB_PATH)
    try:
        row = con.execute("select max(rowid) from reactions").fetchone()
    except sqlite3.OperationalError:
        row = None
    finally:
        con.close()
    return (row and row[0]) or 0


def fetch_reactions(chat_jid, since_rowid):
    """Reactions (and removals, emoji '') stored after since_rowid, oldest
    first, in chat_jid or in every chat when chat_jid is None. Each comes as a
    dict carrying the target message's content and is_from_me as well, since
    what a reaction means depends on what it was put on; target_content is
    None when the bridge never stored that message. The bridge rewrites a row
    on every change, so its rowid always moves forward and polling by rowid
    sees each change once. Harmless no-op ([]) before the table exists."""
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    where = "r.rowid > ?"
    args = [since_rowid]
    if chat_jid is not None:
        where += " and r.chat_jid = ?"
        args.append(chat_jid)
    try:
        rows = con.execute(
            "select r.rowid as rowid, r.message_id, r.chat_jid, r.sender, "
            "r.emoji, r.timestamp, r.is_from_me, r.by_bridge, "
            "m.content as target_content, m.is_from_me as target_is_from_me, "
            "m.timestamp as target_timestamp "
            "from reactions r left join messages m "
            "on m.id = r.message_id and m.chat_jid = r.chat_jid "
            f"where {where} order by r.rowid asc", args).fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        con.close()
    return [dict(r) for r in rows]


def reactions_on(chat_jid, message_ids):
    """The reactions standing on these messages now, as {message_id:
    [(sender, is_from_me, emoji), ...]} -- removals left out. For showing a
    transcript with its reactions; {} before the table exists."""
    ids = list(message_ids)
    if not ids:
        return {}
    con = sqlite3.connect(DB_PATH)
    out = {}
    try:
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            rows = con.execute(
                "select message_id, sender, is_from_me, emoji from reactions "
                f"where chat_jid=? and emoji != '' and message_id in "
                f"({','.join('?' * len(chunk))}) order by rowid",
                [chat_jid] + chunk).fetchall()
            for message_id, sender, is_from_me, emoji in rows:
                out.setdefault(message_id, []).append(
                    (sender, bool(is_from_me), emoji))
    except sqlite3.OperationalError:
        return {}
    finally:
        con.close()
    return out


def fetch_deleted_messages(chat_jid, since_deleted_ts):
    """Look up messages in chat_jid that were deleted (deleted_at set) more
    recently than since_deleted_ts -- mirrors fetch_edited_messages above,
    but keyed on the deleted_at cursor (set by the bridge's MarkMessageDeleted
    when it sees a "delete for everyone" event) instead of edited_at.

    Callers typically use this to find out whether a just-deleted message was
    a question they had answered (via ai_reply_links, looked up through the
    bridge -- see revoke_message) so they can retract their own reply too.

    On a DB that predates the deleted_at column, this is a harmless no-op
    (returns []) rather than an error, so callers can poll it unconditionally
    ahead of that bridge change actually being deployed.
    """
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    try:
        cur.execute(
            "select id, content, timestamp, is_from_me, chat_jid, deleted_at "
            "from messages "
            "where chat_jid=? and deleted_at is not null and deleted_at>? "
            "order by deleted_at asc",
            (chat_jid, since_deleted_ts),
        )
        rows = cur.fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        con.close()
    return rows


def fetch_ai_replies_for_question(chat_jid, question_id):
    """Every message of ours on record as answering question_id, newest first.

    Usually one, but not always: a voice note gets its transcript echoed
    under it and then an answer quoting the same recording (see the direct
    watcher's echo_transcript), so "the reply" is two messages and deleting
    the question has to take both.
    """
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    try:
        cur.execute(
            "select reply_id from ai_reply_links "
            "where question_id=? and chat_jid=? "
            "order by created_at desc",
            (question_id, chat_jid),
        )
        rows = cur.fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        con.close()
    return [row[0] for row in rows if row and row[0]]


def fetch_ai_reply_for_question(chat_jid, question_id):
    """Look up whether an AI reply was ever recorded as answering question_id
    in chat_jid (see the bridge's ai_reply_links table, populated by
    /api/send when called with reply_to_message_id -- see send_reply above).
    Returns the reply's own message ID, or None if no link is on record (e.g.
    the question was never answered, or was answered before this tracking
    existed). Used together with fetch_deleted_messages: when a question
    shows up there, this is how a watcher finds out whether -- and what --
    of its own messages to revoke_message() in response.

    On a DB that predates the ai_reply_links table, this is a harmless no-op
    (returns None) rather than an error, same defensive pattern as
    fetch_edited_messages/fetch_deleted_messages above.
    """
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    try:
        cur.execute(
            "select reply_id from ai_reply_links "
            "where question_id=? and chat_jid=? "
            "order by created_at desc limit 1",
            (question_id, chat_jid),
        )
        row = cur.fetchone()
    except sqlite3.OperationalError:
        row = None
    finally:
        con.close()
    return row[0] if row else None


def transcript_already_echoed(chat_jid, message_id):
    """Whether a voice note already carries its transcript under it.

    The echo is made in the poll loop, and a poll loop reads the same row more
    than once often enough to matter: a redraft rewinds the cursor, a restart
    re-reads from the state file, and while one chat is being handed from one
    watcher to another both are watching it at once. None of those should put
    a second copy of the same words under the recording, so the record that
    the words have been said is the conversation itself rather than anything
    held in memory -- a message of ours quoting that note and carrying the
    voice mark.

    False on a chat where somebody happened to answer a recording with a
    microphone emoji of their own, which costs an echo that was worth having;
    the other way round would put the same sentence in the chat twice.

    Two records are consulted, because `quoted_message_id` alone was not one.
    The bridge only fills that column from an incoming message's ContextInfo;
    a message *it* sends with reply_to_message_id is recorded as answering the
    question in `ai_reply_links` and comes back through the event handler with
    the column empty. So the link table is the record for anything this
    machine sent, and the column still catches a quote typed on the phone.
    """
    if not message_id:
        return False
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    row = None
    try:
        cur.execute(
            "select 1 from ai_reply_links l join messages m "
            "  on m.id=l.reply_id and m.chat_jid=l.chat_jid "
            "where l.question_id=? and l.chat_jid=? "
            "and instr(coalesce(m.content, ''), ?)>0 limit 1",
            (message_id, chat_jid, VOICE_MARK),
        )
        row = cur.fetchone()
    except sqlite3.OperationalError:
        row = None
    if not row:
        try:
            cur.execute(
                "select 1 from messages "
                "where chat_jid=? and quoted_message_id=? and is_from_me=1 "
                "and instr(coalesce(content, ''), ?)>0 limit 1",
                (chat_jid, message_id, VOICE_MARK),
            )
            row = cur.fetchone()
        except sqlite3.OperationalError:
            row = None
    con.close()
    return bool(row)


# Where a watcher leaves its claim on a transcript it is about to echo. One
# empty file per (chat, voice note), created exclusively, so the claim is the
# creation itself and two processes cannot both win it.
ECHO_CLAIM_DIR = Path(os.environ.get("WHATSAPP_ECHO_CLAIMS")
                      or Path(__file__).resolve().parent / "var" / "echoes")


def claim_transcript_echo(chat_jid, message_id):
    """Take the right to echo this voice note, or report it already taken.

    transcript_already_echoed asks the conversation, which is the durable
    record but a late one: the echo only appears there once the send has
    returned and the bridge has stored it. Two watchers on one chat --
    deliberately, while a room is being handed from one to the other, or
    accidentally after a restart -- run Whisper on the same note at the same
    moment and both find the chat still quiet, which is how the same sentence
    reached a group twice. This closes that window: the claim is an O_EXCL
    file create, so exactly one of them gets True.

    Claimed just before the send rather than before Whisper, so a process
    that dies while transcribing does not take the echo down with it. The
    files are tiny and keyed by message id, so they are also a second, cheap
    answer to "has this already been said" across restarts.
    """
    if not message_id:
        return True
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{chat_jid}-{message_id}")
    try:
        ECHO_CLAIM_DIR.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(ECHO_CLAIM_DIR / safe),
                     os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return False
    except OSError:
        # No claim to be had (read-only var, say) -- fall back to the
        # conversation check alone rather than refusing to echo at all.
        return True
    os.close(fd)
    return True


def fetch_message_by_id(chat_jid, message_id):
    """Look up one specific message by ID, regardless of how long ago it was
    sent -- used to resolve a WhatsApp quoted/reply reference, which can
    point arbitrarily far back, well outside the normal history window."""
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute(
        "select id, sender, content, timestamp, is_from_me, media_type, filename from messages "
        "where chat_jid=? and id=?",
        (chat_jid, message_id),
    )
    row = cur.fetchone()
    con.close()
    return row


def fetch_history(chat_jid, before_ts, limit):
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute(
        "select id, sender, content, timestamp, is_from_me, media_type, filename from messages "
        "where chat_jid=? and timestamp<? "
        "order by timestamp desc limit ?",
        (chat_jid, before_ts, limit),
    )
    rows = cur.fetchall()
    con.close()
    return list(reversed(rows))


def count_history_since(chat_jid, since):
    """How many messages of chat_jid are newer than `since`.

    What lets a time window be read as a count: fetch_history takes a limit,
    so a caller that wants "everything in the last ten days" has to know how
    many rows that is before asking. Counting is cheap where fetching the
    rows to count them is not -- a busy chat's ten days is thousands of rows
    and most callers want to cap it.
    """
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute("select count(*) from messages where chat_jid=? and timestamp>=?",
                (chat_jid, str(since)))
    n = cur.fetchone()[0]
    con.close()
    return int(n or 0)


def search_history(chat_jid, query, limit=20):
    """Read-only substring search over past messages in chat_jid, most recent
    match first -- backs the on-demand message-lookup tool so watchers can
    pull specific older context without paying for it in every prompt."""
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute(
        "select id, sender, content, timestamp, is_from_me, media_type, filename from messages "
        "where chat_jid=? and content like ? "
        "order by timestamp desc limit ?",
        (chat_jid, f"%{query}%", limit),
    )
    rows = cur.fetchall()
    con.close()
    return list(reversed(rows))


def start_wake_listener(port, log_path):
    """Start a tiny local HTTP server that sets a threading.Event whenever it
    receives a POST (i.e. whenever the bridge fires a webhook). Returns the
    event -- callers should `event.wait(timeout=POLL_SECONDS)` instead of
    `time.sleep(POLL_SECONDS)` so a new message wakes the loop immediately,
    while the timeout still guarantees regular polling as a fallback if a
    webhook delivery is ever missed."""
    event = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            self.rfile.read(length)
            event.set()
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    url = f"http://127.0.0.1:{port}/wake"
    try:
        payload = json.dumps({"url": url}).encode()
        req = urllib.request.Request(
            WEBHOOK_API_URL, data=payload, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            result = json.loads(resp.read().decode())
        log(log_path, f"Registered wake webhook at {url}: {result}")
    except Exception as e:
        log(log_path, f"Failed to register wake webhook at {url} (falling back to plain polling): {e}")

    return event


def extract_attachments(text, log=None):
    """Split every ATTACH: / ATTACH-GIF: line out of a model's reply,
    returning ([(media_path, gif_playback), ...], remaining_text). Every such
    line is stripped whether or not its file is kept, so a second one never
    reaches the chat as a local path. A path that does not name an existing
    file is dropped, with a line through `log` if one is given: the model
    sometimes announces a file it meant to create and did not, and the reply
    text on its own is a better outcome than the bridge rejecting the send
    and the whole answer being lost. The same file named twice goes once."""
    found = []
    for m in ATTACH_RE.finditer(text or ""):
        path = m.group("path").strip()
        gif = bool(m.group("gif"))
        if not os.path.isfile(path):
            if log:
                log(f"Ignoring ATTACH: {path} -- no such file")
            continue
        if gif and not path.lower().endswith(GIF_PLAYBACK_EXTS):
            # Same principle as the missing-file case: the file is still
            # worth sending, just not as a GIF, so drop the flag, not the file.
            if log:
                log(f"ATTACH-GIF: {path} is not a video -- attaching it normally")
            gif = False
        if path not in (p for p, _ in found):
            found.append((path, gif))
    cleaned = ATTACH_RE.sub("", text or "").strip() if found or ATTACH_RE.search(text or "") else text
    return found, cleaned


def extract_attachment(text, log=None):
    """The one-file form of extract_attachments, for a watcher that sends a
    single file per reply: (media_path, gif_playback, remaining_text) for
    the first ATTACH: line, with every one of them stripped from the text."""
    found, cleaned = extract_attachments(text, log)
    if not found:
        return None, False, cleaned
    if len(found) > 1 and log:
        log("Only one file per reply here -- dropping "
            + ", ".join(p for p, _ in found[1:]))
    return found[0][0], found[0][1], cleaned


def send_more_media(chat_jid, attachments, reply_to_message_id=None):
    """Send the files after a reply's first as messages of their own, no
    caption: WhatsApp carries one file per message, and the reply's words
    already went as the first one's caption. Returns the message ids."""
    ids = []
    for path, gif in attachments or ():
        result = send_reply(chat_jid, "", "", media_path=path, gif=gif,
                            reply_to_message_id=reply_to_message_id)
        ids.append((result or {}).get("message_id"))
    return ids


def extract_reaction(text):
    """Split a REACT: line out of a model's reply, returning (emoji,
    remaining_text); (None, text) when there is none. Only the first one
    counts -- one message, one reaction -- but every REACT: line is stripped
    so a stray second one never reaches the chat as text."""
    m = REACT_RE.search(text or "")
    if not m or not m.group("emoji"):
        return None, text
    return m.group("emoji"), REACT_RE.sub("", text).strip()


# Link previews. A share link from an app -- Facebook Marketplace above all --
# sends WebFetch to a login page, but serves the listing's Open Graph tags to
# WhatsApp's own link previewer, since that is what draws the card in the
# chat. So the watcher reads each link in a message the same way, before the
# agent sees it, and hands over what the person in the chat sees on the card:
# title, description, the real address behind the share link, and the card's
# picture saved locally for Read.
LINK_RE = re.compile(r"https?://[^\s<>\"')\]]+")
PREVIEW_UA = "WhatsApp/2.23.20.0"
PREVIEW_DIR = Path(os.path.expanduser("~/.cache/wa-link-previews"))
PREVIEW_MAX_LINKS = 3
PREVIEW_MAX_BYTES = 2_000_000
_OG_RE = re.compile(
    r"<meta\s+(?:property|name)=\"(og:[a-z:_]+|twitter:[a-z:_]+|description)\"\s+"
    r"content=\"([^\"]*)\"", re.I)


def _og_tags(html):
    import html as html_mod
    tags = {}
    for key, val in _OG_RE.findall(html):
        tags.setdefault(key.lower(), html_mod.unescape(val).strip())
    return tags


def fetch_link_preview(url, timeout=12):
    """The card WhatsApp would draw for `url`: a dict with title,
    description, url (where it really leads), image (a local path or ""),
    or None when the page offers no preview at all."""
    req = urllib.request.Request(url, headers={"User-Agent": PREVIEW_UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        final = resp.geturl()
        ctype = resp.headers.get("Content-Type", "")
        if "html" not in ctype:
            return None
        html = resp.read(PREVIEW_MAX_BYTES).decode("utf-8", "replace")
    tags = _og_tags(html)
    title = tags.get("og:title") or tags.get("twitter:title", "")
    desc = (tags.get("og:description") or tags.get("twitter:description")
            or tags.get("description", ""))
    if not (title or desc):
        return None
    image = ""
    img_url = tags.get("og:image") or tags.get("twitter:image", "")
    if img_url.startswith("http"):
        try:
            PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
            path = PREVIEW_DIR / (hashlib.sha1(url.encode()).hexdigest()[:16] + ".jpg")
            if not path.exists():
                ireq = urllib.request.Request(img_url, headers={"User-Agent": PREVIEW_UA})
                with urllib.request.urlopen(ireq, timeout=timeout) as iresp:
                    path.write_bytes(iresp.read(PREVIEW_MAX_BYTES))
            image = str(path)
        except Exception:
            image = ""
    return {"title": title, "description": desc,
            "url": tags.get("og:url") or final, "image": image,
            "image_url": img_url if img_url.startswith("http") else ""}


# Facebook hands its logged-out mobile page, price and description included,
# to a phone browser, though not to WebFetch or a desktop one. So a Facebook
# link is also loaded once in headless Chromium as a phone, in a throwaway
# profile, and the listing's own part of the page is added to the card. The
# browser runs one-shot (--dump-dom exits when the page is read) and its whole
# process group is killed at FB_PAGE_TIMEOUT whatever happens.
FB_HOST_RE = re.compile(r"^https?://([a-z0-9-]+\.)*(facebook\.com|fb\.com|fb\.me)/", re.I)
FB_CHROME = Path(os.path.expanduser(
    "~/.cache/ms-playwright/chromium-1234/chrome-linux64/chrome"))
FB_MOBILE_UA = ("Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/130.0.0.0 Mobile Safari/537.36")
FB_PAGE_TIMEOUT = 60
FB_PAGE_MAX_CHARS = 1500
_FB_SKIP = {"send seller a message", "send", "alert", "save", "share", "more",
            "›", "...", "log in", "marketplace", "search marketplace",
            "description", "... see more", "use facebook app", "chrome",
            "firefox", "edge", "samsung", "this browser isn't supported",
            "tap to use a supported browser"}


def _fb_listing_text(html):
    """The listing's own lines from Facebook's mobile page: title, price,
    where and when it was listed, the description as far as the page shows
    it, and the seller as the page names them (first name, the year they
    joined Facebook). Stops before the 'similar items' strip."""
    import html as html_mod
    html = re.sub(r"<(script|style)\b.*?</\1>", "", html, flags=re.S | re.I)
    text = html_mod.unescape(re.sub(r"<[^>]+>", "\n", html))
    lines = []
    for raw in text.split("\n"):
        line = re.sub(r"[\ue000-\uf8ff\U000f0000-\U0010ffff]", "", raw).strip()
        if not line:
            continue
        low = line.lower()
        if low in ("similar items near you", "related searches"):
            break
        if low == "seller information":
            lines.append("Seller:")
            continue
        if low in _FB_SKIP or low == "seller details":
            continue
        lines.append(line)
    out = " ".join(lines)
    return out[:FB_PAGE_MAX_CHARS]


def _chrome_dump(url, timeout=FB_PAGE_TIMEOUT):
    """The page's DOM as a logged-out phone sees it, from a one-shot
    headless Chromium in a throwaway profile, or "" on any failure."""
    import shutil
    import signal
    import subprocess
    import tempfile
    if not FB_CHROME.exists():
        return ""
    prof = tempfile.mkdtemp(prefix="fbpage-")
    try:
        proc = subprocess.Popen(
            [str(FB_CHROME), "--headless=new", "--no-sandbox", "--disable-gpu",
             "--incognito", f"--user-data-dir={prof}",
             f"--user-agent={FB_MOBILE_UA}", "--window-size=412,900",
             "--virtual-time-budget=15000", "--dump-dom", url],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True)
        try:
            html, _ = proc.communicate(timeout=timeout)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
    except Exception:
        return ""
    finally:
        shutil.rmtree(prof, ignore_errors=True)
    return html.decode("utf-8", "replace")


def fetch_fb_page(url, timeout=FB_PAGE_TIMEOUT, dump=_chrome_dump):
    """The listing text of a Facebook link as a logged-out phone sees it,
    or "" when the browser is missing, times out or gets a login page."""
    if not FB_HOST_RE.match(url):
        return ""
    html = dump(url, timeout)
    if not html or ("Log into Facebook" in html and "CA$" not in html):
        return ""
    return _fb_listing_text(html)


# The same item on Marketplace. Google does not index Marketplace listings,
# so a SerpApi web search finds forum posts about the model and nothing else;
# Marketplace's own search, though, answers a logged-out phone. One search
# per listing, by its title near the listing's city, cached like the photo
# check: what comes back is the going rate for that item nearby, and any
# listing with the same title elsewhere, a common sign of a scam reposted
# across cities. The seller has no address on the logged-out page, so their
# other listings cannot be looked up.
FB_SEARCH_MAX = 12
_FB_PRICE_RE = re.compile(r"^(CA\$[\d,]+|Free)$")
_FB_PLACE_RE = re.compile(r"^[A-Z][\w .'-]+, [A-Z]{2}$")


def _fb_search_results(html):
    """(price, title, place) triples from a Marketplace search page."""
    import html as html_mod
    html = re.sub(r"<(script|style)\b.*?</\1>", "", html, flags=re.S | re.I)
    text = html_mod.unescape(re.sub(r"<[^>]+>", "\n", html))
    lines = [re.sub(r"[\ue000-\uf8ff\U000f0000-\U0010ffff]", "", l).strip()
             for l in text.split("\n")]
    lines = [l for l in lines if l]
    out = []
    i = 0
    while i < len(lines) and len(out) < FB_SEARCH_MAX:
        if _FB_PRICE_RE.match(lines[i]):
            j = i + 1
            title = []
            while j < len(lines) and j <= i + 3 and not _FB_PLACE_RE.match(lines[j]):
                if lines[j] != "...":
                    title.append(lines[j])
                j += 1
            if j < len(lines) and _FB_PLACE_RE.match(lines[j]) and title:
                out.append((lines[i], " ".join(title), lines[j]))
                i = j
        i += 1
    return out


def fb_market_search(listing_url, title, place, dump=_chrome_dump):
    """Marketplace results for `title` near `place` ("Cambridge, ON"), as a
    list of (price, title, place), [] when none, None when not run."""
    import json
    import urllib.parse
    cache = PREVIEW_DIR / (hashlib.sha1(listing_url.encode()).hexdigest()[:16] + ".fbsearch.json")
    if cache.exists():
        try:
            return [tuple(r) for r in json.loads(cache.read_text())]
        except Exception:
            pass
    city = re.sub(r"[^a-z]", "", place.split(",")[0].lower()) or "toronto"
    url = (f"https://www.facebook.com/marketplace/{city}/search/?query="
           + urllib.parse.quote(title))
    html = dump(url)
    if not html or "Search results for" not in html:
        return None
    results = _fb_search_results(html)
    try:
        PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(results))
    except Exception:
        pass
    return results


def _fb_search_note(title, place, results):
    if not results:
        return ""
    found = "; ".join(f"{t} {p} in {c}" for p, t, c in results)
    return (f"; Marketplace's own search for {title!r} near {place} lists: "
            f"{found}. Titles there are cut short and the first hit is "
            "usually this listing itself. Use these for the going rate, and "
            "if the same item with the same title is listed in another city, "
            "say it may be a scam reposted across cities")


# Photo check for buy-and-sell listings. The listing's card picture goes to
# Google Lens (through SerpApi, key in the keyring) for exact matches only:
# the same photo on an older or distant listing, or on a store page, is the
# classic sign that the seller does not have the item. Lookalike results are
# not asked for, since every white dryer looks like every other. One search
# per listing, cached by the listing's address, because the free plan has
# 250 a month and the same link is read again on every turn.
LISTING_RE = re.compile(
    r"^https?://([a-z0-9-]+\.)*(facebook\.com/marketplace/item/|kijiji\.ca/v-)", re.I)
LENS_MAX_MATCHES = 5


def _serpapi_key():
    try:
        import keyring
        return keyring.get_password("serpapi.com", "ilatypov") or ""
    except Exception:
        return ""


def lens_exact_matches(listing_url, image_url, timeout=60):
    """Pages carrying the same photo as the listing: a list of dicts with
    title, source, link and date (when Lens gives one), [] when Lens finds
    none, or None when the search could not be run."""
    import json
    import urllib.parse
    cache = PREVIEW_DIR / (hashlib.sha1(listing_url.encode()).hexdigest()[:16] + ".lens.json")
    if cache.exists():
        try:
            return json.loads(cache.read_text())
        except Exception:
            pass
    key = _serpapi_key()
    if not key or not image_url:
        return None
    q = urllib.parse.urlencode({"engine": "google_lens", "type": "exact_matches",
                                "url": image_url, "hl": "en", "country": "ca",
                                "api_key": key})
    try:
        with urllib.request.urlopen("https://serpapi.com/search.json?" + q,
                                    timeout=timeout) as resp:
            data = json.load(resp)
    except Exception:
        return None
    err = data.get("error", "")
    if err and "hasn't returned any results" not in err:
        return None
    own = listing_url.split("?")[0].rstrip("/")
    matches = []
    for m in data.get("exact_matches", []):
        link = m.get("link", "")
        if link.split("?")[0].rstrip("/") == own:
            continue
        matches.append({x: m.get(x, "") for x in ("title", "source", "link", "date")})
        if len(matches) >= LENS_MAX_MATCHES:
            break
    try:
        PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(matches))
    except Exception:
        pass
    return matches


def _lens_note(matches):
    if matches is None:
        return ""
    if not matches:
        return ("; a reverse image search (Google Lens, exact matches) found "
                "the listing's photo nowhere else online, which suggests the "
                "seller took it, though it proves nothing")
    found = "; ".join(
        f"{m['title']!r} on {m['source'] or 'a site'}"
        + (f" ({m['date']})" if m.get("date") else "") + f" at {m['link']}"
        for m in matches)
    return ("; a reverse image search (Google Lens, exact matches) found the "
            f"same photo elsewhere: {found}. An older listing, one in another "
            "city or a store's product photo is a common scam sign, so say "
            "so; a repost by the same seller is not")


def link_preview_note(content, fetch=fetch_link_preview, fetch_page=fetch_fb_page,
                      lens=lens_exact_matches, market=fb_market_search):
    """A prompt note with the preview card of each link in `content`, or ""."""
    notes = []
    seen = set()
    for url in LINK_RE.findall(content or ""):
        url = url.rstrip(".,;:!?")
        if url in seen:
            continue
        seen.add(url)
        if len(seen) > PREVIEW_MAX_LINKS:
            break
        try:
            card = fetch(url)
        except Exception:
            card = None
        if not card:
            continue
        line = f"(Link preview for {url}"
        if card["url"] and card["url"] != url:
            line += f", which leads to {card['url']}"
        line += f" -- title: {card['title']!r}"
        if card["description"]:
            line += f"; description: {card['description']!r}"
        if card["image"]:
            line += f"; its picture is saved at {card['image']}, Read it to see it"
        try:
            page = fetch_page(url)
        except Exception:
            page = ""
        if page:
            line += (f"; the page itself, as a logged-out phone sees it, "
                     f"reads: {page!r}")
            where = re.search(r"Listed .*? in ([A-Z][\w .'-]+, [A-Z]{2})", page)
            if LISTING_RE.match(card["url"] or "") and card["title"] and where:
                try:
                    line += _fb_search_note(
                        card["title"], where.group(1),
                        market(card["url"], card["title"], where.group(1)))
                except Exception:
                    pass
        if LISTING_RE.match(card["url"] or "") and card.get("image_url"):
            try:
                line += _lens_note(lens(card["url"], card["image_url"]))
            except Exception:
                pass
        line += (". This is the card shown in the chat, read the way WhatsApp "
                 "reads it; the full page may need a login WebFetch does not "
                 "have, and a price or detail missing here is unknown, not "
                 "absent.)\n")
        notes.append(line)
    return "".join(notes)
