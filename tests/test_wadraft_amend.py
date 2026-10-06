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

os.environ.setdefault("WHATSAPP_FRIENDS_LOG",
                       os.path.join(tempfile.gettempdir(), "friend_ai_watcher_test.log"))

import drafts  # noqa: E402
import friend_ai_watcher  # noqa: E402
import friends  # noqa: E402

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

    def test_a_draft_already_gone_cannot_be_reworked(self):
        drafts.update(self.draft["id"], status=drafts.SENT)
        with self.amended("rewritten") as call:
            with self.assertRaises(SystemExit):
                self.amend(self.draft["id"], "shorter")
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
