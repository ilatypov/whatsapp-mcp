"""Tests for lane_runner.py -- the resident process and the handover lock.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

No test here starts a real `claude`: a resident is a pipe that speaks
stream-json, so a small fake python process on the other end exercises the
whole protocol -- the user-message framing, progress events, the result
event, a crash, a hang -- in milliseconds. The lock tests are the exception
and use the real flock, since that is the thing being tested.
"""

import fcntl
import json
import os
import select
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import lane_runner  # noqa: E402
import lanes  # noqa: E402


# A stand-in for `claude -p --input-format stream-json`: reads one JSON user
# message per line and answers with the events a real one would emit.
FAKE_CLAUDE = r"""
import json, os, select as sel, sys, time
mode = sys.argv[1]

# Reassembled off the raw fd for the same reason the runner does it: a
# buffered reader would swallow a line the fake then waits on select() for,
# and an interjection is exactly the case where both arrive in one read.
buf = b""


def next_line(timeout=None):
    global buf
    while b"\n" not in buf:
        if timeout is not None and not sel.select([0], [], [], timeout)[0]:
            return None
        chunk = os.read(0, 65536)
        if not chunk:
            return None
        buf += chunk
    line, _, buf = buf.partition(b"\n")
    return line.decode()


def message(timeout=None):
    while True:
        line = next_line(timeout)
        if line is None:
            return None
        if line.strip():
            return json.loads(line)["message"]["content"][0]["text"]


while True:
    text = message()
    if text is None:
        break
    if mode in ("burst", "split"):
        # Both write the same two events; what differs is where the byte
        # boundaries fall -- all of it in one write, or a line cut in half
        # across two reads with a pause in the middle.
        payload = json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "partial for " + text}]}}) + "\n"
        payload += json.dumps({"type": "result", "result": "echo: " + text}) + "\n"
        if mode == "burst":
            sys.stdout.write(payload)
            sys.stdout.flush()
        else:
            cut = len(payload) // 3
            sys.stdout.write(payload[:cut])
            sys.stdout.flush()
            time.sleep(0.2)
            sys.stdout.write(payload[cut:])
            sys.stdout.flush()
        continue
    if mode == "steer":
        # Answers only once something *more* arrives, so a reply at all
        # proves the second message reached a turn already running.
        print(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "working on " + text}]}}), flush=True)
        extra = message(timeout=10)
        print(json.dumps({"type": "result",
                          "result": "did " + text + " then " + (extra or "")}),
              flush=True)
        continue
    if mode in ("denied", "denied_explained"):
        # A blocked tool call, twice over plus a repeat, then a reply that
        # either accounts for it or does not -- which is what decides whether
        # the runner adds a line of its own.
        print(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {}}]}}), flush=True)
        for note in ("sudo whoami denied", "sudo whoami denied", "Write denied"):
            print(json.dumps({"type": "system", "subtype": "permission_denied",
                              "tool_name": "Bash", "message": note}), flush=True)
        said = ("Permission was denied, so nothing ran."
                if mode == "denied_explained" else "echo: " + text)
        print(json.dumps({"type": "result", "result": said}), flush=True)
        continue
    if mode in ("usage_high", "usage_low", "model"):
        if mode == "model":
            # The init event a real resident opens with, which is where the
            # id of the model actually answering comes from.
            print(json.dumps({"type": "system", "subtype": "init",
                              "model": "claude-opus-5"}), flush=True)
        # The account's usage, which every real turn reports just before its
        # result -- high enough to be worth a footer, or not.
        used = 0.81 if mode == "usage_high" else 0.11
        print(json.dumps({"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed",
            "unifiedWindows": {
                "five_hour": {"utilization": used, "resetsAt": int(time.time()) + 600},
                "seven_day": {"utilization": 0.2, "resetsAt": int(time.time()) + 600},
            }}}), flush=True)
        print(json.dumps({"type": "result", "result": "echo: " + text}), flush=True)
        continue
    if mode == "notified":
        # What a resumed session does when the one before it was stopped
        # with a background task still running: that task's notification is
        # queued in the transcript, and it is answered first, as a turn of
        # its own that makes no call and ends empty.
        print(json.dumps({"type": "system", "subtype": "task_notification"}),
              flush=True)
        print(json.dumps({"type": "result", "subtype": "success",
                          "result": "", "num_turns": 0}), flush=True)
    if mode == "crash":
        sys.stderr.write("fake claude fell over\n")
        sys.exit(9)
    if mode == "hang":
        time.sleep(60)
    if mode == "tools":
        print(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"description": "look"}},
            {"type": "tool_use", "name": "Glob", "input": {}},
        ]}}), flush=True)
    print(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "partial for " + text}]}}), flush=True)
    print(json.dumps({"type": "result", "result": "echo: " + text,
                      "total_cost_usd": 0.01}), flush=True)
"""


