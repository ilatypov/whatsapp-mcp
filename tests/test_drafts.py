"""Tests for the draft queue and the friend watcher's send/draft decision.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

The queue tests use a temporary drafts file. The watcher tests stub out
everything that touches the network, the message store or `claude -p`, so
what is actually under test is the decision: draft it, send it, or fall
back to a draft when sending fails.
"""

import json
import pathlib
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("WHATSAPP_FRIENDS_LOG",
                       os.path.join(tempfile.gettempdir(), "friend_ai_watcher_test.log"))

import drafts  # noqa: E402
import friends  # noqa: E402


class DraftQueueTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "drafts.json"
        os.environ["WHATSAPP_DRAFTS_FILE"] = str(self.path)

    def tearDown(self):
        os.environ.pop("WHATSAPP_DRAFTS_FILE", None)

    def test_a_new_queue_is_empty_rather_than_missing(self):
        self.assertEqual(drafts.load(), [])
        self.assertEqual(drafts.pending(), [])

    def test_add_assigns_sequential_ids_and_keeps_them_pending(self):
        first = drafts.add("a@lid", "Anna", "привет", prefix="[ии] ")
        second = drafts.add("b@lid", "Bob", "hi", prefix="[ai] ")
        self.assertEqual([first["id"], second["id"]], ["d1", "d2"])
        self.assertEqual([d["id"] for d in drafts.pending()], ["d1", "d2"])

    def test_ids_keep_counting_after_a_draft_is_closed(self):
        drafts.add("a@lid", "Anna", "one")
        drafts.mark_sent("d1", "MSG")
        self.assertEqual(drafts.add("a@lid", "Anna", "two")["id"], "d2")

    def test_pending_filters_by_chat(self):
        drafts.add("a@lid", "Anna", "one")
        drafts.add("b@lid", "Bob", "two")
        self.assertEqual([d["id"] for d in drafts.pending("b@lid")], ["d2"])

    def test_edit_changes_the_text_in_place(self):
        drafts.add("a@lid", "Anna", "первый вариант")
        drafts.update("d1", text="второй вариант")
        self.assertEqual(drafts.get("d1")["text"], "второй вариант")
        self.assertEqual(len(drafts.pending()), 1)

    def test_sending_and_dropping_take_it_out_of_pending(self):
        drafts.add("a@lid", "Anna", "one")
        drafts.add("a@lid", "Anna", "two")
        drafts.mark_sent("d1", "MSG1")
        drafts.mark_dropped("d2", reason="wrong tone")
        self.assertEqual(drafts.pending(), [])
        self.assertEqual(drafts.get("d1")["sent_id"], "MSG1")
        self.assertEqual(drafts.get("d2")["drop_reason"], "wrong tone")
        # Both are still on record -- "what did it tell her" stays answerable.
        self.assertEqual(len(drafts.load()), 2)

    def test_closed_records_are_pruned_but_pending_ones_never_are(self):
        pending = drafts.add("a@lid", "Anna", "keep me")
        for i in range(drafts.KEEP_CLOSED + 10):
            record = drafts.add("a@lid", "Anna", f"sent {i}")
            drafts.mark_sent(record["id"])
        stored = drafts.load()
        self.assertIn(pending["id"], [d["id"] for d in stored])
        self.assertEqual(len([d for d in stored if d["status"] == drafts.SENT]),
                         drafts.KEEP_CLOSED)

    def test_unknown_id_is_none_rather_than_an_error(self):
        self.assertIsNone(drafts.get("d99"))
        self.assertIsNone(drafts.update("d99", text="x"))
        self.assertIsNone(drafts.mark_sent("d99"))


