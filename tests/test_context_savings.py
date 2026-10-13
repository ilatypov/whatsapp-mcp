"""":clear" -- routing, the estimate, and that the history really goes."""

import json
import os
import sys
import tempfile
import time
import unittest
import unittest.mock
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "test@s.whatsapp.net")

import context_savings as cs  # noqa: E402
import direct_session_watcher as watcher  # noqa: E402
import lanes  # noqa: E402

NOW = 1_800_000_000.0


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace(
        "+00:00", "Z")


def turn(user, assistant):
    return {"user": user, "assistant": assistant}


HISTORY = [
    turn("route mom voicemail to elmira", "voicemail router config updated for elmira"),
    turn("and dad too", "voicemail router now sends dad mentions to elmira"),
    turn("push the branch", "pushed whatsapp-mcp branch to remote, tests pass"),
    turn("ride tool for friends", "friend watcher allows ride script lyft uber"),
    turn("voicemail router again", "voicemail router config elmira unchanged"),
]


class RoutingTest(unittest.TestCase):
    def test_clear_words_route_to_clear_and_leave_the_lane(self):
        for text, word in ((":clear", "clear"), (": reset", "reset"),
                           (":clear?", "clear?")):
            state = {"last_lane": "w"}
            key, body, lane = watcher.route(text, state, {})
            self.assertEqual((key, body, lane), (lanes.CLEAR_PREFIX, word, None))
            self.assertEqual(state["last_lane"], "w")

    def test_prose_is_not_a_clear(self):
        key, _, _ = watcher.route(":clear the table please", {}, {})
        self.assertNotEqual(key, lanes.CLEAR_PREFIX)


class EstimateTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        root = self.dir.name
        self.direct = os.path.join(root, "proj")
        os.makedirs(self.direct)
        # Four direct turns in the last half hour, three calls each.
        for i in range(4):
            start = NOW - 300 * (i + 1)
            lines = [{"type": "user", "timestamp": iso(start),
                      "message": {"content": cs.DIRECT_MARK + " ..."}}]
            for c in range(3):
                lines.append({"type": "assistant", "timestamp": iso(start + c),
                              "message": {"id": f"m{i}{c}", "model": "claude-opus-5-5",
                                          "usage": {"input_tokens": 10,
                                                    "cache_read_input_tokens": 10000,
                                                    "output_tokens": 100}}})
            with open(os.path.join(self.direct, f"t{i}.jsonl"), "w") as f:
                f.write("\n".join(json.dumps(x) for x in lines))
        self.budget = os.path.join(root, "budget.json")
        with open(self.budget, "w") as f:
            json.dump({"entries": [], "observed_at": NOW - 60, "windows": {
                "five_hour": {"utilization": 0.2, "resets_at": NOW + 3600},
                "seven_day": {"utilization": 0.1, "resets_at": NOW + 86400}}}, f)
        for path in os.listdir(self.direct):
            os.utime(os.path.join(self.direct, path), (NOW, NOW))

    def tearDown(self):
        self.dir.cleanup()

    def project(self, history=HISTORY, turn_count=5):
        text = watcher.format_history_for_prompt(history)
        return cs.project(text, history, turn_count, 60, now=NOW,
                          root=self.dir.name, direct_dir=self.direct,
                          budget_path=self.budget)

    def test_figures(self):
        f = self.project()
        self.assertEqual(f["rate"], 8.0)
        self.assertEqual(f["calls"], 3.0)
        # One hour left in the 5h window at 8 turns an hour.
        self.assertAlmostEqual(f["windows"]["five_hour"]["turns"], 8.0)
        self.assertEqual(f["windows"]["seven_day"]["turns"], 55)
        for key in ("five_hour", "seven_day"):
            w = f["windows"][key]
            self.assertGreater(w["save"], 0)
            self.assertGreater(w["cost"], 0)
            self.assertAlmostEqual(w["net"], w["save"] - w["cost"])
        self.assertGreater(f["subjects"], 1)
        self.assertLess(f["subjects"], len(HISTORY))

    def test_render_fits_the_phone(self):
        text = cs.render(self.project())
        block = text.split("```")[1].strip("\n").splitlines()
        self.assertTrue(all(len(line) <= 24 for line in block), block)
        # Unused share of each window, straight from the account's reading.
        self.assertIn("left        80      90", block)
        ends = next(line for line in block if line.startswith("ends"))
        self.assertRegex(ends, r"^ends\s+\d\d:\d\d\s+[A-Z][a-z][a-z]$")

    def test_nothing_carried(self):
        self.assertIsNone(self.project(history=[]))
        self.assertIn("nothing to clear", cs.render(None))


class ClearHistoryTest(unittest.TestCase):
    def test_clear_drops_history_and_preview_keeps_it(self):
        with unittest.mock.patch.object(cs, "project", return_value=None):
            state = {"history": list(HISTORY), "summary": "s", "turn_count": 5}
            watcher.clear_history(state, preview=True)
            self.assertEqual(len(state["history"]), 5)
            watcher.clear_history(state)
            self.assertEqual((state["history"], state["summary"],
                              state["turn_count"]), ([], None, 0))

    def test_a_failed_estimate_still_clears(self):
        with unittest.mock.patch.object(cs, "project", side_effect=OSError("x")):
            state = {"history": list(HISTORY), "turn_count": 5}
            text = watcher.clear_history(state)
            self.assertEqual(state["history"], [])
            self.assertIn("Cleared 5 turns", text)


if __name__ == "__main__":
    unittest.main()
