"""Tests for the friend watcher's memory of its own turns -- record_own_reply
(the fallback history a queued or just-sent reply needs before messages.db
catches up), maybe_amend_brief (the every-N-messages cheap brief top-up), the
cursor watermarks a fresh chat is seeded with, and the poll-loop wiring that
ties all four of this batch's functions into poll_chat.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root, or this file on its own.

Nothing here touches the real messages.db, the real briefs file, the real
drafts.json, the network, or spends a model call: chat_brief.amend_brief/
get_brief/apply_amend are stubbed, and every drafts write goes to a temporary
file.
"""

import os
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("WHATSAPP_FRIENDS_LOG",
                       os.path.join(tempfile.gettempdir(), "friend_ai_watcher_test.log"))

os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "self@s.whatsapp.net")

import chat_brief  # noqa: E402
import drafts  # noqa: E402
import friends  # noqa: E402
import friend_ai_watcher as w  # noqa: E402


class RecordOwnReplyTests(unittest.TestCase):
    """record_own_reply: bounded memory of this chat's own drafted/sent
    replies, and that it actually folds into what format_history shows."""

    def test_a_fresh_entry_carries_its_ids(self):
        cursor = {"own_replies": []}
        w.record_own_reply(cursor, "sure, see you then", trigger_id="M1")
        entry = cursor["own_replies"][-1]
        self.assertEqual(entry["text"], "sure, see you then")
        self.assertEqual(entry["trigger_id"], "M1")
        self.assertIsNone(entry["reply_id"])
        self.assertTrue(entry["ts"])

    def test_a_reply_id_is_carried_when_given(self):
        cursor = {"own_replies": []}
        w.record_own_reply(cursor, "ok", trigger_id="M1", reply_id="R1")
        self.assertEqual(cursor["own_replies"][-1]["reply_id"], "R1")

    def test_it_creates_the_list_when_the_cursor_has_none_yet(self):
        # A cursor written before own-reply memory existed (see chat_state's
        # setdefaults) shouldn't blow up the first time this runs.
        cursor = {}
        w.record_own_reply(cursor, "hi", trigger_id="M1")
        self.assertEqual(len(cursor["own_replies"]), 1)

    def test_only_the_last_OWN_REPLY_LIMIT_are_kept(self):
        cursor = {"own_replies": []}
        for i in range(w.OWN_REPLY_LIMIT + 5):
            w.record_own_reply(cursor, f"r{i}", trigger_id=f"M{i}")
        self.assertEqual(len(cursor["own_replies"]), w.OWN_REPLY_LIMIT)

    def test_the_oldest_are_dropped_first_and_order_is_preserved(self):
        cursor = {"own_replies": []}
        for i in range(w.OWN_REPLY_LIMIT + 5):
            w.record_own_reply(cursor, f"r{i}", trigger_id=f"M{i}")
        texts = [e["text"] for e in cursor["own_replies"]]
        self.assertEqual(texts[0], "r5")
        self.assertEqual(texts[-1], f"r{w.OWN_REPLY_LIMIT + 4}")
        self.assertEqual(texts, sorted(texts, key=lambda t: int(t[1:])))


class AmendOwnReplyTests(unittest.TestCase):
    """amend_own_reply: updating a remembered entry in place rather than
    duplicating it, matched by whichever id the caller has -- and falling
    back to a fresh record when nothing matches."""

    def test_matches_by_trigger_id_and_rewrites_text(self):
        cursor = {"own_replies": []}
        w.record_own_reply(cursor, "first draft", trigger_id="M1")
        w.amend_own_reply(cursor, "redrafted text", trigger_id="M1")
        self.assertEqual(len(cursor["own_replies"]), 1)
        self.assertEqual(cursor["own_replies"][0]["text"], "redrafted text")

    def test_matches_by_reply_id_when_a_sent_reply_is_edited(self):
        cursor = {"own_replies": []}
        w.record_own_reply(cursor, "sent text", trigger_id="M1", reply_id="R1")
        w.amend_own_reply(cursor, "edited text", reply_id="R1")
        self.assertEqual(cursor["own_replies"][0]["text"], "edited text")

    def test_no_match_records_a_fresh_entry_instead(self):
        cursor = {"own_replies": []}
        w.record_own_reply(cursor, "unrelated", trigger_id="M1")
        w.amend_own_reply(cursor, "brand new", trigger_id="M9")
        self.assertEqual(len(cursor["own_replies"]), 2)
        self.assertEqual(cursor["own_replies"][-1]["text"], "brand new")