class FakeLane:
    """Enough of a lanes.Lane for the runner, pointed at a fake process."""

    def __init__(self, prefix, directory, mode="plain"):
        self.prefix = prefix
        self.dir = str(directory)
        self.session = "00000000-0000-0000-0000-000000000000"
        self.label = prefix
        self.mode = mode
        self.started = False

    @property
    def tag(self):
        return f"[{self.prefix}]"

    def claude_args(self):
        return ["--session-id", self.session]


class ResidentTestCase(unittest.TestCase):
    """Base: a temp var/ dir, and a fake claude standing in for the real one.

    The substitution is at Popen, not inside Resident, so the code under test
    keeps its own argument building, framing, reads and pidfile handling --
    only the program on the far end of the pipe changes. `self.mode` picks
    which fake behaviour that program has; set it before the first turn.
    """

    mode = "plain"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / "lanes.json").write_text('{"lanes": {}}')
        os.environ["WHATSAPP_LANES_FILE"] = str(root / "lanes.json")
        self.addCleanup(os.environ.pop, "WHATSAPP_LANES_FILE", None)
        self.fake = root / "fake_claude.py"
        self.fake.write_text(FAKE_CLAUDE)
        self.logged = []
        self.claude_argv = None

        real_popen = subprocess.Popen
        test = self

        def popen(args, **kwargs):
            # Anything else a test happens to run is left alone; only the
            # resident's own "claude ..." argv is redirected.
            if args and args[0] == "claude":
                test.claude_argv = list(args)
                args = [sys.executable, str(test.fake), test.mode]
                kwargs["cwd"] = test.tmp.name
            return real_popen(args, **kwargs)

        patcher = unittest.mock.patch.object(subprocess, "Popen", popen)
        patcher.start()
        self.addCleanup(patcher.stop)

    def lane(self, prefix="t"):
        return FakeLane(prefix, self.tmp.name)

    def resident(self, mode="plain", prefix="t"):
        self.mode = mode
        res = lane_runner.Resident(self.lane(prefix), "system prompt",
                                   self.logged.append)
        self.addCleanup(res.stop)
        return res

    def runner(self):
        run = lane_runner.LaneRunner(lambda lane: "prompt", self.logged.append)
        self.addCleanup(run.stop_all)
        return run


class ResidentTest(ResidentTestCase):
    def test_the_resident_runs_without_any_mcp_server(self):
        # A lane's tools are the local commands its prompt names, not the
        # whatsapp server or the account's connectors -- and an argv that
        # quietly lost this flag would cost memory and tokens silently.
        res = self.resident()
        res.ask("hi", lambda ev: None)
        self.assertIn("--strict-mcp-config", self.claude_argv)

    def test_a_turn_returns_the_result_event(self):
        res = self.resident()
        self.assertEqual(res.ask("hello", lambda item: None), "echo: hello")

    def test_the_process_is_reused_across_turns(self):
        res = self.resident()
        res.ask("one", lambda item: None)
        pid = res.proc.pid
        res.ask("two", lambda item: None)
        self.assertEqual(res.proc.pid, pid)

    def test_tool_events_reach_the_progress_callback(self):
        seen = []
        res = self.resident(mode="tools")
        res.ask("hello", seen.append)
        self.assertEqual([i["name"] for i in seen], ["Bash", "Glob"])

    def test_events_arriving_in_one_read_are_all_seen(self):
        # The regression this shape exists for: both events land in a single
        # read, so a loop that asked the kernel whether more was coming would
        # wait on bytes it already had.
        res = self.resident(mode="burst")
        self.assertEqual(res.ask("hello", lambda item: None), "echo: hello")

    def test_a_line_split_across_reads_is_reassembled(self):
        res = self.resident(mode="split")
        self.assertEqual(res.ask("hello", lambda item: None), "echo: hello")

    def test_an_empty_notification_turn_is_not_taken_as_the_reply(self):
        # The vz lane answered "sup" with "(no response)" this way, and its
        # real reply arrived half a minute later with nobody reading.
        res = self.resident(mode="notified")
        self.assertEqual(res.ask("sup", lambda item: None), "echo: sup")

    def test_a_blocked_tool_call_is_named_in_the_reply(self):
        res = self.resident(mode="denied")
        reply = res.ask("hello", lambda item: None)
        self.assertIn("echo: hello", reply)
        self.assertIn("blocked mid-turn", reply)
        self.assertIn("sudo whoami denied", reply)
        self.assertIn("Write denied", reply)
        # The same refusal twice is one refusal to report.
        self.assertEqual(reply.count("sudo whoami denied"), 1)

    def test_a_reply_that_explains_the_block_gets_no_second_copy(self):
        res = self.resident(mode="denied_explained")
        reply = res.ask("hello", lambda item: None)
        self.assertNotIn("blocked mid-turn", reply)

    def test_denials_do_not_carry_into_the_next_turn(self):
        res = self.resident(mode="denied")
        res.ask("one", lambda item: None)
        self.mode = "plain"
        res.stop()
        self.assertNotIn("blocked mid-turn", res.ask("two", lambda item: None))

    def test_pidfile_is_written_and_removed(self):
        res = self.resident(prefix="pid")
        res.ask("hello", lambda item: None)
        path = lanes.pid_path("pid")
        self.assertEqual(path.read_text().strip(), str(res.proc.pid))
        res.stop()
        self.assertFalse(path.exists())

    def test_a_dead_resident_reports_rather_than_hangs(self):
        res = self.resident(mode="crash")
        reply = res.ask("hello", lambda item: None)
        self.assertIn("fell over", reply)
        self.assertFalse(res.alive)

    def test_a_crashed_resident_is_restarted_on_the_next_turn(self):
        res = self.resident(mode="crash")
        res.ask("one", lambda item: None)
        self.assertFalse(res.alive)
        # The next ask must not raise on a None proc: it starts a new one.
        res.ask("two", lambda item: None)

    def test_a_hung_turn_is_cut_off_and_the_resident_ended(self):
        res = self.resident(mode="hang")
        self.addCleanup(setattr, lane_runner, "TURN_TIMEOUT",
                        lane_runner.TURN_TIMEOUT)
        lane_runner.TURN_TIMEOUT = 1
        reply = res.ask("hello", lambda item: None)
        self.assertIn("exceeded", reply)
        self.assertFalse(res.alive)


