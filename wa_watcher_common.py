"""Shared helpers for the WhatsApp watcher scripts (direct_session_watcher.py,
family_ai_watcher.py). Both poll the same local messages.db and talk to the
same whatsapp-bridge REST API; this factors out that boilerplate so each
watcher's main loop can stay focused on its own reply logic and its own
session/safety model, which are deliberately different between the two."""

import json
import os
import re
import sqlite3
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

DB_PATH = os.path.expanduser("~/whatsapp-mcp/whatsapp-bridge/store/messages.db")
API_URL = "http://localhost:8080/api/send"
EDIT_API_URL = "http://localhost:8080/api/edit"
DOWNLOAD_API_URL = "http://localhost:8080/api/download"
WEBHOOK_API_URL = "http://localhost:8080/api/webhooks"
MEDIA_CACHE_PATH = os.path.expanduser("~/whatsapp-mcp/media_descriptions.json")
WHISPER_VENV_PYTHON = os.path.expanduser("~/whatsapp-mcp/.whisper-venv/bin/python3")
WHISPER_SCRIPT = os.path.expanduser("~/whatsapp-mcp/whisper_transcribe.py")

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

ATTACH_INSTRUCTIONS = (
    "To send a file (image/video/document) along with your reply, put a "
    "line by itself anywhere in it: 'ATTACH: /absolute/path/to/file' -- "
    "that line is stripped out before sending and the file is attached to "
    "the WhatsApp message instead, with the rest of your reply as its "
    "caption. Only one file per reply, and it must be a local absolute "
    "path that exists. For a short silent animation, write 'ATTACH-GIF: "
    "/absolute/path/to/clip.mp4' instead: WhatsApp then plays it as a GIF "
    "-- starting on its own and looping forever, with no tap to play. That "
    "needs an .mp4; an actual .gif file arrives as a single still frame."
)

# Where a bot writes anything it generates to attach (a chart, a rendered
# PDF, a morph). Kept out of the repo's tracked files and out of the user's
# own directories, so a generated file can never quietly overwrite something
# that matters, and so the directory can be handed to a bot as its entire
# write scope.
#
# Kept unexpanded as well: a file permission rule has to be written with a
# leading ~ to match (an expanded /home/... path is read as relative to the
# working directory and silently matches nothing).
ATTACH_DIR_RULE = "~/whatsapp-mcp/attachments"
ATTACH_DIR = os.path.expanduser(ATTACH_DIR_RULE)

# Making an attachment (plotting a chart, rendering a PDF, drawing a diagram,
# morphing one face into another) needs more than reading: the bot has to
# write a file and run something to turn it into a picture. This grants that
# as five fixed scripts, not as a shell.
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
ATTACH_BIN = "/home/user/.venvs/pdf/bin"
ATTACH_MAKERS = ("make-chart", "make-diagram", "make-pdf", "make-morph", "make-drawing")
AUTHORING_TOOLS = [
    # Edit(...), not Write(...): file permission checks only consult Edit
    # rules, and one Edit rule covers every file-editing tool.
    f"Edit({ATTACH_DIR_RULE}/**)",
] + [f"Bash({ATTACH_BIN}/{maker} *)" for maker in ATTACH_MAKERS]

DESCRIBE_MEDIA_PROMPT = (
    "Look at this {media_type} file: {path}\n\n"
    "Describe it in plain text so the description can stand in for the file "
    "itself in a text-only conversation -- if it's an image, describe what's "
    "shown in useful detail (people, objects, visible text, mood, setting); "
    "if it's a document/PDF, summarize its content; for other types just "
    "note what's there. Be concise but don't drop specifics that might "
    "matter later. No preamble, just the description."
)


