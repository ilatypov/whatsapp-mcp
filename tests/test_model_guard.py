"""Tests for the Opus/Sonnet switch on the direct chat's 5h window.

What matters is the priority between the two rules: a window past its own
resetsAt always means Opus, even if the last utilization reading on file
was hot, because that reading describes a window that no longer exists.
And the mirror of that, a hot reading inside a window that has not reset
yet still counts however old it is, because the quiet stretch that aged it
is also a stretch in which nothing more was spent.
"""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "test@s.whatsapp.net")

import model_guard  # noqa: E402
import usage_budget  # noqa: E402


class DecideTests(unittest.TestCase):
    def test_under_threshold_stays_on_base_model(self):
        reading = {"utilization": 0.50, "utilization_raw": 0.50,
                   "resets_at": time.time() + 3600}
        self.assertEqual(model_guard.decide(reading, time.time()),
                         model_guard.BASE_MODEL)

    def test_over_threshold_switches_to_hot_model(self):
        reading = {"utilization": 0.93, "utilization_raw": 0.93,
                   "resets_at": time.time() + 3600}
        self.assertEqual(model_guard.decide(reading, time.time()),
                         model_guard.HOT_MODEL)

    def test_past_reset_wins_even_over_a_hot_reading(self):
        now = time.time()
        reading = {"utilization": 0.97, "utilization_raw": 0.97,
                   "resets_at": now - 1}
        self.assertEqual(model_guard.decide(reading, now), model_guard.BASE_MODEL)

    def test_stale_hot_reading_inside_its_own_window_still_counts(self):
        now = time.time()
        reading = {"utilization": None, "utilization_raw": 0.95,
                   "resets_at": now + 600}
        self.assertEqual(model_guard.decide(reading, now), model_guard.HOT_MODEL)

    def test_without_a_reset_time_the_age_gate_is_all_there_is(self):
        now = time.time()
        reading = {"utilization": None, "utilization_raw": 0.95, "resets_at": None}
        self.assertIsNone(model_guard.decide(reading, now))

    def test_no_utilization_and_no_passed_reset_leaves_it_alone(self):
        reading = {"utilization": None, "utilization_raw": None,
                   "resets_at": time.time() + 3600}
        self.assertIsNone(model_guard.decide(reading, time.time()))

    def test_nothing_known_at_all_leaves_it_alone(self):
        self.assertIsNone(model_guard.decide({}, time.time()))


class ModelForTests(unittest.TestCase):
    """The pin is only ever overridden upwards in thrift, never downwards."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "usage.json")

    def note(self, utilization, resets_in=3600):
        usage_budget.note_windows(
            {"unifiedWindows": {"five_hour": {"utilization": utilization,
                                              "resetsAt": time.time() + resets_in}}},
            path=self.path)

    def test_hot_window_overrides_the_pin(self):
        self.note(0.94)
        self.assertEqual(model_guard.model_for("opus", path=self.path),
                         model_guard.HOT_MODEL)

    def test_calm_window_leaves_the_pin_alone(self):
        self.note(0.40)
        self.assertEqual(model_guard.model_for("opus", path=self.path), "opus")

    def test_a_reset_window_comes_back_to_the_pin(self):
        self.note(0.99, resets_in=-1)
        self.assertEqual(model_guard.model_for("opus", path=self.path), "opus")

    def test_an_unset_pin_stays_unset_when_the_window_is_calm(self):
        """Empty means "whatever the CLI's own default is", not "opus"."""
        self.note(0.40)
        self.assertEqual(model_guard.model_for("", path=self.path), "")

    def test_no_ledger_at_all_leaves_the_pin_alone(self):
        self.assertEqual(model_guard.model_for("opus", path=self.path), "opus")


class WiringTests(unittest.TestCase):
    """The watcher has to ask per turn, not once at import.

    A frozen MODEL_ARGS would mean the switch only ever landed on a restart
    of the service, i.e. on killing the process that was answering a
    message, which is the thing this design exists to avoid.
    """

    def test_the_direct_watcher_resolves_its_model_per_spawn(self):
        source = (ROOT / "direct_session_watcher.py").read_text()
        self.assertIn("model_guard.model_for(DIRECT_MODEL)", source)
        self.assertEqual(source.count("] + model_args()"), 2)
        self.assertNotIn("MODEL_ARGS = ", source)

    def test_the_guard_neither_writes_nor_restarts_anything(self):
        source = (ROOT / "model_guard.py").read_text()
        self.assertNotIn("systemctl", source)
        self.assertNotIn("os.replace", source)


if __name__ == "__main__":
    unittest.main()
