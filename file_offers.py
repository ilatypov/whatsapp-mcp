"""The offer list: files an agent has produced and proposed, nothing more.

An agent writing into somebody else's chat can make a file -- a chart, a PDF,
a cropped photo -- and it names it in its answer. That name is an *offer*, not
an instruction: the watcher writes the path down here and sends the text
without it. A file leaves this machine only two ways, both of them the owner's:

    wadraft attach <draft> <offer>   then `wadraft send`, or
                                     `wadraft say ... --attach <offer>`
    the direct watcher's ATTACH:     an upload to the owner's own self-chat

so an autopilot chat, which can send text unattended, still cannot put a file
in front of a friend on its own. Offers are an allowlist for a deliberate
second step, which is why they are kept.

They are *not* a record of files received. Nothing tracks those and nothing
should: messages.db already stores every message's filename beside its id,
written by the bridge before any watcher sees it, and bin/waref reads it. A
second list would only be a copy that drifts.

One JSON file, a list of records, newest last:

    id        short handle the owner types ("f3")
    path      absolute path, as the agent wrote it
    name      basename, what the owner will recognise it by
    byline    who offered it -- the watcher, the lane, the chat's agent
    origin    the chat jid or lane key it was offered from
    note      the agent's own words about the file, if it gave any
    status    offered | sent
    at        when it was offered

Shared by the watchers and the CLI, so it takes the same flock-and-replace
care drafts.json does -- see drafts.py for why the lock is a separate file.
"""

import fcntl
import json
import os
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_OFFERS_PATH = Path(__file__).resolve().parent / "var" / "file_offers.json"
KEEP = 80  # how many records to keep before the oldest are pruned
OFFERED = "offered"
SENT = "sent"
# What a lane's offers are signed with: "lane:vz". Chat agents sign
# "chat:<label>", so the two never collide.
LANE_BYLINE = "lane:"

# The line an agent writes to offer a file. The byline and name in the
# parentheses are for a human reading the answer; the path is the offer.
#     FILE: /abs/path/to/q3.pdf  (agent:vz, q3.pdf)
OFFER_RE = re.compile(
    r"^[ \t]*FILE:[ \t]*(?P<path>[^\n(]+?)"
    r"(?:[ \t]*\((?P<note>[^)\n]*)\))?[ \t]*$",
    re.MULTILINE)


