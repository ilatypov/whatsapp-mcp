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
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "test@s.whatsapp.net")

import wa_watcher_common  # noqa: E402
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

    def test_always_reports_both_windows_however_low(self):
        # The owner's own chat asked for the numbers on every reply: this is
        # the status line, not a warning, so no floor applies to it.
        note = rate_limit_note(info(0.03, 0.01), always=True)
        self.assertIn("5h 3%", note)
        self.assertIn("7d 1%", note)
        self.assertIn("resets", note)

    def test_always_still_has_nothing_to_say_without_a_reading(self):
        self.assertIsNone(rate_limit_note(None, always=True))
        self.assertIsNone(rate_limit_note({}, always=True))

    def test_junk_and_missing_fields_are_survived(self):
        self.assertIsNone(rate_limit_note(None))
        self.assertIsNone(rate_limit_note({}))
        self.assertIsNone(rate_limit_note({"unifiedWindows": {"five_hour": {}}}))
        self.assertIsNone(rate_limit_summary(None))
        # A reset time we cannot read costs the clock, not the whole line.
        broken = info(0.9, 0.1)
        broken["unifiedWindows"]["five_hour"]["resetsAt"] = "not a time"
        self.assertEqual(rate_limit_note(broken), "(5h 90%)")


class ResetClockZoneTests(unittest.TestCase):
    """The reset is one instant; which clock it is named in is not.

    This host runs on UTC and the people reading these replies do not, so a
    reset rendered from the host clock tells a reader several zones away to
    wait hours longer than they actually have to.
    """

    def clock(self, epoch, zone):
        with unittest.mock.patch.object(wa_watcher_common, "LOCAL_TZ_NAME", zone):
            return wa_watcher_common._rate_reset_clock(epoch)

    def test_the_reset_is_named_in_the_owners_zone(self):
        # 2026-09-22 22:50 UTC is 12:50 AM in Berlin and 7:50 AM in Tokyo.
        epoch = int(datetime.datetime(2026, 9, 22, 22, 50,
                                      tzinfo=datetime.timezone.utc).timestamp())
        self.assertIn("12:50 AM", self.clock(epoch, "Europe/Berlin"))
        self.assertIn("7:50 AM", self.clock(epoch, "Asia/Tokyo"))

    def test_a_zone_the_system_does_not_know_falls_back_to_the_host_clock(self):
        # A typo in WHATSAPP_TZ costs the zone, not the reply.
        epoch = int(datetime.datetime(2026, 9, 22, 22, 50,
                                      tzinfo=datetime.timezone.utc).timestamp())
        self.assertRegex(self.clock(epoch, "Mars/Olympus"), r"\d+:\d\d [AP]M")


class RateLimitSummaryTests(unittest.TestCase):
    def test_log_line_carries_both_windows_below_the_floors(self):
        self.assertEqual(rate_limit_summary(info(0.14, 0.29)), "5h 14% 7d 29%")

    def test_log_line_names_a_non_allowed_status(self):
        self.assertIn("rejected", rate_limit_summary(info(0.1, 0.1, status="rejected")))


if __name__ == "__main__":
    unittest.main()