class FormatHistoryFoldingTests(unittest.TestCase):
    """format_history: own_replies fills in for what the DB doesn't have yet
    (a still-queued draft, or a sent reply the bridge hasn't written back
    yet), without duplicating what a stored row already shows."""

    def setUp(self):
        self.chat = friends.FriendChat("a@lid", label="Anna", kind="dm", lang="ru")
        self.roster = friends.Roster()

    def stored_row(self, ts, content, is_from_me=0, sender="12345"):
        return (("id1", sender, content, ts, is_from_me, None, None), self.chat)

    def test_an_own_reply_shows_up_tagged_and_untagged(self):
        own = [{"ts": "2026-09-21 10:05:00+00:00", "text": "[ии] перезвоню позже",
               "trigger_id": "M1", "reply_id": None}]
        history = w.format_history(self.roster, self.chat, [], own)
        self.assertIn("AI (you, already sent): перезвоню позже", history)
        self.assertNotIn("[ии]", history)

    def test_an_own_reply_older_than_the_history_window_is_left_out(self):
        pairs = [self.stored_row("2026-09-21 10:00:00+00:00", "привет")]
        own = [{"ts": "2026-09-21 09:00:00+00:00", "text": "старый ответ"}]
        history = w.format_history(self.roster, self.chat, pairs, own)
        self.assertNotIn("старый ответ", history)

    def test_an_own_reply_already_shown_as_a_stored_row_is_not_duplicated(self):
        pairs = [self.stored_row("2026-09-21 10:05:00+00:00", "[ии] перезвоню позже")]
        own = [{"ts": "2026-09-21 10:05:00+00:00", "text": "перезвоню позже"}]
        history = w.format_history(self.roster, self.chat, pairs, own)
        self.assertEqual(history.count("перезвоню позже"), 1)

    def test_a_relay_post_is_attributed_to_the_relay_not_the_owner(self):
        pairs = [self.stored_row("2026-09-21 10:00:00+00:00",
                                 "\U0001F4E2 Voicemail from 519...", is_from_me=1)]
        history = w.format_history(self.roster, self.chat, pairs)
        self.assertIn(w.RELAY_SPEAKER, history)
        self.assertNotIn(f"{w.OWNER}:", history)

    def test_own_replies_are_interleaved_in_timestamp_order(self):
        pairs = [self.stored_row("2026-09-21 10:00:00+00:00", "вопрос")]
        own = [{"ts": "2026-09-21 10:10:00+00:00", "text": "ответ позже"}]
        history = w.format_history(self.roster, self.chat, pairs, own)
        lines = history.splitlines()
        self.assertLess(lines.index([l for l in lines if "вопрос" in l][0]),
                        lines.index([l for l in lines if "ответ позже" in l][0]))

    def test_no_history_and_no_own_replies_says_so(self):
        self.assertEqual(w.format_history(self.roster, self.chat, [], []),
                         "(no earlier history available)")