class WatcherDecisionTests(unittest.TestCase):
    """Draft, send, or fall back -- with nothing real on the other end."""

    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "drafts.json"
        os.environ["WHATSAPP_DRAFTS_FILE"] = str(self.path)
        import friend_ai_watcher
        self.w = friend_ai_watcher
        patches = {
            "_fetch_history": lambda *a, **k: [],
            "build_media_note": lambda *a, **k: "",
            "resolve_quoted_message": lambda *a, **k: "",
            "maybe_fetch_referenced_media": lambda *a, **k: "",
            "language_samples": lambda chat, extra=(): list(extra),
            "should_quote": lambda chat, ts: False,
            "notify_owner": lambda *a, **k: None,
            "log": lambda msg: None,
        }
        for name, fn in patches.items():
            p = unittest.mock.patch.object(self.w, name, fn)
            p.start()
            self.addCleanup(p.stop)
        self.sent = []
        send = unittest.mock.patch.object(
            self.w, "_send_reply",
            lambda *a, **k: self.sent.append((a, k)) or {"message_id": "MSG1"})
        send.start()
        self.addCleanup(send.stop)
        self.roster = friends.Roster(path=self.path)

    def tearDown(self):
        os.environ.pop("WHATSAPP_DRAFTS_FILE", None)

    def answer(self, text, session=None, model="Sonnet 5"):
        # classify_and_answer hands back the session its turn ran in and the
        # model that wrote the reply, as well as the reply itself: the next
        # message in the chat resumes the one, and the owner is told the other.
        return unittest.mock.patch.object(
            self.w, "classify_and_answer", lambda *a, **k: (text, session, model))

    ROW = ("MSGID", "привет, ты дома?", "2026-09-21 10:00:00+00:00", 0, None, None, None)

    def test_a_draft_chat_queues_instead_of_sending(self):
        chat = friends.FriendChat("a@lid", label="Anna", kind="dm", mode="draft")
        with self.answer("да, дома"):
            self.w.handle_message(self.roster, chat, self.ROW, {})
        self.assertEqual(self.sent, [])
        queued = drafts.pending()
        self.assertEqual([d["text"] for d in queued], ["да, дома"])
        self.assertEqual(queued[0]["prefix"], "[ии] ")
        self.assertEqual(queued[0]["trigger"]["id"], "MSGID")

    def test_a_1to1_on_autopilot_sends_with_the_language_tag(self):
        chat = friends.FriendChat("a@lid", label="Anna", kind="dm", mode="auto")
        with self.answer("так, вдома, дякую"):
            self.w.handle_message(self.roster, chat, self.ROW, {})
        self.assertEqual(len(self.sent), 1)
        args, kwargs = self.sent[0]
        self.assertEqual(args[0], "a@lid")
        self.assertEqual(args[1], "[ші] ")
        self.assertEqual(drafts.pending(), [])
        self.assertEqual(drafts.load()[0]["status"], drafts.SENT)

    def test_a_group_on_autopilot_still_only_drafts(self):
        chat = friends.FriendChat("g@g.us", label="Crew", kind="group", mode="auto")
        with self.answer("yes, tomorrow works"):
            self.w.handle_message(self.roster, chat, self.ROW, {})
        self.assertEqual(self.sent, [])
        self.assertEqual(len(drafts.pending()), 1)

    def test_a_failed_autopilot_send_keeps_the_text_as_a_draft(self):
        chat = friends.FriendChat("a@lid", label="Anna", kind="dm", mode="auto")
        def boom(*a, **k):
            raise OSError("bridge is down")
        with unittest.mock.patch.object(self.w, "_send_reply", boom), self.answer("ок"):
            self.w.handle_message(self.roster, chat, self.ROW, {})
        self.assertEqual([d["text"] for d in drafts.pending()], ["ок"])

    def test_skip_queues_nothing(self):
        chat = friends.FriendChat("a@lid", label="Anna", kind="dm", mode="draft")
        with self.answer(None):
            self.w.handle_message(self.roster, chat, self.ROW, {})
        self.assertEqual(drafts.load(), [])
        self.assertEqual(self.sent, [])

    def test_a_failed_classify_call_queues_nothing(self):
        chat = friends.FriendChat("a@lid", label="Anna", kind="dm", mode="draft")
        with self.answer(self.w.CLASSIFY_FAILED):
            self.w.handle_message(self.roster, chat, self.ROW, {})
        self.assertEqual(drafts.load(), [])

    def test_a_pinned_language_wins_over_the_text_when_sending(self):
        chat = friends.FriendChat("a@lid", label="Anna", kind="dm",
                                  mode="auto", lang="en")
        with self.answer("привет"):
            self.w.handle_message(self.roster, chat, self.ROW, {})
        self.assertEqual(self.sent[0][0][1], "[ai] ")

    def test_the_drafting_turn_names_the_model_it_runs_on(self):
        # Many chats, short pieces of writing: the drafting turn runs on
        # Sonnet rather than on whatever `claude -p` would pick by default.
        seen = {}

        def done(cmd, prompt, timeout, on_tool=None, env=None, cwd=None):
            seen["cmd"] = cmd
            return 0, {"result": "SKIP"}, "", "claude-sonnet-5"

        chat = friends.FriendChat("a@lid", label="Anna", kind="dm", mode="draft")
        with unittest.mock.patch.object(self.w, "run_streaming_turn", done):
            self.w.classify_and_answer(chat, "Anna", "Anna", "привет", "", "", "", "")
        cmd = seen["cmd"]
        self.assertIn("--model", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], self.w.CLAUDE_MODEL)
        self.assertTrue(self.w.CLAUDE_MODEL)
        # Read off the source, not off os.environ: the watchers run with
        # WHATSAPP_FRIENDS_MODEL set in .env, and so do the tests when they
        # are run from a watcher's own environment -- asserting the live
        # value would only be asserting that .env exists.
        source = pathlib.Path(self.w.__file__).read_text()
        self.assertIn('os.environ.get("WHATSAPP_FRIENDS_MODEL", "").strip() or "sonnet"',
                      source)

    def test_the_self_chat_notice_is_tagged_so_the_direct_watcher_skips_it(self):
        # The notice lands in the owner's own chat, which another watcher is
        # reading -- untagged, it would be answered as if the owner had typed it.
        self.assertTrue(friends.is_ai_message(self.w.NOTIFY_PREFIX + "draft d1"))
        self.assertTrue(self.w.NOTIFY_PREFIX.startswith("[claude] "))




