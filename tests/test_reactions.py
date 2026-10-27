"""WhatsApp reactions: the REACT: reply line, the reactions table, and what
each watcher does with a reaction it sees.

The message store is a temporary sqlite file shaped like the bridge's, and
the draft queue a temporary drafts file -- nothing here reaches the real
queue, the real store or the bridge.
"""

import io
import os
import sqlite3
import sys
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stdout
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "self@s.whatsapp.net")
os.environ.setdefault("WHATSAPP_FRIENDS_LOG",
                      os.path.join(tempfile.gettempdir(), "friend_ai_watcher_test.log"))

import drafts  # noqa: E402
import friend_ai_watcher as fw  # noqa: E402
import lanes  # noqa: E402
import wa_watcher_common as common  # noqa: E402
import direct_session_watcher as d  # noqa: E402

_path = ROOT / "bin" / "wadraft"
_spec = spec_from_file_location(
    "wadraft", _path, loader=SourceFileLoader("wadraft", str(_path)))
wadraft = module_from_spec(_spec)
_spec.loader.exec_module(wadraft)

SELF = d.CHAT_JID
_patches = []


def setUpModule():
    # Both watchers log to their real log files by default.
    tmp = tempfile.mkdtemp()
    for mod in (d, fw):
        p = unittest.mock.patch.object(mod, "LOG_PATH", os.path.join(tmp, "log"))
        p.start()
        _patches.append(p)


def tearDownModule():
    for p in _patches:
        p.stop()
THUMB = "\U0001f44d"


def make_store():
    path = Path(tempfile.mkdtemp()) / "messages.db"
    con = sqlite3.connect(path)
    con.executescript("""
        create table messages (id text, chat_jid text, sender text,
            content text, timestamp timestamp, is_from_me boolean,
            media_type text, filename text, quoted_message_id text,
            edited_at timestamp, deleted_at timestamp,
            primary key (id, chat_jid));
        create table reactions (message_id text, chat_jid text, sender text,
            emoji text, timestamp timestamp, is_from_me boolean,
            by_bridge boolean default 0,
            primary key (message_id, chat_jid, sender));
    """)
    con.commit()
    con.close()
    return str(path)


def put_message(db, msg_id, chat, content, from_me=True, sender="me"):
    con = sqlite3.connect(db)
    con.execute("insert into messages (id, chat_jid, sender, content, timestamp, "
                "is_from_me) values (?, ?, ?, ?, '2026-10-15 10:00:00', ?)",
                (msg_id, chat, sender, content, from_me))
    con.commit()
    con.close()


def put_reaction(db, msg_id, chat, emoji, sender="me", from_me=True, by_bridge=False):
    con = sqlite3.connect(db)
    con.execute("insert or replace into reactions values "
                "(?, ?, ?, ?, '2026-10-15 10:01:00', ?, ?)",
                (msg_id, chat, sender, emoji, from_me, by_bridge))
    con.commit()
    con.close()


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.db = make_store()
        p = unittest.mock.patch.object(common, "DB_PATH", self.db)
        p.start()
        self.addCleanup(p.stop)


class ExtractReactionTests(unittest.TestCase):
    def test_a_reaction_alone_leaves_nothing_to_send(self):
        self.assertEqual(common.extract_reaction("REACT: 👍"), ("👍", ""))

    def test_a_reaction_with_text_keeps_the_text(self):
        self.assertEqual(common.extract_reaction("Done, it is booked.\nREACT: ✅"),
                         ("✅", "Done, it is booked."))

    def test_no_line_means_no_reaction(self):
        self.assertEqual(common.extract_reaction("just words"), (None, "just words"))

    def test_only_the_first_counts_but_every_line_is_stripped(self):
        self.assertEqual(common.extract_reaction("REACT: 👍\nhi\nREACT: ❤️"),
                         ("👍", "hi"))

    def test_an_empty_react_line_is_not_a_reaction(self):
        self.assertEqual(common.extract_reaction("REACT:")[0], None)


