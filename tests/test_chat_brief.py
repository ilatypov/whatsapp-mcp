"""Tests for chat_brief.py -- the one-time reading of a chat's recent past.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

Nothing here touches the real message store or the real briefs file: each
test builds a throwaway sqlite database in a temporary directory, and the
summarizing `claude -p` call is replaced with a stub, so no test spends a
token or depends on who this machine happens to be talking to.
"""

import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import chat_brief  # noqa: E402

NOW = datetime(2026, 9, 21, 12, 0, tzinfo=timezone.utc)


def make_db(path, rows):
    con = sqlite3.connect(path)
    con.execute(
        "create table messages (id text, chat_jid text, sender text, content text,"
        " timestamp text, is_from_me integer, media_type text, filename text,"
        " quoted_message_id text, edited_at text)"
    )
    con.executemany(
        "insert into messages (id, chat_jid, sender, content, timestamp,"
        " is_from_me, media_type, filename) values (?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()


def msg(i, days_ago, content="hello", jid="c@s", sender="1", mine=0,
        media_type=None, filename=None):
    ts = (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S+00:00")
    return (f"m{i}", jid, sender, content, ts, mine, media_type, filename)


def as_row(m):
    """An insert tuple in the order the brief's own select returns it."""
    return (m[0], m[2], m[3], m[4], m[5], m[6], m[7])


def speaker(sender, is_from_me):
    return "Owner" if is_from_me else "Friend"


class WindowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "messages.db")
        self.addCleanup(self.tmp.cleanup)

    def test_window_keeps_only_the_last_month(self):
        make_db(self.db, [msg(1, 100, "old"), msg(2, 10, "recent"),
                          msg(3, 1, "newest")])
        rows = chat_brief.fetch_window("c@s", 30, db_path=self.db, now=NOW)
        self.assertEqual([r[2] for r in rows], ["recent", "newest"])

    def test_window_trims_from_the_old_end(self):
        make_db(self.db, [msg(i, 20 - i, f"m{i}") for i in range(10)])
        rows = chat_brief.fetch_window("c@s", 30, limit=3, db_path=self.db, now=NOW)
        self.assertEqual([r[2] for r in rows], ["m7", "m8", "m9"])

    def test_other_chats_are_not_read(self):
        make_db(self.db, [msg(1, 2, "mine"), msg(2, 2, "theirs", jid="other@s")])
        rows = chat_brief.fetch_window("c@s", 30, db_path=self.db, now=NOW)
        self.assertEqual([r[2] for r in rows], ["mine"])

    def test_a_thin_month_widens_the_window(self):
        # Two messages inside the month, plenty just outside it.
        rows = [msg(i, 2, f"in{i}") for i in range(2)]
        rows += [msg(100 + i, 60, f"out{i}") for i in range(80)]
        make_db(self.db, rows)
        got, days = chat_brief.fetch_for_brief("c@s", 30, db_path=self.db, now=NOW)
        self.assertGreater(days, 30)
        self.assertEqual(len(got), 82)

    def test_a_full_month_is_not_widened(self):
        make_db(self.db, [msg(i, 5, f"m{i}") for i in range(chat_brief.THIN_MESSAGES)])
        got, days = chat_brief.fetch_for_brief("c@s", 30, db_path=self.db, now=NOW)
        self.assertEqual(days, 30)
        self.assertEqual(len(got), chat_brief.THIN_MESSAGES)

    def test_widening_stops_when_there_is_nothing_older(self):
        make_db(self.db, [msg(1, 2, "only one")])
        got, days = chat_brief.fetch_for_brief("c@s", 30, db_path=self.db, now=NOW)
        self.assertEqual(len(got), 1)
        self.assertLessEqual(days, chat_brief.MAX_DAYS)


class TranscriptTest(unittest.TestCase):
    def test_speakers_and_empty_lines(self):
        rows = [as_row(m) for m in (msg(1, 1, "hi", mine=1), msg(2, 1, ""),
                                    msg(3, 1, "there"))]
        out = chat_brief.format_transcript(rows, speaker, describe=False)
        self.assertIn("Owner: hi", out)
        self.assertIn("Friend: there", out)
        self.assertEqual(len(out.splitlines()), 2)

    def test_an_undescribed_attachment_is_still_named(self):
        rows = [as_row(msg(1, 1, "look", media_type="image", filename="dog.jpg"))]
        out = chat_brief.format_transcript(rows, speaker, describe=False)
        self.assertIn("[attached image: dog.jpg]", out)

    def test_zero_media_opens_nothing(self):
        """The cheapest setting still names the file -- it just never opens it.

        Describing an attachment is a model call apiece, so max_media=0 is the
        knob for a chat that is not worth that; it must not reach the network.
        """
        calls = []
        rows = [as_row(msg(1, 1, "look", media_type="image", filename="dog.jpg"))]
        with mock.patch.object(chat_brief, "download_media",
                               side_effect=lambda *a: calls.append(a)):
            out = chat_brief.format_transcript(rows, speaker, chat_jid="c@s",
                                               max_media=0)
        self.assertEqual(calls, [])
        self.assertIn("[attached image: dog.jpg]", out)

    def test_brief_media_is_described_by_the_cheap_model(self):
        """Backlog reading picks the model rather than taking the CLI default."""
        seen = {}

        def fake_describe(_id, path, media_type, log_path, model=None, **kw):
            seen["model"] = model
            seen["budget_key"] = kw.get("budget_key")
            return "a dog"

        rows = [as_row(msg(1, 1, "look", media_type="image", filename="dog.jpg"))]
        with mock.patch.object(chat_brief, "download_media",
                               return_value={"success": True, "path": "/tmp/d.jpg"}), \
             mock.patch.object(chat_brief, "describe_media", fake_describe):
            out = chat_brief.format_transcript(rows, speaker, chat_jid="c@s")
        self.assertEqual(seen["model"], chat_brief.CLAUDE_MODEL)
        # and billed to the chat it is reading, not to nobody
        self.assertEqual(seen["budget_key"], "c@s")
        self.assertIn("a dog", out)

    def test_the_character_cap_keeps_the_recent_end(self):
        rows = [as_row(msg(i, 1, f"line{i}" + "x" * 50)) for i in range(100)]
        out = chat_brief.format_transcript(rows, speaker, describe=False,
                                           max_chars=400)
        self.assertLessEqual(len(out), 400)
        self.assertIn("line99", out)
        self.assertNotIn("line0x", out)


class BriefStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "briefs.json")
        self.db = str(Path(self.tmp.name) / "messages.db")
        self.addCleanup(self.tmp.cleanup)

    def test_round_trip_and_drop(self):
        chat_brief.save_brief("c@s", {"text": "a briefing", "days": 30,
                                      "messages": 5, "built_at": NOW.isoformat()},
                              path=self.path)
        self.assertEqual(chat_brief.get_brief("c@s", self.path)["text"], "a briefing")
        self.assertTrue(chat_brief.drop_brief("c@s", self.path))
        self.assertIsNone(chat_brief.get_brief("c@s", self.path))
        self.assertFalse(chat_brief.drop_brief("c@s", self.path))

    def test_note_is_empty_without_a_briefing(self):
        self.assertEqual(chat_brief.brief_note("nobody@s", self.path), "")

    def test_note_carries_the_text_and_says_when_it_was_read(self):
        chat_brief.save_brief("c@s", {"text": "knows Anna", "days": 30,
                                      "messages": 5, "built_at": NOW.isoformat()},
                              path=self.path)
        note = chat_brief.brief_note("c@s", self.path)
        self.assertIn("knows Anna", note)
        self.assertIn("2026-09-21", note)

    def test_note_explains_the_weights_and_the_span_it_covers(self):
        chat_brief.save_brief(
            "c@s", {"text": "[3] knows Anna", "days": 14, "messages": 5,
                    "built_at": NOW.isoformat(),
                    "first_built_at": (NOW - timedelta(days=200)).isoformat()},
            path=self.path)
        note = chat_brief.brief_note("c@s", self.path)
        self.assertIn("[3] durable", note)
        self.assertIn("since 2026-03-05", note)

    def test_staleness(self):
        fresh = {"built_at": (NOW - timedelta(days=3)).isoformat()}
        old = {"built_at": (NOW - timedelta(days=200)).isoformat()}
        self.assertFalse(chat_brief.is_stale(fresh, now=NOW))
        self.assertTrue(chat_brief.is_stale(old, now=NOW))
        self.assertTrue(chat_brief.is_stale(None, now=NOW))
        self.assertTrue(chat_brief.is_stale({"built_at": "not a date"}, now=NOW))

    def test_build_stores_what_the_summarizer_returned(self):
        make_db(self.db, [msg(i, 3, f"m{i}") for i in range(5)])
        calls = {}

        def fake(transcript, owner, audience, days, count, timeout=None,
                 prior=None, people=None):
            calls["transcript"] = transcript
            calls["audience"] = audience
            calls["prior"] = prior
            return "[2] Anna's move is still open."

        real, chat_brief.summarize = chat_brief.summarize, fake
        try:
            record = chat_brief.build_brief(
                "c@s", "Owner", "Anna", speaker, db_path=self.db,
                path=self.path, describe=False, now=NOW)
        finally:
            chat_brief.summarize = real
        self.assertEqual(record["text"], "[2] Anna's move is still open.")
        self.assertIsNone(calls["prior"])
        self.assertEqual(record["generation"], 1)
        self.assertFalse(record["carried"])
        self.assertEqual(record["messages"], 5)
        self.assertIn("m4", calls["transcript"])
        self.assertEqual(calls["audience"], "Anna")
        stored = json.load(open(self.path))
        self.assertIn("c@s", stored)

    def test_a_rebuild_is_handed_what_the_chat_already_knows(self):
        """The point of the carry: a fortnight cannot see last spring."""
        make_db(self.db, [msg(i, 3, f"m{i}") for i in range(5)])
        chat_brief.save_brief(
            "c@s", {"text": "[3] Anna is a nurse in Guelph.", "days": 14,
                    "messages": 40, "built_at": (NOW - timedelta(days=200)).isoformat(),
                    "generation": 1},
            path=self.path)
        seen = {}

        def fake(transcript, owner, audience, days, count, timeout=None,
                 prior=None, people=None):
            seen["prior"] = prior
            return "[3] Anna is a nurse in Guelph.\n[2] Asked about the move."

        real, chat_brief.summarize = chat_brief.summarize, fake
        try:
            record = chat_brief.build_brief(
                "c@s", "Owner", "Anna", speaker, db_path=self.db,
                path=self.path, describe=False, now=NOW)
        finally:
            chat_brief.summarize = real
        self.assertIn("nurse in Guelph", seen["prior"])
        self.assertEqual(record["generation"], 2)
        self.assertTrue(record["carried"])
        self.assertEqual(record["first_built_at"][:10], "2026-03-05")

    def test_fresh_discards_what_was_known(self):
        make_db(self.db, [msg(i, 3, f"m{i}") for i in range(5)])
        chat_brief.save_brief("c@s", {"text": "[3] old memory", "days": 14,
                                      "messages": 4, "built_at": NOW.isoformat()},
                              path=self.path)
        seen = {}

        def fake(transcript, owner, audience, days, count, timeout=None,
                 prior=None, people=None):
            seen["prior"] = prior
            return "[2] rewritten"

        real, chat_brief.summarize = chat_brief.summarize, fake
        try:
            chat_brief.build_brief(
                "c@s", "Owner", "Anna", speaker, db_path=self.db,
                path=self.path, describe=False, now=NOW, fresh=True)
        finally:
            chat_brief.summarize = real
        self.assertIsNone(seen["prior"])

    def test_a_failed_rebuild_leaves_the_old_memory_alone(self):
        make_db(self.db, [msg(1, 2, "hello")])
        chat_brief.save_brief("c@s", {"text": "[3] worth keeping", "days": 14,
                                      "messages": 4, "built_at": NOW.isoformat()},
                              path=self.path)
        real, chat_brief.summarize = chat_brief.summarize, lambda *a, **k: None
        try:
            record = chat_brief.build_brief(
                "c@s", "Owner", "Anna", speaker, db_path=self.db,
                path=self.path, describe=False, now=NOW)
        finally:
            chat_brief.summarize = real
        self.assertEqual(record["text"], "")
        self.assertEqual(chat_brief.get_brief("c@s", self.path)["text"],
                         "[3] worth keeping")

    def test_an_empty_window_is_reported_not_stored(self):
        make_db(self.db, [])
        record = chat_brief.build_brief(
            "c@s", "Owner", "Anna", speaker, db_path=self.db,
            path=self.path, describe=False, now=NOW)
        self.assertEqual(record["text"], "")
        self.assertIn("no messages", record["reason"])
        self.assertFalse(Path(self.path).exists())

    def test_a_failed_summary_is_not_stored(self):
        make_db(self.db, [msg(1, 2, "hello")])
        real, chat_brief.summarize = chat_brief.summarize, \
            lambda *a, **k: None
        try:
            record = chat_brief.build_brief(
                "c@s", "Owner", "Anna", speaker, db_path=self.db,
                path=self.path, describe=False, now=NOW)
        finally:
            chat_brief.summarize = real
        self.assertEqual(record["text"], "")
        self.assertIn("failed", record["reason"])
        self.assertFalse(Path(self.path).exists())