class HoldTests(unittest.TestCase):
    """One draft at a time per conversation, and how the next one is asked for.

    The watcher writes a draft and then stops drafting for that chat: a
    second unsent reply would be a second message to the same person, written
    by a session that already treats the first as delivered. What arrives
    meanwhile is held, and `wadraft redraft` rewinds the cursor to one of
    those messages.
    """

    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "drafts.json"
        os.environ["WHATSAPP_DRAFTS_FILE"] = str(self.path)

    def tearDown(self):
        os.environ.pop("WHATSAPP_DRAFTS_FILE", None)

    def held_msg(self, msg_id, ts, from_ts="2026-09-21 09:00:00+00:00"):
        return {"id": msg_id, "ts": ts, "from": "Anna", "excerpt": "и ещё",
                "from_ts": from_ts}

    def test_held_messages_stack_and_the_same_one_is_not_recorded_twice(self):
        drafts.note_held("a@lid", self.held_msg("M1", "2026-09-21 10:00:00+00:00"))
        drafts.note_held("a@lid", self.held_msg("M2", "2026-09-21 10:01:00+00:00"))
        self.assertIsNone(
            drafts.note_held("a@lid", self.held_msg("M1", "2026-09-21 10:00:00+00:00")))
        self.assertEqual([m["id"] for m in drafts.held("a@lid")], ["M1", "M2"])
        self.assertEqual(list(drafts.held()), ["a@lid"])

    def test_answering_a_message_clears_the_ones_up_to_it(self):
        for n in range(1, 4):
            drafts.note_held("a@lid", self.held_msg(f"M{n}", f"2026-09-21 10:0{n}:00+00:00"))
        drafts.clear_held("a@lid", upto_ts="2026-09-21 10:02:00+00:00")
        self.assertEqual([m["id"] for m in drafts.held("a@lid")], ["M3"])
        drafts.clear_held("a@lid")
        self.assertEqual(drafts.held("a@lid"), [])

    def test_a_redraft_request_is_taken_once(self):
        drafts.note_held("a@lid", self.held_msg("M1", "2026-09-21 10:00:00+00:00"))
        drafts.request_redraft("a@lid", "2026-09-21 09:00:00+00:00")
        # The list is cleared with the request: those messages are about to
        # be read again, and whatever is not answered is held afresh.
        self.assertEqual(drafts.held("a@lid"), [])
        self.assertEqual(drafts.take_redraft("a@lid"), "2026-09-21 09:00:00+00:00")
        self.assertIsNone(drafts.take_redraft("a@lid"))

    def test_a_redraft_request_carries_the_owners_note_once(self):
        drafts.request_redraft("a@lid", "2026-09-21 09:00:00+00:00",
                               note="say yes, after six")
        self.assertEqual(drafts.take_redraft("a@lid", with_note=True),
                         ("2026-09-21 09:00:00+00:00", "say yes, after six"))
        self.assertEqual(drafts.take_redraft("a@lid", with_note=True), (None, ""))

    def test_a_session_drop_is_taken_once_and_leaves_the_hold_alone(self):
        drafts.note_held("a@lid", self.held_msg("M1", "2026-09-21 10:00:00+00:00"))
        self.assertFalse(drafts.take_session_drop("a@lid"))
        drafts.request_session_drop("a@lid")
        self.assertTrue(drafts.take_session_drop("a@lid"))
        self.assertFalse(drafts.take_session_drop("a@lid"))
        self.assertEqual([m["id"] for m in drafts.held("a@lid")], ["M1"])


