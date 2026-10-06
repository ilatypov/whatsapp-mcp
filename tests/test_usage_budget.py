"""Tests for the per-chat share of the account's rate windows.

The behaviour worth protecting is the shape of the degradation, not the
arithmetic: a chat that has eaten its share stops having its *optional*
attachments described, keeps having the one it is actually being asked about
described, and never loses a voice note -- whisper is local and costs the
windows nothing at all.
"""

import os
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "test@s.whatsapp.net")

import usage_budget  # noqa: E402


def windows(five, seven, five_resets_at=None):
    five_window = {"utilization": five}
    if five_resets_at is not None:
        five_window["resetsAt"] = five_resets_at
    return {"unifiedWindows": {"five_hour": five_window,
                               "seven_day": {"utilization": seven}}}


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "budget.json")

    def spend(self, chat, cost, kind="reply"):
        usage_budget.record(chat, cost, kind=kind, path=self.path)

    def test_a_chat_under_its_share_may_keep_spending(self):
        usage_budget.note_windows(windows(0.40, 0.20), path=self.path)
        self.spend("quiet@x", 1.0)
        for other in range(9):
            self.spend(f"other{other}@x", 1.0)
        allowed, why = usage_budget.may_spend("quiet@x", path=self.path)
        self.assertTrue(allowed, why)

    def test_a_chat_over_its_share_stops_paying_for_optional_media(self):
        usage_budget.note_windows(windows(0.80, 0.20), path=self.path)
        self.spend("loud@x", 8.0)
        self.spend("other@x", 2.0)
        allowed, why = usage_budget.may_spend("loud@x", path=self.path)
        self.assertFalse(allowed)
        self.assertIn("five_hour", why)

    def test_the_message_being_answered_gets_more_room_than_a_referenced_one(self):
        # 0.5 * 0.5 = 25% of the five-hour window: past the 20% cap, inside
        # the doubled one the triggering attachment is read under.
        usage_budget.note_windows(windows(0.50, 0.10), path=self.path)
        self.spend("chat@x", 1.0)
        self.spend("other@x", 1.0)
        self.assertFalse(usage_budget.may_spend("chat@x", path=self.path)[0])
        self.assertTrue(
            usage_budget.may_spend("chat@x", essential=True, path=self.path)[0])

    def test_a_stale_utilization_reading_is_not_used(self):
        usage_budget.note_windows(windows(0.90, 0.90), path=self.path)
        self.spend("chat@x", 1.0)
        self.assertFalse(usage_budget.may_spend("chat@x", path=self.path)[0])
        # Hours later the same reading describes windows that have rolled --
        # the gate falls back to raw spend, which this chat is well under.
        later = time.time() + usage_budget.UTILIZATION_MAX_AGE + 60
        allowed, _why = usage_budget.may_spend("chat@x", path=self.path, now=later)
        self.assertTrue(allowed, _why)

    def test_with_no_reading_at_all_the_cost_backstop_still_binds(self):
        self.spend("chat@x", usage_budget.CHAT_COST_CEILING["five_hour"] + 1)
        allowed, why = usage_budget.may_spend("chat@x", path=self.path)
        self.assertFalse(allowed)
        self.assertIn("backstop", why)

    def test_an_unkeyed_caller_is_not_gated_at_all(self):
        # The family watcher and anything predating the budget pass no key;
        # they keep the behaviour they had.
        usage_budget.note_windows(windows(0.99, 0.99), path=self.path)
        self.spend("chat@x", 50.0)
        self.assertTrue(usage_budget.may_spend(None, path=self.path)[0])

    def test_window_reading_carries_resets_at_past_the_freshness_window(self):
        reset_epoch = time.time() + 1800
        usage_budget.note_windows(windows(0.92, 0.10, five_resets_at=reset_epoch),
                                  path=self.path)
        reading = usage_budget.window_reading("five_hour", path=self.path)
        self.assertAlmostEqual(reading["utilization"], 0.92)
        self.assertEqual(reading["resets_at"], reset_epoch)
        # Hours later the utilization reading is stale and dropped, but the
        # reset time it carried is still a plain fact about the window.
        later = time.time() + usage_budget.UTILIZATION_MAX_AGE + 60
        stale = usage_budget.window_reading("five_hour", path=self.path, now=later)
        self.assertIsNone(stale["utilization"])
        self.assertEqual(stale["resets_at"], reset_epoch)

    def test_junk_is_survived_and_free_calls_are_not_ledgered(self):
        usage_budget.note_windows(None, path=self.path)
        usage_budget.record("chat@x", None, path=self.path)
        usage_budget.record("chat@x", 0, path=self.path)
        usage_budget.record(None, 1.0, path=self.path)
        self.assertEqual(
            usage_budget.estimate("chat@x", path=self.path)["five_hour"]["used"], 0)
        self.assertIsNone(usage_budget.summary("chat@x", path=self.path))


class DescribeMediaBudgetTests(unittest.TestCase):
    """The gate as describe_media actually applies it."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "budget.json")
        self.cache = os.path.join(self.dir.name, "media.json")
        self.log = os.path.join(self.dir.name, "w.log")
        import wa_watcher_common
        self.common = wa_watcher_common
        self._cache_path = wa_watcher_common.MEDIA_CACHE_PATH
        wa_watcher_common.MEDIA_CACHE_PATH = self.cache
        self.addCleanup(setattr, wa_watcher_common, "MEDIA_CACHE_PATH",
                        self._cache_path)
        self._state = usage_budget.STATE_PATH
        usage_budget.STATE_PATH = self.path
        self.addCleanup(setattr, usage_budget, "STATE_PATH", self._state)

    def over_budget(self):
        usage_budget.note_windows(windows(0.90, 0.90), path=self.path)
        usage_budget.record("chat@x", 5.0, path=self.path)

    def test_an_optional_image_is_skipped_rather_than_described(self):
        self.over_budget()
        calls = []
        with unittest.mock.patch.object(
                self.common.subprocess, "run",
                lambda *a, **k: calls.append(a) or None):
            desc = self.common.describe_media("M1", "/tmp/x.jpg", "image",
                                              self.log, budget_key="chat@x")
        self.assertIsNone(desc)
        self.assertEqual(calls, [], "no model call should have been made")

    def test_a_voice_note_is_transcribed_whatever_the_budget_says(self):
        self.over_budget()
        with unittest.mock.patch.object(self.common, "transcribe_audio",
                                        lambda *a, **k: "привет"):
            desc = self.common.describe_media("M2", "/tmp/x.ogg", "audio",
                                              self.log, budget_key="chat@x")
        self.assertIn("привет", desc)

    def test_a_cached_description_is_returned_over_budget(self):
        self.over_budget()
        self.common._save_media_cache({"M3": "a dog"})
        self.assertEqual(
            self.common.describe_media("M3", "/tmp/x.jpg", "image", self.log,
                                       budget_key="chat@x"),
            "a dog")


if __name__ == "__main__":
    unittest.main()
