"""Tests for one memory per person: keys, merging, and the reconcile pass.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root, or this file on its own.

The merging `claude -p` call is stubbed throughout, so nothing here spends a
token, and every briefs file is a throwaway in a temporary directory.
"""

import json
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import chat_brief  # noqa: E402

NOW = datetime(2026, 9, 23, 12, 0, tzinfo=timezone.utc)


class FakeChat:
    def __init__(self, jid, label, person=""):
        self.jid = jid
        self.label = label
        self.person = person


class FakeRoster:
    def __init__(self, chats):
        self.chats = {c.jid: c for c in chats}


def record(text, built_at="2026-09-21T00:00:00+00:00", **extra):
    row = {"text": text, "days": 14, "messages": 100, "chars": 5000,
           "oldest": "2026-09-07", "newest": "2026-09-21", "built_at": built_at}
    row.update(extra)
    return row


class KeyTests(unittest.TestCase):
    def test_a_person_owns_the_key_not_the_jid(self):
        self.assertEqual(chat_brief.key_for("1@lid", "Anna Brown"),
                         "person:anna brown")

    def test_both_identities_of_one_person_resolve_alike(self):
        self.assertEqual(chat_brief.key_for("1@lid", "Anna"),
                         chat_brief.key_for("2@s.whatsapp.net", " anna "))

    def test_an_unlinked_chat_keeps_its_own_jid(self):
        self.assertEqual(chat_brief.key_for("g@g.us", "  "), "g@g.us")

    def test_groups_gather_identities_under_one_key(self):
        roster = FakeRoster([
            FakeChat("1@lid", "Anna", "Anna Brown"),
            FakeChat("2@s.whatsapp.net", "Anna-num", "Anna Brown"),
            FakeChat("g@g.us", "Guelph"),
        ])
        groups = dict((key, (label, jids))
                      for key, label, jids in chat_brief.person_groups(roster))
        self.assertEqual(groups["person:anna brown"][1],
                         ["1@lid", "2@s.whatsapp.net"])
        self.assertEqual(groups["g@g.us"][0], "Guelph")