class StoreReadTests(StoreCase):
    def test_reactions_come_with_their_target_and_in_rowid_order(self):
        put_message(self.db, "m1", "c", "[claude] hello")
        put_reaction(self.db, "m1", "c", THUMB)
        put_reaction(self.db, "gone", "c", "❤️", sender="x", from_me=False)
        rows = common.fetch_reactions("c", 0)
        self.assertEqual([r["message_id"] for r in rows], ["m1", "gone"])
        self.assertEqual(rows[0]["target_content"], "[claude] hello")
        self.assertIsNone(rows[1]["target_content"])
        self.assertEqual(common.fetch_reactions("c", rows[0]["rowid"])[0]["message_id"], "gone")

    def test_a_changed_reaction_comes_round_again(self):
        put_reaction(self.db, "m1", "c", THUMB)
        mark = common.latest_reaction_rowid()
        put_reaction(self.db, "m1", "c", "")
        rows = common.fetch_reactions(None, mark)
        self.assertEqual([r["emoji"] for r in rows], [""])

    def test_reactions_on_skips_removals(self):
        put_reaction(self.db, "m1", "c", THUMB, sender="a", from_me=False)
        put_reaction(self.db, "m1", "c", "", sender="b", from_me=False)
        self.assertEqual(common.reactions_on("c", ["m1", "m2"]),
                         {"m1": [("a", False, THUMB)]})

    def test_a_store_without_the_table_reads_as_empty(self):
        os.remove(self.db)
        sqlite3.connect(self.db).close()
        self.assertEqual(common.fetch_reactions(None, 0), [])
        self.assertEqual(common.latest_reaction_rowid(), 0)
        self.assertEqual(common.reactions_on("c", ["m1"]), {})


class ReactionDraftTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "drafts.json"
        os.environ["WHATSAPP_DRAFTS_FILE"] = str(self.path)
        self.addCleanup(os.environ.pop, "WHATSAPP_DRAFTS_FILE", None)

    def test_a_reaction_draft_records_and_lists_its_emoji(self):
        rec = drafts.add("c", "Zed", "", react=THUMB, react_to="m1")
        self.assertEqual((rec["react"], rec["react_to"]), (THUMB, "m1"))
        self.assertIn(f"[react {THUMB}]", drafts.summarize(rec))

    def test_a_text_draft_has_no_reaction_fields(self):
        self.assertNotIn("react", drafts.add("c", "Zed", "hi"))


class DirectApplyTests(unittest.TestCase):
    def test_a_reaction_only_reply_reacts_and_leaves_nothing(self):
        with unittest.mock.patch.object(d, "react_to") as react:
            self.assertEqual(d.apply_reaction("REACT: 👍", "m1"), "")
        react.assert_called_once_with(SELF, "m1", "👍")

    def test_a_failed_reaction_falls_back_to_the_emoji_as_text(self):
        with unittest.mock.patch.object(d, "react_to", side_effect=OSError("down")):
            self.assertEqual(d.apply_reaction("REACT: 👍", "m1"), "👍")

    def test_lane_is_read_off_the_tag(self):
        table = {"o": lanes.Lane("o", "/tmp", None)}
        self.assertEqual(d.reply_lane("[claude] [o] done?", table), ("o", table["o"]))
        self.assertEqual(d.reply_lane("[claude] [w] ```x```", table), ("w", None))
        self.assertEqual(d.reply_lane("[claude] plain", table), ("d", None))

    def test_a_question_is_a_last_paragraph_ending_in_a_question_mark(self):
        self.assertTrue(d.asks_something("[claude] Found it.\n\nShall I book it?"))
        self.assertTrue(d.asks_something("x\n\nReply GO to allow this command."))
        self.assertFalse(d.asks_something("Is it? Yes.\n\nBooked."))

    def test_skin_tones_and_selectors_do_not_hide_a_thumbs_up(self):
        self.assertEqual(d.strip_emoji_variation("\U0001f44d\U0001f3fd"), THUMB)
        self.assertEqual(d.strip_emoji_variation("✅️"), "✅")


