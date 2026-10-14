"""The "still working" note a turn sends after a long quiet stretch.

A turn speaks only through its progress notes, and one step can run for many
minutes, which reads as a hang from the chat. The heartbeat fills only those
gaps: a turn busy with tool calls never gets one.
"""

import os
import sys
import time
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "test@s.whatsapp.net")

import direct_session_watcher as watcher  # noqa: E402


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class HeartbeatTests(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.clock = Clock()
        self.hb = watcher.Heartbeat(self.sent.append, every=180,
                                    clock=self.clock)

    def test_quiet_for_less_than_the_period_sends_nothing(self):
        self.clock.now += 179
        self.assertFalse(self.hb.beat())
        self.assertEqual(self.sent, [])

    def test_a_long_quiet_stretch_says_how_long_the_turn_has_run(self):
        self.clock.now += 180
        self.hb.beat()
        self.clock.now += 180
        self.hb.beat()
        self.assertEqual(self.sent, ["still working (3 min)",
                                     "still working (6 min)"])

    def test_a_progress_note_restarts_the_quiet_period(self):
        self.clock.now += 170
        self.hb.note("→ Run the tests")
        self.clock.now += 170
        self.assertFalse(self.hb.beat())
        self.clock.now += 10
        self.assertTrue(self.hb.beat())
        self.assertEqual(self.sent, ["→ Run the tests",
                                     "still working (5 min)"])

    def test_the_thread_beats_while_the_turn_runs_and_stops_after(self):
        sent = []
        with watcher.Heartbeat(sent.append, every=0.05, poll=0.02) as hb:
            time.sleep(0.2)
        self.assertTrue(sent)
        self.assertFalse(hb.thread.is_alive())
        count = len(sent)
        time.sleep(0.1)
        self.assertEqual(len(sent), count)

    def test_a_failing_send_does_not_end_the_turn(self):
        def boom(text):
            raise OSError("bridge down")
        with unittest.mock.patch.object(watcher, "log", lambda *a: None):
            with watcher.Heartbeat(boom, every=0.01, poll=0.01):
                time.sleep(0.05)



if __name__ == "__main__":
    unittest.main()