def log(log_path, msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    with open(log_path, "a") as f:
        f.write(line + "\n")
    return line


def send_reply(chat_jid, prefix, text, media_path=None, gif=False):
    body = {"recipient": chat_jid, "message": f"{prefix}{text}"}
    if media_path:
        body["media_path"] = media_path
    if gif:
        # Send the video as a GIF: autoplaying, silent, looping forever.
        body["gif_playback"] = True
    payload = json.dumps(body).encode()
    req = urllib.request.Request(
        API_URL, data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=(120 if media_path else 30)) as resp:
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


def transcribe_audio(path, log_path, timeout=120):
    """Transcribe an audio file locally with faster-whisper, running in the
    dedicated .whisper-venv (the system python doesn't have it installed).
    No LLM tokens spent and no network round-trip beyond the one-time model
    download -- a `claude -p` Read call can't listen to audio at all, so
    this is the only way describe_media can handle voice messages."""
    try:
        result = subprocess.run(
            [WHISPER_VENV_PYTHON, WHISPER_SCRIPT, path],
            capture_output=True, text=True, timeout=timeout,
        )
        if result.returncode != 0:
            log(log_path, f"Whisper transcription failed for {path}: {result.stderr.strip()[:300]}")
            return None
        return result.stdout.strip() or None
    except Exception as e:
        log(log_path, f"Whisper transcription error for {path}: {e}")
        return None


def describe_media(message_id, path, media_type, log_path, timeout=120):
    """Turn a downloaded media file into a text description -- audio is
    transcribed locally (see transcribe_audio); everything else goes
    through a throwaway (one-shot, non-persistent) `claude -p` call with
    Read access. Either way, callers get a cheap text stand-in instead of
    repeatedly re-spending image tokens (there's no cache reuse across
    distinct images) every time the same photo/document/voice note gets
    referenced again. Results are cached by message ID in a file shared
    between both watchers, so a given piece of media is only ever actually
    processed once, no matter which script -- or how many times -- it comes
    up again."""
    cache = _load_media_cache()
    if message_id in cache:
        return cache[message_id]

    if media_type == "audio":
        transcript = transcribe_audio(path, log_path, timeout=timeout)
        desc = f'transcript: "{transcript}"' if transcript else None
    else:
        prompt = DESCRIBE_MEDIA_PROMPT.format(media_type=media_type, path=path)
        try:
            result = subprocess.run(
                ["claude", "-p", prompt, "--allowedTools", "Read"],
                capture_output=True, text=True, timeout=timeout,
            )
            if result.returncode != 0:
                log(log_path, f"Media description failed for [{message_id}]: {result.stderr.strip()[:300]}")
                return None
            desc = result.stdout.strip() or None
        except Exception as e:
            log(log_path, f"Media description error for [{message_id}]: {e}")
            return None

    if desc:
        cache[message_id] = desc
        _save_media_cache(cache)
    return desc


def load_state(state_path, chat_jid, defaults, log_path):
    if os.path.exists(state_path):
        with open(state_path) as f:
            return json.load(f)
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute(
        "select timestamp from messages where chat_jid=? order by timestamp desc limit 1",
        (chat_jid,),
    )
    row = cur.fetchone()
    con.close()
    last_ts = row[0] if row else "1970-01-01 00:00:00+00:00"
    state = {"last_timestamp": last_ts, **defaults}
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


def extract_attachment(text, log=None):
    """Split an ATTACH: / ATTACH-GIF: line out of a model's reply, returning
    (media_path, gif_playback, remaining_text). A path that does not name an
    existing file is dropped, with a line through `log` if one is given: the
    model sometimes announces a file it meant to create and did not, and the
    reply text on its own is a better outcome than the bridge rejecting the
    send and the whole answer being lost."""
    m = ATTACH_RE.search(text)
    if not m:
        return None, False, text
    path = m.group("path").strip()
    gif = bool(m.group("gif"))
    cleaned = ATTACH_RE.sub("", text, count=1).strip()
    if not os.path.isfile(path):
        if log:
            log(f"Ignoring ATTACH: {path} -- no such file")
        return None, False, cleaned
    if gif and not path.lower().endswith(GIF_PLAYBACK_EXTS):
        # Same principle as the missing-file case: the file is still worth
        # sending, just not as a GIF, so drop the flag rather than the file.
        if log:
            log(f"ATTACH-GIF: {path} is not a video -- attaching it normally")
        gif = False
    return path, gif, cleaned