def offers_path():
    path = Path(os.environ.get("WHATSAPP_OFFERS_FILE") or DEFAULT_OFFERS_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _lock_path(path):
    return path.with_suffix(path.suffix + ".lock")


@contextmanager
def _locked(path):
    lock = _lock_path(path)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _read(path):
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return {"seq": 0, "offers": []}
    raw.setdefault("seq", 0)
    raw.setdefault("offers", [])
    return raw


def _write(path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat(sep=" ")


def load(path=None):
    """Every offer, oldest first. Read-only -- no lock needed."""
    return _read(Path(path) if path else offers_path())["offers"]


def parse(text):
    """The FILE: lines in an answer, as (path, note) pairs.

    Only absolute paths count. A relative one is almost always the model
    quoting a filename mid-sentence rather than offering something real, and
    a path this process cannot resolve is not an offer anybody can act on.
    """
    found = []
    for m in OFFER_RE.finditer(text or ""):
        path = m.group("path").strip().strip("`")
        if not path.startswith(("/", "~")):
            continue
        found.append((os.path.expanduser(path), (m.group("note") or "").strip()))
    return found


def inside(path, roots):
    """Is this path one the offering agent was allowed to produce?

    The watcher answers several people from one machine, and a FILE: line is
    the agent's own words: a chat member who can talk to it can ask it to
    name any path it can see, including a file made for somebody else. So an
    offer is checked against the directories that turn was given -- its own
    workspace, and the media of the chats that are this same person -- and
    one from anywhere else is refused rather than written down. Symlinks are
    resolved first, since a link inside the workspace is otherwise a way
    round the whole check.
    """
    real = os.path.realpath(os.path.expanduser(str(path or "")))
    for root in roots or ():
        root = os.path.realpath(os.path.expanduser(str(root)))
        if real == root or real.startswith(root + os.sep):
            return True
    return False


def split(pairs, roots):
    """(kept, refused) out of parse()'s pairs, by the rule above."""
    kept, refused = [], []
    for path, note in pairs:
        (kept if inside(path, roots) else refused).append((path, note))
    return kept, refused


def strip(text):
    """The answer without its FILE: lines -- what a person should read.

    A path means nothing on somebody's phone, so the offer is recorded and
    the line comes out before the reply is drafted or sent.
    """
    cleaned = OFFER_RE.sub("", text or "")
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def offer(path, byline, origin, origin_label="", note="", offers_file=None):
    """Write a file down as offered and return the record (with its id).

    Offering the same path twice from the same place refreshes the record
    rather than adding a second one: an agent that repeats itself across two
    turns is pointing at one file, and the owner should see one handle.
    """
    store = Path(offers_file) if offers_file else offers_path()
    path = os.path.abspath(os.path.expanduser(path))
    with _locked(store):
        data = _read(store)
        for rec in data["offers"]:
            if rec["path"] == path and rec.get("origin") == origin:
                rec.update(byline=byline, origin_label=origin_label or rec.get("origin_label", ""),
                           note=note or rec.get("note", ""), at=_now())
                _write(store, data)
                return rec
        data["seq"] += 1
        rec = {
            "id": f"f{data['seq']}",
            "path": path,
            "name": os.path.basename(path),
            "byline": byline,
            "origin": origin,
            "origin_label": origin_label,
            "note": note,
            "status": OFFERED,
            "at": _now(),
        }
        data["offers"].append(rec)
        if len(data["offers"]) > KEEP:
            data["offers"] = data["offers"][-KEEP:]
        _write(store, data)
        return rec


def lane_key(text):
    """The bare prefix out of "vz", "vz:" or "lane:vz"."""
    key = str(text or "").strip().lower().rstrip(":")
    return key[len(LANE_BYLINE):] if key.startswith(LANE_BYLINE) else key


def lane_byline(prefix):
    """How a lane's offers are signed: the direct watcher writes "lane:vz"."""
    return LANE_BYLINE + lane_key(prefix)


def from_lane(prefix, offers_file=None, include_sent=False):
    """What a project lane has offered, oldest first.

    A lane agent works in its own project directory and cannot reach anyone
    else's chat; the only thing it can do with a file it made is name it. The
    direct watcher writes that name down here, and this is the friend side
    reading the same register -- the one place the two halves meet.
    """
    byline = lane_byline(prefix)
    return [r for r in load(offers_file)
            if r.get("byline") == byline
            and (include_sent or r.get("status") == OFFERED)]


def last_from_lane(prefix, offers_file=None, include_sent=False):
    """The newest thing that lane offered, or None."""
    found = from_lane(prefix, offers_file, include_sent)
    return found[-1] if found else None


def get(offer_id, offers_file=None):
    for rec in load(offers_file):
        if rec.get("id") == offer_id:
            return rec
    return None


def find(text, offers_file=None):
    """An offer by id, filename, path, or "lane:<prefix>" -- newest wins."""
    text = (text or "").strip()
    if not text:
        return None
    if text.lower().startswith(LANE_BYLINE):
        # "lane:vz" is not a handle but a standing reference: whatever that
        # lane offered last. It survives the lane offering a second file,
        # which is the point -- the owner asks for the newest, not for f7.
        return last_from_lane(text[len(LANE_BYLINE):], offers_file)
    hits = [r for r in load(offers_file)
            if r.get("id") == text or r.get("name") == text
            or r.get("path") == os.path.abspath(os.path.expanduser(text))]
    if hits:
        return hits[-1]
    lowered = text.lower()
    loose = [r for r in load(offers_file) if lowered in r.get("name", "").lower()]
    return loose[-1] if loose else None


def mark_sent(offer_id, where="", offers_file=None):
    store = Path(offers_file) if offers_file else offers_path()
    with _locked(store):
        data = _read(store)
        for rec in data["offers"]:
            if rec.get("id") == offer_id:
                rec["status"] = SENT
                rec["sent_to"] = where
                rec["sent_at"] = _now()
                _write(store, data)
                return rec
    return None


def record_offers(text, byline, origin, origin_label="", offers_file=None,
                  roots=None):
    """Take the offers out of an answer: (clean_text, records, refused).

    `roots` narrows what counts -- see inside(). A refused path is returned
    for the watcher to log and tell the owner about, and its FILE: line comes
    out of the reply either way: a path on somebody's phone is noise whether
    or not this machine was willing to stand behind it.
    """
    pairs = parse(text)
    kept, refused = split(pairs, roots) if roots is not None else (pairs, [])
    records = [offer(path, byline, origin, origin_label, note, offers_file)
               for path, note in kept]
    return (strip(text) if pairs else (text or "").strip(), records, refused)