class WeightTest(unittest.TestCase):
    """Weights are what make a rebuild safe and a budget honest."""

    def test_unweighted_lines_are_read_as_the_middle(self):
        facts = chat_brief.parse_weighted("[3] durable\nplain prose\n- bullet")
        self.assertEqual(facts[0], (3, "durable"))
        self.assertEqual(facts[1], (2, "plain prose"))
        self.assertEqual(facts[2], (2, "bullet"))

    def test_pruning_drops_the_cheapest_not_the_oldest(self):
        text = "\n".join([
            "[3] " + "durable " * 20,
            "[2] " + "open " * 20,
            "[1] " + "passing " * 20,
        ])
        out = chat_brief.prune(text, words=45)
        self.assertIn("durable", out)
        self.assertIn("open", out)
        self.assertNotIn("passing", out)

    def test_a_durable_fact_outlives_every_other_weight(self):
        text = "\n".join(["[3] " + "durable " * 10] +
                         ["[2] " + "open " * 10] * 3 +
                         ["[1] " + "passing " * 10] * 3)
        out = chat_brief.prune(text, words=12)
        self.assertEqual(out, ("[3] " + "durable " * 10).strip())

    def test_a_memory_inside_budget_is_untouched(self):
        text = "[3] one fact\n[1] another"
        self.assertEqual(chat_brief.prune(text, words=100), text)

    def test_the_carry_block_quotes_the_previous_memory(self):
        block = chat_brief.CARRY_RULES.format(prior="[3] Anna is a nurse.")
        self.assertIn("[3] Anna is a nurse.", block)
        self.assertIn("exactly as it is worded", block)


