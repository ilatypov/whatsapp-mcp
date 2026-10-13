#!/usr/bin/env python3
"""An agent asking somebody a question writes it one way and only one way.

`wadraft say <name> --draft --raw "text"`. Both flags carry policy rather
than taste: without --draft a turn nobody is watching puts a message into
another person's chat under the owner's name, and without --raw that chat's
composing agent rewrites the question, or reads part of it as an aside and
refuses the whole note. The rule is prompt text, so nothing breaks when it
goes missing -- these pin it in place, in the direct prompt, in every lane
prompt, and in the skills that describe the same command.

Run with: python3 -m unittest discover -s tests
"""
import os
import re
import sys
import unittest
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("WHATSAPP_SELF_CHAT_JID", "test@s.whatsapp.net")
os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "test@s.whatsapp.net")

import lanes                      # noqa: E402
import direct_session_watcher as direct  # noqa: E402

_path = ROOT / "bin" / "wadraft"
_spec = spec_from_file_location(
    "wadraft", _path, loader=SourceFileLoader("wadraft", str(_path)))
wadraft = module_from_spec(_spec)
_spec.loader.exec_module(wadraft)

RULE = direct.ASK_A_FRIEND_RULE


class RuleText(unittest.TestCase):
    def test_prescribes_the_whole_invocation(self):
        self.assertIn("say <name> --draft --raw", RULE)
        self.assertIn("--attach <offer|path>", RULE)

    def test_says_both_flags_are_required(self):
        self.assertIn("Never leave either flag off", RULE)

    def test_explains_each_flag(self):
        self.assertIn("queues the message for the user", RULE)
        self.assertIn("keeps the words you chose", RULE)

    def test_says_the_answer_is_not_this_turn(self):
        self.assertIn("will not reach you this turn", RULE)

    def test_names_the_script_by_absolute_path(self):
        # A lane's cwd is its own project, so a bare `wadraft` would not run.
        self.assertIn(str(ROOT / "bin" / "wadraft"), RULE)

    def test_keeps_the_house_voice(self):
        self.assertNotIn("—", RULE)


class WhereItIsCarried(unittest.TestCase):
    def test_direct_prompt(self):
        for with_mcp in (False, True):
            with self.subTest(with_mcp=with_mcp):
                self.assertIn(RULE, direct.direct_system_prompt(with_mcp))

    def test_lane_prompt(self):
        lane = lanes.Lane("vz", "/tmp", "sess", "Test")
        self.assertIn(RULE, direct.lane_system_prompt(lane))

    def test_every_configured_lane(self):
        for lane in lanes.load_lanes().values():
            with self.subTest(lane.prefix):
                self.assertIn(RULE, direct.lane_system_prompt(lane))

    def test_no_prompt_still_shows_the_bare_form(self):
        # The old `say <name> "text"` example is what an agent would copy.
        prompts = [direct.direct_system_prompt(False),
                   direct.direct_system_prompt(True),
                   direct.lane_system_prompt(lanes.Lane("vz", "/tmp", "s", "T"))]
        for p in prompts:
            for m in re.finditer(r"say <name>([^`]*)`", p):
                self.assertIn("--raw", m.group(1))


class TheCommandTakesIt(unittest.TestCase):
    """The prescribed line has to parse, in that order, with the text last."""

    def parse(self, argv):
        return wadraft.build_parser().parse_args(argv)

    def test_flags_before_the_quoted_text(self):
        args = self.parse(["say", "Anna", "--draft", "--raw", "ask her when"])
        self.assertTrue(args.draft)
        self.assertTrue(args.raw)
        self.assertEqual(wadraft.joined(args.text), "ask her when")

    def test_with_an_attachment(self):
        args = self.parse(
            ["say", "Anna", "--draft", "--raw", "--attach", "f3", "here it is"])
        self.assertEqual(args.attach, "f3")
        self.assertTrue(args.draft and args.raw)
        self.assertEqual(wadraft.joined(args.text), "here it is")


class SkillsAgree(unittest.TestCase):
    def test_drafts_skill(self):
        s = (ROOT / "skills" / "whatsapp-drafts" / "SKILL.md").read_text()
        self.assertIn("wadraft say <name> --draft --raw", s)

    def test_handoff_skill(self):
        s = (ROOT / "skills" / "file-handoff" / "SKILL.md").read_text()
        self.assertNotIn('wadraft say <name> "..." --attach', s)
        self.assertIn("--draft --raw --attach", s)


if __name__ == "__main__":
    unittest.main()
