"""The friend roster: which chats the friend watcher watches, how it answers
them, and what language it signs its replies in.

Friends are not one chat: they are a handful of 1:1s and a couple of groups
that come and go, each wanting a different amount of autonomy -- some worth
answering automatically, most worth drafting first and showing to the owner.
So the roster is a file rather than an environment variable, and the owner
edits it from the self-chat through bin/wadraft (see skills/whatsapp-drafts).

    chats    jid -> label, kind (dm/group), mode, language, aliases, person
    people   name -> the phone numbers that are them, and their 1:1 chat

A chat may also carry `lane`, which pins it to one of the project lanes
(lanes.py): its drafting turns then run in that project's directory, with
the project's files to read and its transcripts beside the lane's own, so
the agent answering somebody about their case is working in that case's
project rather than guessing from the chat alone. Several chats may name
the same lane -- two people on one case share it -- and a chat naming none
runs exactly as it always did. A pinned chat's `case_files` names which of
the lane's files are its own person's.

A chat may also carry `grants`, `persona` and `group_auto` -- capability
names, a persona file, and a flag for a group answering itself. All three
are optional and validated at load time (see load_roster). They exist so a
chat can be handed extra abilities one roster entry at a time.
`group_auto` is read by may_autopilot below; `grants` and `persona` are read
by friend_ai_watcher.classify_and_answer, which widens a chat's tools and
prompt to match.

One person is often two chats. WhatsApp hands the same human a second
identity (a "@lid" JID next to their number), and the two are separate
conversations in the message store even though the person sees one thread:
they read a reply sent to the old chat and answer in the new one. A chat
carrying `person` is declared to be that human, and every chat naming the
same person is read as one conversation -- their histories are merged into
the prompt in timestamp order, so an answer is never written blind to what
was said on the other side.

Modes, per chat:

    off      watched for context, never answered and never drafted
    draft    an answer is written and queued for review (the default)
    auto     the answer is sent straight to the chat -- 1:1 only, see below

`auto` is deliberately refused for groups. A draft that turns out wrong costs
the owner a glance; a wrong message auto-posted to a group is read by everyone
in it before anybody can retract it, and the person it is about is in the room.
A group can still be watched and drafted -- it just cannot answer itself.

The one exception is a group carrying `group_auto: true`, which is how the
owner's own family group answers unattended (it did that as its own watcher
before the roster could express it). The flag is not a second way of saying
`mode: auto`: both are required, and the flag can only be set by editing this
file by hand. No bin/wadraft subcommand writes it and none ever should, so
`wadraft mode <somegroup> auto` typed from a phone still refuses, and the
rooms that may answer themselves stay a list somebody chose at a keyboard.

The file names real people, their numbers and their chats, so it is not in
this repo: it lives in a gitignored friends.json next to this module (override
with WHATSAPP_FRIENDS_FILE), and friends.example.json is the tracked template.
An absent file means an empty roster -- the watcher starts, watches nothing,
and waits for the first `wadraft watch`.
"""

import json
import os
import re
import sys
from pathlib import Path

from wa_watcher_common import known_grant, mybenefits_box

DEFAULT_ROSTER_PATH = Path(__file__).resolve().parent / "friends.json"

# A `persona` name has to be safe to turn into personas/<name>.md with no
# further checking at the point it is opened, so it is held to a bare slug
# here rather than trusted as a path fragment -- no slash, no dot (so no
# "..", and no sneaking in a different extension), nothing a shell or a
# filesystem would treat specially.
PERSONA_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]+$")

# A `lane` is a lanes.json prefix ("o", "vz"), held to the same bare slug as
# a persona for the same reason: it is turned into a directory lookup and a
# cwd without further checking. Whether the prefix names a lane that exists
# is not asked here -- the roster loads in processes with no lane map at all
# (tests, the bridge-side tools) and a chat must not lose its pin to that.
# friend_ai_watcher.lane_for resolves it and logs a prefix that is unknown.
LANE_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]+$")

MODES = ("off", "draft", "auto")
KINDS = ("dm", "group")

