"""Tests for the usage footer -- when a reply says how much window is left.

The numbers come free with every turn (a stream-json `rate_limit_event`), so
the only judgment here is when to put one in front of the user. Silence below
the thresholds is the behaviour worth protecting: a footer on every message
is noise, and noise is what stops being read before the one time it matters.
"""

import datetime
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "test@s.whatsapp.net")

from wa_watcher_common import rate_limit_note, rate_limit_summary  # noqa: E402


def info(five, seven, status="allowed", hours=2):
    now = datetime.datetime.now()
    at = int((now + datetime.timedelta(hours=hours)).timestamp())
    return {
        "status": status,
        "unifiedWindows": {
            "five_hour": {"utilization": five, "resetsAt": at},
            "seven_day": {"utilization": seven, "resetsAt": at},
        },
    }


class RateLimitNoteTests(unittest.TestCase):
    def test_quiet_when_there_is_nothing_to_act_on(self):
        self.assertIsNone(rate_limit_note(info(0.14, 0.29)))

    def test_five_hour_past_half_is_shown_with_its_reset(self):
        note = rate_limit_note(info(0.72, 0.29))
        self.assertIn("5h 72%", note)
        self.assertIn("resets", note)
        self.assertNotIn("7d", note)

    def test_seven_day_has_its_own_higher_floor(self):
        self.assertIsNone(rate_limit_note(info(0.10, 0.60)))
        self.assertIn("7d 84%", rate_limit_note(info(0.10, 0.84)))

    def test_both_windows_in_one_line(self):
        note = rate_limit_note(info(0.90, 0.95))
        self.assertTrue(note.startswith("(") and note.endswith(")"))
        self.assertIn("5h 90%", note)
        self.assertIn("7d 95%", note)

    def test_a_refused_turn_is_shown_whatever_the_numbers_say(self):
        note = rate_limit_note(info(0.02, 0.02, status="rejected"))
        self.assertIn("5h 2%", note)

    def test_a_reset_today_is_a_clock_and_a_later_one_names_its_day(self):
        today = rate_limit_note(info(0.9, 0.1, hours=1))
        later = rate_limit_note(info(0.9, 0.1, hours=30))
        self.assertRegex(today, r"resets \d+:\d\d [AP]M\)")
        self.assertRegex(later, r"resets [A-Z][a-z]{2} \d+:\d\d [AP]M\)")

    def test_junk_and_missing_fields_are_survived(self):
        self.assertIsNone(rate_limit_note(None))
        self.assertIsNone(rate_limit_note({}))
        self.assertIsNone(rate_limit_note({"unifiedWindows": {"five_hour": {}}}))
        self.assertIsNone(rate_limit_summary(None))
        # A reset time we cannot read costs the clock, not the whole line.
        broken = info(0.9, 0.1)
        broken["unifiedWindows"]["five_hour"]["resetsAt"] = "not a time"
        self.assertEqual(rate_limit_note(broken), "(5h 90%)")


class RateLimitSummaryTests(unittest.TestCase):
    def test_log_line_carries_both_windows_below_the_floors(self):
        self.assertEqual(rate_limit_summary(info(0.14, 0.29)), "5h 14% 7d 29%")

    def test_log_line_names_a_non_allowed_status(self):
        self.assertIn("rejected", rate_limit_summary(info(0.1, 0.1, status="rejected")))


if __name__ == "__main__":
    unittest.main()
