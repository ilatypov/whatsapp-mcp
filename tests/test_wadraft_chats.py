"""Tests for `wadraft chats`, the roster as it is read out into WhatsApp.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root, or this file on its own.

The listing used to be one wide row per chat -- label, kind, mode, language,
aliases, person, every sibling identity -- which reached 180 characters and
wrapped several times on a phone, and it repeated a chat note identically on
each of a person's identities. So what is asserted here is shape: every line
a chat contributes stays narrow, and a shared note is printed once.
"""

import io
import sys
import unittest
import unittest.mock
from argparse import Namespace
from contextlib import redirect_stdout
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import friends  # noqa: E402

# bin/wadraft has no .py suffix, so it is loaded by path rather than imported.
_path = ROOT / "bin" / "wadraft"
_spec = spec_from_file_location(
    "wadraft", _path, loader=SourceFileLoader("wadraft", str(_path)))
wadraft = module_from_spec(_spec)
_spec.loader.exec_module(wadraft)

NOTE = ("These two chats are one household, linked by the owner, so read "
        "their histories as a single running conversation rather than as two "
        "strangers who happen to ask similar questions.") * 2


def roster_with(note=NOTE):
    roster = friends.Roster(path=None)
    roster.chats = {
        "1@s.whatsapp.net": friends.FriendChat(
            "1@s.whatsapp.net", label="Zed", kind="dm", mode="auto",
            lang="ru", notes=note, person="Zed Zedovych"),
        "2@lid": friends.FriendChat(
            "2@lid", label="Zed-lid", kind="dm", mode="draft", lang="ru",
            notes=note, person="Zed Zedovych"),
        "3@g.us": friends.FriendChat(
            "3@g.us", label="Some Group", kind="group", mode="draft",
            lang="en", aliases=["grp"]),
    }
    roster.people = {"Zed Zedovych": friends.Person(
        "Zed Zedovych", phones=["1", "2"], dm="1@s.whatsapp.net")}
    return roster


def run(roster, **flags):
    args = Namespace(**{"notes": False, **flags})
    out = io.StringIO()
    with unittest.mock.patch.object(wadraft.drafts, "pending", return_value=[]):
        with redirect_stdout(out):
            wadraft.cmd_chats(args, roster)
    return out.getvalue().splitlines()


class ChatsTests(unittest.TestCase):
    def test_no_line_wraps_on_a_phone(self):
        for line in run(roster_with(note="")):
            self.assertLessEqual(len(line), 40, line)

    def test_note_is_trimmed_and_flagged(self):
        lines = run(roster_with())
        notes = [l for l in lines if l.strip().startswith("note:")]
        self.assertTrue(all(len(l) <= wadraft.NOTE_PREVIEW + 12 for l in notes), notes)
        self.assertIn("\n".join(lines).count("--notes"), (1,))

    def test_shared_note_printed_once(self):
        lines = run(roster_with())
        full = [l for l in lines if l.strip().startswith("note:")
                and not l.strip().startswith("note: same as")]
        echo = [l for l in lines if l.strip().startswith("note: same as")]
        self.assertEqual(len(full), 1, lines)
        self.assertEqual(echo, ["  note: same as Zed"])

    def test_notes_flag_prints_the_whole_note(self):
        lines = run(roster_with(), notes=True)
        self.assertIn("  note: " + " ".join(NOTE.split()), lines)

    def test_identities_stand_together_and_are_numbered(self):
        lines = run(roster_with(note=""))
        self.assertEqual([l for l in lines if "of 2" in l],
                         ["  Zed Zedovych (1 of 2)", "  Zed Zedovych (2 of 2)"])
        self.assertLess(lines.index("Zed"), lines.index("Zed-lid"))

    def test_person_without_a_chat_is_named(self):
        roster = roster_with(note="")
        roster.people["Gone Away"] = friends.Person("Gone Away")
        self.assertIn("Gone Away: no watched chat", run(roster))


if __name__ == "__main__":
    unittest.main()
