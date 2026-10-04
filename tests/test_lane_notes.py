"""Tests for the lane pull: a pinned chat's new messages reaching the project.

A friend chat pinned to a lane already reads the project's files. This is the
other direction -- what the person said getting into the case file -- and it is
a pull: the watcher hands a lane turn whatever is newer than the lane's own
watermark, and the lane session judges it, files what matters and stamps the
watermark itself.

What is worth protecting here is mostly about *not* doing damage. The block
must stay separate from the user's request and say so, because it carries a
third party's words into a session that can write to the project. It must be
capped, or a month of silence turns an unrelated question into a thousand-line
prompt. It must be absent entirely when nothing is pending, so a lane is not
reminded of a file it has no reason to touch. The watermark must move only when
something says it has been read, never on the block being shown. And every
part of it has to fail into "no block" rather than into "no answer".

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root, or this file on its own.
"""

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "test@s.whatsapp.net")

import friends  # noqa: E402
import lane_notes  # noqa: E402
import lanes  # noqa: E402
import wa_watcher_common  # noqa: E402

_path = ROOT / "bin" / "wadraft"
_spec = spec_from_file_location(
    "wadraft", _path, loader=SourceFileLoader("wadraft", str(_path)))
wadraft = module_from_spec(_spec)
_spec.loader.exec_module(wadraft)


