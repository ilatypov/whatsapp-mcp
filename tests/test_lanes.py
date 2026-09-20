"""Tests for lanes.py -- the prefix/directory/session map.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

Nothing here reads the real lanes.json: every test builds its own map in a
temporary directory, so a test never depends on which projects happen to be
configured on this machine.
"""

import json
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import lanes  # noqa: E402


def write_map(tmp, rows):
    path = Path(tmp) / "lanes.json"
    path.write_text(json.dumps({"lanes": rows}))
    return path


class LoadLanesTest(unittest.TestCase):
    def test_missing_file_is_no_lanes(self):
        self.assertEqual(lanes.load_lanes(Path("/nonexistent/lanes.json")), {})

    def test_malformed_file_is_no_lanes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lanes.json"
            path.write_text("{not json")
            self.assertEqual(lanes.load_lanes(path), {})

    def test_rows_missing_dir_or_session_are_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_map(tmp, {
                "a": {"dir": "~/a"},
                "b": {"session": "sid"},
                "c": {"dir": "~/c", "session": "sid-c"},
            })
            self.assertEqual(sorted(lanes.load_lanes(path)), ["c"])

    def test_dir_is_expanded(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_map(tmp, {"c": {"dir": "~/c", "session": "sid-c"}})
            self.assertEqual(lanes.load_lanes(path)["c"].dir,
                             str(Path.home() / "c"))

    def test_env_var_overrides_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_map(tmp, {"c": {"dir": "~/c", "session": "sid-c"}})
            with unittest.mock.patch.dict("os.environ",
                                          {"WHATSAPP_LANES_FILE": str(path)}):
                self.assertEqual(sorted(lanes.load_lanes()), ["c"])


class LaneTest(unittest.TestCase):
    def test_transcript_path_flattens_the_directory(self):
        lane = lanes.Lane("vz", "/home/x/proj", "sid")
        self.assertEqual(lane.transcript.name, "sid.jsonl")
        self.assertEqual(lane.transcript.parent.name, "-home-x-proj")

    def test_unstarted_session_is_created_not_resumed(self):
        lane = lanes.Lane("vz", "/nonexistent/proj", "sid")
        self.assertEqual(lane.claude_args(), ["--session-id", "sid"])

    def test_started_session_is_resumed(self):
        with tempfile.TemporaryDirectory() as tmp:
            lane = lanes.Lane("vz", "/home/x/proj", "sid")
            transcript = Path(tmp) / "-home-x-proj" / "sid.jsonl"
            transcript.parent.mkdir(parents=True)
            transcript.write_text("")
            with unittest.mock.patch.object(lanes, "PROJECTS_ROOT", Path(tmp)):
                self.assertTrue(lane.started)
                self.assertEqual(lane.claude_args(), ["--resume", "sid"])

    def test_tag_is_what_the_reply_is_labelled_with(self):
        self.assertEqual(lanes.Lane("vz", "/p", "sid").tag, "[vz]")


class SplitPrefixTest(unittest.TestCase):
    def setUp(self):
        self.lanes = {"vz": lanes.Lane("vz", "/p", "sid")}

    def test_known_prefix_is_stripped(self):
        self.assertEqual(lanes.split_prefix("vz: who filed?", self.lanes),
                         ("vz", "who filed?"))

    def test_direct_prefix_needs_no_map_entry(self):
        self.assertEqual(lanes.split_prefix("d: hi", self.lanes), ("d", "hi"))

    def test_case_and_space_tolerant(self):
        self.assertEqual(lanes.split_prefix(" VZ : hi", self.lanes),
                         ("vz", "hi"))

    def test_unknown_prefix_is_left_alone(self):
        # A URL or a colon in ordinary prose must not read as a lane.
        for text in ("https://example.com/x", "note: buy milk", "no colon here"):
            self.assertEqual(lanes.split_prefix(text, self.lanes), (None, text))


if __name__ == "__main__":
    unittest.main()
