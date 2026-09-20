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
import json, sys, time
mode = sys.argv[1]
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    text = json.loads(line)["message"]["content"][0]["text"]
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
    if mode == "crash":
        sys.stderr.write("fake claude fell over\n")
        sys.exit(9)
    if mode == "hang":
        import time; time.sleep(60)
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

        real_popen = subprocess.Popen
        test = self

        def popen(args, **kwargs):
            # Anything else a test happens to run is left alone; only the
            # resident's own "claude ..." argv is redirected.
            if args and args[0] == "claude":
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
        event = json.loads(lane_runner._user_message("hi"))
        self.assertEqual(event["type"], "user")
        self.assertEqual(event["message"]["role"], "user")
        self.assertEqual(event["message"]["content"],
                         [{"type": "text", "text": "hi"}])

    def test_newlines_survive_the_framing(self):
        # A WhatsApp message with a fence in it is multi-line, and the
        # protocol is line-delimited -- so this is the one that would bite.
        text = "look at\nthis\n```\ncode\n```"
        line = lane_runner._user_message(text)
        self.assertNotIn("\n", line)
        self.assertEqual(
            json.loads(line)["message"]["content"][0]["text"], text)


if __name__ == "__main__":
    unittest.main()
