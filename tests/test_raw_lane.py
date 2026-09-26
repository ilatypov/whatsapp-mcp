"""The raw lane: "x: transit next 4023", one local tool run as typed.

The wadraft and ride lanes each earned a letter of their own by being asked
for constantly; this is the general case of the same bargain. A command whose
answer *is* its own output does not need a model in front of it, so the rest
of the toolbox -- transit, via, waref, the mail store, the Drive sync -- is
reachable without spending a turn on a session that would only have run it.

What is tested here is the boundary, not the tools: the first word picks a
tool from a fixed table, the rest is its argv untouched, and nothing outside
the table runs at all.
"""

import os
import sys
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "self@s.whatsapp.net")

import lanes  # noqa: E402
import direct_session_watcher as d  # noqa: E402

BOARD = ("Columbia / Sundew, stop 4023\n"
         "31  Conestoga Station  06:42  (4 min late)\n")


class Proc:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout, self.stderr, self.returncode = stdout, stderr, returncode


class PrefixTests(unittest.TestCase):
    """A built-in lane, so it routes and is listed like the others."""

    def test_the_prefix_is_recognised_without_a_lane_map_entry(self):
        self.assertEqual(lanes.split_prefix("x: transit next 4023", {}),
                         ("x", "transit next 4023"))

    def test_it_is_offered_when_the_watcher_asks_which_lane(self):
        self.assertIn("x:", lanes.prefix_menu({}))

    def test_an_answer_says_which_lane_wrote_it(self):
        self.assertEqual(d.lane_tag(lanes.RAW_PREFIX, None), "[x] ")

    def test_a_sentence_with_a_colon_is_not_this_lane(self):
        self.assertEqual(lanes.split_prefix("box: find the receipt", {}),
                         (None, "box: find the receipt"))


class ArgvTests(unittest.TestCase):
    """The first word names a tool; everything after it is that tool's own."""

    def test_the_rest_of_the_line_is_passed_through_untouched(self):
        name, path, _timeout, argv = d.raw_argv("transit next 4023 -n 2")
        self.assertEqual(name, "transit")
        self.assertTrue(path.endswith(os.path.join("transit_tools", "transit")))
        self.assertEqual(argv, ["next", "4023", "-n", "2"])

    def test_an_alias_reaches_the_same_tool(self):
        for text, name in (("t next 4023", "transit"), ("v status 84", "via"),
                           ("m from:anna", "mail-search"),
                           ("show 4f2a", "mail-show"),
                           ("drive search notes", "gdrive")):
            self.assertEqual(d.raw_argv(text)[0], name, text)

    def test_a_tool_name_is_case_insensitive(self):
        self.assertEqual(d.raw_argv("Transit alerts")[0], "transit")

    def test_quoted_arguments_survive_as_one_word(self):
        self.assertEqual(d.raw_argv('t stops "Columbia / Sundew"')[3],
                         ["stops", "Columbia / Sundew"])

    def test_an_odd_quote_still_runs_rather_than_erroring(self):
        self.assertEqual(d.raw_argv('t stops "Columbia')[0], "transit")

    def test_an_unknown_tool_is_not_resolved_to_anything(self):
        for text in ("rm -rf /", "bash -c ls", "", "sudo apt install x"):
            self.assertIsNone(d.raw_argv(text)[0], text)

    def test_every_alias_points_at_a_real_row(self):
        for alias, name in d.RAW_ALIASES.items():
            self.assertIn(name, d.RAW_TOOLS, alias)

    def test_no_alias_shadows_a_tool_name(self):
        for alias in d.RAW_ALIASES:
            self.assertNotIn(alias, d.RAW_TOOLS, alias)