class LaneRunnerTest(ResidentTestCase):
    def test_ask_holds_the_lane_lock_only_for_the_turn(self):
        runner, lane = self.runner(), self.lane()
        self.assertEqual(runner.ask(lane, "hi", lambda item: None), "echo: hi")
        # Released again afterwards, or the handover script could never run.
        fd = os.open(str(lanes.lock_path("t")), os.O_CREAT | os.O_RDWR, 0o644)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_a_held_lane_refuses_rather_than_forking_the_transcript(self):
        runner, lane = self.runner(), self.lane()
        fd = os.open(str(lanes.lock_path("t")), os.O_CREAT | os.O_RDWR, 0o644)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with self.assertRaises(lane_runner.LaneHeld):
            runner.ask(lane, "hi", lambda item: None)

    def test_idle_residents_are_reaped(self):
        runner, lane = self.runner(), self.lane()
        runner.ask(lane, "hi", lambda item: None)
        self.assertTrue(runner.residents["t"].alive)
        runner.reap_idle(now=time.time() + lane_runner.IDLE_SECONDS + 1)
        self.assertFalse(runner.residents["t"].alive)

    def test_a_busy_lane_is_not_reaped(self):
        runner, lane = self.runner(), self.lane()
        runner.ask(lane, "hi", lambda item: None)
        runner.reap_idle(now=time.time())
        self.assertTrue(runner.residents["t"].alive)

    def test_a_second_lane_evicts_the_first(self):
        # The cgroup cannot hold two residents; the older lane gives way and
        # pays a cold start next time rather than risking an OOM kill.
        runner = self.runner()
        runner.ask(self.lane("t"), "hi", lambda item: None)
        runner.ask(self.lane("u"), "hi", lambda item: None)
        self.assertFalse(runner.residents["t"].alive)
        self.assertTrue(runner.residents["u"].alive)

    def test_an_evicted_lane_comes_back_on_its_next_turn(self):
        runner = self.runner()
        runner.ask(self.lane("t"), "hi", lambda item: None)
        runner.ask(self.lane("u"), "hi", lambda item: None)
        self.assertEqual(runner.ask(self.lane("t"), "back", lambda item: None),
                         "echo: back")
        self.assertTrue(runner.residents["t"].alive)
        self.assertFalse(runner.residents["u"].alive)