# What an AI reply is signed with, per language. The owner writes to these
# people in their own language so they are understood best, and a reply that
# opens with a bracket of Latin letters in an otherwise Russian conversation
# reads as somebody else's bot wandering in. The tag still has to be a tag --
# short, bracketed, and obviously not a human speaking.
LANG_PREFIXES = {
    "ru": "[ии] ",
    "uk": "[ші] ",
    "be": "[ші] ",
    "en": "[ai] ",
    "it": "[IA] ",
    "es": "[IA] ",
    "fr": "[IA] ",
    "pt": "[IA] ",
    "de": "[KI] ",
    "pl": "[SI] ",
}
DEFAULT_LANG = "en"

# The same codes as words, for a prompt that has to name a language rather
# than tag one ("write it in Ukrainian"). A code with no entry here is left
# to the model to recognise from the conversation.
LANG_NAMES = {
    "ru": "Russian",
    "uk": "Ukrainian",
    "be": "Belarusian",
    "en": "English",
    "it": "Italian",
    "es": "Spanish",
    "fr": "French",
    "pt": "Portuguese",
    "de": "German",
    "pl": "Polish",
}

# Every tag any watcher in this repo signs with -- this one in any language,
# the self-chat's "[claude] ", and a lane's tag
# stacked after it. The watcher skips a message matching this instead of
# answering it, which is the whole reason replies can be recorded in the
# message store at all (see whatsapp-bridge/main.go's /api/send handler)
# without the bots then talking to each other, or to themselves.
#
# It is one regex rather than a list of exact prefixes on purpose: the tag is
# language-dependent now, so "which prefix did I use" is a question with a
# different answer per chat, and a filter that only knows its own answer would
# ingest another chat's reply the moment a roster language changed.
AI_TAG_RE = re.compile(
    r"^\[(?:ai|claude|ии|ші|шi|ia|ki|si)\]\s", re.IGNORECASE
)
# A voice note's transcript, echoed under it, carries no tag at all: it is the
# speaker's own words, and "[ai]" in front of them read as the bot claiming
# them. It opens with the microphone instead (wa_watcher_common.VOICE_MARK,
# repeated here so this module stays free of the watcher imports), and that
# mark is as much our signature as a tag is. Only in the echo's own shape --
# the mark, maybe a label, then the words quoted on the next line -- so a
# person who sends a microphone emoji is still a person.
VOICE_ECHO_RE = re.compile("^\U0001f3a4[^\\n]*\\n> ")

CYRILLIC_RE = re.compile(r"[Ѐ-ӿ]")
LATIN_RE = re.compile(r"[A-Za-z]")
# Letters that exist in one of the two languages and not the other.
UK_ONLY = set("іїєґ")
RU_ONLY = set("ыэъё")
# Short, extremely common words, for the case where a message is Cyrillic but
# carries none of the letters above ("как дела" / "як справи" differ only in
# one such letter, but "спасибо" / "дякую" do not overlap at all).
UK_WORDS = ("дякую", "будь ласка", "добре", "зараз", "треба", "щось", "разом", "гаразд")
RU_WORDS = ("спасибо", "пожалуйста", "хорошо", "сейчас", "надо", "что-то", "вместе", "ладно")


def is_ai_message(content):
    """True for a message one of these bots wrote, in any language -- a
    tagged reply or an untagged transcript echo."""
    t = (content or "").strip()
    return bool(t and (AI_TAG_RE.match(t) or VOICE_ECHO_RE.match(t)))


def strip_ai_tag(text):
    """Drop a leading bot tag from a reply, if it carries one.

    Two places need this. A past reply read back out of the message store
    still has the tag the bridge sent it with, and showing it to the model
    that way teaches it that a reply is a thing that starts with "[ai] " --
    it then writes its own, and the sender prepends a second one. And an
    answer that arrives tagged anyway (a resumed session, a model copying a
    quoted line) is stripped before sending rather than doubled.
    """
    t = (text or "").strip()
    return AI_TAG_RE.sub("", t, count=1).strip() if AI_TAG_RE.match(t) else t