class SummarizeModelTest(unittest.TestCase):
    """The briefing is read by the same model that later drafts the replies."""

    def run_summarize(self, **kwargs):
        seen = {}

        class Done:
            returncode = 0
            stdout = json.dumps({"result": "a briefing"})

        def fake_run(cmd, **_):
            seen["cmd"] = cmd
            return Done()

        real, chat_brief.subprocess.run = chat_brief.subprocess.run, fake_run
        try:
            out = chat_brief.summarize("t", "Owner", "Anna", 30, 5, **kwargs)
        finally:
            chat_brief.subprocess.run = real
        return seen["cmd"], out

    def test_the_model_is_named_on_the_command_line(self):
        cmd, out = self.run_summarize()
        self.assertEqual(out, "a briefing")
        self.assertIn("--model", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], chat_brief.CLAUDE_MODEL)

    def test_the_caller_can_override_it(self):
        cmd, _ = self.run_summarize(model="opus")
        self.assertEqual(cmd[cmd.index("--model") + 1], "opus")


class SummarizePromptTest(unittest.TestCase):
    """What the rebuild call is actually asked to do."""

    def prompt_for(self, **kwargs):
        seen = {}

        class Done:
            returncode = 0
            stdout = json.dumps({"result": "[2] a briefing"})

        def fake_run(cmd, **kw):
            seen["input"] = kw.get("input", "")
            return Done()

        real, chat_brief.subprocess.run = chat_brief.subprocess.run, fake_run
        try:
            chat_brief.summarize("transcript here", "Owner", "Anna", 14, 5,
                                 **kwargs)
        finally:
            chat_brief.subprocess.run = real
        return seen["input"]

    def test_without_a_prior_it_does_not_mention_one(self):
        prompt = self.prompt_for()
        self.assertNotIn("PREVIOUS MEMORY", prompt)
        self.assertIn("[3] durable", prompt)

    def test_with_a_prior_it_is_told_to_amend_rather_than_rewrite(self):
        prompt = self.prompt_for(prior="[3] Anna is a nurse in Guelph.")
        self.assertIn("PREVIOUS MEMORY", prompt)
        self.assertIn("Anna is a nurse in Guelph.", prompt)
        self.assertIn("Never delete a [3] line", prompt)

    def test_an_empty_prior_is_not_a_carry(self):
        self.assertNotIn("PREVIOUS MEMORY", self.prompt_for(prior="   "))


