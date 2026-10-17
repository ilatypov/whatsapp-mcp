"""Tests for pinning a friend chat to a project lane.

A pinned chat answers out of a directory instead of out of the conversation
alone: the turn runs in the lane's project, reads its files, writes its
transcript there beside the lane's own, and is told in the prompt that the
project is read-only and not all about the person being written to. What is
worth protecting here is each of those four, plus the two ways a pin can be
wrong -- a prefix the lane map does not name, and a live session that cannot
follow the move -- since both have to fail into "answer unpinned" rather than
into no answer at all.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root, or this file on its own.
"""

import io
import json
import os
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

os.environ.setdefault("WHATSAPP_FRIENDS_LOG",
                      os.path.join(tempfile.gettempdir(), "friend_ai_watcher_test.log"))
os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "test@s.whatsapp.net")

import friends  # noqa: E402
import lanes  # noqa: E402
import friend_ai_watcher as w  # noqa: E402

_path = ROOT / "bin" / "wadraft"
_spec = spec_from_file_location(
    "wadraft", _path, loader=SourceFileLoader("wadraft", str(_path)))
wadraft = module_from_spec(_spec)
_spec.loader.exec_module(wadraft)


class LaneFixture(unittest.TestCase):
    """A lane map, a projects root and a roster, all under one temp dir."""

    def setUp(self):
        # These are about resuming, so they run with it on whatever the
        # local .env says.
        patcher = unittest.mock.patch.object(w, "RESUME", True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.project = self.root / "odsp"
        self.project.mkdir()
        self.projects_root = self.root / "projects"
        self.projects_root.mkdir()
        self.lanes_file = self.root / "lanes.json"
        self.lanes_file.write_text(json.dumps({"lanes": {
            "o": {"dir": str(self.project), "session": "LANE-SESSION",
                  "label": "ODSP casework"},
        }}))
        patch = unittest.mock.patch.dict(
            os.environ, {"WHATSAPP_LANES_FILE": str(self.lanes_file)})
        patch.start()
        self.addCleanup(patch.stop)
        root_patch = unittest.mock.patch.object(lanes, "PROJECTS_ROOT",
                                                self.projects_root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

    def chat(self, lane="o", **kw):
        return friends.FriendChat("a@lid", label="Heorhii", kind="dm",
                                  mode="draft", lane=lane, **kw)


class RosterFieldTests(LaneFixture):
    """The pin is a roster field, so it has to survive a round trip and a
    typo has to cost the pin rather than the whole roster."""

    def roster(self, **rows):
        path = self.root / "friends.json"
        path.write_text(json.dumps({"chats": rows, "people": {}}))
        return friends.load_roster(path)

    def test_a_pin_round_trips(self):
        roster = self.roster(**{"a@lid": {"label": "Heorhii", "lane": "o"}})
        self.assertEqual(roster.chats["a@lid"].lane, "o")
        self.assertEqual(roster.chats["a@lid"].to_json()["lane"], "o")

    def test_a_chat_with_no_pin_is_unpinned(self):
        roster = self.roster(**{"a@lid": {"label": "Heorhii"}})
        self.assertEqual(roster.chats["a@lid"].lane, "")

    def test_a_pin_that_is_not_a_bare_prefix_is_dropped(self):
        # Not a path and not a shell word: it becomes a cwd without further
        # checking, so anything but a slug loses the pin (and says so).
        err = io.StringIO()
        with unittest.mock.patch.object(sys, "stderr", err):
            roster = self.roster(**{"a@lid": {"label": "H", "lane": "../etc"}})
        self.assertEqual(roster.chats["a@lid"].lane, "")
        self.assertIn("lane", err.getvalue())

    def test_the_rest_of_the_row_survives_a_bad_pin(self):
        with unittest.mock.patch.object(sys, "stderr", io.StringIO()):
            roster = self.roster(**{"a@lid": {"label": "H", "lane": {},
                                              "mode": "auto"}})
        self.assertEqual(roster.chats["a@lid"].mode, "auto")


class LaneResolutionTests(LaneFixture):
    def test_a_pinned_chat_resolves_to_its_project(self):
        lane = w.lane_for(self.chat())
        self.assertEqual(lane.dir, str(self.project))
        self.assertEqual(lane.label, "ODSP casework")

    def test_an_unpinned_chat_resolves_to_nothing(self):
        self.assertIsNone(w.lane_for(self.chat(lane="")))

    def test_a_pin_naming_no_lane_answers_unpinned(self):
        # The owner renamed or removed the lane row. Losing the project is a
        # worse answer; losing the reply is not an answer at all.
        self.assertIsNone(w.lane_for(self.chat(lane="nosuch")))

    def test_a_pin_whose_directory_is_gone_answers_unpinned(self):
        self.lanes_file.write_text(json.dumps({"lanes": {
            "o": {"dir": str(self.root / "never-existed"),
                  "session": "S"}}}))
        self.assertIsNone(w.lane_for(self.chat()))


class PinnedTurnTests(LaneFixture):
    """What the pin actually changes about one reply turn."""

    def run_turn(self, chat):
        seen = {}

        def fake_run(cmd, prompt, timeout, on_tool=None, env=None, cwd=None):
            seen["cmd"] = cmd
            seen["prompt"] = prompt
            seen["cwd"] = cwd
            return 0, {"result": "ok", "session_id": "NEW"}, "", "m"

        with unittest.mock.patch.object(w, "run_streaming_turn", fake_run), \
             unittest.mock.patch.object(w, "sandbox_cmd",
                                        lambda cmd, write_dirs=(): (
                                            seen.setdefault("write_dirs",
                                                            list(write_dirs)),
                                            list(cmd))[1]), \
             unittest.mock.patch.object(w.chat_brief, "brief_note",
                                        lambda *a, **k: ""), \
             unittest.mock.patch.object(w.usage_budget, "record",
                                        lambda *a, **k: None), \
             unittest.mock.patch.object(w.usage_budget, "summary",
                                        lambda *a, **k: None):
            w.classify_and_answer(chat, "Heorhii", "Heorhii", "привет",
                                  "HISTORY", "", "", "")
        return seen

    def test_the_turn_runs_in_the_project(self):
        self.assertEqual(self.run_turn(self.chat())["cwd"], str(self.project))

    def test_an_unpinned_turn_keeps_the_watchers_own_directory(self):
        self.assertIsNone(self.run_turn(self.chat(lane=""))["cwd"])

    def test_the_prompt_names_the_project_and_its_directory(self):
        prompt = self.run_turn(self.chat())["prompt"]
        self.assertIn(str(self.project), prompt)
        self.assertIn("ODSP casework", prompt)

    def test_the_prompt_says_the_project_is_read_only(self):
        self.assertIn("read-only", self.run_turn(self.chat())["prompt"])

    def test_the_prompt_forbids_quoting_somebody_elses_file(self):
        # One lane can be shared by two chats, so the project holds documents
        # that are not the reader's. This is the clause that keeps them out.
        prompt = self.run_turn(self.chat())["prompt"]
        self.assertIn("not only about", prompt)

    def test_an_unpinned_prompt_says_nothing_about_a_project(self):
        prompt = self.run_turn(self.chat(lane=""))["prompt"]
        self.assertNotIn("THE PROJECT", prompt)

    def test_a_pinned_turn_can_search_the_project(self):
        cmd = self.run_turn(self.chat())["cmd"]
        tools = cmd[cmd.index("--allowedTools") + 1]
        self.assertIn("Grep", tools)
        self.assertIn("Glob", tools)

    def test_an_unpinned_turn_gets_no_search_tools(self):
        cmd = self.run_turn(self.chat(lane=""))["cmd"]
        tools = cmd[cmd.index("--allowedTools") + 1]
        self.assertNotIn("Grep", tools)

    def test_writing_the_project_is_still_denied(self):
        cmd = self.run_turn(self.chat())["cmd"]
        self.assertIn("--disallowedTools", cmd)

    def test_the_session_directory_is_writable_and_the_project_is_not(self):
        # The guard binds a lane's transcript directory read-only against a
        # turn editing a lane's memory; the CLI still has to file this
        # session, which is the one write this opens.
        dirs = self.run_turn(self.chat())["write_dirs"]
        self.assertIn(str(lanes.transcript_dir(str(self.project))), dirs)
        self.assertNotIn(str(self.project), dirs)


class SessionFollowsThePinTests(LaneFixture):
    """A session belongs to the directory it was started in, so a pin that
    changes cannot resume -- and the transcript has to move with it."""

    def cursor(self, lane=""):
        cursor = {}
        w.remember_session(cursor, "a@lid", self.chat(lane=lane), "SID",
                           resumed=False)
        return cursor

    def test_a_session_records_the_lane_it_ran_in(self):
        self.assertEqual(self.cursor("o")["session"]["lane"], "o")

    def test_a_session_from_the_same_lane_is_resumed(self):
        cursor = self.cursor("o")
        self.assertEqual(w.resumable(cursor, "a@lid", self.chat("o")), "SID")

    def test_a_session_from_another_lane_is_not_resumed(self):
        cursor = self.cursor("")
        self.assertIsNone(w.resumable(cursor, "a@lid", self.chat("o")))

    def test_a_repin_carries_the_transcript_into_the_project(self):
        old = lanes.transcript_dir(w.PROJECT_DIR)
        old.mkdir(parents=True, exist_ok=True)
        (old / "SID.jsonl").write_text('{"type": "user"}\n')
        cursor = self.cursor("")
        w.repin_session(cursor, self.chat("o"))
        moved = lanes.transcript_dir(str(self.project)) / "SID.jsonl"
        self.assertTrue(moved.exists())
        self.assertFalse((old / "SID.jsonl").exists())
        # And the session itself is dropped: it was opened under a prompt
        # that said nothing about the project.
        self.assertNotIn("session", cursor)

    def test_a_repin_with_nothing_to_move_still_drops_the_session(self):
        cursor = self.cursor("")
        w.repin_session(cursor, self.chat("o"))
        self.assertNotIn("session", cursor)

    def test_an_unchanged_pin_leaves_the_session_alone(self):
        cursor = self.cursor("o")
        w.repin_session(cursor, self.chat("o"))
        self.assertEqual(cursor["session"]["id"], "SID")

    def test_a_transcript_already_in_the_target_is_not_overwritten(self):
        dst = lanes.transcript_dir(str(self.project))
        dst.mkdir(parents=True, exist_ok=True)
        (dst / "SID.jsonl").write_text("KEEP")
        src = lanes.transcript_dir(w.PROJECT_DIR)
        src.mkdir(parents=True, exist_ok=True)
        (src / "SID.jsonl").write_text("OTHER")
        self.assertIsNone(lanes.move_transcript("SID", w.PROJECT_DIR,
                                                str(self.project)))
        self.assertEqual((dst / "SID.jsonl").read_text(), "KEEP")


class CarryTranscriptsTests(LaneFixture):
    """The sweep that takes a conversation's earlier drafting transcripts
    into the project with it, and leaves everything else alone."""

    REPLY = ("You are writing a reply on behalf of Ilguiz in a WhatsApp "
             "conversation with {who}. You are not a separate personality.")
    COMPOSE = ("You are putting Ilguiz's own words into a WhatsApp message "
               "to {who}. Ilguiz typed the note below.")

    def setUp(self):
        super().setUp()
        self.src = lanes.transcript_dir(w.PROJECT_DIR)
        self.src.mkdir(parents=True, exist_ok=True)
        path = self.root / "friends.json"
        path.write_text(json.dumps({
            "chats": {"a@lid": {"label": "Heorhii", "person": "Heorhii"},
                      "b@s.whatsapp.net": {"label": "Heorhii-num",
                                           "person": "Heorhii"},
                      "c@lid": {"label": "Anna"}},
            "people": {}}))
        self.roster = friends.load_roster(path)

    def write(self, name, text):
        (self.src / f"{name}.jsonl").write_text(json.dumps(
            {"type": "user", "message": {"content": text}}) + "\n")

    def carry(self):
        return w.carry_transcripts(self.roster, self.roster.chats["a@lid"],
                                   str(self.project))

    def test_a_reply_transcript_for_this_person_moves(self):
        self.write("T1", self.REPLY.format(who="Heorhii"))
        self.assertEqual(len(self.carry()), 1)
        self.assertTrue((lanes.transcript_dir(str(self.project))
                         / "T1.jsonl").exists())

    def test_every_identity_of_the_person_moves(self):
        self.write("T1", self.REPLY.format(who="Heorhii"))
        self.write("T2", self.REPLY.format(who="Heorhii-num"))
        self.assertEqual(len(self.carry()), 2)

    def test_a_composing_transcript_moves_too(self):
        self.write("T3", self.COMPOSE.format(who="Heorhii"))
        self.assertEqual(len(self.carry()), 1)

    def test_somebody_elses_transcript_stays(self):
        self.write("T4", self.REPLY.format(who="Anna"))
        self.assertEqual(self.carry(), [])
        self.assertTrue((self.src / "T4.jsonl").exists())

    def test_a_transcript_that_is_not_a_chat_turn_stays(self):
        # The same directory holds the owner's own sessions -- this one
        # even mentions the person by name, which is why the audience has to
        # be read out of the prompt's shape rather than grepped for.
        self.write("T5", "Pin Heorhii's chat to the ODSP lane, please.")
        self.assertEqual(self.carry(), [])
        self.assertTrue((self.src / "T5.jsonl").exists())

    def test_a_group_is_matched_as_a_group(self):
        path = self.root / "rooms.json"
        path.write_text(json.dumps({"chats": {
            "g@g.us": {"label": "Food team", "kind": "group"}}, "people": {}}))
        roster = friends.load_roster(path)
        self.write("T6", self.REPLY.format(who='the group "Food team"'))
        moved = w.carry_transcripts(roster, roster.chats["g@g.us"],
                                    str(self.project))
        self.assertEqual(len(moved), 1)

    def test_carrying_into_the_same_project_does_nothing(self):
        self.write("T7", self.REPLY.format(who="Heorhii"))
        moved = w.carry_transcripts(self.roster, self.roster.chats["a@lid"],
                                    w.PROJECT_DIR)
        self.assertEqual(moved, [])
        self.assertTrue((self.src / "T7.jsonl").exists())


class WadraftLaneTests(LaneFixture):
    """`wadraft lane` -- the only way a pin is meant to be set."""

    def roster(self, **rows):
        self.roster_path = self.root / "friends.json"
        self.roster_path.write_text(json.dumps(
            {"chats": rows,
             "people": {"Heorhii": {"phones": [], "aliases": [], "dm": "a@lid"}}}))
        return friends.load_roster(self.roster_path)

    def run_lane(self, roster, target, lane="", carried=()):
        out = io.StringIO()
        with redirect_stdout(out), \
             unittest.mock.patch.object(wadraft.friend_ai_watcher,
                                        "repin_sessions", lambda *a: []), \
             unittest.mock.patch.object(wadraft.friend_ai_watcher,
                                        "carry_transcripts",
                                        lambda *a, **k: list(carried)):
            wadraft.cmd_lane(Namespace(target=target, lane=lane,
                                       keep_history=False), roster)
        return out.getvalue()

    def saved(self, jid):
        return friends.load_roster(self.roster_path).chats[jid]

    def test_pinning_names_the_project(self):
        roster = self.roster(**{"a@lid": {"label": "Heorhii"}})
        out = self.run_lane(roster, "Heorhii", "o")
        self.assertIn(str(self.project), out)
        self.assertEqual(self.saved("a@lid").lane, "o")

    def test_both_identities_of_one_person_are_pinned_together(self):
        roster = self.roster(**{
            "a@lid": {"label": "Heorhii", "person": "Heorhii"},
            "b@s.whatsapp.net": {"label": "Heorhii-num", "person": "Heorhii"}})
        self.run_lane(roster, "Heorhii", "o")
        self.assertEqual(self.saved("a@lid").lane, "o")
        self.assertEqual(self.saved("b@s.whatsapp.net").lane, "o")

    def test_an_unknown_lane_is_refused_and_writes_nothing(self):
        roster = self.roster(**{"a@lid": {"label": "Heorhii"}})
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit):
            wadraft.cmd_lane(Namespace(target="Heorhii", lane="zz",
                                       keep_history=False), roster)
        self.assertIn("o", out.getvalue())
        self.assertEqual(self.saved("a@lid").lane, "")

    def test_none_unpins(self):
        roster = self.roster(**{"a@lid": {"label": "Heorhii", "lane": "o"}})
        out = self.run_lane(roster, "Heorhii", "none")
        self.assertIn("unpinned", out)
        self.assertEqual(self.saved("a@lid").lane, "")

    def test_with_no_lane_argument_it_reports_where_the_chat_answers(self):
        roster = self.roster(**{"a@lid": {"label": "Heorhii", "lane": "o"}})
        out = self.run_lane(roster, "Heorhii")
        self.assertIn(str(self.project), out)
        self.assertEqual(self.saved("a@lid").lane, "o")

    def test_a_broken_pin_is_printed_as_broken(self):
        roster = self.roster(**{"a@lid": {"label": "Heorhii", "lane": "zz"}})
        out = self.run_lane(roster, "Heorhii")
        self.assertIn("no such lane", out)

    def test_the_roster_listing_shows_the_pin(self):
        roster = self.roster(**{"a@lid": {"label": "Heorhii", "lane": "o"}})
        out = io.StringIO()
        with redirect_stdout(out), \
             unittest.mock.patch.object(wadraft.drafts, "pending",
                                        lambda *a, **k: []):
            wadraft.cmd_chats(Namespace(notes=False), roster)
        self.assertIn("lane: o", out.getvalue())


if __name__ == "__main__":
    unittest.main()
