#!/usr/bin/env python3
"""Every prompt that writes a message carries the shared voice rule.

The rule is what keeps a reply from arriving as a report: no headings, no
list of points, nothing flagged as the important part, no long dash, no
advice nobody asked for. It is easy to drop a slot from a prompt and never
notice, since a missing rule shows up only as tone.
"""
import os
import re
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("WHATSAPP_FRIENDS_LOG",
                       os.path.join(tempfile.gettempdir(), "friend_ai_watcher_test.log"))
os.environ.setdefault("WHATSAPP_SELF_CHAT_JID", "test@s.whatsapp.net")
os.environ.setdefault("WHATSAPP_FAMILY_CHAT_JID", "fam@g.us")

import lanes                      # noqa: E402
import direct_session_watcher     # noqa: E402
import family_ai_watcher          # noqa: E402
import friend_ai_watcher          # noqa: E402
from wa_watcher_common import PURPOSE_RULES, SCOPE_RULES, VOICE_RULES  # noqa: E402


class VoiceRuleText(unittest.TestCase):
    def test_says_what_it_forbids(self):
        for phrase in ("VOICE.", "long dash", "double hyphen", "headings",
                       "numbered or bulleted points"):
            self.assertIn(phrase, VOICE_RULES)

    def test_practises_what_it_preaches(self):
        # A rule against dashes written with dashes teaches the dash.
        self.assertNotIn("—", VOICE_RULES)
        self.assertNotIn("–", VOICE_RULES)


class DirectAndLanes(unittest.TestCase):
    def test_direct_prompt(self):
        for with_mcp in (False, True):
            self.assertIn(VOICE_RULES,
                          direct_session_watcher.direct_system_prompt(with_mcp))

    def test_lane_prompt(self):
        lane = lanes.Lane("vz", "/tmp", "sess", "Test")
        self.assertIn(VOICE_RULES, direct_session_watcher.lane_system_prompt(lane))


class WatcherPrompts(unittest.TestCase):
    def prompts(self):
        return {
            "family reply": family_ai_watcher.CLASSIFY_PROMPT,
            "friend reply": friend_ai_watcher.CLASSIFY_PROMPT,
            "friend compose": friend_ai_watcher.COMPOSE_PROMPT,
            "friend amend": friend_ai_watcher.AMEND_PROMPT,
        }

    def test_each_has_a_voice_slot(self):
        for name, tmpl in self.prompts().items():
            with self.subTest(name):
                self.assertIn("voice_note", re.findall(r"\{(\w+)\}", tmpl))


class ScopeRuleText(unittest.TestCase):
    """A reply-writing turn is one message, not a repair job.

    A garbled whisper transcript once sent a drafting turn looking for the
    .ogg, grepping the repo and writing a script, all of it denied, before
    it answered SKIP. The rule is what tells it to answer from what it was
    handed.
    """

    def test_says_what_it_forbids(self):
        for phrase in ("SCOPE.", "one message", "garbled",
                       "do not write or run anything"):
            self.assertIn(phrase, SCOPE_RULES)

    def test_no_long_dashes_either(self):
        self.assertNotIn("\u2014", SCOPE_RULES)

    def test_every_chat_prompt_has_a_scope_slot(self):
        prompts = {
            "family reply": family_ai_watcher.CLASSIFY_PROMPT,
            "friend reply": friend_ai_watcher.CLASSIFY_PROMPT,
            "friend compose": friend_ai_watcher.COMPOSE_PROMPT,
            "friend amend": friend_ai_watcher.AMEND_PROMPT,
        }
        for name, tmpl in prompts.items():
            with self.subTest(name):
                self.assertIn("scope_note", re.findall(r"\{(\w+)\}", tmpl))


class PurposeRuleText(unittest.TestCase):
    """A reply is for the person it is written to, not for the owner's role in
    it.

    Drafts kept routing other people through the owner -- offering to pass a
    question along to somebody they could ask themselves, and closing by
    asking to be kept in the loop -- which turns the owner into a checkpoint
    on business that was never theirs.
    """

    def test_says_what_it_forbids(self):
        rendered = PURPOSE_RULES.format(owner="Owner", who="Anna")
        for phrase in ("PURPOSE.", "talk directly", "kept in the loop",
                       "obstacle"):
            self.assertIn(phrase, rendered)

    def test_it_still_allows_the_answers_that_are_the_owner_s(self):
        rendered = PURPOSE_RULES.format(owner="Owner", who="Anna")
        self.assertIn("only when the answer is genuinely Owner's to give",
                      rendered)

    def test_no_long_dashes_either(self):
        self.assertNotIn("\u2014", PURPOSE_RULES)

    def test_no_signature_and_no_pretended_record(self):
        # Drafts signed off with the owner's name, and told people a date
        # was "written in the calendar" by a turn with no way to write one.
        rendered = PURPOSE_RULES.format(owner="Owner", who="Anna")
        self.assertIn("Do not sign the message", rendered)
        self.assertIn("unless a tool you ran this turn actually did it",
                      rendered)

    def test_friend_turns_may_search_the_web(self):
        self.assertIn("WebSearch", friend_ai_watcher.allowed_tools().split())

    def test_both_reply_prompts_have_a_purpose_slot(self):
        prompts = {
            "family reply": family_ai_watcher.CLASSIFY_PROMPT,
            "friend reply": friend_ai_watcher.CLASSIFY_PROMPT,
        }
        for name, tmpl in prompts.items():
            with self.subTest(name):
                self.assertIn("purpose_note", re.findall(r"\{(\w+)\}", tmpl))


if __name__ == "__main__":
    unittest.main(verbosity=0)
