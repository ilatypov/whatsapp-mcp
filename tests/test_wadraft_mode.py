"""Tests for `wadraft mode`, and for the one thing it must never be able to do.

Autopilot in a group is refused (friends.py says why): a wrong draft costs the
owner a glance, a wrong unreviewed message is read by everyone in the room
before it can be pulled back. The single exception is a group carrying
`group_auto` in the roster file, which is how the owner's own family group
answers unattended -- and the point of that flag is that only a hand edit of
the file grants it. So what is asserted here is both halves: the flag works,
and no subcommand of bin/wadraft can write it.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root, or this file on its own.
"""

import io
import json
import re
import sys
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import friends  # noqa: E402

_path = ROOT / "bin" / "wadraft"
_spec = spec_from_file_location(
    "wadraft", _path, loader=SourceFileLoader("wadraft", str(_path)))
wadraft = module_from_spec(_spec)
_spec.loader.exec_module(wadraft)


class ModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.path = self.tmp / "friends.json"

    def roster(self, **rows):
        self.path.write_text(json.dumps({"chats": rows, "people": {}}))
        return friends.load_roster(self.path)

    def run_mode(self, roster, target, mode):
        """cmd_mode's printed output, or SystemExit if it refused."""
        out = io.StringIO()
        with redirect_stdout(out):
            wadraft.cmd_mode(Namespace(target=target, mode=mode), roster)
        return out.getvalue()

    def saved(self, jid):
        return friends.load_roster(self.path).chats[jid]

    def test_a_room_without_the_flag_is_refused(self):
        roster = self.roster(**{"g@g.us": {"label": "Crew", "kind": "group"}})
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit):
            wadraft.cmd_mode(Namespace(target="Crew", mode="auto"), roster)
        self.assertIn("group", out.getvalue())
        # And it says where the exception lives, since "refused" with no way
        # forward is what makes somebody go looking for a flag to type.
        self.assertIn("group_auto", out.getvalue())
        self.assertEqual(roster.chats["g@g.us"].mode, "draft")

    def test_a_refusal_writes_nothing(self):
        roster = self.roster(**{"g@g.us": {"label": "Crew", "kind": "group"}})
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            wadraft.cmd_mode(Namespace(target="Crew", mode="auto"), roster)
        self.assertEqual(self.saved("g@g.us").mode, "draft")

    def test_a_room_carrying_the_flag_may_be_switched_on(self):
        roster = self.roster(**{
            "g@g.us": {"label": "Fam", "kind": "group", "group_auto": True}})
        out = self.run_mode(roster, "Fam", "auto")
        self.assertIn("AUTOPILOT", out)
        chat = self.saved("g@g.us")
        self.assertEqual(chat.mode, "auto")
        self.assertTrue(chat.may_autopilot)
        self.assertTrue(chat.group_auto)

    def test_switching_a_room_on_says_the_room_will_read_it(self):
        roster = self.roster(**{
            "g@g.us": {"label": "Fam", "kind": "group", "group_auto": True}})
        out = self.run_mode(roster, "Fam", "auto")
        self.assertIn("everyone in it reads", out)

    def test_a_dm_going_auto_says_nothing_about_a_room(self):
        roster = self.roster(**{"a@lid": {"label": "Anna", "kind": "dm"}})
        out = self.run_mode(roster, "Anna", "auto")
        self.assertIn("AUTOPILOT", out)
        self.assertNotIn("everyone in it", out)

    def test_turning_a_room_back_off_always_works(self):
        # The flag must never become a thing that traps a group ON: stopping
        # it from the phone is the one move that has to stay available.
        roster = self.roster(**{
            "g@g.us": {"label": "Fam", "kind": "group", "mode": "auto",
                       "group_auto": True}})
        self.assertTrue(roster.chats["g@g.us"].may_autopilot)
        out = self.run_mode(roster, "Fam", "draft")
        self.assertIn("draft", out)
        self.assertFalse(self.saved("g@g.us").may_autopilot)

    def test_an_identity_sweep_skips_a_flagless_room(self):
        # One person's chats move together, but a group among them without the
        # flag stays where it is rather than being carried along.
        roster = self.roster(**{
            "a@lid": {"label": "Anna", "kind": "dm", "person": "Anna"},
            "g@g.us": {"label": "Annas group", "kind": "group",
                       "person": "Anna"}})
        self.run_mode(roster, "Anna", "auto")
        self.assertEqual(self.saved("a@lid").mode, "auto")
        self.assertEqual(self.saved("g@g.us").mode, "draft")

    def test_an_identity_sweep_carries_a_flagged_room(self):
        roster = self.roster(**{
            "a@lid": {"label": "Anna", "kind": "dm", "person": "Anna"},
            "g@g.us": {"label": "Annas group", "kind": "group",
                       "person": "Anna", "group_auto": True}})
        self.run_mode(roster, "Anna", "auto")
        self.assertEqual(self.saved("g@g.us").mode, "auto")
        self.assertTrue(self.saved("g@g.us").may_autopilot)

    def test_no_subcommand_takes_the_flag_as_an_argument(self):
        # The whole safety of the exception rests on this and the next test:
        # nothing in bin/wadraft writes group_auto, so a message typed at the
        # self-chat cannot make a room answer unattended, whatever it says.
        parser = wadraft.build_parser()
        dests, flags = set(), set()

        def walk(p):
            for action in p._actions:
                dests.add(action.dest)
                flags.update(action.option_strings)
                choices = getattr(action, "choices", None)
                if isinstance(choices, dict):
                    for sub in choices.values():
                        if hasattr(sub, "_actions"):
                            walk(sub)
        walk(parser)
        self.assertNotIn("group_auto", dests)
        for flag in flags:
            self.assertNotIn("group", flag.lower(), flag)

    def test_nothing_in_the_script_assigns_the_flag(self):
        source = (ROOT / "bin" / "wadraft").read_text()
        writes = [l.strip() for l in source.splitlines()
                  if re.search(r"group_auto\s*=", l)]
        self.assertEqual(writes, [], writes)

    def test_watching_a_room_as_auto_is_still_refused(self):
        # A chat being watched for the first time has no entry yet, so the
        # exception cannot apply to it -- and `watch` has no way to grant it.
        # The label and kind are given so this refuses before cmd_watch goes
        # anywhere near the phone's address book.
        roster = self.roster()
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit):
            wadraft.cmd_watch(Namespace(
                target="g@g.us", label="Crew", kind="group", mode="auto",
                lang=None, alias=None, notes=None, person=None, days=None,
                no_brief=True), roster)
        self.assertIn("refused for groups", out.getvalue())
        self.assertEqual(roster.chats, {})


if __name__ == "__main__":
    unittest.main()
