"""Tests for the cheap top-up between a briefing's wide, media-aware
rebuilds: fetch_recent, amend_brief and apply_amend.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root, or this file on its own.

The amending `claude -p` call is stubbed throughout, so nothing here spends
a token, and every database and briefs file is a throwaway in a temporary
directory.
"""

import json
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import chat_brief  # noqa: E402

NOW = datetime(2026, 9, 27, 12, 0, tzinfo=timezone.utc)


def make_db(path, rows):
    con = sqlite3.connect(path)
    con.execute(
        "create table messages (id text, chat_jid text, sender text, content text,"
        " timestamp text, is_from_me integer, media_type text, filename text)"
    )
    con.executemany(
        "insert into messages (id, chat_jid, sender, content, timestamp,"
        " is_from_me, media_type, filename) values (?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()


def msg(i, minutes_ago, content="hello", jid="c@s", sender="1", mine=0,
        media_type=None, filename=None):
    ts = (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S+00:00")
    return (f"m{i}", jid, sender, content, ts, mine, media_type, filename)


def speaker(sender, is_from_me):
    return "Owner" if is_from_me else "Anna"


class FetchRecentTest(unittest.TestCase):
    """fetch_recent: sized by count, never widened -- unlike fetch_window."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "messages.db")
        self.addCleanup(self.tmp.cleanup)

    def test_only_the_newest_limit_come_back(self):
        make_db(self.db, [msg(i, 50 - i, f"m{i}") for i in range(10)])
        rows = chat_brief.fetch_recent("c@s", 3, db_path=self.db)
        self.assertEqual([r[2] for r in rows], ["m7", "m8", "m9"])

    def test_oldest_first(self):
        make_db(self.db, [msg(1, 5, "later"), msg(2, 10, "earlier")])
        rows = chat_brief.fetch_recent("c@s", 10, db_path=self.db)
        self.assertEqual([r[2] for r in rows], ["earlier", "later"])

    def test_other_chats_are_not_read(self):
        make_db(self.db, [msg(1, 5, "mine"), msg(2, 5, "theirs", jid="other@s")])
        rows = chat_brief.fetch_recent("c@s", 10, db_path=self.db)
        self.assertEqual([r[2] for r in rows], ["mine"])

    def test_nothing_in_the_chat_is_an_empty_list(self):
        make_db(self.db, [])
        self.assertEqual(chat_brief.fetch_recent("c@s", 10, db_path=self.db), [])


class AmendBriefTest(unittest.TestCase):
    """amend_brief: a cheap, text-only call that never opens an attachment."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "messages.db")
        self.addCleanup(self.tmp.cleanup)

    def run_amend(self, rows, prior="", **kwargs):
        make_db(self.db, rows)
        seen = {}

        class Done:
            returncode = 0
            stdout = json.dumps({"result": "[2] a fresh fact"})

        def fake_run(cmd, **kw):
            seen["cmd"] = cmd
            seen["input"] = kw.get("input", "")
            return Done()

        real, chat_brief.subprocess.run = chat_brief.subprocess.run, fake_run
        try:
            out = chat_brief.amend_brief("c@s", "Owner", "Anna", speaker, prior,
                                         db_path=self.db, **kwargs)
        finally:
            chat_brief.subprocess.run = real
        return out, seen

    def test_nothing_in_the_window_is_nothing_amended(self):
        out, seen = self.run_amend([])
        self.assertIsNone(out)
        self.assertEqual(seen, {})

    def test_a_successful_call_returns_the_pruned_text(self):
        out, _seen = self.run_amend([msg(1, 5, "still going strong")])
        self.assertEqual(out, "[2] a fresh fact")

    def test_it_opens_no_attachment_even_when_one_is_in_the_window(self):
        def boom(*a, **k):
            raise AssertionError("amend_brief opened an attachment")
        with mock.patch.object(chat_brief, "download_media", boom), \
                mock.patch.object(chat_brief, "describe_media", boom):
            out, seen = self.run_amend(
                [msg(1, 5, "look at this", media_type="image", filename="q.jpg")])
        self.assertIsNotNone(out)
        # The file is still named in the transcript (unopened) -- just never
        # described: describe=False and chat_jid=None together, belt and
        # suspenders, so nothing here spends a vision or Whisper call.
        self.assertIn("q.jpg", seen["input"])

    def test_a_prior_memory_is_carried_in_through_carry_rules(self):
        _out, seen = self.run_amend([msg(1, 5, "hi")],
                                    prior="[3] Anna lives in Guelph.")
        self.assertIn("PREVIOUS MEMORY", seen["input"])
        self.assertIn("Anna lives in Guelph.", seen["input"])

    def test_without_a_prior_nothing_is_carried(self):
        _out, seen = self.run_amend([msg(1, 5, "hi")])
        self.assertNotIn("PREVIOUS MEMORY", seen["input"])

    def test_the_window_is_the_caller_s_not_a_rebuild_s(self):
        make_db(self.db, [msg(i, 300 - i, f"m{i}") for i in range(5)])
        seen = {}

        class Done:
            returncode = 0
            stdout = json.dumps({"result": "[2] fact"})

        def fake_run(cmd, **kw):
            seen["input"] = kw.get("input", "")
            return Done()

        real, chat_brief.subprocess.run = chat_brief.subprocess.run, fake_run
        try:
            chat_brief.amend_brief("c@s", "Owner", "Anna", speaker, "",
                                   window=2, db_path=self.db)
        finally:
            chat_brief.subprocess.run = real
        self.assertIn("m3", seen["input"])
        self.assertIn("m4", seen["input"])
        self.assertNotIn("m0", seen["input"])

    def test_a_failed_call_returns_none_and_logs(self):
        make_db(self.db, [msg(1, 5, "hi")])
        log_path = str(Path(self.tmp.name) / "watcher.log")

        class Broken:
            returncode = 1
            stdout = json.dumps({"is_error": True, "result": "overloaded"})

        real, chat_brief.subprocess.run = chat_brief.subprocess.run, \
            lambda *a, **k: Broken()
        try:
            out = chat_brief.amend_brief(
                "c@s", "Owner", "Anna", speaker, "", db_path=self.db,
                log_path=log_path, model=None)
        finally:
            chat_brief.subprocess.run = real
        self.assertIsNone(out)
        self.assertIn("brief amend failed: overloaded",
                      Path(log_path).read_text())

    def test_a_timeout_is_survived(self):
        import subprocess
        make_db(self.db, [msg(1, 5, "hi")])

        def boom(*a, **k):
            raise subprocess.TimeoutExpired(cmd="claude", timeout=1)

        real, chat_brief.subprocess.run = chat_brief.subprocess.run, boom
        try:
            out = chat_brief.amend_brief("c@s", "Owner", "Anna", speaker, "",
                                         db_path=self.db)
        finally:
            chat_brief.subprocess.run = real
        self.assertIsNone(out)


class ApplyAmendTest(unittest.TestCase):
    """apply_amend: only text and amended_at change -- built_at (what
    is_stale checks) is left exactly as the last rebuild set it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "briefs.json")
        self.addCleanup(self.tmp.cleanup)

    def test_text_is_replaced(self):
        chat_brief.save_brief("k", {"text": "[2] old", "built_at": "2026-01-01T00:00:00+00:00"},
                              self.path)
        chat_brief.apply_amend("k", "[3] new", path=self.path, now=NOW)
        record = chat_brief.get_brief("k", self.path)
        self.assertEqual(record["text"], "[3] new")

    def test_built_at_is_not_touched(self):
        chat_brief.save_brief("k", {"text": "[2] old", "built_at": "2026-01-01T00:00:00+00:00"},
                              self.path)
        chat_brief.apply_amend("k", "[3] new", path=self.path, now=NOW)
        record = chat_brief.get_brief("k", self.path)
        self.assertEqual(record["built_at"], "2026-01-01T00:00:00+00:00")

    def test_amended_at_is_stamped(self):
        chat_brief.save_brief("k", {"text": "[2] old", "built_at": "2026-01-01T00:00:00+00:00"},
                              self.path)
        chat_brief.apply_amend("k", "[3] new", path=self.path, now=NOW)
        record = chat_brief.get_brief("k", self.path)
        self.assertEqual(record["amended_at"], NOW.isoformat())

    def test_amendments_count_up(self):
        chat_brief.save_brief("k", {"text": "[2] old", "built_at": "x"}, self.path)
        chat_brief.apply_amend("k", "[2] one", path=self.path, now=NOW)
        chat_brief.apply_amend("k", "[2] two", path=self.path, now=NOW)
        record = chat_brief.get_brief("k", self.path)
        self.assertEqual(record["amendments"], 2)

    def test_amending_a_key_with_no_prior_record_still_works(self):
        chat_brief.apply_amend("brand-new-key", "[2] fact", path=self.path, now=NOW)
        record = chat_brief.get_brief("brand-new-key", self.path)
        self.assertEqual(record["text"], "[2] fact")


if __name__ == "__main__":
    unittest.main()