def draft(draft_id, created, status="pending", chat="c@g.us", updated=None):
    r = {"id": draft_id, "chat_jid": chat, "created": created, "status": status}
    if updated:
        r["updated"] = updated
    return r


class ReportedDraftTests(unittest.TestCase):
    POSTED = "2026-10-15 10:00:00.123456789+00:00"

    def pick(self, text, records):
        return d.reported_draft(text, self.POSTED, records)

    def test_a_pending_draft_made_just_before_is_sent(self):
        self.assertEqual(self.pick("queued as d8", [draft("d8", "2026-10-15 09:40:00+00:00")]),
                         ("d8", None))

    def test_a_replacement_wins_over_what_it_replaced(self):
        recs = [draft("d5", "2026-10-15 08:00:00+00:00", "dropped",
                      updated="2026-10-15 09:58:00+00:00"),
                draft("d6", "2026-10-15 09:58:00+00:00")]
        self.assertEqual(self.pick("I've replaced d5 with d6.", recs), ("d6", None))

    def test_a_notice_for_a_redrafted_draft_sends_the_new_one(self):
        recs = [draft("d5", "2026-10-15 09:59:00+00:00", "dropped",
                      updated="2026-10-15 11:00:00+00:00"),
                draft("d6", "2026-10-15 11:05:00+00:00"),
                draft("d7", "2026-10-15 11:06:00+00:00", chat="other@g.us")]
        self.assertEqual(self.pick("draft d5 for Zed", recs), ("d6", None))

    def test_a_draft_already_sent_is_only_acknowledged(self):
        recs = [draft("d8", "2026-10-15 09:40:00+00:00", "sent",
                      updated="2026-10-15 09:59:00+00:00")]
        self.assertEqual(self.pick("I sent d8.", recs), (None, None))

    def test_a_dropped_draft_with_nothing_after_it_says_so(self):
        recs = [draft("d8", "2026-10-15 09:40:00+00:00", "dropped")]
        draft_id, why = self.pick("dropped d8", recs)
        self.assertIsNone(draft_id)
        self.assertIn("d8 was dropped", why)

    def test_old_drafts_paths_and_unknown_ids_are_not_reports(self):
        recs = [draft("d3", "2026-10-12 09:00:00+00:00"),
                draft("d4", "2026-10-15 09:50:00+00:00")]
        self.assertEqual(self.pick("d3 is still waiting; see /tmp/d4 and d99", recs),
                         (None, None))


