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
import unittest.mock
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


def row(msg_id, content, ts=1, media_type=""):
    """One messages-table row in the shape fetch_new_messages returns."""
    return (msg_id, content, ts, 0, media_type, "", "")


class InterjectionTest(unittest.TestCase):
    """Which mid-turn messages are fed into the turn already running.

    Getting this wrong is not a cosmetic mistake in either direction: feed a
    message that belongs elsewhere and it is answered by the wrong project's
    Claude, or fail to record one that was fed and the main loop runs it a
    second time as a turn of its own.
    """

    def collect(self, rows, key="vz", answered=None, last_ts=0):
        state = {"last_timestamp": last_ts, "last_lane": key}
        answered = set() if answered is None else answered
        with unittest.mock.patch.object(watcher, "fetch_new_messages",
                                        lambda jid, since: rows):
            return watcher.collect_interjections(key, state, TABLE, answered), answered

    def test_an_unaddressed_message_belongs_to_the_running_lane(self):
        extra, _ = self.collect([row("m1", "no, the other file")])
        self.assertEqual(extra, ["no, the other file"])

    def test_the_lanes_own_prefix_is_stripped(self):
        extra, _ = self.collect([row("m1", "vz: stop that")])
        self.assertEqual(extra, ["stop that"])

    def test_another_lanes_message_is_left_for_the_main_loop(self):
        extra, answered = self.collect([row("m1", "ym: when is the referral?"),
                                        row("m2", "d: how much quota is left?")])
        self.assertEqual(extra, [])
        self.assertEqual(answered, set())

    def test_media_steers_the_running_turn_too(self):
        # "no, this one instead" with a photo attached is most of what an
        # attachment mid-turn ever means, so it is described and fed in.
        with unittest.mock.patch.object(watcher, "media_note",
                                        lambda *a, **k: "[a photo of a bus]"):
            extra, answered = self.collect(
                [row("m1", "look at this", media_type="image")])
        self.assertEqual(extra, ["[a photo of a bus]\nlook at this"])
        self.assertEqual(answered, {"m1"})

    def test_media_with_no_caption_is_still_fed_in(self):
        with unittest.mock.patch.object(watcher, "media_note",
                                        lambda *a, **k: "[a photo of a bus]"):
            extra, _ = self.collect([row("m1", "", media_type="image")])
        self.assertEqual(extra, ["[a photo of a bus]"])

    def test_another_lanes_media_is_left_alone(self):
        # And left alone *before* the download: describing a photo costs a
        # whole claude call, and this one is not ours to answer.
        def boom(*a, **k):
            raise AssertionError("described media for another lane")
        with unittest.mock.patch.object(watcher, "media_note", boom):
            extra, answered = self.collect(
                [row("m1", "ym: is this the right scan?", media_type="image")])
        self.assertEqual(extra, [])
        self.assertEqual(answered, set())

    def test_our_own_progress_notes_are_not_fed_back(self):
        note = watcher.REPLY_PREFIX + "[vz] $ grep -rn foo ."
        extra, _ = self.collect([row("m1", note), row("m2", "")])
        self.assertEqual(extra, [])

    def test_what_was_fed_is_recorded_and_not_fed_twice(self):
        rows = [row("m1", "and also the exhibits")]
        extra, answered = self.collect(rows)
        self.assertEqual(extra, ["and also the exhibits"])
        self.assertEqual(answered, {"m1"})
        again, _ = self.collect(rows, answered=answered)
        self.assertEqual(again, [])

    def test_the_message_being_answered_is_not_fed_to_itself(self):
        # The cursor still sits behind it while its own turn runs, so the
        # poll sees it -- the main loop puts its id in `answered` first.
        extra, _ = self.collect([row("m1", "vz: what did John file?")],
                                answered={"m1"})
        self.assertEqual(extra, [])

    def test_an_unknown_prefix_keeps_its_text(self):
        extra, _ = self.collect([row("m1", "note: buy milk")])
        self.assertEqual(extra, ["note: buy milk"])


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

    def test_a_lane_keeps_what_it_generates_with_the_project(self):
        # Generated files belong beside the project, sent straight from
        # there -- and the path has to be said, or the user cannot keep or
        # delete the file without asking where it went.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lanes.json"
            path.write_text('{"lanes": {"vz": {"dir": "' + tmp +
                            '", "session": "abc"}}}')
            lane = lanes.load_lanes(path)["vz"]
        prompt = watcher.lane_system_prompt(lane)
        self.assertIn("this project's own directory", prompt)
        self.assertIn("Say the path in your reply", prompt)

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
