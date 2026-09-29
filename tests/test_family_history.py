"""Tests for how the family watcher renders past replies into its prompt.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

The bridge now records outgoing messages in messages.db, so a reply reaches
format_history twice over: once as a stored row, once from the local
own_replies list that predates that change. Showing it twice would teach the
model it repeats itself, so the overlap is what these tests pin down.
"""

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("WHATSAPP_FAMILY_CHAT_JID", "test@g.us")

import family_ai_watcher as watcher  # noqa: E402


def row(msg_id, sender, content, ts, is_from_me=0, media_type="", filename=""):
    return (msg_id, sender, content, ts, is_from_me, media_type, filename)


class FormatHistoryTest(unittest.TestCase):
    def test_stored_reply_is_labelled_as_ours(self):
        out = watcher.format_history([
            row("1", "999", "when is dinner", "2026-01-01 10:00:00+00:00"),
            row("2", "me", watcher.REPLY_PREFIX + "at seven", "2026-01-01 10:01:00+00:00", 1),
        ])
        self.assertIn("AI (you): at seven", out)

    def test_stored_reply_is_shown_without_its_tag(self):
        """The speaker label already says whose line it is. Leaving the tag on
        it as well taught the model that a reply opens with "[ai] ", and the
        sender then signed the tagged answer a second time."""
        out = watcher.format_history([
            row("2", "me", watcher.REPLY_PREFIX + "at seven", "2026-01-01 10:01:00+00:00", 1),
        ])
        self.assertNotIn(watcher.REPLY_PREFIX, out)

    def test_reply_present_in_both_sources_is_shown_once(self):
        out = watcher.format_history(
            [
                row("1", "999", "when is dinner", "2026-01-01 10:00:00+00:00"),
                row("2", "me", watcher.REPLY_PREFIX + "at seven", "2026-01-01 10:01:00+00:00", 1),
            ],
            own_replies=[{"ts": "2026-01-01 10:01:00+00:00", "text": "at seven"}],
        )
        self.assertEqual(out.count("at seven"), 1)

    def test_own_reply_with_no_stored_row_still_shows(self):
        """Replies sent before the bridge recorded them have no row, and the
        local list is the only place they survive."""
        out = watcher.format_history(
            [row("1", "999", "when is dinner", "2026-01-01 10:00:00+00:00")],
            own_replies=[{"ts": "2026-01-01 10:01:00+00:00", "text": "at seven"}],
        )
        self.assertIn("AI (you): at seven", out)

    def test_edited_reply_is_not_mistaken_for_a_second_one(self):
        """An edit rewrites both the stored row and the own_replies entry, so
        the two still match and collapse to one line."""
        out = watcher.format_history(
            [row("2", "me", watcher.REPLY_PREFIX + "at eight", "2026-01-01 10:01:00+00:00", 1)],
            own_replies=[{"ts": "2026-01-01 10:01:00+00:00", "text": "at eight"}],
        )
        self.assertEqual(out.count("at eight"), 1)


class SummaryCarryTest(unittest.TestCase):
    """The family's long-term summary amends itself rather than starting over.

    It used to be re-derived from the last 150 messages every 20 messages,
    which made it a sliding window wearing a memory's name: a fact fell out
    the moment it left the window, however often the summary was refreshed.
    """

    def run_summary(self, prior=None, stdout="[3] Grandma is in Kyiv."):
        seen = {}

        class Done:
            returncode = 0

        Done.stdout = stdout

        def fake_run(cmd, **kw):
            seen["input"] = kw.get("input", "")
            seen["cmd"] = cmd
            return Done()

        rows = [row("1", "999", "hello", "2026-01-01 10:00:00+00:00")]
        real_fetch = watcher._fetch_history
        real_run = watcher.subprocess.run
        watcher._fetch_history = lambda *a, **k: rows
        watcher.subprocess.run = fake_run
        try:
            out = watcher.summarize_older_history("2026-01-02 00:00:00+00:00",
                                                  prior=prior)
        finally:
            watcher._fetch_history = real_fetch
            watcher.subprocess.run = real_run
        return seen["input"], out

    def test_the_previous_summary_is_handed_back_in(self):
        prompt, _ = self.run_summary(prior="[3] Grandma lives in Kyiv.")
        self.assertIn("PREVIOUS MEMORY", prompt)
        self.assertIn("Grandma lives in Kyiv.", prompt)
        self.assertIn("exactly as it is worded", prompt)

    def test_the_first_summary_has_nothing_to_carry(self):
        prompt, _ = self.run_summary()
        self.assertNotIn("PREVIOUS MEMORY", prompt)
        self.assertIn("[3] durable", prompt)

    def test_the_word_budget_is_enforced_not_just_asked_for(self):
        long_one = "\n".join(["[3] " + "kept " * 10, "[1] " + "dropped " * 40])
        real, watcher.SUMMARY_WORDS = watcher.SUMMARY_WORDS, 15
        try:
            _, out = self.run_summary(stdout=long_one)
        finally:
            watcher.SUMMARY_WORDS = real
        self.assertIn("kept", out)
        self.assertNotIn("dropped", out)


class ModelPinTest(unittest.TestCase):
    """The family group runs whichever model WHATSAPP_FAMILY_MODEL names, and
    the CLI's own setting when it names none -- so pinning this watcher does
    not move every terminal session on the box with it."""

    def summary_cmd(self):
        seen = {}

        class Done:
            returncode = 0
            stdout = "[3] Grandma is in Kyiv."

        def fake_run(cmd, **kw):
            seen["cmd"] = cmd
            return Done()

        real_fetch, real_run = watcher._fetch_history, watcher.subprocess.run
        watcher._fetch_history = lambda *a, **k: [
            row("1", "999", "hello", "2026-01-01 10:00:00+00:00")]
        watcher.subprocess.run = fake_run
        try:
            watcher.summarize_older_history("2026-01-02 00:00:00+00:00")
        finally:
            watcher._fetch_history, watcher.subprocess.run = real_fetch, real_run
        return seen["cmd"]

    def with_model_args(self, args):
        real = watcher.MODEL_ARGS
        watcher.MODEL_ARGS = args
        try:
            return self.summary_cmd()
        finally:
            watcher.MODEL_ARGS = real

    def test_the_env_var_reaches_the_summarizing_call(self):
        cmd = self.with_model_args(["--model", "opus"])
        self.assertIn("--model", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "opus")

    def test_no_model_flag_when_the_var_is_unset(self):
        self.assertNotIn("--model", self.with_model_args([]))

    def test_the_default_is_the_cli_setting(self):
        source = Path(watcher.__file__).read_text()
        self.assertIn('os.environ.get("WHATSAPP_FAMILY_MODEL", "").strip()', source)
        self.assertIn('MODEL_ARGS = ["--model", CLAUDE_MODEL] if CLAUDE_MODEL else []',
                      source)

    def test_the_reply_turn_and_the_media_reader_are_pinned_too(self):
        source = Path(watcher.__file__).read_text()
        self.assertIn("+ MODEL_ARGS", source)
        # Four describe_media call sites now: the new message, the edited
        # one, a past file someone refers back to, and the transcript echo.
        self.assertEqual(source.count("model=CLAUDE_MODEL or None"), 4)


if __name__ == "__main__":
    unittest.main()
