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
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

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

    def answer(self, text, session=None):
        # classify_and_answer hands back the session its turn ran in as well
        # as the reply, so the next message in the chat can resume it.
        return unittest.mock.patch.object(
            self.w, "classify_and_answer", lambda *a, **k: (text, session))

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

        class Done:
            returncode = 0
            stdout = json.dumps({"result": "SKIP"})

        chat = friends.FriendChat("a@lid", label="Anna", kind="dm", mode="draft")
        with unittest.mock.patch.object(
                self.w.subprocess, "run",
                lambda cmd, **k: (seen.update(cmd=cmd), Done())[1]):
            self.w.classify_and_answer(chat, "Anna", "Anna", "привет", "", "", "", "")
        cmd = seen["cmd"]
        self.assertIn("--model", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], self.w.CLAUDE_MODEL)
        self.assertEqual(self.w.CLAUDE_MODEL, "sonnet")

    def test_the_self_chat_notice_is_tagged_so_the_direct_watcher_skips_it(self):
        # The notice lands in the owner's own chat, which another watcher is
        # reading -- untagged, it would be answered as if the owner had typed it.
        self.assertTrue(friends.is_ai_message(self.w.NOTIFY_PREFIX + "draft d1"))
        self.assertTrue(self.w.NOTIFY_PREFIX.startswith("[claude] "))


if __name__ == "__main__":
    unittest.main()
