"""Tests for reading a project lane's offers from the friend side.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root, or this file on its own.

The two halves never touch each other: a lane agent works in its own project
directory and cannot reach a chat, a chat agent cannot see the project. The
offer register is the only thing they share -- the direct watcher writes a
lane's `FILE:` line into it, and `wadraft offers <lane>` reads it back out.
What is pinned here is that handshake, and that "lane:vz" keeps meaning the
newest file rather than a handle that goes stale.
"""

import io
import sys
import tempfile
import unittest
import unittest.mock
from argparse import Namespace
from contextlib import redirect_stdout
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import file_offers  # noqa: E402
import friends  # noqa: E402
import lanes  # noqa: E402
import direct_session_watcher as watcher  # noqa: E402

_path = ROOT / "bin" / "wadraft"
_spec = spec_from_file_location(
    "wadraft", _path, loader=SourceFileLoader("wadraft", str(_path)))
wadraft = module_from_spec(_spec)
_spec.loader.exec_module(wadraft)


class LaneKeyCase(unittest.TestCase):
    def test_a_prefix_is_read_in_any_of_the_three_ways_it_is_typed(self):
        for text in ("vz", "vz:", "lane:vz", " LANE:VZ "):
            self.assertEqual(file_offers.lane_key(text), "vz", text)

    def test_stripping_is_exact_not_character_wise(self):
        # A lane could be called "lane" or "an"; only the literal prefix goes.
        self.assertEqual(file_offers.lane_key("lane"), "lane")
        self.assertEqual(file_offers.lane_byline("an"), "lane:an")


class RegisterCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Path(self.tmp.name) / "offers.json"
        self.addCleanup(self.tmp.cleanup)

    def offer(self, path, byline="lane:vz", origin="vz"):
        return file_offers.offer(path, byline, origin, "the vz lane",
                                 offers_file=self.store)

    def test_a_lane_sees_only_its_own_files(self):
        self.offer("/tmp/a.png")
        self.offer("/tmp/b.png", byline="lane:ym", origin="ym")
        self.offer("/tmp/c.png", byline="chat:Anna", origin="1@lid")
        self.assertEqual([r["name"] for r in
                          file_offers.from_lane("vz", self.store)], ["a.png"])
        self.assertEqual([r["name"] for r in
                          file_offers.from_lane("ym", self.store)], ["b.png"])

    def test_the_last_one_is_the_newest(self):
        self.offer("/tmp/a.png")
        self.offer("/tmp/b.png")
        self.assertEqual(
            file_offers.last_from_lane("vz", self.store)["name"], "b.png")

    def test_a_lane_that_offered_nothing_answers_none(self):
        self.assertIsNone(file_offers.last_from_lane("g", self.store))

    def test_a_sent_file_drops_out_unless_asked_for(self):
        rec = self.offer("/tmp/a.png")
        file_offers.mark_sent(rec["id"], "Anna", offers_file=self.store)
        self.assertEqual(file_offers.from_lane("vz", self.store), [])
        self.assertEqual(
            file_offers.last_from_lane("vz", self.store,
                                       include_sent=True)["name"], "a.png")

    def test_lane_reference_resolves_to_the_newest_not_to_a_handle(self):
        first = self.offer("/tmp/a.png")
        second = self.offer("/tmp/b.png")
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(
            file_offers.find("lane:vz", self.store)["id"], second["id"])

    def test_a_handle_still_wins_over_the_standing_reference(self):
        first = self.offer("/tmp/a.png")
        self.offer("/tmp/b.png")
        self.assertEqual(file_offers.find(first["id"], self.store)["id"],
                         first["id"])


class CommandCase(unittest.TestCase):
    """`wadraft offers <lane>` -- the friend side reading the direct side."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Path(self.tmp.name) / "offers.json"
        self.made = Path(self.tmp.name) / "chart.png"
        self.made.write_text("x")
        file_offers.offer(str(self.made), "lane:vz", "vz", "the vz lane",
                          "a chart of the case", offers_file=self.store)
        self.table = {"vz": lanes.Lane("vz", self.tmp.name, "sess", "the case")}

    def run_offers(self, **flags):
        args = Namespace(**{"target": None, "lane": None, "last": False,
                            "all": False, "limit": 20, **flags})
        out = io.StringIO()
        with unittest.mock.patch.object(file_offers, "offers_path",
                                        return_value=self.store), \
                unittest.mock.patch.object(lanes, "load_lanes",
                                           return_value=self.table), \
                redirect_stdout(out):
            wadraft.cmd_offers(args, friends.Roster(path=None))
        return out.getvalue()

    def test_a_lane_prefix_is_accepted_where_a_chat_name_goes(self):
        self.assertIn("chart.png", self.run_offers(target="vz"))

    def test_last_prints_the_path_and_how_to_attach_it(self):
        out = self.run_offers(target="vz", last=True)
        self.assertIn(str(self.made), out)
        self.assertIn("--attach lane:vz", out)

    def test_every_printed_line_stays_narrow_enough_to_read_on_a_phone(self):
        # Same rule as the roster: a path is one unbreakable line and may run,
        # but nothing else may push a reply into wrapping.
        for line in self.run_offers(target="vz").splitlines():
            self.assertLessEqual(len(line), 30, line)

    def test_an_unknown_lane_is_named_rather_than_guessed_at(self):
        with self.assertRaises(SystemExit):
            self.run_offers(lane="nope")


class LaneReplyRecordingCase(unittest.TestCase):
    """What the direct watcher takes out of a lane's answer.

    The bug this pins: a lane agent asked to "offer the pdf" uploaded it with
    ATTACH: instead of naming it with FILE:, and `wadraft offers vz` then said
    nothing had been offered. Both lines name a file the agent made, so both
    are offers -- ATTACH: only says where it is going first.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = str(Path(self.tmp.name) / "offers.json")
        self.made = Path(self.tmp.name) / "summary.pdf"
        self.made.write_bytes(b"%PDF-1.4\n")

    def record(self, text, attach=None):
        return watcher.record_lane_offers(
            "vz", text, attach, log=lambda *a: None, offers_file=self.store)

    def test_an_uploaded_file_is_offered_too(self):
        self.record("Here it is again.", attach=str(self.made))
        rec = file_offers.last_from_lane("vz", self.store)
        self.assertEqual(rec["path"], str(self.made))
        self.assertEqual(rec["byline"], "lane:vz")

    def test_a_named_file_is_still_offered(self):
        self.record(f"Done.\nFILE: {self.made}  (the summary)")
        rec = file_offers.last_from_lane("vz", self.store)
        self.assertEqual(rec["path"], str(self.made))
        self.assertEqual(rec["note"], "the summary")

    def test_naming_and_uploading_the_same_file_offers_it_once(self):
        self.record(f"Done.\nFILE: {self.made}  (the summary)",
                    attach=str(self.made))
        self.assertEqual(len(file_offers.from_lane("vz", self.store)), 1)

    def test_the_reply_is_told_the_handle(self):
        note = self.record("Here it is.", attach=str(self.made))
        rec = file_offers.last_from_lane("vz", self.store)
        self.assertIn(rec["id"], note)
        self.assertIn("summary.pdf", note)

    def test_a_turn_with_no_file_says_nothing(self):
        self.assertEqual(self.record("Nothing to show."), "")
        self.assertEqual(file_offers.from_lane("vz", self.store), [])


if __name__ == "__main__":
    unittest.main()