class PeopleNoteTest(unittest.TestCase):
    """A chat's persona names the people a transcript only numbers.

    The drift this fixes was real: the household brief rebuilt without it
    wrote the mother's standing request up as the owner's own preference,
    because the transcript shows her only as a phone number.
    """

    def prompt_for(self, fn, **kwargs):
        seen = {}

        class Done:
            returncode = 0
            stdout = json.dumps({"result": "[3] a memory"})

        def fake_run(cmd, **kw):
            seen["input"] = kw.get("input", "")
            return Done()

        real, chat_brief.subprocess.run = chat_brief.subprocess.run, fake_run
        try:
            fn(**kwargs)
        finally:
            chat_brief.subprocess.run = real
        return seen.get("input", "")

    def summarize_prompt(self, **kwargs):
        return self.prompt_for(
            lambda **kw: chat_brief.summarize("Alice: hi", "Owner", "Anna",
                                              14, 5, **kw), **kwargs)

    def test_no_persona_leaves_the_prompt_as_it_was(self):
        self.assertEqual(chat_brief.people_note(""), "")
        self.assertEqual(chat_brief.people_note(None), "")
        self.assertEqual(chat_brief.people_note("   "), "")
        self.assertNotIn("WHO THESE PEOPLE ARE", self.summarize_prompt())

    def test_a_persona_names_them_in_the_rebuild(self):
        prompt = self.summarize_prompt(people="Elmira is the owner's wife.")
        self.assertIn("WHO THESE PEOPLE ARE", prompt)
        self.assertIn("Elmira is the owner's wife.", prompt)

    def test_the_persona_is_identification_not_facts_to_copy(self):
        prompt = self.summarize_prompt(people="Elmira is the owner's wife.")
        self.assertIn("must not be copied into the memory", prompt)
        self.assertIn('rather than to "someone"', prompt)

    def test_the_amend_carries_it_too(self):
        rows = [("m1", "s", "hi", "2026-09-01 00:00:00+00:00", 0, "", "")]
        real = chat_brief.fetch_recent
        chat_brief.fetch_recent = lambda *a, **k: rows
        try:
            prompt = self.prompt_for(
                lambda **kw: chat_brief.amend_brief(
                    "j", "Owner", "the group", lambda s, m: "Someone",
                    "[3] known", **kw),
                people="Elmira is the owner's wife.")
        finally:
            chat_brief.fetch_recent = real
        self.assertIn("Elmira is the owner's wife.", prompt)
        self.assertIn("PREVIOUS MEMORY", prompt)

    def test_the_friend_watcher_hands_over_the_chats_own_persona(self):
        import friend_ai_watcher
        seen = {}
        roster = None  # only reached by the speaker_name callback
        chat = types.SimpleNamespace(jid="j@g.us", label="Family",
                                     kind="group", persona="fam",
                                     aliases=(), person="")
        real_build = chat_brief.build_brief
        real_get = chat_brief.get_brief
        real_persona = friend_ai_watcher.load_persona
        real_log = friend_ai_watcher.LOG_PATH
        # Without this the two log lines ensure_brief writes land in the
        # running watcher's own log, where they read as a real chat.
        friend_ai_watcher.LOG_PATH = os.path.join(tempfile.mkdtemp(), "log")
        chat_brief.get_brief = lambda *a, **k: None
        chat_brief.build_brief = lambda *a, **k: seen.update(k) or {"text": ""}
        friend_ai_watcher.load_persona = lambda name: f"persona:{name}"
        try:
            friend_ai_watcher.ensure_brief(roster, chat, "the group")
        finally:
            chat_brief.build_brief = real_build
            chat_brief.get_brief = real_get
            friend_ai_watcher.load_persona = real_persona
            friend_ai_watcher.LOG_PATH = real_log
        self.assertEqual(seen.get("people"), "persona:fam")


if __name__ == "__main__":
    unittest.main()