class HoldingWatcherTests(unittest.TestCase):
    """poll_chat's side of the hold: what it skips, and what it rewinds to."""

    ROWS = [("M2", "ещё одно", "2026-09-21 10:05:00+00:00", 0, None, None, None)]

    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "drafts.json"
        os.environ["WHATSAPP_DRAFTS_FILE"] = str(self.path)
        import friend_ai_watcher
        self.w = friend_ai_watcher
        for name, fn in {"log": lambda msg: None,
                         "save_state": lambda state: None,
                         "fetch_new_messages": lambda jid, ts: list(self.ROWS),
                         "message_speaker": lambda *a, **k: "Anna"}.items():
            p = unittest.mock.patch.object(self.w, name, fn)
            p.start()
            self.addCleanup(p.stop)
        self.handled = []
        h = unittest.mock.patch.object(
            self.w, "handle_message",
            lambda roster, chat, row, cursor, **kw: self.handled.append(row[0]))
        h.start()
        self.addCleanup(h.stop)
        self.roster = friends.Roster(path=self.path)
        self.chat = friends.FriendChat("a@lid", label="Anna", kind="dm", mode="draft")
        self.roster.chats[self.chat.jid] = self.chat
        self.state = {"chats": {self.chat.jid: {
            "last_timestamp": "2026-09-21 10:00:00+00:00", "attempts": {}}}}

    def tearDown(self):
        os.environ.pop("WHATSAPP_DRAFTS_FILE", None)

    def test_a_waiting_draft_holds_the_next_message_instead_of_answering_it(self):
        drafts.add(self.chat.jid, "Anna", "да, дома")
        self.w.poll_chat(self.state, self.roster, self.chat)
        self.assertEqual(self.handled, [])
        held = drafts.held(self.chat.jid)
        self.assertEqual([m["id"] for m in held], ["M2"])
        # Rewinding to from_ts is what makes the message readable again.
        self.assertEqual(held[0]["from_ts"], "2026-09-21 10:00:00+00:00")
        self.assertEqual(len(drafts.pending()), 1)

    def test_nothing_waiting_means_the_message_is_answered_as_usual(self):
        self.w.poll_chat(self.state, self.roster, self.chat)
        self.assertEqual(self.handled, ["M2"])
        self.assertEqual(drafts.held(self.chat.jid), [])

    def test_a_draft_in_the_linked_chat_holds_this_one_too(self):
        other = friends.FriendChat("a@s.whatsapp.net", label="Anna-num",
                                   kind="dm", mode="draft", person="Anna")
        self.chat.person = "Anna"
        self.roster.chats[other.jid] = other
        drafts.add(other.jid, "Anna-num", "да, дома")
        self.assertIsNotNone(self.w.draft_in_the_way(self.roster, self.chat))
        self.w.poll_chat(self.state, self.roster, self.chat)
        self.assertEqual(self.handled, [])

    def test_autopilot_never_holds(self):
        auto = friends.FriendChat("b@lid", label="Bob", kind="dm", mode="auto")
        drafts.add(auto.jid, "Bob", "left over from a failed send")
        self.assertIsNone(self.w.draft_in_the_way(self.roster, auto))

    def test_a_session_drop_reaches_the_running_watcher(self):
        # `wadraft say` clears the session out of the state file, but this
        # process holds its own copy of that file and would write it back.
        self.state["chats"][self.chat.jid]["session"] = {"id": "S1", "turns": 1}
        drafts.request_session_drop(self.chat.jid)
        self.w.poll_chat(self.state, self.roster, self.chat)
        self.assertNotIn("session", self.state["chats"][self.chat.jid])
        self.assertEqual(self.handled, ["M2"])

    def test_a_redraft_request_rewinds_the_cursor_past_the_held_message(self):
        record = drafts.add(self.chat.jid, "Anna", "да, дома")
        self.w.poll_chat(self.state, self.roster, self.chat)  # holds M2
        drafts.mark_dropped(record["id"], reason="superseded")
        drafts.request_redraft(self.chat.jid, "2026-09-21 10:00:00+00:00")
        self.w.poll_chat(self.state, self.roster, self.chat)
        self.assertEqual(self.handled, ["M2"])
        self.assertEqual(
            self.state["chats"][self.chat.jid]["last_timestamp"],
            "2026-09-21 10:05:00+00:00")

    def test_a_redraft_note_reaches_the_turn_that_answers(self):
        record = drafts.add(self.chat.jid, "Anna", "да, дома")
        self.w.poll_chat(self.state, self.roster, self.chat)  # holds M2
        drafts.mark_dropped(record["id"], reason="superseded")
        drafts.request_redraft(self.chat.jid, "2026-09-21 10:00:00+00:00",
                               note="say no")
        seen = []
        with unittest.mock.patch.object(
                self.w, "handle_message",
                lambda roster, chat, row, cursor, **kw:
                seen.append(cursor.get("redraft_note"))):
            self.w.poll_chat(self.state, self.roster, self.chat)
        self.assertEqual(seen, ["say no"])