class DirectSenseTests(StoreCase):
    def setUp(self):
        super().setUp()
        self.state = {"reaction_rowid": 0, "history": []}
        for name in ("save_state", "mark_reply_posted", "send_reply", "react_to",
                     "run_reaction_turn", "send_draft_by_reaction"):
            p = unittest.mock.patch.object(d, name)
            setattr(self, name, p.start())
            self.addCleanup(p.stop)
        p = unittest.mock.patch.object(d.lanes, "load_lanes", return_value={})
        p.start()
        self.addCleanup(p.stop)
        self.drafts = []
        p = unittest.mock.patch.object(d.drafts, "load", side_effect=lambda: self.drafts)
        p.start()
        self.addCleanup(p.stop)

    def sense(self):
        d.process_reactions(self.state, runner=None)

    def test_thumbs_up_on_the_go_question_is_go(self):
        put_message(self.db, "q", SELF, "[claude] sudo apt x\n\nReply GO to allow this command.")
        put_reaction(self.db, "q", SELF, THUMB)
        self.state["pending_sudo_confirmation"] = True
        self.sense()
        args, kwargs = self.run_reaction_turn.call_args
        self.assertEqual(args[2], "d")
        self.assertTrue(kwargs["allow_sudo"])
        self.assertFalse(self.state["pending_sudo_confirmation"])

    def test_without_a_pending_go_it_is_only_an_answer(self):
        put_message(self.db, "q", SELF, "[claude] x\n\nReply GO to allow this command.")
        put_reaction(self.db, "q", SELF, THUMB)
        self.sense()
        self.assertNotIn("allow_sudo", self.run_reaction_turn.call_args.kwargs)

    def test_thumbs_up_on_a_draft_notice_sends_that_draft(self):
        put_message(self.db, "n", SELF, "[claude] [draft] draft d7 for Zed\n"
                    "reply: hi\nsend it with: wadraft send d7")
        put_reaction(self.db, "n", SELF, THUMB)
        self.sense()
        self.send_draft_by_reaction.assert_called_once_with("d7", "n")
        self.run_reaction_turn.assert_not_called()

    def test_thumbs_up_on_a_lane_report_sends_the_draft_it_made(self):
        self.drafts = [draft("d8", "2026-10-15 09:55:00+00:00")]
        put_message(self.db, "r", SELF, "[claude] [vz] Queued as d8. Shall I add more?")
        put_reaction(self.db, "r", SELF, THUMB)
        self.sense()
        self.send_draft_by_reaction.assert_called_once_with("d8", "r")
        self.run_reaction_turn.assert_not_called()

    def test_an_old_draft_named_in_passing_is_not_sent(self):
        self.drafts = [draft("d3", "2026-10-12 09:00:00+00:00")]
        put_message(self.db, "s", SELF, "[claude] Not much. d3 is still waiting.")
        put_reaction(self.db, "s", SELF, THUMB)
        self.sense()
        self.send_draft_by_reaction.assert_not_called()
        self.assertIn("d3", d.take_reaction_notes(self.state, "d"))

    def test_a_reaction_on_a_question_runs_the_lane_that_asked(self):
        put_message(self.db, "q", SELF, "[claude] [o] Two options.\n\nGo with the first?")
        put_reaction(self.db, "q", SELF, THUMB)
        with unittest.mock.patch.object(
                d.lanes, "load_lanes", return_value={"o": lanes.Lane("o", "/tmp", None)}):
            self.sense()
        args = self.run_reaction_turn.call_args.args
        self.assertEqual(args[2], "o")
        self.assertIn("reacted 👍", args[4])

    def test_any_other_reaction_is_carried_to_the_lanes_next_prompt(self):
        put_message(self.db, "a", SELF, "[claude] It is booked.")
        put_reaction(self.db, "a", SELF, "❤️")
        self.sense()
        self.run_reaction_turn.assert_not_called()
        note = d.take_reaction_notes(self.state, "d")
        self.assertIn("❤️", note)
        self.assertIn("It is booked.", note)
        self.assertEqual(d.take_reaction_notes(self.state, "d"), "")

    def test_own_reactions_removals_and_unknown_targets_are_skipped(self):
        put_message(self.db, "a", SELF, "[claude] ok")
        put_message(self.db, "u", SELF, "a note to self")
        put_reaction(self.db, "a", SELF, THUMB, by_bridge=True)
        put_reaction(self.db, "a", SELF, "", sender="me2")
        put_reaction(self.db, "u", SELF, THUMB, sender="me3")
        self.sense()
        self.run_reaction_turn.assert_not_called()
        self.assertFalse(self.state.get("reaction_notes"))
        self.assertEqual(self.state["reaction_rowid"], common.latest_reaction_rowid())


class FriendSenseTests(StoreCase):
    def setUp(self):
        super().setUp()
        p = unittest.mock.patch.object(fw, "save_state")
        p.start()
        self.addCleanup(p.stop)
        self.chat = unittest.mock.Mock(jid="z@lid", label="Zed")

    def test_their_reaction_on_our_message_becomes_a_note_not_a_turn(self):
        put_message(self.db, "m", "z@lid", "see you at six")
        put_message(self.db, "t", "z@lid", "thanks!", from_me=False, sender="z")
        put_reaction(self.db, "m", "z@lid", THUMB, sender="z", from_me=False)
        put_reaction(self.db, "t", "z@lid", THUMB)  # ours, on theirs
        cursor = {"reaction_rowid": 0}
        fw.process_reactions({}, self.chat, cursor)
        self.assertEqual(len(cursor["reaction_notes"]), 1)
        note = fw.take_reaction_notes(cursor)
        self.assertIn("see you at six", note)
        self.assertEqual(fw.take_reaction_notes(cursor), "")


class FriendReactTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "drafts.json"
        os.environ["WHATSAPP_DRAFTS_FILE"] = str(self.path)
        self.addCleanup(os.environ.pop, "WHATSAPP_DRAFTS_FILE", None)
        p = unittest.mock.patch.object(fw, "notify_owner")
        self.notify = p.start()
        self.addCleanup(p.stop)

    def test_draft_mode_queues_a_reaction_draft(self):
        chat = unittest.mock.Mock(jid="z@lid", label="Zed", may_autopilot=False)
        with unittest.mock.patch.object(fw, "react_to") as react:
            fw.react_or_draft(chat, "m1", "Zed", "thanks!", "", THUMB)
        react.assert_not_called()
        (rec,) = drafts.pending()
        self.assertEqual((rec["react"], rec["react_to"]), (THUMB, "m1"))
        self.notify.assert_called_once()

    def test_autopilot_reacts_straight_away(self):
        chat = unittest.mock.Mock(jid="z@lid", label="Zed", may_autopilot=True)
        with unittest.mock.patch.object(fw, "react_to") as react:
            fw.react_or_draft(chat, "m1", "Zed", "thanks!", "", THUMB)
        react.assert_called_once_with("z@lid", "m1", THUMB)
        self.assertEqual(drafts.pending(), [])

    def test_a_reaction_only_answer_sends_no_text(self):
        chat = unittest.mock.Mock(jid="z@lid", label="Zed", may_autopilot=False)
        with unittest.mock.patch.object(fw, "react_or_draft") as rod, \
                unittest.mock.patch.object(fw, "settle_offers") as settle:
            fw.dispatch_answer(None, chat, {}, "m1", "Zed", "ts", "thanks!",
                               "thanks!", "", "REACT: 👍", "", None)
        rod.assert_called_once()
        settle.assert_not_called()


class WadraftReactTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "drafts.json"
        os.environ["WHATSAPP_DRAFTS_FILE"] = str(self.path)
        self.addCleanup(os.environ.pop, "WHATSAPP_DRAFTS_FILE", None)
        self.chat = fw.friends.FriendChat("him@lid", label="Zed", person="Zed")
        self.roster = fw.friends.Roster(chats={self.chat.jid: self.chat},
                                        path=Path(os.devnull))
        for name, value in (("last_incoming_id", "m9"),
                            ("fetch_message_by_id",
                             ("m9", "z", "see you", "ts", 0, None, None))):
            p = unittest.mock.patch.object(wadraft, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def run_cmd(self, fn, **fields):
        out = io.StringIO()
        with redirect_stdout(out):
            fn(unittest.mock.Mock(**fields), self.roster)
        return out.getvalue()

    def test_draft_queues_and_send_performs_it(self):
        with unittest.mock.patch.object(wadraft, "react_to") as react:
            out = self.run_cmd(wadraft.cmd_react, target="Zed", emoji=THUMB,
                               message_id=None, draft=True)
            react.assert_not_called()
            self.assertIn("Queued", out)
            (rec,) = drafts.pending()
            react.return_value = {"success": True}
            self.run_cmd(wadraft.cmd_send, id=rec["id"], again=False)
        react.assert_called_once_with("him@lid", "m9", THUMB)
        self.assertEqual(drafts.get(rec["id"])["status"], drafts.SENT)

    def test_none_takes_the_reaction_off(self):
        with unittest.mock.patch.object(wadraft, "react_to",
                                        return_value={"success": True}) as react:
            out = self.run_cmd(wadraft.cmd_react, target="Zed", emoji="none",
                               message_id=None, draft=False)
        react.assert_called_once_with("him@lid", "m9", "")
        self.assertIn("Took the reaction off", out)

    def test_help_lists_react(self):
        self.assertIn("wadraft react", wadraft.HELP_TEXT)
        self.assertIn("wadraft react", wadraft.__doc__)


if __name__ == "__main__":
    unittest.main()
