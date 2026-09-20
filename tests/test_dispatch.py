"""Tests for the watcher's lane routing -- which lane a message goes to.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

Only the decision is tested here, not the turn: route() is the whole of what
the watcher has to get right before anything runs, and it is the part where a
mistake is expensive -- a message routed to the wrong session is answered by
a Claude that knows the wrong project, and the mistake is recorded in that
project's transcript.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "test@s.whatsapp.net")

import direct_session_watcher as watcher  # noqa: E402
import lanes  # noqa: E402


class FakeLane:
    def __init__(self, prefix):
        self.prefix = prefix
        self.dir = f"/tmp/{prefix}"
        self.session = "0" * 8
        self.label = prefix

    @property
    def tag(self):
        return f"[{self.prefix}]"


TABLE = {"vz": FakeLane("vz"), "ym": FakeLane("ym")}


class RouteTest(unittest.TestCase):
    def test_a_prefix_routes_and_strips(self):
        state = {}
        key, body, lane = watcher.route("vz: what did John file?", state, TABLE)
        self.assertEqual(key, "vz")
        self.assertEqual(body, "what did John file?")
        self.assertIs(lane, TABLE["vz"])

    def test_the_direct_lane_has_no_lane_object(self):
        key, body, lane = watcher.route("d: how much quota is left?", {}, TABLE)
        self.assertEqual((key, body), ("d", "how much quota is left?"))
        self.assertIsNone(lane)

    def test_the_lane_sticks_for_the_next_message(self):
        state = {}
        watcher.route("vz: first", state, TABLE)
        key, body, lane = watcher.route("and the second?", state, TABLE)
        self.assertEqual(key, "vz")
        self.assertEqual(body, "and the second?")

    def test_the_default_before_anything_is_addressed_is_direct(self):
        key, _body, lane = watcher.route("just asking", {}, TABLE)
        self.assertEqual(key, "d")
        self.assertIsNone(lane)

    def test_switching_back_to_direct_sticks_too(self):
        state = {"last_lane": "vz"}
        watcher.route("d: back here", state, TABLE)
        key, _body, lane = watcher.route("and stay", state, TABLE)
        self.assertEqual(key, "d")
        self.assertIsNone(lane)

    def test_an_unknown_prefix_is_left_alone(self):
        # The text must survive intact: this is the case where beheading it
        # would silently destroy the message rather than misroute it.
        state = {"last_lane": "vz"}
        for text in ("https://example.com/x", "note: buy milk", "TODO: later"):
            with self.subTest(text=text):
                key, body, _lane = watcher.route(text, state, TABLE)
                self.assertEqual(key, "vz")
                self.assertEqual(body, text)

    def test_a_lane_that_left_the_map_falls_back_to_direct(self):
        # Sticky state outlives an edit to lanes.json; the message must still
        # be answered rather than crash the loop on a missing key.
        state = {"last_lane": "gone"}
        key, body, lane = watcher.route("still here?", state, TABLE)
        self.assertEqual(key, "gone")
        self.assertIsNone(lane)
        self.assertEqual(body, "still here?")

    def test_empty_content_is_routed_not_crashed(self):
        # A media-only message has no text at all.
        key, body, lane = watcher.route(None, {}, TABLE)
        self.assertEqual((key, body, lane), ("d", "", None))


class LanePromptTest(unittest.TestCase):
    def test_a_lane_prompt_carries_the_whatsapp_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lanes.json"
            path.write_text('{"lanes": {"vz": {"dir": "' + tmp +
                            '", "session": "abc"}}}')
            lane = lanes.load_lanes(path)["vz"]
        prompt = watcher.lane_system_prompt(lane)
        self.assertIn("Never use single backticks", prompt)
        self.assertIn("Never send WhatsApp messages yourself", prompt)
        self.assertIn("ATTACH:", prompt)
        self.assertIn('"vz:"', prompt)

    def test_a_lane_prompt_leaves_out_the_direct_lane_machinery(self):
        # A lane must not be told it has a text-only history to carry, nor
        # offered the "reply GO" escalation, which it cannot honour.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lanes.json"
            path.write_text('{"lanes": {"vz": {"dir": "' + tmp +
                            '", "session": "abc"}}}')
            lane = lanes.load_lanes(path)["vz"]
        prompt = watcher.lane_system_prompt(lane)
        self.assertNotIn("Reply GO to allow this command", prompt)
        self.assertNotIn("carried forward as plain text", prompt)


if __name__ == "__main__":
    unittest.main()
