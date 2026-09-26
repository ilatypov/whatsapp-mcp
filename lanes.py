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
project, it is the same one. Only one side may write it at a time, though, so
the terminal takes it over rather than joining it -- see bin/lane, and
lane_runner.py for the warm process the chat side talks to.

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

# The two prefixes that are not projects and are never in the map. "d:" is the
# watcher's own history -- no directory, no session. "w:" is the wadraft CLI
# with no model behind it at all: the message after the colon is the command
# line. Both are here rather than in the watcher because split_prefix is what
# decides whether a leading word is a route or just prose with a colon in it.
DIRECT_PREFIX = "d"
WADRAFT_PREFIX = "w"
# The ride lane: "r: home to Union Station" is a trip, run by the ride script
# with no model in front of it. A built-in for the same reason wadraft is --
# a link is one command's worth of work, and a turn spent deciding to run that
# command is a turn wasted.
RIDE_PREFIX = "r"
# The raw lane: "x: transit next 4023" runs one of this machine's own local
# tools, as typed, with no model anywhere in it. The wadraft and ride lanes
# are each one tool that earned its own letter by being asked for constantly;
# this is the general case of the same bargain, so the rest of the toolbox --
# transit, via, waref, the mail store, the Drive sync -- is reachable without
# a turn spent on a session that would only have run the command.
RAW_PREFIX = "x"
BUILTIN_PREFIXES = (DIRECT_PREFIX, WADRAFT_PREFIX, RIDE_PREFIX, RAW_PREFIX)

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
        """The command that opens this same transcript in the full TUI.

        Built from claude_args() rather than hard-coding --resume, so it is
        still correct for a lane whose session has not been started yet.
        """
        return f"cd {self.dir} && claude {' '.join(self.claude_args())}"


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

    The built-in prefixes answer here too and are not in the map: "d:" is the
    watcher's own history, "w:" is the wadraft command line, "r:" a ride and
    "x:" any other local tool. Returns
    (None, text) when nothing is addressed, which the caller resolves as
    "whichever lane was used last" rather than as "direct".
    """
    head, sep, rest = text.partition(":")
    if not sep:
        return None, text
    key = head.strip().lower()
    if key in BUILTIN_PREFIXES or key in lanes:
        return key, rest.strip()
    return None, text


def prefix_menu(lanes):
    """The prefixes a message may be addressed to, as one readable line.

    Used when the watcher declines to guess which lane an unprefixed message
    belongs to: the answer has to name the ways out, and the project ones are
    only knowable from the map.
    """
    keys = [f"{DIRECT_PREFIX}:", f"{WADRAFT_PREFIX}:", f"{RIDE_PREFIX}:",
            f"{RAW_PREFIX}:"]
    keys += [f"{prefix}:" for prefix in sorted(lanes)]
    return ", ".join(keys)


def lane_var_dir():
    """Where a lane's pidfile and lockfile live.

    Next to the map by default, so a checkout used for development keeps its
    runtime files to itself rather than fighting the installed watcher over
    the same locks. Overridden together with the map by WHATSAPP_LANES_FILE.
    """
    path = Path(os.environ.get("WHATSAPP_LANE_VAR") or lanes_path().parent / "var")
    path.mkdir(parents=True, exist_ok=True)
    return path


def lock_path(prefix):
    """The flock both sides take: the watcher for the length of one turn, the
    tmux handover for as long as the terminal session is open.

    It is a lock file rather than a pidfile check because the two questions
    differ -- "is a resident running" is not "may I write this transcript" --
    and only a lock answers the second one without a race.
    """
    return lane_var_dir() / f"lane-{prefix}.lock"


def pid_path(prefix):
    """Where the watcher records its resident's pid, so the handover script
    can end it without knowing anything else about the watcher."""
    return lane_var_dir() / f"lane-{prefix}.pid"
