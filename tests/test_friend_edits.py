"""Tests for the two pollers that watch a friend chat for changes to
messages already on record -- an edit and a "delete for everyone" -- neither
of which the ordinary new-message cursor ever sees (see fetch_edited_messages
and fetch_deleted_messages in wa_watcher_common.py for why each needs its own
cursor field).

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root, or this file on its own.

Nothing here touches the real messages.db, the real drafts.json, or spends a
model call: fetch_edited_messages/fetch_deleted_messages are stubbed with
canned rows, handle_edit is stubbed so process_edited_messages is tested on
its own polling/cursor logic, and process_deleted_messages -- which really
does revoke a message and drop a draft -- is exercised against a real
drafts.json in a temporary directory with revoke_message stubbed out (it
would otherwise be an HTTP call to the bridge).
"""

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

os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "self@s.whatsapp.net")

import drafts  # noqa: E402
import friends  # noqa: E402
import friend_ai_watcher as w  # noqa: E402


def edited_row(msg_id="M1", content="new text", ts="2026-09-21 10:00:00+00:00",
               is_from_me=0, media_type=None, filename=None, quoted=None,
               edited_at="2026-09-21 10:05:00+00:00"):
    return (msg_id, content, ts, is_from_me, media_type, filename, quoted, edited_at)


def deleted_row(msg_id="M1", content="bye now", ts="2026-09-21 10:00:00+00:00",
                is_from_me=0, chat_jid="a@lid", deleted_at="2026-09-21 10:05:00+00:00"):
    return (msg_id, content, ts, is_from_me, chat_jid, deleted_at)


class ClassifyPromptEditNoteTests(unittest.TestCase):
    """CLASSIFY_PROMPT carries an {edit_note} slot alongside the others
    classify_and_answer always fills -- assert it's actually defined in the
    template and that formatting with every slot filled (edit_note included)
    never raises KeyError, the way a stray placeholder or a renamed kwarg
    would."""

    def test_prompt_formats_with_every_slot_filled(self):
        try:
            rendered = w.CLASSIFY_PROMPT.format(
                owner="Owner", audience="Anna", who="Anna", content="hi",
                history="(no earlier history available)", media_note="",
                past_media_note="", quoted_note="", chat_note="", brief_note="",
                audience_note="", tools_note="", project_note="",
                edit_note='(This message was edited -- it originally said: "hey")\n',
                prior_reply_note="", markup_note="", voice_note="", scope_note="",
                purpose_note="",
                ask_note="",
                persona_note="You are a helper.",
            )
        except KeyError as e:
            self.fail(f"CLASSIFY_PROMPT is missing a slot: {e}")
        self.assertIn("edited", rendered)

    def test_an_ordinary_message_formats_with_edit_note_blank(self):
        # The default every non-edited message actually passes (see
        # classify_and_answer's signature: edit_note="").
        try:
            w.CLASSIFY_PROMPT.format(
                owner="Owner", audience="Anna", who="Anna", content="hi",
                history="", media_note="", past_media_note="", quoted_note="",
                chat_note="", brief_note="", audience_note="", tools_note="",
                project_note="",
                edit_note="", prior_reply_note="", markup_note="",
                voice_note="", scope_note="", purpose_note="",
                ask_note="",
                persona_note="You are a helper.",
            )
        except KeyError as e:
            self.fail(f"CLASSIFY_PROMPT is missing a slot: {e}")