class AlbumWatcherTests(HoldingWatcherTests):
    """Several caption-less attachments in a row are one post: one turn sees
    them all, and the cursor moves past every part, so the rest are neither
    answered again nor held behind the draft that answers the first."""

    ROWS = [("P1", "", "2026-09-21 10:05:00+00:00", 0, "image", "a.jpg", None),
            ("P2", "", "2026-09-21 10:05:00+00:00", 0, "image", "b.jpg", None),
            ("P3", "", "2026-09-21 10:05:20+00:00", 0, "image", "c.jpg", None)]

    def setUp(self):
        super().setUp()
        self.albums = []
        h = unittest.mock.patch.object(
            self.w, "handle_message",
            lambda roster, chat, row, cursor, album=(), **kw: (
                self.handled.append(row[0]),
                self.albums.append([r[0] for r in album])))
        h.start()
        self.addCleanup(h.stop)

    def cursor(self):
        return self.state["chats"][self.chat.jid]

    def test_one_turn_answers_the_whole_burst(self):
        self.w.poll_chat(self.state, self.roster, self.chat)
        self.assertEqual(self.handled, ["P1"])
        self.assertEqual(self.albums, [["P2", "P3"]])
        self.assertEqual(self.cursor()["last_timestamp"], "2026-09-21 10:05:20+00:00")

    def test_a_part_that_lands_after_the_turn_is_stepped_over_not_held(self):
        self.ROWS = self.ROWS[:1]
        self.w.poll_chat(self.state, self.roster, self.chat)
        drafts.add(self.chat.jid, "Anna", "это копия письма")
        self.ROWS = [("P2", "", "2026-09-21 10:05:01+00:00", 0, "image", "b.jpg", None)]
        self.w.poll_chat(self.state, self.roster, self.chat)
        self.assertEqual(self.handled, ["P1"])
        self.assertEqual(drafts.held(self.chat.jid), [])
        self.assertEqual(self.cursor()["last_timestamp"], "2026-09-21 10:05:01+00:00")

    def test_text_in_between_ends_the_post(self):
        self.ROWS = [self.ROWS[0],
                     ("T", "смотрите", "2026-09-21 10:05:01+00:00", 0, None, None, None),
                     self.ROWS[1]]
        self.w.poll_chat(self.state, self.roster, self.chat)
        self.assertEqual(self.handled, ["P1", "T", "P2"])

    def test_an_attachment_long_after_is_a_new_post(self):
        self.ROWS = [self.ROWS[0],
                     ("P9", "", "2026-09-21 10:30:00+00:00", 0, "image", "z.jpg", None)]
        self.w.poll_chat(self.state, self.roster, self.chat)
        self.assertEqual(self.handled, ["P1", "P9"])

    def test_a_held_post_is_held_once_and_a_redraft_reads_it_whole(self):
        record = drafts.add(self.chat.jid, "Anna", "да, дома")
        self.w.poll_chat(self.state, self.roster, self.chat)
        self.assertEqual([m["id"] for m in drafts.held(self.chat.jid)], ["P1"])
        drafts.mark_dropped(record["id"], reason="superseded")
        drafts.request_redraft(self.chat.jid, "2026-09-21 10:00:00+00:00")
        self.w.poll_chat(self.state, self.roster, self.chat)
        self.assertEqual(self.handled, ["P1"])
        self.assertEqual(self.albums, [["P2", "P3"]])

    # The inherited tests are about text messages and do not apply here.
    test_a_waiting_draft_holds_the_next_message_instead_of_answering_it = None
    test_nothing_waiting_means_the_message_is_answered_as_usual = None
    test_a_draft_in_the_linked_chat_holds_this_one_too = None
    test_a_session_drop_reaches_the_running_watcher = None
    test_a_redraft_request_rewinds_the_cursor_past_the_held_message = None
    test_a_redraft_note_reaches_the_turn_that_answers = None


if __name__ == "__main__":
    unittest.main()