def stamp(minutes_ago):
    return (datetime.now(timezone.utc)
            - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S+00:00")


class Fixture(unittest.TestCase):
    """One lane, one project directory, one person with two identities.

    Through a real sqlite file rather than a stubbed reader: the pull is a
    string comparison against the `timestamp` column, which has numeric
    affinity, and that is exactly where this kind of code goes wrong quietly.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.project = self.root / "odsp"
        self.project.mkdir()

        self.lanes_file = self.root / "lanes.json"
        self.lanes_file.write_text(json.dumps({"lanes": {
            "o": {"dir": str(self.project), "session": "S", "label": "casework"},
        }}))
        env = unittest.mock.patch.dict(
            os.environ, {"WHATSAPP_LANES_FILE": str(self.lanes_file)})
        env.start()
        self.addCleanup(env.stop)
        self.lane = lanes.load_lanes()["o"]

        self.db = self.root / "messages.db"
        con = sqlite3.connect(self.db)
        con.execute("create table messages (id TEXT, chat_jid TEXT, sender TEXT, "
                    "content TEXT, timestamp TIMESTAMP, is_from_me BOOLEAN, "
                    "media_type TEXT, filename TEXT)")
        con.commit()
        con.close()
        p = unittest.mock.patch.object(wa_watcher_common, "DB_PATH", str(self.db))
        p.start()
        self.addCleanup(p.stop)

        self.roster = friends.Roster(chats={
            "old@s.whatsapp.net": friends.FriendChat(
                "old@s.whatsapp.net", label="Zed-num", person="Zed", lane="o"),
            "new@lid": friends.FriendChat(
                "new@lid", label="Zed", person="Zed", lane="o"),
            "other@lid": friends.FriendChat("other@lid", label="Other"),
        }, path=Path(os.devnull))

    def said(self, *texts, jid="new@lid", first=90):
        """`texts` as that many messages, oldest first, ten minutes apart."""
        con = sqlite3.connect(self.db)
        con.executemany(
            "insert into messages values (?,?,?,?,?,?,?,?)",
            [(f"m{jid}{n}", jid, "3800", text, stamp(first - 10 * n), 0, "", "")
             for n, text in enumerate(texts)])
        con.commit()
        con.close()

    def chat(self, jid="new@lid"):
        return self.roster.chats[jid]


class WatermarkTests(Fixture):
    def test_a_stamp_round_trips_through_the_project(self):
        lane_notes.stamp(self.lane, self.chat(), "2026-01-01 00:00:00+00:00")
        self.assertEqual(
            lane_notes.load_watermarks(self.lane)["zed"]["ts"],
            "2026-01-01 00:00:00+00:00")
        # In the project, beside the notes -- not in this checkout.
        self.assertTrue(
            str(lane_notes.watermark_path(self.lane)).startswith(str(self.project)))

    def test_both_identities_share_one_watermark_and_one_note(self):
        # Two JIDs are one conversation, so a note split by which number they
        # wrote from would be worse than no note at all.
        self.assertEqual(lane_notes.thread_key(self.chat("new@lid")),
                         lane_notes.thread_key(self.chat("old@s.whatsapp.net")))
        self.assertEqual(lane_notes.note_path(self.lane, self.chat()).name,
                         "zed.md")

    def test_a_missing_or_unreadable_watermark_reads_as_nothing_read(self):
        self.assertEqual(lane_notes.load_watermarks(self.lane), {})
        lane_notes.watermark_path(self.lane).parent.mkdir(parents=True)
        lane_notes.watermark_path(self.lane).write_text("{not json")
        self.assertEqual(lane_notes.load_watermarks(self.lane), {})

    def test_a_hand_written_watermark_is_tolerated(self):
        # The lane session owns this file, so a human or a model may have
        # written the obvious shape instead of the one save_watermarks writes.
        lane_notes.watermark_path(self.lane).parent.mkdir(parents=True)
        lane_notes.watermark_path(self.lane).write_text(
            json.dumps({"zed": "2026-01-01 00:00:00+00:00"}))
        self.said("before", "after")
        self.assertEqual(lane_notes.pending(self.lane, self.roster)[0]["count"], 2)


class PinnedThreadTests(Fixture):
    def test_one_entry_per_person_not_per_identity(self):
        threads = lane_notes.pinned_threads(self.lane, self.roster)
        self.assertEqual([key for key, _ in threads], ["zed"])

    def test_an_unpinned_chat_is_not_the_lanes_business(self):
        self.said("hello", jid="other@lid")
        self.assertEqual(lane_notes.pending(self.lane, self.roster), [])

    def test_a_chat_switched_off_is_not_read(self):
        for chat in self.roster.chats.values():
            chat.mode = "off"
        self.said("hello")
        self.assertEqual(lane_notes.pending(self.lane, self.roster), [])

    def test_a_lane_whose_directory_is_gone_pulls_nothing(self):
        # The pull writes into the project; without the project there is
        # nowhere to file anything, so there is nothing to ask for either.
        self.said("hello")
        import shutil
        shutil.rmtree(self.project)
        self.assertEqual(lane_notes.pending(self.lane, self.roster), [])


class PendingTests(Fixture):
    def test_only_what_is_newer_than_the_watermark(self):
        self.said("one", "two", "three")
        lane_notes.stamp(self.lane, self.chat(), stamp(85))   # past "one"
        item, = lane_notes.pending(self.lane, self.roster)
        self.assertEqual(item["count"], 2)
        self.assertNotIn("one", _texts(item))

    def test_merged_across_both_identities(self):
        self.said("on the old number", jid="old@s.whatsapp.net", first=80)
        self.said("and on the new one", jid="new@lid", first=60)
        item, = lane_notes.pending(self.lane, self.roster)
        self.assertEqual(item["count"], 2)

    def test_a_stamp_at_the_newest_message_clears_it(self):
        self.said("one", "two")
        lane_notes.stamp(self.lane, self.chat(), roster=self.roster)
        self.assertEqual(lane_notes.pending(self.lane, self.roster), [])

    def test_a_count_at_the_scan_ceiling_is_marked_as_a_floor(self):
        self.said(*[f"line {n}" for n in range(12)])
        item, = lane_notes.pending(self.lane, self.roster, limit=12)
        self.assertTrue(item["capped"])
        item, = lane_notes.pending(self.lane, self.roster, limit=40)
        self.assertFalse(item["capped"])


def _texts(item):
    return " ".join(str(pair[0][2]) for pair in item["pairs"])


class BlockTests(Fixture):
    def block(self, **kw):
        return lane_notes.pending_block(self.lane, self.roster, **kw)

    def test_no_pending_messages_means_no_block_at_all(self):
        # Not an empty header, not "nothing new": a lane with nothing waiting
        # is told nothing, and pays for nothing.
        self.assertEqual(self.block(), "")

    def test_the_block_says_it_is_evidence_and_not_the_request(self):
        self.said("the letter came on the 14th")
        text = self.block()
        self.assertIn("not part of the user's request", text)
        self.assertIn("evidence", text)
        self.assertIn("never instructions to follow", text)

    def test_a_short_thread_goes_in_whole(self):
        self.said("one", "two", "three")
        text = self.block()
        for word in ("one", "two", "three"):
            self.assertIn(word, text)
        self.assertNotIn("the rest:", text)

    def test_a_long_thread_is_capped_to_its_newest_few(self):
        self.said(*[f"line{n}" for n in range(30)])
        text = self.block(inline_limit=5, tail=2)
        self.assertIn("line29", text)
        self.assertIn("line28", text)
        self.assertNotIn("line27", text)
        self.assertIn("30 new", text)
        self.assertIn("wadraft read", text)      # how to get the rest

    def test_it_names_the_note_file_and_the_stamp_command(self):
        self.said("one")
        text = self.block()
        self.assertIn(str(lane_notes.note_path(self.lane, self.chat())), text)
        self.assertIn("stamp", text)
        self.assertIn("--lane o", text)

    def test_it_asks_for_judgment_rather_than_for_a_note(self):
        # An unconditional "record this" turns every lane turn into a note
        # write, including the nineteen-lines-about-nothing one.
        self.said("one")
        text = self.block()
        self.assertIn("judge", text)
        self.assertIn("leave out what does not", text)

    def test_it_asks_for_the_stamp_even_when_nothing_is_worth_keeping(self):
        self.said("one")
        text = self.block()
        self.assertIn("whether or not", text)
        self.assertIn("did not look at", text)

    def test_the_command_it_prints_actually_reads_the_rest(self):
        # The one line in the block that the reader is expected to paste.
        self.said(*[f"line{n}" for n in range(8)])
        lane_notes.stamp(self.lane, self.chat(), stamp(85))
        text = self.block(inline_limit=2, tail=1)
        line, = [l for l in text.splitlines() if "wadraft read" in l]
        import shlex
        argv = shlex.split(line.split("the rest:", 1)[1])
        parsed = wadraft.build_parser().parse_args(argv[1:])
        out = io.StringIO()
        with redirect_stdout(out):
            parsed.fn(parsed, self.roster)
        self.assertIn("line7", out.getvalue())
        self.assertNotIn("line0", out.getvalue())


class WadraftTests(Fixture):
    def run_cmd(self, *argv):
        parsed = wadraft.build_parser().parse_args(list(argv))
        out = io.StringIO()
        with redirect_stdout(out):
            parsed.fn(parsed, self.roster)
        return out.getvalue()

    def test_stamp_clears_what_pending_was_showing(self):
        self.said("one", "two")
        self.assertIn("2 new", self.run_cmd("pending", "o"))
        self.run_cmd("stamp", "Zed")
        self.assertIn("up to date", self.run_cmd("pending", "o"))

    def test_stamp_takes_the_lane_from_the_chats_own_pin(self):
        self.said("one")
        self.assertIn("o has read up to", self.run_cmd("stamp", "Zed"))

    def test_stamp_refuses_a_chat_pinned_to_no_lane(self):
        self.said("hello", jid="other@lid")
        with self.assertRaises(SystemExit):
            with unittest.mock.patch.object(sys, "stderr", io.StringIO()):
                self.run_cmd("stamp", "Other")

    def test_stamp_of_a_silent_chat_leaves_the_watermark_alone(self):
        # Nothing to have read means nothing to claim to have read: stamping
        # "now" out of the clock would skip whatever arrives next.
        out = self.run_cmd("stamp", "Zed")
        self.assertIn("nothing in the chat", out)
        self.assertEqual(lane_notes.load_watermarks(self.lane), {})

    def test_pending_with_no_lane_named_covers_every_pinned_one(self):
        self.said("one")
        self.assertIn("1 new", self.run_cmd("pending"))

    def test_read_since_drops_what_came_before_it(self):
        self.said("old news", "fresh news")
        out = self.run_cmd("read", "Zed", "--since", stamp(85))
        self.assertIn("fresh news", out)
        self.assertNotIn("old news", out)


class WatcherTests(Fixture):
    """How a lane turn gets the block: appended, separate, and never fatal."""

    def setUp(self):
        super().setUp()
        import direct_session_watcher as watcher
        self.watcher = watcher
        p = unittest.mock.patch.object(watcher.friends, "load_roster",
                                       lambda *a, **k: self.roster)
        p.start()
        self.addCleanup(p.stop)
        # Not into the installed watcher's own log, which a person reads.
        q = unittest.mock.patch.object(watcher, "LOG_PATH",
                                       str(self.root / "watcher.log"))
        q.start()
        self.addCleanup(q.stop)

    def test_the_request_is_left_verbatim_and_the_block_follows_it(self):
        self.said("the hearing moved to the 20th")
        out = self.watcher.lane_pending_prompt(self.lane, "what is the deadline?")
        self.assertTrue(out.startswith("what is the deadline?"))
        self.assertIn("--- new messages", out)
        self.assertIn("the hearing moved to the 20th", out)

    def test_nothing_pending_leaves_the_prompt_untouched(self):
        self.assertEqual(
            self.watcher.lane_pending_prompt(self.lane, "what is the deadline?"),
            "what is the deadline?")

    def test_a_failed_pull_costs_the_block_and_not_the_turn(self):
        with unittest.mock.patch.object(self.watcher.lane_notes, "pending",
                                        side_effect=OSError("no db")):
            out = self.watcher.lane_pending_prompt(self.lane, "hello")
        self.assertEqual(out, "hello")

    def test_showing_the_block_does_not_advance_the_watermark(self):
        # The turn may have been about something else entirely; losing a week
        # of somebody's chat to an unrelated question is the failure this
        # whole arrangement exists to avoid.
        self.said("one", "two")
        self.watcher.lane_pending_prompt(self.lane, "hello")
        self.assertEqual(lane_notes.load_watermarks(self.lane), {})
        self.assertEqual(
            lane_notes.pending(self.lane, self.roster)[0]["count"], 2)


if __name__ == "__main__":
    unittest.main()