def detect_language(texts):
    """Guess the language a chat is conducted in, from a few of its messages.

    Covers the three this roster actually sees written by hand -- Russian,
    Ukrainian and English -- and nothing else: a chat held in Italian or
    Polish gets its tag by pinning `lang` in the roster, not from here.
    Guessing a fourth language badly would sign a Russian reply "[IA]",
    which is worse than the honest default.
    """
    blob = "\n".join(t for t in texts if t)
    if not blob.strip():
        return DEFAULT_LANG
    cyr = len(CYRILLIC_RE.findall(blob))
    lat = len(LATIN_RE.findall(blob))
    if cyr < 3 or cyr * 2 < lat:
        return DEFAULT_LANG
    low = blob.lower()
    uk = sum(low.count(ch) for ch in UK_ONLY) + 3 * sum(w in low for w in UK_WORDS)
    ru = sum(low.count(ch) for ch in RU_ONLY) + 3 * sum(w in low for w in RU_WORDS)
    if uk > ru:
        return "uk"
    # Cyrillic with no marker either way is far more often Russian than not,
    # and the owner can pin the roster entry if a particular chat isn't.
    return "ru"


def prefix_for(lang):
    return LANG_PREFIXES.get((lang or "").lower(), LANG_PREFIXES[DEFAULT_LANG])


class FriendChat:
    """One watched conversation."""

    def __init__(self, jid, label="", kind="dm", mode="draft", lang="auto",
                 aliases=(), notes="", person="", grants=(), persona="",
                 group_auto=False, lane="", case_files=()):
        self.jid = jid
        self.label = label or jid
        self.kind = kind if kind in KINDS else "dm"
        self.mode = mode if mode in MODES else "draft"
        self.lang = lang or "auto"
        self.aliases = list(aliases or ())
        self.notes = notes or ""
        # The human behind the chat, when more than one chat is them --
        # see the module docstring. Empty means "this chat stands alone".
        self.person = person or ""
        # Capability names (wa_watcher_common.GRANT_TOOLS, or
        # "mailbox:<acct>" for one person's own mailbox) this chat is
        # given -- validated in load_roster, not here, since a value
        # reaching this constructor directly (tests, `wadraft watch`) is
        # code's, not a roster file's, to get right. Read by
        # friend_ai_watcher.allowed_tools/classify_and_answer to widen this
        # chat's turn's tools and prompt to match.
        self.grants = list(grants or ())
        # A persona file's bare name (personas/<persona>.md). Read by
        # friend_ai_watcher.classify_and_answer (via wa_watcher_common.
        # load_persona) to replace this chat's identity paragraph.
        self.persona = persona or ""
        # Whether a *group* chat may answer itself -- the single exception to
        # the rule in the module docstring, and the only thing that lifts it.
        # Settable ONLY by editing the roster file by hand: no bin/wadraft
        # subcommand writes it, deliberately, so a mistyped message from the
        # owner's phone can never turn a room full of people into an
        # unattended one. `mode` still has to be "auto" on top of it, so the
        # flag reads as "this group is ALLOWED to answer itself" and the mode
        # as "it does" -- which keeps `wadraft mode <group> draft` working as
        # the ordinary way to stop it.
        self.group_auto = bool(group_auto)
        # The project lane this chat's turns run in, by prefix -- see the
        # module docstring. Also what lane_notes pulls on: a pinned chat's
        # new messages are offered to that lane's own session, which judges
        # them and files what bears on the case.
        # Read by friend_ai_watcher.lane_for, which turns
        # it into the cwd of the reply turn, the directory its transcript is
        # written to, and a paragraph in the prompt naming the project.
        self.lane = lane or ""
        # Which of the lane's files are this chat's own person's, as globs
        # relative to the lane directory ("notes/<name>.*"). A lane is often
        # several people's case, and the prompt already says the others'
        # files are off limits; this is the other half, telling the turn
        # where its own person's are so it looks there first. Held per row
        # rather than derived from `person`: a relative helping somebody
        # with their case shares their `person` without sharing their file.
        self.case_files = list(case_files or ())

    def __repr__(self):
        return f"<FriendChat {self.label} {self.kind}/{self.mode}>"

    @property
    def may_autopilot(self):
        """Autopilot is a 1:1 privilege, unless a group was hand-granted it.
        See the module docstring and group_auto above."""
        if self.mode != "auto":
            return False
        return self.kind == "dm" or self.group_auto

    def language(self, samples=()):
        """The chat's language: pinned in the roster, or read off the text."""
        if self.lang and self.lang != "auto":
            return self.lang
        return detect_language(samples)

    def prefix(self, samples=()):
        return prefix_for(self.language(samples))

    def to_json(self):
        return {
            "label": self.label,
            "kind": self.kind,
            "mode": self.mode,
            "lang": self.lang,
            "aliases": self.aliases,
            "notes": self.notes,
            "person": self.person,
            "grants": self.grants,
            "persona": self.persona,
            "group_auto": self.group_auto,
            "lane": self.lane,
            "case_files": self.case_files,
        }

    def matches(self, term):
        """Does this chat answer to `term` typed in the self-chat?"""
        t = (term or "").strip().lower()
        if not t:
            return False
        if t == self.jid.lower():
            return True
        names = [self.label.lower()] + [a.lower() for a in self.aliases]
        if self.person:
            names.append(self.person.lower())
        return any(t == n or t in n for n in names)