class RunTests(unittest.TestCase):
    def run_raw(self, text, out=BOARD, **kw):
        with unittest.mock.patch.object(d.subprocess, "run",
                                        return_value=Proc(out, **kw)) as run:
            reply = d.run_raw(text)
        return reply, run

    def test_the_tool_s_output_comes_back_fenced(self):
        reply, _run = self.run_raw("t next 4023")
        self.assertTrue(reply.startswith("```\n"))
        self.assertIn("Conestoga Station", reply)

    def test_the_script_named_in_the_table_is_what_runs(self):
        _reply, run = self.run_raw("t next 4023")
        argv = run.call_args[0][0]
        self.assertEqual(argv[1], d.RAW_TOOLS["transit"][0])
        self.assertEqual(argv[2:], ["next", "4023"])

    def test_no_model_is_reached_for_on_this_lane(self):
        _reply, run = self.run_raw("t alerts")
        self.assertNotIn("claude", " ".join(run.call_args[0][0]).lower())

    def test_a_tool_s_own_usage_on_stderr_is_the_answer(self):
        reply, _run = self.run_raw("t bogus", out="",
                                   stderr="usage: transit ...", returncode=2)
        self.assertIn("usage: transit", reply)

    def test_both_streams_reach_the_phone(self):
        reply, _run = self.run_raw("t next 4023", out="board",
                                   stderr="schedule is stale")
        self.assertIn("board", reply)
        self.assertIn("schedule is stale", reply)

    def test_silence_is_said_rather_than_sent_as_an_empty_fence(self):
        reply, _run = self.run_raw("t alerts", out="")
        self.assertIn("(no output)", reply)

    def test_a_hang_is_reported_rather_than_waited_out(self):
        with unittest.mock.patch.object(
                d.subprocess, "run",
                side_effect=d.subprocess.TimeoutExpired("transit", 300)):
            self.assertIn("gave up waiting", d.run_raw("t next 4023"))

    def test_long_output_is_trimmed_to_one_readable_message(self):
        reply, _run = self.run_raw("t next 4023", out="x" * 9000)
        self.assertLess(len(reply), 4000)
        self.assertIn("trimmed", reply)

    def test_an_unknown_tool_runs_nothing_and_lists_what_it_could_have(self):
        with unittest.mock.patch.object(d.subprocess, "run") as run:
            reply = d.run_raw("rm -rf /")
        run.assert_not_called()
        self.assertIn("No local tool called", reply)
        self.assertIn("transit", reply)

    def test_a_missing_script_is_said_rather_than_tried(self):
        table = dict(d.RAW_TOOLS, ghost=("/nope/ghost", 60, "not here"))
        with unittest.mock.patch.object(d, "RAW_TOOLS", table):
            with unittest.mock.patch.object(d.subprocess, "run") as run:
                reply = d.run_raw("ghost anything")
        run.assert_not_called()
        self.assertIn("not installed", reply)

    def test_a_slow_tool_tells_the_phone_to_wait(self):
        notes = []
        with unittest.mock.patch.object(d.subprocess, "run",
                                        return_value=Proc("done")):
            d.run_raw("drive search notes", on_progress=notes.append)
        self.assertTrue(any("gdrive" in n for n in notes), notes)

    def test_nothing_runs_at_all_for_a_help_request(self):
        with unittest.mock.patch.object(d.subprocess, "run") as run:
            for ask in ("", "help", "--help", "?", "tools"):
                self.assertIn("x: transit", d.run_raw(ask), ask)
            run.assert_not_called()


class HelpTests(unittest.TestCase):
    """The page is built from the table, so adding a tool documents it."""

    def test_every_tool_is_listed(self):
        page = d.raw_help()
        for name in d.RAW_TOOLS:
            self.assertIn(name, page)

    def test_it_says_no_model_reads_the_command_or_its_output(self):
        self.assertIn("No model", d.raw_help())

    def test_a_tool_that_is_not_installed_says_so_before_it_is_tried(self):
        table = dict(d.RAW_TOOLS, ghost=("/nope/ghost", 60, "not here"))
        with unittest.mock.patch.object(d, "RAW_TOOLS", table):
            self.assertIn("(not installed)", d.raw_help())

    def test_no_line_is_wider_than_whatsapp_s_monospace_column(self):
        # The fenced lines are read on a phone, where a long one wraps and
        # loses the shape the fence was for.
        for line in d.raw_help().splitlines():
            if line.startswith(("x: ", "  ")) or line in d.RAW_TOOLS:
                self.assertLessEqual(len(line), 28, line)


if __name__ == "__main__":
    unittest.main()
