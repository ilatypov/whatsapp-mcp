"""":clean?" -- the direct watcher's ":clear?" under the Claude Code hook's word,
answered for a project lane by ~/spells/bin/clean_savings.py."""

import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "test@s.whatsapp.net")

import direct_session_watcher as watcher  # noqa: E402
import lanes  # noqa: E402


class CleanWordTest(unittest.TestCase):
    def test_clean_is_a_preview_of_clear(self):
        key, word = lanes.split_prefix(":clean?", {})
        self.assertEqual(key, lanes.CLEAR_PREFIX)
        self.assertIn(word, lanes.CLEAR_PREVIEW_WORDS)


class LaneReportTest(unittest.TestCase):
    def setUp(self):
        root = Path(tempfile.mkdtemp())
        patcher = unittest.mock.patch.object(lanes, "PROJECTS_ROOT", root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def lane(self, started=True):
        lane = lanes.Lane("vz", tempfile.mkdtemp(), "s1")
        if started:
            lane.transcript.parent.mkdir(parents=True, exist_ok=True)
            lane.transcript.write_text("")
        return lane

    def test_the_lanes_transcript_and_window_readings_are_handed_over(self):
        seen = {}

        def run(args, **_kw):
            seen["args"] = args
            seen["limits"] = Path(args[args.index("--limits") + 1]).read_text()
            return unittest.mock.Mock(stdout="Context 38k tokens\n", stderr="")

        reading = {"utilization_raw": 0.25, "resets_at": 2e9}
        lane = self.lane()
        with unittest.mock.patch.object(watcher.subprocess, "run", run), \
                unittest.mock.patch.object(watcher.usage_budget, "window_reading",
                                           lambda key: reading):
            text = watcher.lane_clean_report(lane)
        self.assertEqual(text, "[vz] Context 38k tokens")
        self.assertIn(str(lane.transcript), seen["args"])
        self.assertIn('"used_percentage": 25.0', seen["limits"])

    def test_a_lane_with_no_session_is_said_so(self):
        self.assertIn("no session yet",
                      watcher.lane_clean_report(self.lane(started=False)))


if __name__ == "__main__":
    unittest.main()
