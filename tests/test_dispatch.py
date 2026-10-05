"""Tests for the watcher's lane routing -- which lane a message goes to.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

Only the decision is tested here, not the turn: route() is the whole of what
the watcher has to get right before anything runs, and it is the part where a
mistake is expensive -- a message routed to the wrong session is answered by
a Claude that knows the wrong project, and the mistake is recorded in that
project's transcript.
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

os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "test@s.whatsapp.net")

import direct_session_watcher as watcher  # noqa: E402
import friends  # noqa: E402
import lanes  # noqa: E402


class FakeLane:
    def __init__(self, prefix):
        self.prefix = prefix
        self.dir = f"/tmp/{prefix}"
        self.session = "0" * 8
        self.label = prefix

    @property
    def tag(self):
        return f"[{self.prefix}]"


TABLE = {"vz": FakeLane("vz"), "ym": FakeLane("ym")}

EMPTY_ROSTER = friends.Roster(chats={}, path=Path(os.devnull))


def pinned_roster():
    """Two identities of one pinned person, a second lane, and a stranger."""
    return friends.Roster(chats={
        "a@s.whatsapp.net": friends.FriendChat(
            "a@s.whatsapp.net", label="Zed-num", person="Zed Zedov",
            lane="vz"),
        "a@lid": friends.FriendChat(
            "a@lid", label="Zed", person="Zed Zedov", lane="vz"),
        "b@lid": friends.FriendChat(
            "b@lid", label="Mykola", person="Mykola Mykolaiv", lane="ym"),
        "c@lid": friends.FriendChat("c@lid", label="Nobody"),
    }, path=Path(os.devnull))


class RouteTest(unittest.TestCase):
    def test_a_prefix_routes_and_strips(self):
        state = {}
        key, body, lane = watcher.route("vz: what did John file?", state, TABLE)
        self.assertEqual(key, "vz")
        self.assertEqual(body, "what did John file?")
        self.assertIs(lane, TABLE["vz"])

    def test_the_direct_lane_has_no_lane_object(self):
        key, body, lane = watcher.route("d: how much quota is left?", {}, TABLE)
        self.assertEqual((key, body), ("d", "how much quota is left?"))
        self.assertIsNone(lane)

    def test_the_lane_sticks_for_the_next_message(self):
        state = {}
        watcher.route("vz: first", state, TABLE)
        key, body, lane = watcher.route("and the second?", state, TABLE)
        self.assertEqual(key, "vz")
        self.assertEqual(body, "and the second?")

    def test_the_default_before_anything_is_addressed_is_direct(self):
        key, _body, lane = watcher.route("just asking", {}, TABLE)
        self.assertEqual(key, "d")
        self.assertIsNone(lane)

    def test_switching_back_to_direct_sticks_too(self):
        state = {"last_lane": "vz"}
        watcher.route("d: back here", state, TABLE)
        key, _body, lane = watcher.route("and stay", state, TABLE)
        self.assertEqual(key, "d")
        self.assertIsNone(lane)

    def test_an_unknown_prefix_is_left_alone(self):
        # The text must survive intact: this is the case where beheading it
        # would silently destroy the message rather than misroute it.
        state = {"last_lane": "vz"}
        for text in ("https://example.com/x", "note: buy milk", "TODO: later"):
            with self.subTest(text=text):
                key, body, _lane = watcher.route(text, state, TABLE)
                self.assertEqual(key, "vz")
                self.assertEqual(body, text)

    def test_a_lane_that_left_the_map_falls_back_to_direct(self):
        # Sticky state outlives an edit to lanes.json; the message must still
        # be answered rather than crash the loop on a missing key.
        state = {"last_lane": "gone"}
        key, body, lane = watcher.route("still here?", state, TABLE)
        self.assertEqual(key, "gone")
        self.assertIsNone(lane)
        self.assertEqual(body, "still here?")

    def test_empty_content_is_routed_not_crashed(self):
        # A media-only message has no text at all.
        key, body, lane = watcher.route(None, {}, TABLE)
        self.assertEqual((key, body, lane), ("d", "", None))


def row(msg_id, content, ts=1, media_type=""):
    """One messages-table row in the shape fetch_new_messages returns."""
    return (msg_id, content, ts, 0, media_type, "", "")


class InterjectionTest(unittest.TestCase):
    """Which mid-turn messages are fed into the turn already running.

    Getting this wrong is not a cosmetic mistake in either direction: feed a
    message that belongs elsewhere and it is answered by the wrong project's
    Claude, or fail to record one that was fed and the main loop runs it a
    second time as a turn of its own.
    """

    def collect(self, rows, key="vz", answered=None, last_ts=0):
        state = {"last_timestamp": last_ts, "last_lane": key}
        answered = set() if answered is None else answered
        with unittest.mock.patch.object(watcher, "fetch_new_messages",
                                        lambda jid, since: rows):
            return watcher.collect_interjections(key, state, TABLE, answered), answered

    def test_an_unaddressed_message_belongs_to_the_running_lane(self):
        extra, _ = self.collect([row("m1", "no, the other file")])
        self.assertEqual(extra, ["no, the other file"])

    def test_the_lanes_own_prefix_is_stripped(self):
        extra, _ = self.collect([row("m1", "vz: stop that")])
        self.assertEqual(extra, ["stop that"])

    def test_another_lanes_message_is_left_for_the_main_loop(self):
        extra, answered = self.collect([row("m1", "ym: when is the referral?"),
                                        row("m2", "d: how much quota is left?")])
        self.assertEqual(extra, [])
        self.assertEqual(answered, set())

    def test_media_steers_the_running_turn_too(self):
        # "no, this one instead" with a photo attached is most of what an
        # attachment mid-turn ever means, so it is described and fed in.
        with unittest.mock.patch.object(watcher, "media_note",
                                        lambda *a, **k: "[a photo of a bus]"):
            extra, answered = self.collect(
                [row("m1", "look at this", media_type="image")])
        self.assertEqual(extra, ["[a photo of a bus]\nlook at this"])
        self.assertEqual(answered, {"m1"})

    def test_media_with_no_caption_is_still_fed_in(self):
        with unittest.mock.patch.object(watcher, "media_note",
                                        lambda *a, **k: "[a photo of a bus]"):
            extra, _ = self.collect([row("m1", "", media_type="image")])
        self.assertEqual(extra, ["[a photo of a bus]"])

    def test_another_lanes_media_is_left_alone(self):
        # And left alone *before* the download: describing a photo costs a
        # whole claude call, and this one is not ours to answer.
        def boom(*a, **k):
            raise AssertionError("described media for another lane")
        with unittest.mock.patch.object(watcher, "media_note", boom):
            extra, answered = self.collect(
                [row("m1", "ym: is this the right scan?", media_type="image")])
        self.assertEqual(extra, [])
        self.assertEqual(answered, set())

    def test_our_own_progress_notes_are_not_fed_back(self):
        note = watcher.REPLY_PREFIX + "[vz] $ grep -rn foo ."
        extra, _ = self.collect([row("m1", note), row("m2", "")])
        self.assertEqual(extra, [])

    def test_what_was_fed_is_recorded_and_not_fed_twice(self):
        rows = [row("m1", "and also the exhibits")]
        extra, answered = self.collect(rows)
        self.assertEqual(extra, ["and also the exhibits"])
        self.assertEqual(answered, {"m1"})
        again, _ = self.collect(rows, answered=answered)
        self.assertEqual(again, [])

    def test_the_message_being_answered_is_not_fed_to_itself(self):
        # The cursor still sits behind it while its own turn runs, so the
        # poll sees it -- the main loop puts its id in `answered` first.
        extra, _ = self.collect([row("m1", "vz: what did John file?")],
                                answered={"m1"})
        self.assertEqual(extra, [])

    def test_an_unknown_prefix_keeps_its_text(self):
        extra, _ = self.collect([row("m1", "note: buy milk")])
        self.assertEqual(extra, ["note: buy milk"])


class LanePromptTest(unittest.TestCase):
    def test_a_lane_prompt_carries_the_whatsapp_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lanes.json"
            path.write_text('{"lanes": {"vz": {"dir": "' + tmp +
                            '", "session": "abc"}}}')
            lane = lanes.load_lanes(path)["vz"]
        prompt = watcher.lane_system_prompt(lane)
        self.assertIn("Never use single backticks", prompt)
        self.assertIn("Never send WhatsApp messages yourself", prompt)
        self.assertIn("ATTACH:", prompt)
        self.assertIn('"vz:"', prompt)

    def test_a_lane_keeps_what_it_generates_with_the_project(self):
        # Generated files belong beside the project, sent straight from
        # there -- and the path has to be said, or the user cannot keep or
        # delete the file without asking where it went.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lanes.json"
            path.write_text('{"lanes": {"vz": {"dir": "' + tmp +
                            '", "session": "abc"}}}')
            lane = lanes.load_lanes(path)["vz"]
        prompt = watcher.lane_system_prompt(lane)
        self.assertIn("this project's own directory", prompt)
        self.assertIn("Say the path in your reply", prompt)

    def test_a_lane_prompt_leaves_out_the_direct_lane_machinery(self):
        # A lane must not be told it has a text-only history to carry, nor
        # offered the "reply GO" escalation, which it cannot honour.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lanes.json"
            path.write_text('{"lanes": {"vz": {"dir": "' + tmp +
                            '", "session": "abc"}}}')
            lane = lanes.load_lanes(path)["vz"]
        prompt = watcher.lane_system_prompt(lane)
        self.assertNotIn("Reply GO to allow this command", prompt)
        self.assertNotIn("carried forward as plain text", prompt)


class PrefixHelpTest(unittest.TestCase):
    """":help" -- the prefix that names the others and goes nowhere."""

    def test_the_bare_colon_asks_for_the_list(self):
        for text in (":help", ": help", ":HELP", ":?", ":prefixes", ":"):
            key, body, lane = watcher.route(text, {}, TABLE)
            self.assertEqual(key, lanes.HELP_PREFIX, text)
            self.assertIsNone(lane)

    def test_prose_with_a_leading_colon_is_not_the_help_page(self):
        for text in (":)", ": see below", ":help me with the filing"):
            key, _body, _lane = watcher.route(text, {"last_lane": "vz"}, TABLE)
            self.assertEqual(key, "vz", text)

    def test_asking_does_not_move_the_sticky_lane(self):
        state = {"last_lane": "vz"}
        watcher.route(":help", state, TABLE)
        self.assertEqual(state["last_lane"], "vz")
        key, body, _lane = watcher.route("and what did he file?", state, TABLE)
        self.assertEqual((key, body), ("vz", "and what did he file?"))

    def test_the_page_lists_every_builtin_and_every_lane(self):
        page = watcher.prefix_help(TABLE, roster=EMPTY_ROSTER)
        for prefix in ("d:", "w:", "r:", "x:", "mcp:", "vz:", "ym:", ":help"):
            self.assertIn(prefix, page)

    def test_the_aligned_lines_fit_the_monospace_column(self):
        page = watcher.prefix_help(TABLE, roster=pinned_roster())
        blocks = page.split("```")[1::2]
        self.assertEqual(len(blocks), 2)
        for block in blocks:
            for line in block.strip().splitlines():
                self.assertLessEqual(len(line), 24, line)

    def test_a_pinned_person_is_named_against_their_lane(self):
        page = watcher.prefix_help(TABLE, roster=pinned_roster())
        people = page.split("```")[3].strip().splitlines()
        self.assertEqual(people, ["Mykola ym:", "Zed    vz:"])

    def test_two_identities_of_one_person_are_one_row(self):
        page = watcher.prefix_help(TABLE, roster=pinned_roster())
        self.assertEqual(page.count("Zed"), 1)

    def test_an_unpinned_chat_is_not_in_the_page(self):
        page = watcher.prefix_help(TABLE, roster=pinned_roster())
        self.assertNotIn("Nobody", page)

    def test_a_lane_with_nobody_pinned_prints_the_prefixes_alone(self):
        page = watcher.prefix_help(TABLE, roster=EMPTY_ROSTER)
        self.assertEqual(page.count("```"), 2)

    def test_an_unreadable_roster_still_prints_the_prefixes(self):
        with unittest.mock.patch.object(watcher.friends, "load_roster",
                                        side_effect=OSError("no file")):
            page = watcher.prefix_help(TABLE)
        self.assertIn("vz:", page)
        self.assertEqual(page.count("```"), 2)


class McpEscapeTest(unittest.TestCase):
    """The one prefix that is not a lane: it buys this turn its MCP servers."""

    def test_the_prefix_is_recognized_and_stripped(self):
        escaped, body = watcher.split_mcp_escape("mcp: what is on my calendar?")
        self.assertTrue(escaped)
        self.assertEqual(body, "what is on my calendar?")

    def test_case_and_spacing_do_not_matter(self):
        self.assertEqual(watcher.split_mcp_escape("MCP : hello"), (True, "hello"))

    def test_anything_else_is_left_verbatim(self):
        for text in ("https://example.com", "note: buy milk", "vz: hello",
                     "no colon here", "", None):
            escaped, body = watcher.split_mcp_escape(text)
            self.assertFalse(escaped, text)
            self.assertEqual(body, text or "")

    def test_a_strict_turn_is_told_where_the_local_tools_are(self):
        prompt = watcher.direct_system_prompt(with_mcp=False)
        self.assertIn("No MCP servers are loaded", prompt)
        self.assertIn("gdrive_sync.py", prompt)
        self.assertIn('"mcp:"', prompt)

    def test_an_escaped_turn_is_told_it_is_the_exception(self):
        prompt = watcher.direct_system_prompt(with_mcp=True)
        self.assertIn("This one turn has the MCP servers loaded", prompt)
        self.assertNotIn("No MCP servers are loaded", prompt)

    def test_both_keep_the_whatsapp_rules(self):
        for with_mcp in (True, False):
            prompt = watcher.direct_system_prompt(with_mcp)
            self.assertIn("Never use single backticks", prompt)
            self.assertIn("Reply GO to allow this command", prompt)


class FakeProc:
    """Just enough of a `claude -p` to let run_claude finish a turn.

    Real pipes, because the turn is driven by select() on the process's own
    file descriptors and fed through its stdin -- neither of which an
    iterator of strings can stand in for.
    """

    def __init__(self, lines, stderr=b""):
        self.stdout, out_w = self._pipe("".join(lines).encode())
        self.stderr, err_w = self._pipe(stderr)
        in_r, in_w = os.pipe()
        self._in_r = os.fdopen(in_r, "rb", 0)  # held open, or writes EPIPE
        self.stdin = os.fdopen(in_w, "wb", 0)
        self.received = b""
        self.returncode = 0

    @staticmethod
    def _pipe(data):
        r, w = os.pipe()
        os.write(w, data)
        os.close(w)  # the reader sees EOF right after the canned output
        return os.fdopen(r, "rb", 0), w

    def sent(self):
        """Every user message the turn pushed, in order."""
        return [json.loads(line)["message"]["content"][0]["text"]
                for line in self.received.decode().splitlines() if line]

    def wait(self, timeout=None):
        # run_claude closes its end of stdin before waiting, so this read
        # ends rather than hanging -- and it is the only chance to take
        # what was written before the descriptors go.
        self.received = self._in_r.read()
        for f in (self.stdout, self.stderr, self._in_r):
            f.close()
        return 0

    def kill(self):
        pass


class DirectTurnArgsTest(unittest.TestCase):
    """What the direct lane actually launches -- strict unless asked."""

    RESULT = '{"type": "result", "result": "ok"}\n'

    def run_turn(self, **kwargs):
        """Returns the launch as seen from inside Popen.

        The system prompt is read there and not after: it is handed over in
        a temp file now (argv is public in `ps`), and the file is gone by
        the time the turn returns.
        """
        seen = {}

        def fake_popen(args, **_kw):
            seen["args"] = args
            path = args[args.index("--append-system-prompt-file") + 1]
            with open(path) as f:
                seen["system_prompt"] = f.read()
            return FakeProc([self.RESULT])

        with unittest.mock.patch("subprocess.Popen", side_effect=fake_popen):
            reply, note = watcher.run_claude("hi", {}, False, lambda _n: None,
                                             **kwargs)
        return seen, reply, note

    def test_an_ordinary_turn_is_strict(self):
        seen, reply, _note = self.run_turn()
        self.assertIn("--strict-mcp-config", seen["args"])
        self.assertEqual(reply, "ok")
        self.assertIn("No MCP servers are loaded", seen["system_prompt"])

    def test_an_escaped_turn_keeps_its_servers(self):
        seen, _reply, _note = self.run_turn(with_mcp=True)
        self.assertNotIn("--strict-mcp-config", seen["args"])
        self.assertIn("This one turn has the MCP servers loaded",
                      seen["system_prompt"])

    def test_the_prompt_never_reaches_the_command_line(self):
        """Anything in argv is readable in `ps` by anyone on the machine,
        and this prompt is the whole conversation."""
        seen, _reply, _note = self.run_turn()
        self.assertNotIn("--append-system-prompt", seen["args"])
        self.assertIn("--input-format", seen["args"])
        for arg in seen["args"]:
            self.assertNotIn("No MCP servers are loaded", arg)
            self.assertNotIn("hi", arg.split("/")[-1].split("-"))

    def test_the_usage_footer_comes_back_apart_from_the_reply(self):
        """So the stored history keeps the answer and not the footer --
        a footer in history is stale, and the model copies it into the
        next answer, which then gets the live one appended under it."""
        rate = json.dumps({
            "type": "rate_limit_event",
            "rate_limit_info": {"unifiedWindows": {
                "five_hour": {"utilization": 0.9}}},
        }) + "\n"
        with unittest.mock.patch("subprocess.Popen",
                                 return_value=FakeProc([rate, self.RESULT])):
            reply, note = watcher.run_claude("hi", {}, False, lambda _n: None)
        self.assertEqual(reply, "ok")
        self.assertTrue(note.startswith("(5h 90%"), note)

    def test_the_footer_names_the_model_that_answered(self):
        """The alias in MODEL_ARGS does not say which numbered version ran,
        and the self-chat's footer is the status line -- so the id the CLI
        reports in its init event is what goes in front of the owner."""
        init = json.dumps({"type": "system", "subtype": "init",
                           "model": "claude-opus-5"}) + "\n"
        rate = json.dumps({
            "type": "rate_limit_event",
            "rate_limit_info": {"unifiedWindows": {
                "five_hour": {"utilization": 0.9}}},
        }) + "\n"
        with unittest.mock.patch("subprocess.Popen",
                                 return_value=FakeProc([init, rate, self.RESULT])):
            reply, note = watcher.run_claude("hi", {}, False, lambda _n: None)
        self.assertEqual(reply, "ok")
        self.assertTrue(note.startswith("(Opus 5 \u00b7 5h 90%"), note)

    def test_the_model_is_reported_even_with_no_usage_reading(self):
        init = json.dumps({"type": "system", "subtype": "init",
                           "model": "claude-sonnet-5"}) + "\n"
        with unittest.mock.patch("subprocess.Popen",
                                 return_value=FakeProc([init, self.RESULT])):
            _reply, note = watcher.run_claude("hi", {}, False, lambda _n: None)
        self.assertEqual(note, "(Sonnet 5)")

    def test_a_footer_the_model_wrote_itself_is_cut_off(self):
        """One stale footer in history teaches the shape, and from then on
        the model writes its own and the live one lands underneath it."""
        result = json.dumps({
            "type": "result",
            "result": "ok\n\n(5h 71% \u00b7 resets 11:10 AM)",
        }) + "\n"
        with unittest.mock.patch("subprocess.Popen",
                                 return_value=FakeProc([result])):
            reply, _note = watcher.run_claude("hi", {}, False, lambda _n: None)
        self.assertEqual(reply, "ok")

    def test_a_message_that_lands_mid_turn_joins_the_same_turn(self):
        """The point of an interjection is arriving before the thing it
        wants changed, so it is pushed into the running turn rather than
        queued behind it as a turn of its own."""
        proc = FakeProc([self.RESULT])
        waiting = [["no, the other one"]]
        with unittest.mock.patch("subprocess.Popen", return_value=proc):
            reply, _note = watcher.run_claude(
                "hi", {}, False, lambda _n: None,
                interjections=lambda: waiting.pop(0) if waiting else [])
        self.assertEqual(reply, "ok")
        sent = proc.sent()
        self.assertTrue(sent[0].endswith("hi"), sent[0])
        self.assertEqual(sent[1], "no, the other one")

    def test_a_turn_with_nobody_interjecting_sends_one_message(self):
        proc = FakeProc([self.RESULT])
        with unittest.mock.patch("subprocess.Popen", return_value=proc):
            watcher.run_claude("hi", {}, False, lambda _n: None)
        self.assertEqual(len(proc.sent()), 1)

    def test_sudo_stays_blocked_either_way(self):
        for kwargs in ({}, {"with_mcp": True}):
            seen, _reply, _note = self.run_turn(**kwargs)
            self.assertIn(watcher.SUDO_DISALLOWED_TOOLS, seen["args"])


class ToolNoteTest(unittest.TestCase):
    """A note says what the turn is doing, not which call it made."""

    @staticmethod
    def use(name, **inp):
        return {"type": "tool_use", "name": name, "input": inp}

    def test_a_bash_call_prefers_its_description(self):
        note = watcher.describe_tool_use(
            self.use("Bash", command="ls -la /tmp", description="List files"))
        self.assertIn("→ List files", note)
        self.assertNotIn("ls -la", note)

    def test_a_bash_call_without_one_names_the_program_only(self):
        note = watcher.describe_tool_use(self.use("Bash", command="ls -la /tmp"))
        self.assertIn("Running ls", note)
        self.assertNotIn("-la", note)

    def test_the_fallback_skips_scaffolding_to_the_real_command(self):
        note = watcher.describe_tool_use(self.use(
            "Bash", command="cd /srv && PAGER=cat git log --oneline | head"))
        self.assertIn("Running git log", note)
        self.assertNotIn("/srv", note)
        self.assertNotIn("--oneline", note)

    def test_the_fallback_does_not_paste_a_script_body(self):
        note = watcher.describe_tool_use(self.use(
            "Bash", command="python3 - <<'PY'\nprint(secret)\nPY"))
        self.assertIn("Running python3", note)
        self.assertNotIn("secret", note)

    def test_both_prompts_ask_for_a_bash_description(self):
        for prompt in (watcher.direct_system_prompt(),
                       watcher.lane_system_prompt(
                           watcher.lanes.Lane("d", "/tmp", "d", "Demo"))):
            self.assertIn("description", prompt)
            self.assertIn("one short note per tool call", prompt)

    def test_a_read_reads_as_a_sentence(self):
        note = watcher.describe_tool_use(self.use("Read", file_path="/tmp/a.py"))
        self.assertIn("→ Reading /tmp/a.py", note)
        self.assertNotIn("Read:", note)

    def test_a_search_says_what_it_is_looking_for(self):
        self.assertIn("Searching for def route in lib",
                      watcher.describe_tool_use(
                          self.use("Grep", pattern="def route", path="lib")))
        self.assertIn("Searching the web for via rail",
                      watcher.describe_tool_use(
                          self.use("WebSearch", query="via rail")))

    def test_a_connector_tool_is_named_in_words(self):
        note = watcher.describe_tool_use(
            self.use("mcp__claude_ai_Gmail__search_threads", query="from:john"))
        self.assertIn("Asking Gmail to search threads: from:john", note)
        self.assertNotIn("mcp__", note)

    def test_a_skill_is_named_as_a_skill(self):
        self.assertIn("Using the dataviz skill",
                      watcher.describe_tool_use(self.use("Skill", skill="dataviz")))

    def test_a_subagent_says_what_it_was_given(self):
        self.assertIn("→ Find the config",
                      watcher.describe_tool_use(
                          self.use("Task", description="Find the config",
                                   prompt="...", subagent_type="Explore")))
        self.assertIn("Handing a subtask to Explore",
                      watcher.describe_tool_use(
                          self.use("Task", prompt="...", subagent_type="Explore")))

    def test_a_tool_with_nothing_to_say_still_says_something(self):
        note = watcher.describe_tool_use(self.use("TodoWrite", todos=[]))
        self.assertIn("Updating its task list", note)

    def test_every_note_is_fenced(self):
        note = watcher.describe_tool_use(self.use("Read", file_path="/a/b_c.py"))
        self.assertTrue(note.startswith("```\n") and note.endswith("\n```"))

    def test_a_repeat_of_the_last_note_is_dropped(self):
        sent = []
        report = watcher.tool_reporter(sent.append)
        for _ in range(3):
            report(self.use("Read", file_path="/tmp/a.py"))
        report(self.use("Read", file_path="/tmp/b.py"))
        self.assertEqual(len(sent), 2)

    def test_a_long_turn_keeps_reporting(self):
        sent = []
        report = watcher.tool_reporter(sent.append)
        for i in range(60):
            report(self.use("Read", file_path=f"/tmp/{i}.py"))
        self.assertEqual(len(sent), 60)
        self.assertIn("/tmp/59.py", sent[-1])


if __name__ == "__main__":
    unittest.main()


class WadraftLaneTest(unittest.TestCase):
    """"w:" is not a session at all -- it is the review desk's command line.

    What matters here is that nothing model-shaped happens: the text after
    the colon reaches wadraft as argv, and an unknown command comes back as
    wadraft's own usage rather than being second-guessed first.
    """

    def run_with(self, body, stdout="", stderr="", returncode=0,
                 on_progress=None):
        calls = {}

        def fake_run(argv, **kwargs):
            calls["argv"] = argv
            calls["kwargs"] = kwargs
            return unittest.mock.Mock(stdout=stdout, stderr=stderr,
                                      returncode=returncode)

        with unittest.mock.patch.object(watcher.subprocess, "run", fake_run):
            out = watcher.run_wadraft(body, on_progress)
        return out, calls

    def test_the_message_is_the_command_line(self):
        _out, calls = self.run_with("send d12", stdout="Sent to Anna as [ai].")
        self.assertEqual(calls["argv"][-2:], ["send", "d12"])
        self.assertEqual(calls["argv"][1], watcher.WADRAFT_BIN)

    def test_quoted_text_stays_one_argument(self):
        _out, calls = self.run_with('say Bob "два слова"')
        self.assertEqual(calls["argv"][-3:], ["say", "Bob", "два слова"])

    def test_unbalanced_quotes_still_run(self):
        # Better a command wadraft can complain about than an error message
        # of our own about quoting.
        _out, calls = self.run_with('say Bob "oops')
        self.assertEqual(calls["argv"][-3:], ["say", "Bob", '"oops'])

    def test_a_bare_prefix_asks_what_is_waiting(self):
        for body in ("", "   ", None):
            with self.subTest(body=body):
                _out, calls = self.run_with(body)
                self.assertEqual(calls["argv"][-1], "drafts")

    def test_output_comes_back_fenced(self):
        out, _calls = self.run_with("drafts", stdout="· d12  Anna: hi")
        self.assertTrue(out.startswith("```\n"))
        self.assertTrue(out.endswith("\n```"))
        self.assertIn("· d12  Anna: hi", out)

    def test_both_streams_are_reported(self):
        # argparse writes the usage to stderr and exits 2; die() writes to
        # stdout and exits 1. Neither one alone is "the error".
        out, _calls = self.run_with("nonsense", stderr="invalid choice: 'nonsense'")
        self.assertIn("invalid choice", out)
        out, _calls = self.run_with("send d99", stdout="No draft d99.")
        self.assertIn("No draft d99.", out)

    def test_silence_is_said_out_loud(self):
        out, _calls = self.run_with("drop d12")
        self.assertIn("(no output)", out)

    def test_a_slow_command_says_so_before_it_runs(self):
        notes = []
        self.run_with("brief Anna", stdout="ok", on_progress=notes.append)
        self.assertEqual(len(notes), 1)
        self.assertIn("brief", notes[0])

    def test_a_quick_command_says_nothing(self):
        notes = []
        self.run_with("drafts", stdout="ok", on_progress=notes.append)
        self.assertEqual(notes, [])

    def test_a_command_that_never_returns_is_reported(self):
        def hang(argv, **kwargs):
            raise watcher.subprocess.TimeoutExpired(argv, watcher.WADRAFT_TIMEOUT)
        with unittest.mock.patch.object(watcher.subprocess, "run", hang):
            out = watcher.run_wadraft("briefs --merge")
        self.assertIn("still running", out)

    def test_routing_lands_on_the_lane_with_no_lane_object(self):
        state = {}
        key, body, lane = watcher.route("w: drafts", state, TABLE)
        self.assertEqual((key, body), ("w", "drafts"))
        self.assertIsNone(lane)

    def test_the_wadraft_lane_sticks_like_any_other(self):
        state = {}
        watcher.route("w: drafts", state, TABLE)
        key, body, _lane = watcher.route("send d12", state, TABLE)
        self.assertEqual((key, body), ("w", "send d12"))

    def test_its_answers_are_tagged_but_the_direct_lane_is_not(self):
        self.assertEqual(watcher.lane_tag("w", None), "[w] ")
        self.assertEqual(watcher.lane_tag("d", None), "")
        self.assertEqual(watcher.lane_tag("vz", TABLE["vz"]), "[vz] ")


class TrimOutputTest(unittest.TestCase):
    def test_short_output_is_untouched(self):
        self.assertEqual(watcher.trim_output("two lines\nhere", "drafts"),
                         "two lines\nhere")

    def test_a_listing_keeps_its_head(self):
        text = "".join(f"line {n}\n" for n in range(2000))
        out = watcher.trim_output(text, "chats")
        self.assertIn("line 0", out)
        self.assertNotIn("line 1999", out)
        self.assertIn("trimmed", out)

    def test_a_transcript_keeps_its_tail(self):
        # `read` is chronological: the newest message is the last line, and
        # dropping it would answer "what did she say" with last month.
        text = "".join(f"line {n}\n" for n in range(2000))
        out = watcher.trim_output(text, "read")
        self.assertIn("line 1999", out)
        self.assertNotIn("line 0\n", out)


class LaneDriftTest(unittest.TestCase):
    """When the watcher refuses to guess which lane a message belongs to.

    Turns are answered in the order they were sent, not the order they
    finish, so the last answer on screen is not always from the lane
    stickiness points at. Guessing there sends "yes, go ahead" to the wrong
    project -- or, on the wadraft lane, runs it as a command.
    """

    def state(self, sticky, posted):
        return {"last_lane": sticky,
                "posted": [{"lane": lane, "ts": ts} for lane, ts in posted]}

    def test_the_lane_seen_last_is_the_newest_answer_before_that_message(self):
        state = self.state("w", [("d", "10"), ("w", "30")])
        self.assertEqual(watcher.last_lane_seen(state, "20"), "d")
        self.assertEqual(watcher.last_lane_seen(state, "40"), "w")
        self.assertIsNone(watcher.last_lane_seen(state, "05"))

    def test_an_unprefixed_message_after_another_lanes_answer_is_declined(self):
        state = self.state("w", [("d", "20")])
        key, body, lane = watcher.route("send d12", state, TABLE, ts="30")
        self.assertIsNone(key)
        self.assertIsNone(lane)
        self.assertEqual(body, "send d12")
        # Declining must not move the sticky lane either -- the next message
        # is ambiguous for exactly the same reason until it says otherwise.
        self.assertEqual(state["last_lane"], "w")

    def test_a_prefix_is_answered_during_the_same_drift(self):
        state = self.state("w", [("d", "20")])
        key, body, _lane = watcher.route("d: yes, go ahead", state, TABLE, ts="30")
        self.assertEqual((key, body), ("d", "yes, go ahead"))
        self.assertEqual(state["last_lane"], "d")

    def test_the_usual_case_is_not_disturbed(self):
        state = self.state("d", [("d", "20")])
        key, _body, _lane = watcher.route("and the other file?", state,
                                          TABLE, ts="30")
        self.assertEqual(key, "d")

    def test_a_message_typed_before_that_answer_landed_is_not_declined(self):
        # It was sent while the previous answer was still the last thing on
        # screen, so stickiness is exactly what the person meant.
        state = self.state("w", [("d", "40")])
        key, _body, _lane = watcher.route("send d12", state, TABLE, ts="30")
        self.assertEqual(key, "w")

    def test_nothing_answered_yet_means_nothing_to_be_confused_by(self):
        key, _body, _lane = watcher.route("hello", {}, TABLE, ts="10")
        self.assertEqual(key, "d")

    def test_the_note_names_both_lanes_and_the_way_out(self):
        state = self.state("w", [("d", "20")])
        note = watcher.which_lane_note(state, TABLE, "30")
        self.assertIn("[d]", note)
        self.assertIn("[w]", note)
        for prefix in ("d:", "w:", "vz:", "ym:"):
            self.assertIn(prefix, note)

    def test_a_posted_answer_is_marked_with_the_chats_high_water_mark(self):
        state = {}
        with unittest.mock.patch.object(watcher, "fetch_latest_timestamp",
                                        lambda jid: "2026-09-23 14:00"):
            watcher.mark_reply_posted(state, "d")
        self.assertEqual(state["posted"],
                         [{"lane": "d", "ts": "2026-09-23 14:00"}])

    def test_marks_are_bounded(self):
        state = {}
        with unittest.mock.patch.object(watcher, "fetch_latest_timestamp",
                                        lambda jid: "t"):
            for _ in range(watcher.POSTED_MARKS + 5):
                watcher.mark_reply_posted(state, "d")
        self.assertEqual(len(state["posted"]), watcher.POSTED_MARKS)
