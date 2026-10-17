"""Tests for resuming a friend chat's own session instead of rebuilding it.

The saving is real only while the session is warm, so most of what is worth
protecting here is when a session is *not* resumed: cold, long, or opened
under instructions that have since changed. Resuming one of those costs more
than the thirty-line prompt it replaces, or answers under rules that no
longer apply -- both worse than paying for a fresh prompt.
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

os.environ.setdefault("WHATSAPP_FRIENDS_LOG",
                       os.path.join(tempfile.gettempdir(), "friend_ai_watcher_test.log"))

os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "test@s.whatsapp.net")

import friends  # noqa: E402
import friend_ai_watcher as w  # noqa: E402


def chat(mode="draft", person=""):
    return friends.FriendChat("a@lid", label="Anna", kind="dm", mode=mode,
                              person=person)


def session(cursor):
    return cursor.get("session") or {}


class ResumeEligibilityTests(unittest.TestCase):
    def setUp(self):
        # These are about resuming, so they run with it on whatever the
        # local .env says.
        patcher = unittest.mock.patch.object(w, "RESUME", True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.chat = chat()
        self.key = "a@lid"
        self.cursor = {}
        w.remember_session(self.cursor, self.key, self.chat, "SID", resumed=False)

    def test_a_warm_session_is_resumed(self):
        self.assertEqual(w.resumable(self.cursor, self.key, self.chat), "SID")

    def test_a_cold_session_is_dropped_rather_than_resumed(self):
        # Past the prompt cache's life the replay is paid for in full, which
        # is the opposite of the saving this exists for.
        cold = session(self.cursor)["at"] + w.RESUME_MAX_IDLE + 60
        self.assertIsNone(w.resumable(self.cursor, self.key, self.chat, now=cold))

    def test_a_long_session_is_retired(self):
        session(self.cursor)["turns"] = w.RESUME_MAX_TURNS
        self.assertIsNone(w.resumable(self.cursor, self.key, self.chat))

    def test_flipping_the_chat_to_autopilot_starts_a_new_session(self):
        # The standing instructions a draft session was opened with say
        # somebody reads the reply first. On autopilot nobody does.
        self.assertIsNone(w.resumable(self.cursor, self.key, chat(mode="auto")))

    def test_a_new_grant_starts_a_new_session(self):
        # The opening prompt explains each grant; a session opened before
        # one was given keeps saying it has no such tool.
        granted = friends.FriendChat("a@lid", label="Anna", kind="dm",
                                     mode="draft", grants=("history",))
        self.assertIsNone(w.resumable(self.cursor, self.key, granted))

    def test_a_session_stored_without_grants_is_not_resumed(self):
        session(self.cursor).pop("grants")
        self.assertIsNone(w.resumable(self.cursor, self.key, self.chat))

    def test_a_session_from_another_identity_is_not_reused(self):
        self.assertIsNone(w.resumable(self.cursor, "a@lid|b@s.whatsapp.net",
                                      self.chat))

    def test_turns_accumulate_only_while_the_session_is_carried(self):
        w.remember_session(self.cursor, self.key, self.chat, "SID", resumed=True)
        self.assertEqual(session(self.cursor)["turns"], 2)
        w.remember_session(self.cursor, self.key, self.chat, "SID2", resumed=False)
        self.assertEqual(session(self.cursor)["turns"], 1)

    def test_a_session_id_is_not_kept_when_resuming_is_off(self):
        with unittest.mock.patch.object(w, "RESUME", False):
            cursor = {}
            w.remember_session(cursor, self.key, self.chat, "SID", resumed=False)
            self.assertEqual(cursor, {})
            self.assertIsNone(w.resumable(self.cursor, self.key, self.chat))

    def test_linked_identities_share_one_session(self):
        roster = friends.Roster(chats={
            "a@lid": friends.FriendChat("a@lid", label="Anna", person="Anna"),
            "b@s.whatsapp.net": friends.FriendChat(
                "b@s.whatsapp.net", label="Anna (old)", person="Anna"),
        })
        both = w.session_key(roster, roster.chats["a@lid"])
        self.assertEqual(both, w.session_key(roster, roster.chats["b@s.whatsapp.net"]))
        self.assertIn("|", both)


class Done:
    """One finished turn, in the shape run_streaming_turn hands back:
    (returncode, the result event, stderr, the model that answered)."""

    def __init__(self, result="SKIP", rc=0, session_id="NEW",
                 model="claude-sonnet-5"):
        self.value = (rc, {"result": result, "session_id": session_id,
                           "is_error": rc != 0}, "", model)


class ResumedTurnTests(unittest.TestCase):
    def setUp(self):
        # These are about resuming, so they run with it on whatever the
        # local .env says.
        patcher = unittest.mock.patch.object(w, "RESUME", True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_turn(self, resume_id, results):
        seen = []

        def fake_run(cmd, prompt, timeout, on_tool=None, env=None, cwd=None):
            seen.append((cmd, prompt))
            return results.pop(0).value

        with unittest.mock.patch.object(w, "run_streaming_turn", fake_run), \
             unittest.mock.patch.object(w.chat_brief, "brief_note",
                                        lambda *a, **k: "brief"), \
             unittest.mock.patch.object(w.usage_budget, "record",
                                        lambda *a, **k: None), \
             unittest.mock.patch.object(w.usage_budget, "summary",
                                        lambda *a, **k: None):
            out = w.classify_and_answer(chat(), "Anna", "Anna", "привет",
                                        "HISTORY LINE", "", "", "",
                                        resume_id=resume_id)
        return out, seen

    def test_a_fresh_turn_carries_the_history_and_no_resume_flag(self):
        (_answer, _session, _model), seen = self.run_turn(None, [Done()])
        cmd, prompt = seen[0]
        self.assertNotIn("--resume", cmd)
        self.assertIn("HISTORY LINE", prompt)

    def test_a_resumed_turn_drops_the_history_from_the_prompt(self):
        (_answer, _session, _model), seen = self.run_turn("SID", [Done()])
        cmd, prompt = seen[0]
        self.assertEqual(cmd[cmd.index("--resume") + 1], "SID")
        self.assertNotIn("HISTORY LINE", prompt)
        self.assertIn("привет", prompt)
        # and it is much shorter than the prompt it replaced
        self.assertLess(len(prompt), 1000)

    def test_a_session_the_cli_will_not_open_is_rebuilt_not_failed(self):
        (answer, (session_id, resumed), _model), seen = self.run_turn(
            "GONE", [Done(rc=1), Done(result="да", session_id="NEW")])
        self.assertEqual(answer, "да")
        self.assertEqual(session_id, "NEW")
        self.assertFalse(resumed)
        self.assertEqual(len(seen), 2)
        self.assertNotIn("--resume", seen[1][0])
        self.assertIn("HISTORY LINE", seen[1][1])

    def test_a_real_failure_on_a_fresh_turn_is_still_a_failure(self):
        with unittest.mock.patch.object(w.auth_alert,
                                        "report_failure_from_watcher",
                                        lambda *a, **k: None):
            (answer, session_id, _model), seen = self.run_turn(None, [Done(rc=1)])
        self.assertIs(answer, w.CLASSIFY_FAILED)
        self.assertIsNone(session_id)
        self.assertEqual(len(seen), 1, "a fresh turn must not be retried")


if __name__ == "__main__":
    unittest.main()
