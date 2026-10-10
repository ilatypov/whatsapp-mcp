"""Tests for `wadraft amend`, and for the id a bare `send` means.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

Three things are pinned here. A remark about the waiting draft goes to that
chat's own agent rather than being written into the draft by hand, and what
comes back replaces it -- unless the agent says KEEP or the call fails, in
which case the draft stands. A command given no id means the draft that is
waiting, and refuses to guess when more than one is. And every prompt that
writes a message into a chat tells the model what WhatsApp actually renders,
because its default is Markdown and Markdown is not it.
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

os.environ.setdefault("WHATSAPP_FRIENDS_LOG",
                       os.path.join(tempfile.gettempdir(), "friend_ai_watcher_test.log"))

import drafts  # noqa: E402
import friend_ai_watcher  # noqa: E402
import friends  # noqa: E402
import wa_watcher_common  # noqa: E402

_path = ROOT / "bin" / "wadraft"
_spec = spec_from_file_location(
    "wadraft", _path, loader=SourceFileLoader("wadraft", str(_path)))
wadraft = module_from_spec(_spec)
_spec.loader.exec_module(wadraft)


class QueueCase(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "drafts.json"
        os.environ["WHATSAPP_DRAFTS_FILE"] = str(self.path)
        self.addCleanup(os.environ.pop, "WHATSAPP_DRAFTS_FILE", None)
        self.chat = friends.FriendChat("her@lid", label="Anna", person="Anna", lang="ru")
        self.roster = friends.Roster(chats={self.chat.jid: self.chat},
                                     path=Path(os.devnull))

    def run_cmd(self, fn, **fields):
        args = unittest.mock.Mock(**fields)
        out = io.StringIO()
        with redirect_stdout(out):
            fn(args, self.roster)
        return out.getvalue()

    def amend(self, *words):
        return self.run_cmd(wadraft.cmd_amend, text=list(words))


class AmendTests(QueueCase):
    def setUp(self):
        super().setUp()
        self.draft = drafts.add(self.chat.jid, "Anna", "Привет, увидимся в семь.",
                                prefix="[ии] ", lang="ru")

    def amended(self, text="", note="", err=""):
        return unittest.mock.patch.object(
            friend_ai_watcher, "amend_draft",
            unittest.mock.Mock(return_value=(text or None, note, err)))

    def test_the_rewrite_replaces_the_draft(self):
        with self.amended("Привет! Буду в семь."):
            out = self.amend("make", "it", "warmer")
        self.assertEqual(drafts.get("d1")["text"], "Привет! Буду в семь.")
        self.assertIn("Привет! Буду в семь.", out)
        self.assertIn("d1", out)

    def test_the_remark_is_the_rest_of_the_line(self):
        with self.amended("ok") as call:
            self.amend("make", "it", "shorter", "and", "warmer")
        self.assertEqual(call.call_args.args[3], "make it shorter and warmer")

    def test_the_agent_is_handed_the_draft_and_its_chat(self):
        with self.amended("ok") as call:
            self.amend("shorter")
        _roster, chat, record, _comment = call.call_args.args
        self.assertEqual(chat.jid, self.chat.jid)
        self.assertEqual(record["id"], "d1")

    def test_keep_leaves_the_draft_alone_and_says_why(self):
        with self.amended(note="it already says that"):
            out = self.amend("does", "this", "mention", "the", "time?")
        self.assertEqual(drafts.get("d1")["text"], "Привет, увидимся в семь.")
        self.assertIn("it already says that", out)

    def test_the_words_it_replaced_are_kept_on_the_record(self):
        with self.amended("Привет! Буду в семь."):
            self.amend("make it warmer")
        self.assertEqual(drafts.get("d1")["prior_text"], ["Привет, увидимся в семь."])

    def test_show_reads_back_what_the_amend_replaced(self):
        with self.amended("Привет! Буду в семь."):
            self.amend("make it warmer")
        out = self.run_cmd(wadraft.cmd_show, id="d1")
        self.assertIn("amended 1 time", out)
        self.assertIn("Привет, увидимся в семь.", out)

    def test_a_failed_call_leaves_the_draft_standing(self):
        with self.amended(err="the amending call timed out after 300s"):
            with self.assertRaises(SystemExit):
                self.amend("shorter")
        self.assertEqual(drafts.get("d1")["text"], "Привет, увидимся в семь.")

    def test_a_bare_amend_asks_what_to_change(self):
        with self.assertRaises(SystemExit):
            self.amend()

    def test_an_unwatched_chat_has_no_agent_to_ask(self):
        self.roster.chats.clear()
        with self.amended("rewritten") as call:
            with self.assertRaises(SystemExit):
                self.amend("shorter")
        call.assert_not_called()

    def test_several_waiting_is_an_answer_rather_than_a_guess(self):
        drafts.add("him@lid", "Bob", "hi", prefix="[ai] ")
        with self.amended("rewritten") as call:
            with self.assertRaises(SystemExit):
                self.amend("shorter")
        call.assert_not_called()

    def test_an_id_before_the_remark_says_which_draft_to_rework(self):
        second = drafts.add(self.chat.jid, "Anna", "Второе", prefix="[ии] ", lang="ru")
        with self.amended("переписано") as call:
            out = self.amend(self.draft["id"], "shorter")
        self.assertEqual(drafts.get(self.draft["id"])["text"], "переписано")
        self.assertEqual(drafts.get(second["id"])["text"], "Второе")
        self.assertEqual(call.call_args[0][2]["id"], self.draft["id"])
        self.assertEqual(call.call_args[0][3], "shorter")
        self.assertIn(self.draft["id"], out)

    def test_the_id_is_not_taken_for_a_word_of_the_remark(self):
        with self.amended("rewritten") as call:
            self.amend("d1", "drop", "the", "d1", "bit")
        self.assertEqual(call.call_args[0][3], "drop the d1 bit")

    def test_a_remark_that_merely_starts_with_a_word_is_still_a_remark(self):
        with self.amended("rewritten") as call:
            self.amend("drop", "d1")
        self.assertEqual(call.call_args[0][3], "drop d1")

    def test_an_id_naming_no_draft_is_refused_rather_than_read_as_words(self):
        with self.amended("rewritten") as call:
            with self.assertRaises(SystemExit):
                self.amend("d77", "shorter")
        call.assert_not_called()
        self.assertEqual(drafts.get(self.draft["id"])["text"], "Привет, увидимся в семь.")

    def test_an_id_with_nothing_after_it_asks_what_to_change(self):
        with self.amended("rewritten") as call:
            with self.assertRaises(SystemExit):
                self.amend(self.draft["id"])
        call.assert_not_called()

    def test_a_dropped_draft_cannot_be_reworked(self):
        # Nothing waiting and nothing in the chat: there is no message a
        # rewrite could become.
        drafts.mark_dropped(self.draft["id"], "answered by phone")
        with self.amended("rewritten") as call:
            with self.assertRaises(SystemExit):
                self.amend(self.draft["id"], "shorter")
        call.assert_not_called()


def stamp(minutes_ago):
    return (datetime.now(timezone.utc)
            - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S+00:00")


class AmendSentTests(QueueCase):
    """A remark that arrives after the draft has gone.

    The rewrite is not queued as a new draft: it replaces the sent message
    in place through WhatsApp's edit, so the chat shows one message instead
    of a message and a correction after it. Everything that makes that
    impossible -- a closed window, no recorded message id, a message deleted
    for everyone -- is said before the agent is asked, because a rewrite
    nobody can use still costs a model call.
    """

    def setUp(self):
        super().setUp()
        self.db = Path(tempfile.mkdtemp()) / "messages.db"
        con = sqlite3.connect(self.db)
        con.execute("create table messages (id TEXT, chat_jid TEXT, sender TEXT, "
                    "content TEXT, timestamp TIMESTAMP, is_from_me BOOLEAN, "
                    "media_type TEXT, filename TEXT, deleted_at TIMESTAMP)")
        con.commit()
        con.close()
        self.patch(wa_watcher_common, "DB_PATH", str(self.db))
        self.edits = []
        self.patch(wadraft, "edit_message",
                   lambda jid, mid, text: self.edits.append((jid, mid, text))
                   or {"success": True})
        self.dropped = []
        self.patch(friend_ai_watcher, "invalidate_session",
                   lambda roster, chat: self.dropped.append(chat.jid))

    def patch(self, target, name, value):
        p = unittest.mock.patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)

    def in_chat(self, msg_id, content, minutes_ago=2, deleted=None):
        con = sqlite3.connect(self.db)
        con.execute("insert into messages values (?,?,?,?,?,?,?,?,?)",
                    (msg_id, self.chat.jid, "", content, stamp(minutes_ago), 1,
                     "", "", deleted))
        con.commit()
        con.close()

    def gone(self, text="[ии] Привет, увидимся в семь.", minutes_ago=2,
             msg_id="m1", store=True):
        """A draft that has already been sent, as the records would have it."""
        d = drafts.add(self.chat.jid, "Anna", text.split("] ")[-1],
                       prefix="[ии] ", lang="ru")
        drafts.update(d["id"], status=drafts.SENT, sent_id=msg_id,
                      sent_at=stamp(minutes_ago))
        if store:
            self.in_chat(msg_id, text, minutes_ago)
        return drafts.get(d["id"])

    def amended(self, text="", note="", err=""):
        return unittest.mock.patch.object(
            friend_ai_watcher, "amend_draft",
            unittest.mock.Mock(return_value=(text or None, note, err)))

    def test_the_rewrite_replaces_the_sent_message_in_the_chat(self):
        d = self.gone()
        with self.amended("Привет! Буду в семь."):
            out = self.amend(d["id"], "warmer")
        self.assertEqual(self.edits, [(self.chat.jid, "m1", "[ии] Привет! Буду в семь.")])
        self.assertEqual(drafts.get(d["id"])["text"], "Привет! Буду в семь.")
        self.assertEqual(drafts.get(d["id"])["status"], drafts.SENT)
        self.assertIn("m1", out)

    def test_what_it_said_before_is_kept_on_the_record(self):
        d = self.gone()
        with self.amended("Привет! Буду в семь."):
            self.amend(d["id"], "warmer")
        self.assertEqual(drafts.get(d["id"])["prior_text"],
                         ["Привет, увидимся в семь."])

    def test_the_agent_is_told_the_message_has_already_gone(self):
        d = self.gone()
        with self.amended("Привет!") as call:
            self.amend(d["id"], "warmer")
        self.assertTrue(call.call_args.kwargs["sent"])

    def test_a_waiting_draft_is_still_only_rewritten(self):
        drafts.add(self.chat.jid, "Anna", "Привет!", prefix="[ии] ", lang="ru")
        with self.amended("переписано") as call:
            self.amend("make it shorter")
        self.assertEqual(self.edits, [])
        self.assertFalse(call.call_args.kwargs["sent"])

    def test_the_chats_session_is_dropped_after_an_edit(self):
        # It believes it said the words that were there, and is told only
        # what newly arrives.
        d = self.gone()
        with self.amended("Привет!"):
            self.amend(d["id"], "warmer")
        self.assertEqual(self.dropped, [self.chat.jid])

    def test_too_late_is_refused_before_the_agent_is_asked(self):
        d = self.gone(minutes_ago=wadraft.EDIT_WINDOW_MINUTES + 1)
        with self.amended("Привет!") as call:
            with self.assertRaises(SystemExit):
                self.amend(d["id"], "warmer")
        call.assert_not_called()
        self.assertEqual(self.edits, [])

    def test_a_send_with_no_recorded_id_has_nothing_to_edit(self):
        d = self.gone(msg_id=None, store=False)
        with self.amended("Привет!") as call:
            with self.assertRaises(SystemExit):
                self.amend(d["id"], "warmer")
        call.assert_not_called()

    def test_a_message_deleted_for_everyone_is_refused(self):
        d = self.gone(store=False)
        self.in_chat("m1", "[ии] Привет, увидимся в семь.", deleted=stamp(1))
        with self.amended("Привет!") as call:
            with self.assertRaises(SystemExit):
                self.amend(d["id"], "warmer")
        call.assert_not_called()

    def test_a_message_the_store_never_saw_is_still_edited(self):
        # The chat has it even when the store was behind; only the tag it
        # went out with has to come from the draft instead.
        d = self.gone(store=False)
        with self.amended("Привет!"):
            self.amend(d["id"], "warmer")
        self.assertEqual(self.edits, [(self.chat.jid, "m1", "[ии] Привет!")])

    def test_a_rewrite_that_changes_nothing_is_not_an_edit(self):
        d = self.gone()
        with self.amended("Привет, увидимся в семь."):
            out = self.amend(d["id"], "warmer")
        self.assertEqual(self.edits, [])
        self.assertIn("already says", out)

    def test_keep_leaves_the_sent_message_alone(self):
        d = self.gone()
        with self.amended(note="it already says seven."):
            out = self.amend(d["id"], "does it say the time?")
        self.assertEqual(self.edits, [])
        self.assertIn("it already says seven.", out)

    def test_a_failed_edit_leaves_the_record_as_it_was(self):
        d = self.gone()
        self.patch(wadraft, "edit_message",
                   lambda *a: {"success": False, "message": "no caption to edit"})
        with self.amended("Привет!"):
            with self.assertRaises(SystemExit):
                self.amend(d["id"], "warmer")
        self.assertEqual(drafts.get(d["id"])["text"], "Привет, увидимся в семь.")

    def test_a_bare_amend_means_the_message_just_sent(self):
        d = self.gone()
        with self.amended("Привет!"):
            self.amend("warmer")
        self.assertEqual(self.edits, [(self.chat.jid, "m1", "[ии] Привет!")])
        self.assertEqual(drafts.get(d["id"])["text"], "Привет!")

    def test_several_still_editable_is_an_answer_rather_than_a_guess(self):
        self.gone(msg_id="m1")
        self.gone(msg_id="m2", minutes_ago=1)
        with self.amended("Привет!") as call:
            with self.assertRaises(SystemExit):
                self.amend("warmer")
        call.assert_not_called()
        self.assertEqual(self.edits, [])

    def test_a_bare_amend_ignores_what_can_no_longer_be_edited(self):
        self.gone(msg_id="m0", minutes_ago=wadraft.EDIT_WINDOW_MINUTES + 5)
        d = self.gone(msg_id="m1")
        with self.amended("Привет!"):
            self.amend("warmer")
        self.assertEqual(self.edits, [(self.chat.jid, "m1", "[ии] Привет!")])
        self.assertEqual(drafts.get(d["id"])["text"], "Привет!")

    def test_nothing_waiting_and_nothing_editable_says_both(self):
        with self.amended("Привет!") as call:
            with self.assertRaises(SystemExit):
                self.amend("warmer")
        call.assert_not_called()


class BareSendTests(QueueCase):
    def setUp(self):
        super().setUp()
        self.sent = []
        p = unittest.mock.patch.object(
            wadraft, "send_reply",
            lambda *a, **k: self.sent.append((a, k)) or {"message_id": "x"})
        p.start()
        self.addCleanup(p.stop)
        p = unittest.mock.patch.object(wadraft, "friends_samples", lambda chat: ["привет"])
        p.start()
        self.addCleanup(p.stop)

    def send(self, draft_id=None):
        return self.run_cmd(wadraft.cmd_send, id=draft_id, text=None, reply=False,
                            no_reply=False, no_file=True, again=False)

    def test_no_id_means_the_one_that_is_waiting(self):
        drafts.add(self.chat.jid, "Anna", "Привет!", prefix="[ии] ", lang="ru")
        out = self.send()
        self.assertEqual(drafts.get("d1")["status"], drafts.SENT)
        self.assertIn("Anna", out)
        self.assertEqual(self.sent[0][0][2], "Привет!")

    def test_no_id_with_two_waiting_sends_neither(self):
        drafts.add(self.chat.jid, "Anna", "Привет!", prefix="[ии] ")
        drafts.add("him@lid", "Bob", "hi", prefix="[ai] ")
        with self.assertRaises(SystemExit):
            self.send()
        self.assertEqual(self.sent, [])
        self.assertEqual([d["status"] for d in drafts.load()],
                         [drafts.PENDING, drafts.PENDING])

    def test_no_id_and_an_empty_queue_says_so(self):
        with self.assertRaises(SystemExit):
            self.send()
        self.assertEqual(self.sent, [])

    def test_an_id_still_wins_over_the_newest(self):
        drafts.add(self.chat.jid, "Anna", "первое", prefix="[ии] ")
        drafts.add(self.chat.jid, "Anna", "второе", prefix="[ии] ")
        self.send("d1")
        self.assertEqual(drafts.get("d1")["status"], drafts.SENT)
        self.assertEqual(drafts.get("d2")["status"], drafts.PENDING)


class ParserTests(unittest.TestCase):
    def parse(self, argv):
        return wadraft.build_parser().parse_args(argv)

    def test_say_takes_the_rest_of_the_line_unquoted(self):
        args = self.parse(["say", "Anna", "буду", "в", "семь"])
        self.assertEqual(wadraft.joined(args.text), "буду в семь")

    def test_say_still_takes_one_quoted_argument(self):
        args = self.parse(["say", "Anna", "буду в семь"])
        self.assertEqual(wadraft.joined(args.text), "буду в семь")

    def test_amend_has_no_id_argument_of_its_own(self):
        args = self.parse(["amend", "make", "it", "shorter"])
        self.assertFalse(hasattr(args, "id"))
        self.assertEqual(wadraft.joined(args.text), "make it shorter")
        # An id, when there is one, is the first word of that same text.
        self.assertEqual(self.parse(["amend", "d7", "too", "formal"]).text,
                         ["d7", "too", "formal"])

    def test_send_can_be_given_no_id(self):
        self.assertIsNone(self.parse(["send"]).id)
        self.assertEqual(self.parse(["send", "d3"]).id, "d3")

    def test_edit_is_gone_because_amend_and_say_cover_it(self):
        with self.assertRaises(SystemExit):
            with redirect_stdout(io.StringIO()), \
                    unittest.mock.patch.object(sys, "stderr", io.StringIO()):
                self.parse(["edit", "d1", "new text"])


class AmendPromptTests(unittest.TestCase):
    def setUp(self):
        self.chat = friends.FriendChat("her@lid", label="Anna", person="Anna")
        self.roster = friends.Roster(chats={self.chat.jid: self.chat},
                                     path=Path(os.devnull))
        for target, repl in (("fetch_linked_history", lambda *a, **k: []),
                             ("format_history", lambda *a, **k: "(nothing yet)")):
            p = unittest.mock.patch.object(friend_ai_watcher, target, repl)
            p.start()
            self.addCleanup(p.stop)
        for mod, target, repl in (
                (friend_ai_watcher.chat_brief, "brief_note", lambda *a, **k: "Short lines."),
                (friend_ai_watcher.usage_budget, "record", unittest.mock.Mock())):
            p = unittest.mock.patch.object(mod, target, repl)
            p.start()
            self.addCleanup(p.stop)
        self.draft = {"id": "d1", "text": "Привет, увидимся в семь.",
                      "trigger": {"from": "Anna", "ts": "2026-09-24 10:00",
                                  "excerpt": "во сколько?"}}

    def run_claude(self, payload, returncode=0):
        result = unittest.mock.Mock(returncode=returncode, stdout=json.dumps(payload),
                                    stderr="")
        return unittest.mock.patch.object(
            friend_ai_watcher.subprocess, "run", unittest.mock.Mock(return_value=result))

    def test_the_prompt_carries_the_draft_the_remark_and_the_briefing(self):
        with self.run_claude({"result": "Привет! Буду в семь."}) as run:
            text, note, err = friend_ai_watcher.amend_draft(
                self.roster, self.chat, self.draft, "make it warmer")
        self.assertEqual(text, "Привет! Буду в семь.")
        self.assertEqual((note, err), ("", ""))
        prompt = run.call_args.kwargs["input"]
        self.assertIn("Привет, увидимся в семь.", prompt)
        self.assertIn("make it warmer", prompt)
        self.assertIn("Short lines.", prompt)
        self.assertIn("во сколько?", prompt)

    def test_a_sent_draft_is_told_its_rewrite_replaces_it_in_place(self):
        with self.run_claude({"result": "Привет!"}) as run:
            friend_ai_watcher.amend_draft(self.roster, self.chat, self.draft,
                                          "warmer", sent=True)
        prompt = run.call_args.kwargs["input"]
        self.assertIn("already been sent", prompt)
        self.assertIn("in place of it", prompt)

    def test_a_waiting_draft_is_not_told_that(self):
        with self.run_claude({"result": "Привет!"}) as run:
            friend_ai_watcher.amend_draft(self.roster, self.chat, self.draft, "warmer")
        self.assertNotIn("already been sent", run.call_args.kwargs["input"])

    def test_it_never_resumes_the_chats_own_session(self):
        # The live session believes its draft was the last thing it said; a
        # rewriting turn folded in would leave it answering as a follow-up.
        with self.run_claude({"result": "ok"}) as run:
            friend_ai_watcher.amend_draft(self.roster, self.chat, self.draft, "shorter")
        argv = run.call_args.args[0]
        self.assertNotIn("--resume", argv)
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "")

    def test_keep_comes_back_as_a_note_not_a_rewrite(self):
        with self.run_claude({"result": "KEEP: it already says seven."}):
            text, note, err = friend_ai_watcher.amend_draft(
                self.roster, self.chat, self.draft, "does it say the time?")
        self.assertIsNone(text)
        self.assertEqual(note, "it already says seven.")
        self.assertEqual(err, "")

    def test_a_failed_call_is_an_error_not_a_rewrite(self):
        with self.run_claude({"is_error": True, "result": "overloaded"}):
            text, note, err = friend_ai_watcher.amend_draft(
                self.roster, self.chat, self.draft, "shorter")
        self.assertIsNone(text)
        self.assertIn("overloaded", err)

    def test_a_tag_the_model_signed_itself_with_is_dropped(self):
        with self.run_claude({"result": "[ии] Привет!"}):
            text, _note, _err = friend_ai_watcher.amend_draft(
                self.roster, self.chat, self.draft, "warmer")
        self.assertEqual(text, "Привет!")

    def test_the_charge_is_billed_to_the_chat(self):
        with self.run_claude({"result": "ok", "total_cost_usd": 0.03}):
            friend_ai_watcher.amend_draft(self.roster, self.chat, self.draft, "shorter")
        friend_ai_watcher.usage_budget.record.assert_called_once_with(
            self.chat.jid, 0.03, kind="amend")


class MarkupNoteTests(unittest.TestCase):
    """Every prompt that writes a message into a chat says what WhatsApp
    renders. Left alone the model writes Markdown, and a # heading or a **
    pair arrives on the phone as those characters."""

    def test_the_note_names_what_whatsapp_understands_and_what_it_does_not(self):
        note = friend_ai_watcher.WHATSAPP_MARKUP
        for mark in ("*bold*", "_italic_", "~strikethrough~", "triple-backtick"):
            self.assertIn(mark, note)
        self.assertIn("not Markdown", note)

    def test_every_message_writing_prompt_carries_it(self):
        for prompt in (friend_ai_watcher.CLASSIFY_PROMPT,
                       friend_ai_watcher.COMPOSE_PROMPT,
                       friend_ai_watcher.AMEND_PROMPT):
            self.assertIn("{markup_note}", prompt)

    def test_no_prompt_still_asks_for_no_markdown_at_all(self):
        for prompt in (friend_ai_watcher.CLASSIFY_PROMPT,
                       friend_ai_watcher.COMPOSE_PROMPT,
                       friend_ai_watcher.AMEND_PROMPT):
            self.assertNotIn("no markdown", prompt.lower())


if __name__ == "__main__":
    unittest.main()