class MaybeAmendBriefTests(unittest.TestCase):
    """maybe_amend_brief: the every-AMEND_EVERY-messages cheap top-up, kept
    strictly separate from ensure_brief's wide rebuild."""

    def setUp(self):
        self.chat = friends.FriendChat("a@lid", label="Anna", kind="dm")
        self.roster = friends.Roster()
        self.amend_calls = []
        self.apply_calls = []
        p1 = unittest.mock.patch.object(chat_brief, "AMEND_EVERY", 3)
        p1.start()
        self.addCleanup(p1.stop)
        p2 = unittest.mock.patch.object(chat_brief, "get_brief",
                                        lambda key, path=None: None)
        p2.start()
        self.addCleanup(p2.stop)
        p3 = unittest.mock.patch.object(
            chat_brief, "build_brief",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("maybe_amend_brief must never rebuild")))
        p3.start()
        self.addCleanup(p3.stop)
        p4 = unittest.mock.patch.object(w, "log", lambda msg: None)
        p4.start()
        self.addCleanup(p4.stop)

    def patch_amend(self, fn):
        p = unittest.mock.patch.object(chat_brief, "amend_brief", fn)
        p.start()
        self.addCleanup(p.stop)

    def patch_apply(self, fn):
        p = unittest.mock.patch.object(chat_brief, "apply_amend", fn)
        p.start()
        self.addCleanup(p.stop)

    def test_it_does_not_fire_before_the_threshold(self):
        self.patch_amend(lambda *a, **k: self.amend_calls.append(1) or "[2] x")
        cursor = {"messages_since_amend": 0}
        w.maybe_amend_brief(self.roster, self.chat, cursor)
        w.maybe_amend_brief(self.roster, self.chat, cursor)
        self.assertEqual(self.amend_calls, [])
        self.assertEqual(cursor["messages_since_amend"], 2)

    def test_it_fires_on_the_AMEND_EVERY_th_message_and_resets_the_counter(self):
        self.patch_amend(lambda *a, **k: self.amend_calls.append(1) or "[2] x")
        self.patch_apply(lambda key, text, **k: self.apply_calls.append((key, text)))
        cursor = {"messages_since_amend": 0}
        for _ in range(3):
            w.maybe_amend_brief(self.roster, self.chat, cursor)
        self.assertEqual(len(self.amend_calls), 1)
        self.assertEqual(cursor["messages_since_amend"], 0)

    def test_it_amends_rather_than_rebuilds(self):
        # build_brief is patched to blow up if called at all -- this only
        # verifies amend_brief is the function actually reached.
        self.patch_amend(lambda *a, **k: self.amend_calls.append(1) or "[2] x")
        self.patch_apply(lambda key, text, **k: self.apply_calls.append((key, text)))
        cursor = {"messages_since_amend": 2}
        w.maybe_amend_brief(self.roster, self.chat, cursor)
        self.assertEqual(len(self.amend_calls), 1)

    def test_a_successful_amend_is_applied_under_the_chat_s_key(self):
        self.patch_amend(lambda *a, **k: "[3] a fresh fact")
        self.patch_apply(lambda key, text, **k: self.apply_calls.append((key, text)))
        cursor = {"messages_since_amend": 2}
        w.maybe_amend_brief(self.roster, self.chat, cursor)
        self.assertEqual(self.apply_calls, [(w.brief_key(self.chat), "[3] a fresh fact")])

    def test_a_raised_failure_leaves_the_existing_brief_standing(self):
        self.patch_amend(lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
        self.patch_apply(lambda key, text, **k: self.apply_calls.append((key, text)))
        cursor = {"messages_since_amend": 2}
        w.maybe_amend_brief(self.roster, self.chat, cursor)
        self.assertEqual(self.apply_calls, [])

    def test_no_text_back_from_amend_leaves_the_existing_brief_standing(self):
        # "nothing new in the window" -- amend_brief's own None case.
        self.patch_amend(lambda *a, **k: None)
        self.patch_apply(lambda key, text, **k: self.apply_calls.append((key, text)))
        cursor = {"messages_since_amend": 2}
        w.maybe_amend_brief(self.roster, self.chat, cursor)
        self.assertEqual(self.apply_calls, [])

    def test_turned_off_it_does_not_even_count(self):
        self.patch_amend(lambda *a, **k: self.amend_calls.append(1) or "[2] x")
        cursor = {"messages_since_amend": 2}
        with unittest.mock.patch.object(w, "AUTOBRIEF", False):
            w.maybe_amend_brief(self.roster, self.chat, cursor)
        self.assertEqual(self.amend_calls, [])
        self.assertEqual(cursor["messages_since_amend"], 2)


class ChatStateWatermarkTests(unittest.TestCase):
    """chat_state: a fresh chat's edit/deletion cursors are seeded from
    initial_watermarks, and an older cursor missing those fields (written
    before edits/deletions were tracked here) picks up last_timestamp as the
    default rather than erroring."""

    def setUp(self):
        self.chat = friends.FriendChat("a@lid", label="Anna", kind="dm")
        p = unittest.mock.patch.object(w, "log", lambda msg: None)
        p.start()
        self.addCleanup(p.stop)

    def test_a_brand_new_chat_is_seeded_from_initial_watermarks(self):
        with unittest.mock.patch.object(
                w, "initial_watermarks",
                lambda jid: ("2026-09-01 00:00:00+00:00",
                            "2026-09-02 00:00:00+00:00",
                            "2026-09-03 00:00:00+00:00")):
            with unittest.mock.patch.object(w, "save_state", lambda s: None):
                cursor = w.chat_state({"chats": {}}, self.chat)
        self.assertEqual(cursor["last_timestamp"], "2026-09-01 00:00:00+00:00")
        self.assertEqual(cursor["last_edited_ts"], "2026-09-02 00:00:00+00:00")
        self.assertEqual(cursor["last_deleted_ts"], "2026-09-03 00:00:00+00:00")
        self.assertEqual(cursor["own_replies"], [])
        self.assertEqual(cursor["messages_since_amend"], 0)

    def test_an_older_cursor_missing_edit_and_delete_watermarks_defaults_from_last_timestamp(self):
        state = {"chats": {self.chat.jid: {
            "last_timestamp": "2026-09-10 00:00:00+00:00", "attempts": {},
        }}}
        cursor = w.chat_state(state, self.chat)
        self.assertEqual(cursor["last_edited_ts"], "2026-09-10 00:00:00+00:00")
        self.assertEqual(cursor["last_deleted_ts"], "2026-09-10 00:00:00+00:00")
        self.assertEqual(cursor["own_replies"], [])
        self.assertEqual(cursor["seen_content"], {})
        self.assertEqual(cursor["messages_since_amend"], 0)

    def test_an_already_seeded_cursor_is_left_alone(self):
        state = {"chats": {self.chat.jid: {
            "last_timestamp": "2026-09-10 00:00:00+00:00",
            "last_edited_ts": "2026-09-05 00:00:00+00:00",
            "last_deleted_ts": "2026-09-06 00:00:00+00:00",
        }}}
        cursor = w.chat_state(state, self.chat)
        self.assertEqual(cursor["last_edited_ts"], "2026-09-05 00:00:00+00:00")
        self.assertEqual(cursor["last_deleted_ts"], "2026-09-06 00:00:00+00:00")


class PollLoopWiringTests(unittest.TestCase):
    """poll_chat: the edit poll, the deletion poll, and the brief amend are
    actually reached from the loop -- and a handled message's own reply
    reaches the same cursor object the loop goes on to save."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.drafts_path = str(Path(self.tmp.name) / "drafts.json")
        os.environ["WHATSAPP_DRAFTS_FILE"] = self.drafts_path
        self.addCleanup(lambda: os.environ.pop("WHATSAPP_DRAFTS_FILE", None))

        self.chat = friends.FriendChat("a@lid", label="Anna", kind="dm", mode="draft")
        self.roster = friends.Roster()
        self.roster.chats[self.chat.jid] = self.chat
        self.state = {"chats": {self.chat.jid: {
            "last_timestamp": "2026-09-21 10:00:00+00:00",
            "last_edited_ts": "2026-09-21 10:00:00+00:00",
            "last_deleted_ts": "2026-09-21 10:00:00+00:00",
            "attempts": {}, "seen_content": {}, "own_replies": [],
            "messages_since_amend": 0,
        }}}
        self.rows = [("M1", "hello there", "2026-09-21 10:05:00+00:00", 0, None, None, None)]
        self.calls = []
        for name in ("process_edited_messages", "process_deleted_messages",
                    "maybe_amend_brief"):
            p = unittest.mock.patch.object(
                w, name,
                (lambda n: lambda *a, **k: self.calls.append(n))(name))
            p.start()
            self.addCleanup(p.stop)
        for name, fn in {
            "log": lambda msg: None,
            "save_state": lambda state: None,
            "fetch_new_messages": lambda jid, ts: list(self.rows),
            "message_speaker": lambda *a, **k: "Anna",
        }.items():
            p = unittest.mock.patch.object(w, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def poll(self):
        w.poll_chat(self.state, self.roster, self.chat)

    def test_the_edit_and_deletion_polls_run_once_per_pass(self):
        with unittest.mock.patch.object(w, "handle_message",
                                        lambda *a, **k: None):
            self.poll()
        self.assertEqual(self.calls.count("process_edited_messages"), 1)
        self.assertEqual(self.calls.count("process_deleted_messages"), 1)

    def test_the_edit_poll_runs_before_the_deletion_poll(self):
        with unittest.mock.patch.object(w, "handle_message",
                                        lambda *a, **k: None):
            self.poll()
        self.assertLess(self.calls.index("process_edited_messages"),
                        self.calls.index("process_deleted_messages"))

    def test_the_brief_amend_runs_after_a_handled_message(self):
        with unittest.mock.patch.object(w, "handle_message",
                                        lambda *a, **k: None):
            self.poll()
        self.assertIn("maybe_amend_brief", self.calls)

    def test_the_brief_amend_is_skipped_for_a_message_held_behind_a_draft(self):
        drafts.add(self.chat.jid, self.chat.label, "still waiting")
        with unittest.mock.patch.object(w, "handle_message",
                                        lambda *a, **k: None):
            self.poll()
        self.assertNotIn("maybe_amend_brief", self.calls)
        # The edit/deletion polls still run every pass regardless.
        self.assertIn("process_edited_messages", self.calls)
        self.assertIn("process_deleted_messages", self.calls)

    def test_a_handled_message_s_own_reply_reaches_the_saved_cursor(self):
        # Stands in for dispatch_answer, which is what a real handled
        # message calls record_own_reply from -- this only exercises the
        # plumbing: that poll_chat hands handle_message the very cursor
        # object it goes on to save, so a reply recorded mid-turn is not
        # lost or recorded onto a copy.
        def fake_handle_message(roster, chat, row, cursor, spoken=""):
            w.record_own_reply(cursor, "sure, see you then", trigger_id=row[0])

        with unittest.mock.patch.object(w, "handle_message", fake_handle_message):
            self.poll()
        cursor = self.state["chats"][self.chat.jid]
        self.assertEqual(cursor["own_replies"][-1]["text"], "sure, see you then")
        self.assertEqual(cursor["own_replies"][-1]["trigger_id"], "M1")


if __name__ == "__main__":
    unittest.main()