class StitchTests(unittest.TestCase):
    """merge_texts -- the fallback that runs when the model call fails."""

    def test_a_fact_in_both_memories_is_kept_once(self):
        out = chat_brief.merge_texts([
            "[3] Deaf from birth.\n[2] Owes the tax agency $9,000.",
            "[3] Deaf from birth!\n[1] Likes the 7am shift.",
        ])
        self.assertEqual(out.count("Deaf from birth"), 1)

    def test_it_keeps_the_higher_weight_of_a_repeated_fact(self):
        out = chat_brief.merge_texts(["[1] Rent is $600.", "[3] Rent is $600."])
        self.assertTrue(out.startswith("[3] Rent is $600."))

    def test_nothing_is_lost_and_the_durable_comes_first(self):
        out = chat_brief.merge_texts([
            "[1] Sent a photo of a bus.", "[3] Lives in North York."])
        self.assertEqual(out.splitlines()[0], "[3] Lives in North York.")
        self.assertIn("bus", out)


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.calls = []

    def stub(self, answer="[3] One memory now."):
        def run(cmd, input=None, **kw):
            self.calls.append(input)
            return mock.Mock(returncode=0,
                             stdout=json.dumps({"result": answer}))
        return run

    def test_one_memory_is_returned_unchanged_without_a_call(self):
        with mock.patch.object(chat_brief.subprocess, "run", self.stub()):
            out = chat_brief.merge_briefs([record("[3] Only one.")], "Anna")
        self.assertEqual(out["text"], "[3] Only one.")
        self.assertEqual(self.calls, [])

    def test_the_prompt_carries_both_memories_oldest_first(self):
        with mock.patch.object(chat_brief.subprocess, "run", self.stub()):
            chat_brief.merge_briefs(
                [record("[3] Newer.", built_at="2026-09-21T00:00:00+00:00"),
                 record("[3] Older.", built_at="2026-06-01T00:00:00+00:00")],
                "Anna")
        prompt = self.calls[0]
        self.assertLess(prompt.index("Older."), prompt.index("Newer."))
        self.assertIn("these are not two people", prompt)

    def test_a_failed_call_stitches_instead_of_losing_one(self):
        def boom(cmd, input=None, **kw):
            return mock.Mock(returncode=1, stdout="{}")
        with mock.patch.object(chat_brief.subprocess, "run", boom):
            out = chat_brief.merge_briefs(
                [record("[3] Deaf from birth."), record("[2] Owes $9,000.")],
                "Anna")
        self.assertEqual(out["merged"], "stitched")
        self.assertIn("Deaf from birth.", out["text"])
        self.assertIn("Owes $9,000.", out["text"])

    def test_the_merged_record_counts_both_windows(self):
        with mock.patch.object(chat_brief.subprocess, "run", self.stub()):
            out = chat_brief.merge_briefs(
                [record("[3] a", generation=3), record("[3] b", generation=1)],
                "Anna", now=NOW)
        self.assertEqual(out["messages"], 200)
        self.assertEqual(out["generation"], 4)
        self.assertEqual(out["built_at"], NOW.isoformat())


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = str(Path(self.dir.name) / "briefs.json")
        self.roster = FakeRoster([
            FakeChat("1@lid", "Anna", "Anna Brown"),
            FakeChat("2@s.whatsapp.net", "Anna-num", "Anna Brown"),
            FakeChat("g@g.us", "Guelph"),
        ])
        self.groups = chat_brief.person_groups(self.roster)

    def write(self, briefs):
        Path(self.path).write_text(json.dumps(briefs))

    def stub(self, answer="[3] Merged."):
        def run(cmd, input=None, **kw):
            return mock.Mock(returncode=0,
                             stdout=json.dumps({"result": answer}))
        return run

    def test_two_identity_memories_become_one_under_the_person(self):
        self.write({"1@lid": record("[3] lid facts."),
                    "2@s.whatsapp.net": record("[3] number facts.")})
        with mock.patch.object(chat_brief.subprocess, "run", self.stub()):
            actions = chat_brief.reconcile(self.groups, path=self.path)
        briefs = chat_brief.load_briefs(self.path)
        self.assertEqual(list(briefs), ["person:anna brown"])
        self.assertEqual(actions[0]["action"], "merged")

    def test_a_lone_memory_is_moved_without_a_model_call(self):
        self.write({"2@s.whatsapp.net": record("[3] number facts.")})
        def boom(*a, **kw):  # a call here would be a bug, not a merge
            raise AssertionError("no model call for a single memory")
        with mock.patch.object(chat_brief.subprocess, "run", boom):
            chat_brief.reconcile(self.groups, path=self.path)
        briefs = chat_brief.load_briefs(self.path)
        self.assertEqual(briefs["person:anna brown"]["text"],
                         "[3] number facts.")

    def test_an_unlinked_chat_is_left_where_it_is(self):
        self.write({"g@g.us": record("[3] group facts.")})
        chat_brief.reconcile(self.groups, path=self.path)
        self.assertEqual(list(chat_brief.load_briefs(self.path)), ["g@g.us"])

    def test_a_settled_roster_costs_nothing(self):
        self.write({"person:anna brown": record("[3] done.")})
        def boom(*a, **kw):
            raise AssertionError("nothing to reconcile, yet it called out")
        with mock.patch.object(chat_brief.subprocess, "run", boom):
            self.assertEqual(chat_brief.reconcile(self.groups, path=self.path), [])

    def test_dry_run_reports_without_touching_the_file(self):
        self.write({"1@lid": record("[3] a"), "2@s.whatsapp.net": record("[3] b")})
        actions = chat_brief.reconcile(self.groups, path=self.path, apply=False)
        self.assertEqual(actions[0]["action"], "merged")
        self.assertEqual(sorted(chat_brief.load_briefs(self.path)),
                         ["1@lid", "2@s.whatsapp.net"])

    def test_an_empty_stray_is_dropped_not_merged(self):
        self.write({"person:anna brown": record("[3] kept."),
                    "1@lid": record("")})
        with mock.patch.object(chat_brief.subprocess, "run", self.stub()):
            chat_brief.reconcile(self.groups, path=self.path)
        briefs = chat_brief.load_briefs(self.path)
        self.assertEqual(list(briefs), ["person:anna brown"])
        self.assertEqual(briefs["person:anna brown"]["text"], "[3] kept.")


if __name__ == "__main__":
    unittest.main()