class Person:
    """Somebody the owner talks to, and the numbers/chat that are them."""

    def __init__(self, name, phones=(), aliases=(), dm=""):
        self.name = name
        self.phones = [str(p) for p in (phones or ())]
        self.aliases = list(aliases or ())
        self.dm = dm or ""

    def to_json(self):
        return {"phones": self.phones, "aliases": self.aliases, "dm": self.dm}

    def matches(self, term):
        t = (term or "").strip().lower()
        if not t:
            return False
        names = [self.name.lower()] + [a.lower() for a in self.aliases]
        return any(t == n or t in n for n in names) or t in self.phones


class Roster:
    def __init__(self, chats=None, people=None, path=None):
        self.chats = chats or {}
        self.people = people or {}
        self.path = Path(path) if path else roster_path()

    def active(self):
        """Chats the watcher should actually read, newest cursor per chat."""
        return [c for c in self.chats.values() if c.mode != "off"]

    def find(self, term):
        """Chats matching a name, alias or JID -- exact match wins outright."""
        t = (term or "").strip().lower()
        exact = [c for c in self.chats.values()
                 if t == c.jid.lower() or t == c.label.lower()
                 or t in [a.lower() for a in c.aliases]]
        if exact:
            return exact
        return [c for c in self.chats.values() if c.matches(term)]

    def identity_chats(self, chat):
        """Every chat that is the same human as `chat`, oldest label first.

        Just `[chat]` unless it names a person -- the merge is opt-in, because
        guessing that two JIDs are one person from a name or a number is
        exactly the mistake that would paste one friend's history into
        another friend's prompt.
        """
        if not chat.person:
            return [chat]
        who = chat.person.strip().lower()
        same = [c for c in self.chats.values()
                if c.person.strip().lower() == who]
        return sorted(same, key=lambda c: c.label.lower()) or [chat]

    def find_people(self, term):
        return [p for p in self.people.values() if p.matches(term)]

    def to_json(self):
        return {
            "chats": {jid: c.to_json() for jid, c in self.chats.items()},
            "people": {n: p.to_json() for n, p in self.people.items()},
        }

    def save(self, path=None):
        target = Path(path) if path else self.path
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(json.dumps(self.to_json(), indent=2, ensure_ascii=False) + "\n")
        os.replace(tmp, target)


def roster_path():
    return Path(os.environ.get("WHATSAPP_FRIENDS_FILE") or DEFAULT_ROSTER_PATH)


def _row_warn(jid, field, value, why):
    """One log line for a roster row that failed validation -- printed
    rather than raised, since the chat still has to load, just with the
    safe default for that one field. Goes to stderr, same as this repo's
    other load-time diagnostics (see whisper_transcribe.py), because
    load_roster is called from several processes with no log file of its
    own to write into."""
    print(f"friends: {jid}: {field}={value!r} {why} -- using the default",
          file=sys.stderr)