class ProcessEditedMessagesTests(unittest.TestCase):
    """process_edited_messages: which edits are worth a fresh look, and that
    the cursor always moves past what was just polled -- whichever branch it
    took -- so nothing is looked at twice."""

    def setUp(self):
        self.chat = friends.FriendChat("a@lid", label="Anna", kind="dm",
                                       mode="draft", lang="ru")
        self.roster = friends.Roster()
        self.cursor = {
            "last_timestamp": "2026-09-21 12:00:00+00:00",
            "last_edited_ts": "2026-09-21 09:00:00+00:00",
            "seen_content": {},
            "own_replies": [],
        }
        self.state = {"chats": {self.chat.jid: self.cursor}}
        self.handled = []
        self.remembered = []
        for name, fn in {
            "log": lambda msg: None,
            "save_state": lambda state: None,
            "handle_edit": lambda roster, chat, cursor, row, old: (
                self.handled.append((row[0], old))),
        }.items():
            p = unittest.mock.patch.object(w, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def poll(self):
        w.process_edited_messages(self.state, self.roster, self.chat, self.cursor)

    def with_rows(self, rows):
        p = unittest.mock.patch.object(w, "fetch_edited_messages",
                                       lambda jid, since: list(rows))
        p.start()
        self.addCleanup(p.stop)

    def test_an_edit_of_our_own_message_is_skipped(self):
        # is_ai_message matches any of this repo's tags, in any language --
        # never react to an edit of a reply or an echoed transcript.
        row = edited_row(content="[ии] я перезвоню")
        self.with_rows([row])
        self.poll()
        self.assertEqual(self.handled, [])
        self.assertEqual(self.cursor["last_edited_ts"], row[-1])

    def test_an_edit_not_yet_through_the_new_message_poll_is_skipped(self):
        # ts > last_timestamp: fetch_new_messages will see this one on its
        # own next pass, already carrying the edited text.
        row = edited_row(ts="2026-09-21 13:00:00+00:00")
        self.with_rows([row])
        self.poll()
        self.assertEqual(self.handled, [])
        self.assertEqual(self.cursor["last_edited_ts"], row[-1])

    def test_an_edit_never_seen_originally_is_skipped(self):
        # No snapshot on record (a restart between the send and the edit) --
        # nothing to diff against, so there's nothing to judge.
        row = edited_row(msg_id="M9")
        self.assertNotIn("M9", self.cursor["seen_content"])
        self.with_rows([row])
        self.poll()
        self.assertEqual(self.handled, [])
        self.assertEqual(self.cursor["last_edited_ts"], row[-1])

    def test_an_edit_with_unchanged_content_is_skipped(self):
        row = edited_row(msg_id="M2", content="same as before")
        self.cursor["seen_content"]["M2"] = "same as before"
        self.with_rows([row])
        self.poll()
        self.assertEqual(self.handled, [])
        self.assertEqual(self.cursor["last_edited_ts"], row[-1])

    def test_a_genuine_edit_is_handed_to_handle_edit(self):
        row = edited_row(msg_id="M3", content="actually, tomorrow at 5")
        self.cursor["seen_content"]["M3"] = "actually, today at 5"
        self.with_rows([row])
        self.poll()
        self.assertEqual(self.handled, [("M3", "actually, today at 5")])
        self.assertEqual(self.cursor["seen_content"]["M3"],
                         "actually, tomorrow at 5")
        self.assertEqual(self.cursor["last_edited_ts"], row[-1])

    def test_the_cursor_advances_through_every_row_even_when_all_are_skipped(self):
        rows = [
            edited_row(msg_id="M1", content="[ии] hi", edited_at="2026-09-21 10:00:00+00:00"),
            edited_row(msg_id="M2", ts="2026-09-21 13:00:00+00:00",
                      edited_at="2026-09-21 10:01:00+00:00"),
            edited_row(msg_id="M3", edited_at="2026-09-21 10:02:00+00:00"),
        ]
        self.with_rows(rows)
        self.poll()
        self.assertEqual(self.handled, [])
        self.assertEqual(self.cursor["last_edited_ts"], "2026-09-21 10:02:00+00:00")

    def test_a_mix_of_skipped_and_genuine_edits_only_hands_over_the_genuine_one(self):
        rows = [
            edited_row(msg_id="M1", content="[ии] hi", edited_at="2026-09-21 10:00:00+00:00"),
            edited_row(msg_id="M2", content="brand new question",
                      edited_at="2026-09-21 10:01:00+00:00"),
        ]
        self.cursor["seen_content"]["M2"] = "old question"
        self.with_rows(rows)
        self.poll()
        self.assertEqual(self.handled, [("M2", "old question")])
        self.assertEqual(self.cursor["last_edited_ts"], "2026-09-21 10:01:00+00:00")


class ProcessDeletedMessagesTests(unittest.TestCase):
    """process_deleted_messages: revoking every AI reply on record for a
    deleted question (plural, since a voice note has both an echo and an
    answer), dropping any draft still waiting on it, and always moving the
    cursor past what was polled."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.drafts_path = str(Path(self.tmp.name) / "drafts.json")
        os.environ["WHATSAPP_DRAFTS_FILE"] = self.drafts_path
        self.addCleanup(lambda: os.environ.pop("WHATSAPP_DRAFTS_FILE", None))

        self.chat = friends.FriendChat("a@lid", label="Anna", kind="dm", mode="draft")
        self.cursor = {"last_deleted_ts": "2026-09-21 09:00:00+00:00"}
        self.state = {"chats": {self.chat.jid: self.cursor}}
        self.revoked = []
        self.replies_by_question = {}
        for name, fn in {
            "log": lambda msg: None,
            "save_state": lambda state: None,
            "fetch_ai_replies_for_question": lambda jid, qid: list(
                self.replies_by_question.get(qid, [])),
            "revoke_message": lambda jid, mid: (
                self.revoked.append((jid, mid)) or {"ok": True}),
        }.items():
            p = unittest.mock.patch.object(w, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def poll(self):
        w.process_deleted_messages(self.state, self.chat, self.cursor)

    def with_rows(self, rows):
        p = unittest.mock.patch.object(w, "fetch_deleted_messages",
                                       lambda jid, since: list(rows))
        p.start()
        self.addCleanup(p.stop)

    def test_nothing_deleted_is_a_no_op(self):
        self.with_rows([])
        self.poll()
        self.assertEqual(self.revoked, [])
        self.assertEqual(self.cursor["last_deleted_ts"], "2026-09-21 09:00:00+00:00")

    def test_a_deleted_message_with_no_reply_on_record_revokes_nothing(self):
        row = deleted_row(msg_id="M1")
        self.with_rows([row])
        self.poll()
        self.assertEqual(self.revoked, [])
        self.assertEqual(self.cursor["last_deleted_ts"], row[-1])

    def test_a_deleted_message_with_one_reply_revokes_it(self):
        row = deleted_row(msg_id="M1")
        self.replies_by_question["M1"] = ["R1"]
        self.with_rows([row])
        self.poll()
        self.assertEqual(self.revoked, [(self.chat.jid, "R1")])
        self.assertEqual(self.cursor["last_deleted_ts"], row[-1])

    def test_a_deleted_voice_note_revokes_both_the_echo_and_the_answer(self):
        row = deleted_row(msg_id="M1")
        self.replies_by_question["M1"] = ["R_answer", "R_echo"]
        self.with_rows([row])
        self.poll()
        self.assertEqual(self.revoked,
                         [(self.chat.jid, "R_answer"), (self.chat.jid, "R_echo")])

    def test_a_revoke_that_throws_does_not_stop_the_rest(self):
        row = deleted_row(msg_id="M1")
        self.replies_by_question["M1"] = ["R_bad", "R_good"]

        def flaky(jid, mid):
            if mid == "R_bad":
                raise RuntimeError("bridge down")
            self.revoked.append((jid, mid))
            return {"ok": True}

        with unittest.mock.patch.object(w, "revoke_message", flaky):
            self.with_rows([row])
            self.poll()
        self.assertEqual(self.revoked, [(self.chat.jid, "R_good")])
        self.assertEqual(self.cursor["last_deleted_ts"], row[-1])

    def test_a_pending_draft_answering_the_deleted_message_is_dropped(self):
        rec = drafts.add(self.chat.jid, self.chat.label, "answer text",
                         trigger={"id": "M1"})
        row = deleted_row(msg_id="M1")
        self.with_rows([row])
        self.poll()
        stored = drafts.get(rec["id"])
        self.assertEqual(stored["status"], drafts.DROPPED)
        self.assertTrue(stored.get("drop_reason"))

    def test_a_pending_draft_for_a_different_message_is_left_alone(self):
        rec = drafts.add(self.chat.jid, self.chat.label, "answer text",
                         trigger={"id": "M_other"})
        row = deleted_row(msg_id="M1")
        self.with_rows([row])
        self.poll()
        stored = drafts.get(rec["id"])
        self.assertEqual(stored["status"], drafts.PENDING)

    def test_the_cursor_advances_through_multiple_deleted_rows(self):
        rows = [
            deleted_row(msg_id="M1", deleted_at="2026-09-21 10:00:00+00:00"),
            deleted_row(msg_id="M2", deleted_at="2026-09-21 10:01:00+00:00"),
        ]
        self.with_rows(rows)
        self.poll()
        self.assertEqual(self.cursor["last_deleted_ts"], "2026-09-21 10:01:00+00:00")


class FirstSightSnapshotTests(unittest.TestCase):
    """The other half of the edit poll: poll_chat has to record what a
    message said the first time it saw it, or process_edited_messages has
    nothing to compare a later edit against and skips every edit forever
    (family_ai_watcher does the same snapshot in its own loop)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["WHATSAPP_DRAFTS_FILE"] = str(Path(self.tmp.name) / "drafts.json")
        self.addCleanup(lambda: os.environ.pop("WHATSAPP_DRAFTS_FILE", None))

        self.chat = friends.FriendChat("a@lid", label="Anna", kind="dm",
                                       mode="draft", lang="ru")
        self.roster = friends.Roster()
        self.roster.chats[self.chat.jid] = self.chat
        self.cursor = {
            "last_timestamp": "2026-09-21 09:00:00+00:00",
            "last_edited_ts": "2026-09-21 09:00:00+00:00",
            "last_deleted_ts": "2026-09-21 09:00:00+00:00",
            "attempts": {}, "seen_content": {}, "own_replies": [],
            "messages_since_amend": 0,
        }
        self.state = {"chats": {self.chat.jid: self.cursor}}
        self.new_rows = [("M1", "at six then", "2026-09-21 10:00:00+00:00",
                          0, None, None, None)]
        self.handled = []
        for name, fn in {
            "log": lambda msg: None,
            "save_state": lambda state: None,
            "message_speaker": lambda *a, **k: "Anna",
            "maybe_amend_brief": lambda *a, **k: None,
            "process_deleted_messages": lambda *a, **k: None,
            "fetch_new_messages": lambda jid, ts: list(self.new_rows),
            "fetch_edited_messages": lambda jid, since: [],
            "handle_message": lambda *a, **k: None,
            "handle_edit": lambda roster, chat, cursor, row, old: (
                self.handled.append((row[0], old, row[1]))),
        }.items():
            p = unittest.mock.patch.object(w, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def test_a_handled_message_is_snapshotted_when_first_seen(self):
        w.poll_chat(self.state, self.roster, self.chat)
        self.assertEqual(self.cursor["seen_content"]["M1"], "at six then")

    def test_a_message_held_behind_a_draft_is_snapshotted_too(self):
        # It never reaches handle_message, but it can still be edited while
        # it waits, so it needs its original text on record just the same.
        drafts.add(self.chat.jid, self.chat.label, "still waiting")
        w.poll_chat(self.state, self.roster, self.chat)
        self.assertEqual(self.cursor["seen_content"]["M1"], "at six then")

    def test_an_edit_after_an_ordinary_pass_reaches_handle_edit(self):
        # The case the feature exists for, end to end: seen on one pass,
        # edited before the next, and the change is genuine.
        w.poll_chat(self.state, self.roster, self.chat)
        self.new_rows = []
        with unittest.mock.patch.object(
                w, "fetch_edited_messages",
                lambda jid, since: [edited_row(content="at seven then",
                                               ts="2026-09-21 10:00:00+00:00")]):
            w.poll_chat(self.state, self.roster, self.chat)
        self.assertEqual(self.handled, [("M1", "at six then", "at seven then")])


if __name__ == "__main__":
    unittest.main()
