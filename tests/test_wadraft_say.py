"""Tests for `wadraft say`, and for the ironing pass it can run first.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

Two things are being pinned here. A note typed from the phone is rendered by
the chat's own agent by default, and what actually went out is printed next
to what was typed, because the owner is the one whose name is on it -- with
`--raw` sending the exact words instead. And a failing or declining composer
falls back to the typed note rather than losing the message.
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

import friend_ai_watcher  # noqa: E402
import friends  # noqa: E402

_path = ROOT / "bin" / "wadraft"
_spec = spec_from_file_location(
    "wadraft", _path, loader=SourceFileLoader("wadraft", str(_path)))
wadraft = module_from_spec(_spec)
_spec.loader.exec_module(wadraft)


class SayTests(unittest.TestCase):
    def setUp(self):
        self.chat = friends.FriendChat("him@lid", label="Zed", person="Zed", lang="uk")
        self.roster = friends.Roster(chats={self.chat.jid: self.chat},
                                     path=Path(os.devnull))
        self.sent = []
        for target, repl in (
            ("send_reply", lambda *a, **k: self.sent.append((a, k)) or {"message_id": "x"}),
            ("friends_samples", lambda chat: ["привіт"]),
        ):
            p = unittest.mock.patch.object(wadraft, target, repl)
            p.start()
            self.addCleanup(p.stop)
        for mod, target in ((wadraft.drafts, "add"), (wadraft.drafts, "mark_sent"),
                            (wadraft.drafts, "pending"),
                            (friend_ai_watcher, "invalidate_session")):
            p = unittest.mock.patch.object(
                mod, target,
                unittest.mock.Mock(return_value={"id": "d1"} if target == "add" else []))
            p.start()
            self.addCleanup(p.stop)

    def say(self, text, **flags):
        fields = dict(target="Zed", text=text, file=None, attach=None, gif=False,
                      quote=False, draft=False, iron=True, raw=False)
        fields.update(flags)
        args = unittest.mock.Mock(**fields)
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                wadraft.cmd_say(args, self.roster)
        finally:
            # Kept off the return value so a command that exits -- a note the
            # composer declined -- can still be read for what it printed.
            self.printed = out.getvalue()
        return out.getvalue()

    def test_raw_sends_the_typed_words_untouched(self):
        with unittest.mock.patch.object(friend_ai_watcher, "compose_owner_message") as c:
            out = self.say("Привіт, буду о сьомій", raw=True)
        c.assert_not_called()
        self.assertIn("Привіт, буду о сьомій", self.sent[0][0])
        self.assertNotIn("you typed:", out)

    def test_ironing_is_what_a_bare_say_does(self):
        # The default is the flagless command line, not cmd_say's argument:
        # a note typed from a phone is a rough one, so it is rendered unless
        # the owner says otherwise.
        args = wadraft.build_parser().parse_args(["say", "Zed", "привіт"])
        self.assertTrue(args.iron)
        self.assertFalse(args.raw)
        self.assertTrue(wadraft.build_parser().parse_args(
            ["say", "Zed", "привіт", "--raw"]).raw)

    def test_ironing_sends_the_composed_message_and_shows_both(self):
        with unittest.mock.patch.object(friend_ai_watcher, "compose_owner_message",
                                        return_value=("Привіт! Буду о сьомій.", "", "")):
            out = self.say("tell him I'll be there at seven", iron=True)
        self.assertIn("Привіт! Буду о сьомій.", self.sent[0][0])
        self.assertIn("you typed: tell him I'll be there at seven", out)
        self.assertIn("sent:", out)

    def test_raw_overrides_ironing(self):
        with unittest.mock.patch.object(friend_ai_watcher, "compose_owner_message") as c:
            self.say("exactly these words", iron=True, raw=True)
        c.assert_not_called()
        self.assertIn("exactly these words", self.sent[0][0])

    def test_a_declined_note_is_not_sent_at_all(self):
        # The note carried a question to the agent as well as a message, so
        # sending it as typed would have pushed the aside into their chat.
        with unittest.mock.patch.object(
                friend_ai_watcher, "compose_owner_message",
                return_value=(None, "", "the third question is about residency.")):
            with self.assertRaises(SystemExit) as caught:
                self.say("ask him about it (agent: which paragraph?)", iron=True)
        said = self.printed
        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(self.sent, [])
        wadraft.drafts.add.assert_not_called()
        self.assertIn("Not sent", said)
        self.assertIn("the third question is about residency.", said)
        self.assertIn("--raw", said)

    def test_a_failed_composer_still_sends_the_note(self):
        with unittest.mock.patch.object(friend_ai_watcher, "compose_owner_message",
                                        return_value=(None, "the composing call timed out", "")):
            out = self.say("say hello", iron=True)
        self.assertIn("say hello", self.sent[0][0])
        self.assertIn("Sent as you typed it", out)
        self.assertIn("timed out", out)

    def test_the_pinned_language_is_named_to_the_composer(self):
        with unittest.mock.patch.object(friend_ai_watcher, "compose_owner_message",
                                        return_value=("ok", "", "")) as c:
            self.say("hello", iron=True)
        self.assertEqual(c.call_args.kwargs["language"], "Ukrainian")

    def test_an_auto_language_chat_leaves_it_to_the_conversation(self):
        self.chat.lang = "auto"
        with unittest.mock.patch.object(friend_ai_watcher, "compose_owner_message",
                                        return_value=("ok", "", "")) as c:
            self.say("hello", iron=True)
        self.assertEqual(c.call_args.kwargs["language"], "")

    def test_the_draft_record_keeps_what_was_typed(self):
        with unittest.mock.patch.object(friend_ai_watcher, "compose_owner_message",
                                        return_value=("Привіт!", "", "")):
            self.say("say hi to him", iron=True)
        trigger = wadraft.drafts.add.call_args.kwargs["trigger"]
        self.assertIn("say hi to him", trigger["excerpt"])

    def test_sending_by_hand_retires_the_chats_warm_session(self):
        # A resumed turn is told only what newly arrived, so a session that
        # never saw this message would answer their next one as if the owner
        # had said nothing.
        self.say("привіт", raw=True)
        friend_ai_watcher.invalidate_session.assert_called_once()

    def test_drafting_it_does_not_touch_the_session(self):
        self.say("привіт", raw=True, draft=True)
        friend_ai_watcher.invalidate_session.assert_not_called()
        self.assertEqual(self.sent, [])


class ComposeTests(unittest.TestCase):
    def setUp(self):
        self.chat = friends.FriendChat("him@lid", label="Zed", person="Zed")
        self.roster = friends.Roster(chats={self.chat.jid: self.chat},
                                     path=Path(os.devnull))
        for target, repl in (("fetch_linked_history", lambda *a, **k: []),
                             ("format_history", lambda *a, **k: "(nothing yet)")):
            p = unittest.mock.patch.object(friend_ai_watcher, target, repl)
            p.start()
            self.addCleanup(p.stop)
        p = unittest.mock.patch.object(friend_ai_watcher.chat_brief, "brief_note",
                                       lambda *a, **k: "Write in short simple lines.")
        p.start()
        self.addCleanup(p.stop)
        p = unittest.mock.patch.object(friend_ai_watcher.usage_budget, "record",
                                       unittest.mock.Mock())
        p.start()
        self.addCleanup(p.stop)

    def run_claude(self, payload, returncode=0):
        result = unittest.mock.Mock(returncode=returncode, stdout=json.dumps(payload),
                                    stderr="")
        return unittest.mock.patch.object(
            friend_ai_watcher.subprocess, "run", unittest.mock.Mock(return_value=result))

    def test_the_composed_message_comes_back_clean(self):
        with self.run_claude({"result": "Привіт! Буду о сьомій.",
                              "total_cost_usd": 0.01}) as run:
            text, why, aside = friend_ai_watcher.compose_owner_message(
                self.roster, self.chat, "I'll be there at seven", language="Ukrainian")
        self.assertEqual(text, "Привіт! Буду о сьомій.")
        self.assertEqual((why, aside), ("", ""))
        prompt = run.call_args.kwargs["input"]
        self.assertIn("I'll be there at seven", prompt)
        self.assertIn("Write it in Ukrainian", prompt)
        self.assertIn("Write in short simple lines.", prompt)

    def test_it_carries_no_tools_to_answer_with(self):
        with self.run_claude({"result": "ok"}) as run:
            friend_ai_watcher.compose_owner_message(self.roster, self.chat, "hi")
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "")
        self.assertNotIn("--resume", argv)

    def test_a_tag_the_model_signed_itself_with_is_dropped(self):
        with self.run_claude({"result": "[ші] Привіт"}):
            text, _why, _aside = friend_ai_watcher.compose_owner_message(
                self.roster, self.chat, "hi")
        self.assertEqual(text, "Привіт")

    def test_skip_is_not_a_message(self):
        with self.run_claude({"result": "SKIP"}):
            text, why, aside = friend_ai_watcher.compose_owner_message(
                self.roster, self.chat, "what did he say yesterday?")
        self.assertIsNone(text)
        # A decline is not a failure: the caller must tell them apart, since
        # one falls back to sending and the other must not.
        self.assertEqual(why, "")
        self.assertIn("message", aside)

    def test_the_line_after_skip_is_the_answer_to_the_aside(self):
        with self.run_claude({"result": "SKIP -- the third question is about "
                                        "the paragraph on residency."}):
            text, why, aside = friend_ai_watcher.compose_owner_message(
                self.roster, self.chat, "ask him -- (agent: which paragraph?)")
        self.assertIsNone(text)
        self.assertEqual(why, "")
        self.assertEqual(aside, "the third question is about the paragraph "
                                "on residency.")

    def test_an_empty_answer_is_a_broken_call_not_a_decline(self):
        with self.run_claude({"result": "   "}):
            text, why, aside = friend_ai_watcher.compose_owner_message(
                self.roster, self.chat, "hi")
        self.assertIsNone(text)
        self.assertEqual(aside, "")
        self.assertIn("empty", why)

    def test_a_failed_call_says_so_rather_than_returning_nothing(self):
        with self.run_claude({"is_error": True, "result": "overloaded"}):
            text, why, aside = friend_ai_watcher.compose_owner_message(
                self.roster, self.chat, "hi")
        self.assertIsNone(text)
        self.assertIn("overloaded", why)
        self.assertEqual(aside, "")

    def test_the_charge_is_billed_to_the_chat(self):
        with self.run_claude({"result": "ok", "total_cost_usd": 0.02}):
            friend_ai_watcher.compose_owner_message(self.roster, self.chat, "hi")
        friend_ai_watcher.usage_budget.record.assert_called_once_with(
            self.chat.jid, 0.02, kind="say")


class InvalidateSessionTests(unittest.TestCase):
    def setUp(self):
        self.asked = []
        p = unittest.mock.patch.object(friend_ai_watcher.drafts,
                                       "request_session_drop", self.asked.append)
        p.start()
        self.addCleanup(p.stop)

    def test_every_identity_of_the_person_forgets_its_session(self):
        chats = {"a@lid": friends.FriendChat("a@lid", label="Zed", person="Zed"),
                 "b@s.whatsapp.net": friends.FriendChat("b@s.whatsapp.net",
                                                        label="Zed-num", person="Zed"),
                 "c@lid": friends.FriendChat("c@lid", label="Other")}
        roster = friends.Roster(chats=chats, path=Path(os.devnull))
        state = {"chats": {jid: {"last_timestamp": "x", "session": {"id": jid}}
                           for jid in chats}}
        saved = {}
        with unittest.mock.patch.object(friend_ai_watcher, "load_state",
                                        lambda: state), \
             unittest.mock.patch.object(friend_ai_watcher, "save_state",
                                        lambda s: saved.update(s)):
            touched = friend_ai_watcher.invalidate_session(roster, chats["a@lid"])
        self.assertTrue(touched)
        self.assertNotIn("session", state["chats"]["a@lid"])
        self.assertNotIn("session", state["chats"]["b@s.whatsapp.net"])
        self.assertIn("session", state["chats"]["c@lid"])
        self.assertTrue(saved)

    def test_a_running_watcher_is_asked_too(self):
        # It holds its own copy of the state file in memory and writes it
        # back after every poll, so clearing the file is not enough.
        chats = {"a@lid": friends.FriendChat("a@lid", label="Zed", person="Zed"),
                 "b@s.whatsapp.net": friends.FriendChat("b@s.whatsapp.net",
                                                        label="Zed-num", person="Zed")}
        roster = friends.Roster(chats=chats, path=Path(os.devnull))
        with unittest.mock.patch.object(friend_ai_watcher, "load_state",
                                        lambda: {"chats": {}}), \
             unittest.mock.patch.object(friend_ai_watcher, "save_state",
                                        unittest.mock.Mock()):
            friend_ai_watcher.invalidate_session(roster, chats["a@lid"])
        self.assertEqual(sorted(self.asked), ["a@lid", "b@s.whatsapp.net"])

    def test_nothing_to_forget_writes_nothing(self):
        chat = friends.FriendChat("a@lid", label="Zed")
        roster = friends.Roster(chats={"a@lid": chat}, path=Path(os.devnull))
        save = unittest.mock.Mock()
        with unittest.mock.patch.object(friend_ai_watcher, "load_state",
                                        lambda: {"chats": {"a@lid": {}}}), \
             unittest.mock.patch.object(friend_ai_watcher, "save_state", save):
            self.assertFalse(friend_ai_watcher.invalidate_session(roster, chat))
        save.assert_not_called()


if __name__ == "__main__":
    unittest.main()
