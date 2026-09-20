"""The lane map: sticky chat prefix -> project directory -> Claude session.

The direct watcher answers from a text-only history it assembles itself (see
direct_session_watcher.py). That is fine for one-off questions but it forgets
everything it *saw* -- greps, file reads, command output -- the moment a turn
ends. For project work that is the wrong trade, so a message may instead be
addressed to a named lane:

    vz: what did John file on the 14th?

A lane is three things bound together, and this module is the only place that
binding lives:

    prefix    what you type in the chat ("vz:")
    dir       the project's directory on disk, which becomes the cwd
    session   a fixed Claude session id, resumed on every turn

Because the session id is fixed rather than discovered, the same transcript is
reachable from a terminal whenever you want the full TUI:

    cd <dir> && claude --resume <session>

which is the point: the lane is not a second, lesser conversation about the
project, it is the same one.

The map itself names real people's files, so it is not in this repo. It lives
in a gitignored lanes.json next to this module (override with WHATSAPP_LANES_FILE);
lanes.example.json is the tracked template. Nothing here fails when the file is
absent -- no lanes simply means every message goes to the direct lane, exactly
as before.
"""

import json
import os
from pathlib import Path

DEFAULT_LANES_PATH = Path(__file__).resolve().parent / "lanes.json"

# Where Claude Code keeps a session's transcript: one directory per working
# directory, with the path's separators flattened to dashes.
PROJECTS_ROOT = Path.home() / ".claude" / "projects"


class Lane:
    """One row of the map, plus the few questions callers ask about it."""

    def __init__(self, prefix, directory, session, label=""):
        self.prefix = prefix
        self.dir = os.path.expanduser(directory)
        self.session = session
        self.label = label or prefix

    def __repr__(self):
        return f"<Lane {self.prefix}: {self.dir} {self.session}>"

    @property
    def tag(self):
        """What the reply is tagged with in the chat: "[vz] ..."."""
        return f"[{self.prefix}]"

    @property
    def transcript(self):
        """Path Claude Code will write this session's transcript to."""
        slug = self.dir.replace("/", "-")
        return PROJECTS_ROOT / slug / f"{self.session}.jsonl"

    @property
    def started(self):
        """True once the session exists -- i.e. resume it rather than create it."""
        return self.transcript.exists()

    def claude_args(self):
        """The session flags for this turn: create the id, or resume it.

        --session-id refuses an id that already exists and --resume refuses one
        that does not, so which of the two to pass is a fact about the disk, not
        a preference.
        """
        if self.started:
            return ["--resume", self.session]
        return ["--session-id", self.session]

    def tmux_hint(self):
        """The command that opens this same transcript in the full TUI."""
        return f"cd {self.dir} && claude --resume {self.session}"


def lanes_path():
    return Path(os.environ.get("WHATSAPP_LANES_FILE") or DEFAULT_LANES_PATH)


def load_lanes(path=None):
    """{prefix: Lane}, or {} when no map is configured.

    A malformed or unreadable map is the same as no map: the watcher keeps
    answering on the direct lane instead of dying on a config file.
    """
    path = Path(path) if path else lanes_path()
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    lanes = {}
    for prefix, row in (raw.get("lanes") or {}).items():
        directory = (row or {}).get("dir")
        session = (row or {}).get("session")
        if not directory or not session:
            continue
        lanes[prefix] = Lane(prefix, directory, session, (row or {}).get("label", ""))
    return lanes


def split_prefix(text, lanes):
    """("vz", "rest of the message") when text is addressed to a lane.

    The direct lane answers to "d:" and is not in the map -- it has no directory
    and no session, it is the watcher's own history. Returns (None, text) when
    nothing is addressed, which the caller resolves as "whichever lane was used
    last" rather than as "direct".
    """
    head, sep, rest = text.partition(":")
    if not sep:
        return None, text
    key = head.strip().lower()
    if key == "d" or key in lanes:
        return key, rest.strip()
    return None, text