class InterjectionTest(ResidentTestCase):
    """Messages that arrive while a turn is already running.

    The thing being pinned down is that they steer the turn rather than
    queue behind it: the fake refuses to produce a result until a second
    message shows up, so a reply at all means the write reached a process
    that was mid-turn.
    """

    def poller(self, *batches):
        """A poll callback handing out one batch per call, then nothing."""
        queue = list(batches)

        def poll():
            return queue.pop(0) if queue else []
        return poll

    def test_a_mid_turn_message_reaches_the_running_turn(self):
        res = self.resident(mode="steer")
        reply = res.ask("one", lambda item: None,
                        self.poller(["not that file"]))
        self.assertEqual(reply, "did one then not that file")

    def test_both_messages_are_answered_by_one_result(self):
        # Two inputs, one result event -- so the loop must keep reading
        # rather than expect a reply per message, and the next turn must not
        # find a spare result waiting for it.
        res = self.resident(mode="steer")
        res.ask("one", lambda item: None, self.poller(["and also this"]))
        # The tell is that the second turn's reply answers the second turn:
        # a spare result left over from the first would arrive here instead.
        self.assertEqual(res.ask("two", lambda item: None,
                                 self.poller(["and this"])),
                         "did two then and this")

    def test_nothing_to_say_leaves_the_turn_alone(self):
        res = self.resident()
        reply = res.ask("hello", lambda item: None, self.poller())
        self.assertEqual(reply, "echo: hello")

    def test_a_failing_poll_does_not_end_the_turn(self):
        def poll():
            raise RuntimeError("database is locked")

        res = self.resident()
        self.assertEqual(res.ask("hello", lambda item: None, poll),
                         "echo: hello")
        self.assertTrue(any("interjection poll failed" in line
                            for line in self.logged))

    def test_an_interjection_to_a_dead_resident_is_refused(self):
        res = self.resident(mode="crash")
        res.ask("one", lambda item: None)
        self.assertFalse(res.alive)
        self.assertFalse(res._interject("too late"))

    def test_a_late_answer_is_carried_into_the_next_reply(self):
        # The gap case: a message written just after the turn ended starts a
        # second turn of its own, whose result nobody is reading. Unclaimed
        # it would be handed out as the reply to the next question, and every
        # reply after that would be one behind.
        res = self.resident()
        res.ask("one", lambda item: None)
        self.assertTrue(res._interject("late one"))
        deadline = time.time() + 5
        while (time.time() < deadline
               and not select.select([res.proc.stdout.fileno()], [], [], 0.1)[0]):
            pass
        reply = res.ask("two", lambda item: None)
        self.assertIn("echo: late one", reply)
        self.assertIn("echo: two", reply)
        self.assertLess(reply.index("echo: late one"), reply.index("echo: two"))


class KillResidentTest(ResidentTestCase):
    def test_no_pidfile_is_not_an_error(self):
        self.assertIsNone(lane_runner.kill_resident("nobody"))

    def test_a_stale_pidfile_is_cleaned_up(self):
        path = lanes.pid_path("stale")
        # A pid that cannot exist: kill(2) reports no such process.
        path.write_text("2147483646")
        self.assertIsNone(lane_runner.kill_resident("stale"))
        self.assertFalse(path.exists())

    def test_a_live_resident_is_ended_from_outside(self):
        res = self.resident(prefix="live")
        res.ask("hello", lambda item: None)
        proc = res.proc
        self.assertEqual(lane_runner.kill_resident("live"), proc.pid)
        self.assertIsNotNone(proc.poll())
        self.assertFalse(lanes.pid_path("live").exists())


class UserMessageTest(unittest.TestCase):
    def test_framing_matches_what_the_cli_reads(self):
        event = json.loads(lane_runner.user_message_json("hi"))
        self.assertEqual(event["type"], "user")
        self.assertEqual(event["message"]["role"], "user")
        self.assertEqual(event["message"]["content"],
                         [{"type": "text", "text": "hi"}])

    def test_newlines_survive_the_framing(self):
        # A WhatsApp message with a fence in it is multi-line, and the
        # protocol is line-delimited -- so this is the one that would bite.
        text = "look at\nthis\n```\ncode\n```"
        line = lane_runner.user_message_json(text)
        self.assertNotIn("\n", line)
        self.assertEqual(
            json.loads(line)["message"]["content"][0]["text"], text)


class UsageFooterTests(ResidentTestCase):
    """The usage line a lane reply carries when the window is running down."""

    def test_a_high_reading_is_appended_to_the_reply(self):
        res = self.resident("usage_high")
        reply = res.ask("hello", lambda item: None)
        self.assertTrue(reply.startswith("echo: hello"))
        self.assertIn("5h 81%", reply)
        self.assertTrue(any("rate limits: 5h 81%" in line for line in self.logged))

    def test_a_low_reading_is_shown_too_since_this_chat_is_the_owner_s(self):
        # A lane answers into the owner's own self-chat, where the footer is
        # the status line rather than a warning -- so no floor applies.
        res = self.resident("usage_low")
        reply = res.ask("hello", lambda item: None)
        self.assertTrue(reply.startswith("echo: hello"))
        self.assertIn("5h 11%", reply)
        self.assertTrue(any("rate limits: 5h 11%" in line for line in self.logged))

    def test_the_footer_says_which_model_answered(self):
        # A lane is pinned by alias at most, so the id the resident reports
        # is the only thing that says which numbered version is on the line.
        res = self.resident("model")
        reply = res.ask("hello", lambda item: None)
        self.assertIn("(Opus 5 \u00b7 5h 11%", reply)
        self.assertTrue(any("running on Opus 5" in line for line in self.logged))


if __name__ == "__main__":
    unittest.main()
