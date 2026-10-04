"""A drafting turn narrated while it runs, and the model that wrote it.

The self-chat watcher has always reported its own tool calls as they happen:
a turn that goes quiet for a minute looks stuck. A draft is read at the same
desk by the same person, so the turn that writes one is narrated the same
way -- into the self-chat, tagged like the draft notice. An autopilot chat
is the exception: nobody is waiting on that turn, and a line every time a
friend says hello is noise.

The other half is which model answered. Every watcher is pinned by alias at
most, so the id on the wire is the only thing that says "Sonnet 5".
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

os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "self@s.whatsapp.net")

import friends  # noqa: E402
import friend_ai_watcher as w  # noqa: E402
import wa_watcher_common  # noqa: E402


class FakeProc:
    """Enough of a `claude -p` for run_streaming_turn to finish a turn.

    Real pipes: the loop waits on select() over the process's own file
    descriptors, which no iterator of strings can stand in for.
    """

    def __init__(self, lines, stderr=b"", returncode=0):
        self.stdout = self._pipe("".join(lines).encode())
        self.stderr = self._pipe(stderr)
        in_r, in_w = os.pipe()
        self._in_r = os.fdopen(in_r, "rb", 0)  # held open, or writes EPIPE
        self.stdin = os.fdopen(in_w, "wb", 0)
        self.received = b""
        self.returncode = returncode

    @staticmethod
    def _pipe(data):
        r, wfd = os.pipe()
        os.write(wfd, data)
        os.close(wfd)  # the reader sees EOF right after the canned output
        return os.fdopen(r, "rb", 0)

    def wait(self, timeout=None):
        self.received = self._in_r.read()
        for f in (self.stdout, self.stderr, self._in_r):
            f.close()
        return self.returncode

    def kill(self):
        pass


def event(**fields):
    return json.dumps(fields) + "\n"


def tool_use(name, **tool_input):
    return event(type="assistant", message={"content": [
        {"type": "tool_use", "name": name, "input": tool_input}]})


class StreamingTurnTests(unittest.TestCase):
    """run_streaming_turn: the same answer as before, but live."""

    def run_turn(self, lines, on_tool=None, **kwargs):
        proc = FakeProc(lines, **kwargs)
        with unittest.mock.patch("subprocess.Popen", return_value=proc):
            out = wa_watcher_common.run_streaming_turn(
                ["claude", "-p"], "the prompt", 30, on_tool=on_tool)
        return out, proc

    def test_the_result_event_comes_back_as_the_payload(self):
        (rc, payload, stderr, model), proc = self.run_turn([
            event(type="result", result="да", session_id="SID",
                  total_cost_usd=0.01)])
        self.assertEqual(rc, 0)
        self.assertEqual(payload["result"], "да")
        self.assertEqual(payload["session_id"], "SID")
        self.assertEqual(stderr, "")
        self.assertEqual(proc.received.decode(), "the prompt")

    def test_the_output_flags_are_added_for_the_caller(self):
        seen = {}

        def popen(args, **_kw):
            seen["args"] = args
            return FakeProc([event(type="result", result="ok")])

        with unittest.mock.patch("subprocess.Popen", side_effect=popen):
            wa_watcher_common.run_streaming_turn(["claude", "-p"], "hi", 30)
        self.assertEqual(seen["args"][-3:],
                         ["--output-format", "stream-json", "--verbose"])

    def test_every_tool_call_is_reported_as_it_arrives(self):
        notes = []
        self.run_turn([tool_use("Bash", description="Check the timetable"),
                       tool_use("Read", file_path="/tmp/a.txt"),
                       event(type="result", result="ok")],
                      on_tool=w.tool_reporter(notes.append))
        self.assertEqual(len(notes), 2)
        self.assertIn("Check the timetable", notes[0])
        self.assertIn("/tmp/a.txt", notes[1])

    def test_the_model_that_answered_is_read_off_the_stream(self):
        (_rc, _payload, _stderr, model), _proc = self.run_turn([
            event(type="system", subtype="init", model="claude-sonnet-5"),
            event(type="result", result="ok")])
        self.assertEqual(model, "claude-sonnet-5")

    def test_a_crash_comes_back_with_its_stderr(self):
        (rc, payload, stderr, _model), _proc = self.run_turn(
            [], stderr=b"fell over\n", returncode=1)
        self.assertEqual(rc, 1)
        self.assertIsNone(payload)
        self.assertIn("fell over", stderr)

    def test_text_said_along_the_way_is_not_lost_to_an_empty_result(self):
        (_rc, payload, _stderr, _model), _proc = self.run_turn([
            event(type="assistant",
                  message={"content": [{"type": "text", "text": "да, дома"}]}),
            event(type="result", result="")])
        self.assertEqual(payload["result"], "да, дома")


class NarrationTests(unittest.TestCase):
    """Who gets told what a drafting turn is doing."""

    def setUp(self):
        self.sent = []
        p = unittest.mock.patch.object(
            w, "_send_reply",
            lambda *a, **k: self.sent.append(a) or {"message_id": "M1"})
        p.start()
        self.addCleanup(p.stop)

    def test_a_reviewed_turn_narrates_into_the_self_chat(self):
        report = w.watcher_progress("Anna", watched=True)
        report({"name": "Bash", "input": {"description": "Check the timetable"}})
        self.assertEqual(len(self.sent), 1)
        jid, prefix, text = self.sent[0]
        self.assertEqual(jid, w.NOTIFY_JID)
        self.assertTrue(text.startswith("Anna\n"))
        self.assertIn("Check the timetable", text)

    def test_the_note_is_tagged_so_the_direct_watcher_skips_it(self):
        # It lands in the owner's own chat, which another watcher reads --
        # untagged, it would come back as a question the owner had typed.
        report = w.watcher_progress("Anna")
        report({"name": "Read", "input": {"file_path": "/tmp/a.txt"}})
        self.assertTrue(self.sent[0][1].startswith("[claude] "))
        self.assertTrue(friends.is_ai_message(self.sent[0][1] + self.sent[0][2]))

    def test_an_autopilot_chat_is_not_narrated(self):
        # It answers unattended by design: nobody is waiting on that turn.
        self.assertIsNone(w.watcher_progress("Anna", watched=False))

    def test_the_same_note_twice_running_is_sent_once(self):
        report = w.watcher_progress("Anna")
        for _ in range(2):
            report({"name": "Bash", "input": {"description": "Retry it"}})
        self.assertEqual(len(self.sent), 1)

    def test_a_failed_note_does_not_take_the_turn_down(self):
        with unittest.mock.patch.object(
                w, "_send_reply", side_effect=RuntimeError("bridge down")):
            report = w.watcher_progress("Anna")
            report({"name": "Bash", "input": {"description": "Look"}})

    def test_narration_can_be_turned_off_altogether(self):
        with unittest.mock.patch.object(w, "WATCH", False):
            self.assertIsNone(w.watcher_progress("Anna"))
        with unittest.mock.patch.object(w, "NOTIFY", False):
            self.assertIsNone(w.watcher_progress("Anna"))


class DraftNoticeModelTests(unittest.TestCase):
    """The notice says what wrote the words the owner is about to send."""

    def setUp(self):
        self.sent = []
        p = unittest.mock.patch.object(
            w, "_send_reply",
            lambda *a, **k: self.sent.append(a) or {"message_id": "M1"})
        p.start()
        self.addCleanup(p.stop)
        self.record = {"id": "d7", "chat_label": "Anna", "text": "да, дома",
                       "trigger": {"excerpt": "ты дома?"}}

    def test_the_model_is_named_beside_the_draft_id(self):
        w.notify_owner(self.record, model="Sonnet 5")
        self.assertIn("draft d7 for Anna · Sonnet 5", self.sent[0][2])

    def test_an_unknown_model_leaves_the_line_as_it_was(self):
        w.notify_owner(self.record)
        self.assertIn("draft d7 for Anna\n", self.sent[0][2])

    def test_a_turn_that_reports_only_its_result_still_names_its_model(self):
        # Composing and amending run with no tools, so they stay on the
        # one-shot call -- and bill what they used, which is what answered.
        self.assertEqual(w.turn_model({"modelUsage": {"claude-opus-5": {}}}),
                         "Opus 5")
        self.assertEqual(w.turn_model({}), "")


class ReplyTurnNarrationTests(unittest.TestCase):
    """The reply turn itself: narrated when a person will read the draft."""

    def setUp(self):
        for mod, target, repl in (
                (w.chat_brief, "brief_note", lambda *a, **k: "brief"),
                (w.usage_budget, "record", lambda *a, **k: None),
                (w.usage_budget, "summary", lambda *a, **k: None)):
            p = unittest.mock.patch.object(mod, target, repl)
            p.start()
            self.addCleanup(p.stop)

    def turn(self, mode):
        seen = {}

        def fake(cmd, prompt, timeout, on_tool=None, env=None, cwd=None):
            seen["on_tool"] = on_tool
            return 0, {"result": "SKIP"}, "", "claude-sonnet-5"

        chat = friends.FriendChat("a@lid", label="Anna", kind="dm", mode=mode)
        with unittest.mock.patch.object(w, "run_streaming_turn", fake):
            out = w.classify_and_answer(chat, "Anna", "Anna", "привет",
                                        "", "", "", "")
        return seen, out

    def test_a_drafting_turn_is_given_somewhere_to_report(self):
        seen, _out = self.turn("draft")
        self.assertIsNotNone(seen["on_tool"])

    def test_an_autopilot_turn_is_not(self):
        seen, _out = self.turn("auto")
        self.assertIsNone(seen["on_tool"])

    def test_the_turn_hands_back_the_model_that_wrote_the_reply(self):
        _seen, (_answer, _session, model) = self.turn("draft")
        self.assertEqual(model, "Sonnet 5")


if __name__ == "__main__":
    unittest.main()