def _valid_grants(jid, value):
    """`value` as a list of grant names (GRANT_TOOLS keys, or
    "mailbox:<acct>"), or [] if it is not a list or names a capability
    wa_watcher_common does not know."""
    if value in ((), [], None):
        return []
    if not isinstance(value, list):
        _row_warn(jid, "grants", value, "is not a list")
        return []
    unknown = [g for g in value if not known_grant(g)]
    if unknown:
        _row_warn(jid, "grants", value, f"names unknown capability {unknown!r}")
        return []
    if "mybenefits" in value:
        # Somebody's benefits case, so only on the chat holding the mailbox
        # that account signs in as -- dropped, not the whole row, otherwise.
        box = mybenefits_box()
        if not box or f"mailbox:{box}" not in value:
            _row_warn(jid, "grants", value, "gives mybenefits to a chat without "
                      "the mailbox that account signs in as; dropping mybenefits")
            return [g for g in value if g != "mybenefits"]
    return list(value)


def _valid_persona(jid, value):
    """`value` as a bare persona slug, or "" if it is not a safe one."""
    if not value:
        return ""
    if not isinstance(value, str) or not PERSONA_SLUG_RE.match(value):
        _row_warn(jid, "persona", value, "is not a bare letters/digits/-/_ slug")
        return ""
    return value


def _valid_lane(jid, value):
    """`value` as a bare lane prefix, or "" if it is not one."""
    if not value:
        return ""
    if not isinstance(value, str) or not LANE_SLUG_RE.match(value):
        _row_warn(jid, "lane", value, "is not a bare lane prefix")
        return ""
    return value


def _valid_case_files(jid, value):
    """`value` as a list of relative globs, or [] if it is not one. A
    pattern that is absolute or climbs out with .. would point a turn
    outside its own lane, so it is refused rather than followed."""
    if value in ((), [], None):
        return []
    if (not isinstance(value, list)
            or not all(isinstance(g, str) and g and not g.startswith(("/", "~"))
                       and ".." not in g.split("/") for g in value)):
        _row_warn(jid, "case_files", value, "is not a list of relative globs")
        return []
    return list(value)


def _valid_group_auto(jid, value):
    """`value` as a bool, or False if it is not one (json null included --
    a roster row omitting the key hits the row.get default below instead,
    so this only ever sees a value somebody actually wrote)."""
    if isinstance(value, bool):
        return value
    _row_warn(jid, "group_auto", value, "is not true/false")
    return False


def load_roster(path=None):
    """The roster, or an empty one when the file is absent or malformed.

    Same reasoning as lanes.load_lanes: a config file that fails to parse
    must not take the watcher down with it -- an empty roster answers
    nothing, which is the safe failure for a bot that posts to other
    people's chats. A single row surviving with a bad `grants`, `persona`
    or `group_auto` follows the same rule one level down: that one field
    falls back to its safe default (and prints why, see _row_warn) rather
    than the whole roster failing to load over one typo.
    """
    target = Path(path) if path else roster_path()
    try:
        raw = json.loads(target.read_text())
    except (OSError, ValueError):
        return Roster(path=target)
    chats = {}
    for jid, row in (raw.get("chats") or {}).items():
        row = row or {}
        chats[jid] = FriendChat(
            jid,
            label=row.get("label", ""),
            kind=row.get("kind", "dm"),
            mode=row.get("mode", "draft"),
            lang=row.get("lang", "auto"),
            aliases=row.get("aliases", ()),
            notes=row.get("notes", ""),
            person=row.get("person", ""),
            grants=_valid_grants(jid, row.get("grants", [])),
            persona=_valid_persona(jid, row.get("persona", "")),
            group_auto=_valid_group_auto(jid, row.get("group_auto", False)),
            lane=_valid_lane(jid, row.get("lane", "")),
            case_files=_valid_case_files(jid, row.get("case_files", [])),
        )
    people = {}
    for name, row in (raw.get("people") or {}).items():
        row = row or {}
        people[name] = Person(
            name,
            phones=row.get("phones", ()),
            aliases=row.get("aliases", ()),
            dm=row.get("dm", ""),
        )
    return Roster(chats, people, path=target)
