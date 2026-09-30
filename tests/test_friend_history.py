"""Tests for the transcript the friend watcher puts in front of the model.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

The case that matters here is one human with two WhatsApp identities: they
read an answer sent to their old chat and reply on the new one, so a
transcript built from a single chat shows questions with no antecedent.
"""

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

import friends  # noqa: E402
import friend_ai_watcher as watcher  # noqa: E402


def row(msg_id, ts, text, mine=0, media_type="", filename=""):
    return (msg_id, "3800000" if not mine else "", text, ts, mine,
            media_type, filename)


class LinkedHistoryTests(unittest.TestCase):
    def setUp(self):
        self.roster = friends.Roster(chats={
            "num@s.whatsapp.net": friends.FriendChat(
                "num@s.whatsapp.net", label="Zed-num", person="Zed"),
            "new@lid": friends.FriendChat("new@lid", label="Zed", person="Zed"),
            "stranger@lid": friends.FriendChat("stranger@lid", label="Other"),
        }, path=Path(os.devnull))
        self.store = {
            "num@s.whatsapp.net": [
                row("m1", "2026-09-01 10:00:00+00:00", "sent to the old chat", mine=1),
            ],
            "new@lid": [
                row("m2", "2026-09-01 11:00:00+00:00", "answering it here"),
            ],
            "stranger@lid": [
                row("m3", "2026-09-01 10:30:00+00:00", "nothing to do with Zed"),
            ],
        }
        p = unittest.mock.patch.object(
            watcher, "_fetch_history",
            lambda jid, before, limit: self.store.get(jid, [])[-limit:])
        p.start()
        self.addCleanup(p.stop)

    def pairs(self, jid, limit=10):
        return watcher.fetch_linked_history(
            self.roster, self.roster.chats[jid], "2027-01-01", limit)

    def test_one_person_two_chats_is_one_transcript_in_time_order(self):
        pairs = self.pairs("new@lid")
        self.assertEqual([p[0][0] for p in pairs], ["m1", "m2"])

    def test_an_unlinked_chat_reads_only_itself(self):
        pairs = self.pairs("stranger@lid")
        self.assertEqual([p[0][0] for p in pairs], ["m3"])

    def test_the_merged_stream_keeps_the_newest_within_the_limit(self):
        self.store["num@s.whatsapp.net"].append(
            row("m4", "2026-09-01 12:00:00+00:00", "and again on the old one", mine=1))
        pairs = self.pairs("new@lid", limit=2)
        self.assertEqual([p[0][0] for p in pairs], ["m2", "m4"])

    def test_lines_from_the_other_chat_say_where_they_were_said(self):
        text = watcher.format_history(self.roster,
                                      self.roster.chats["new@lid"],
                                      self.pairs("new@lid"))
        lines = text.splitlines()
        self.assertIn("(in the Zed-num chat)", lines[0])
        # The chat being answered is not annotated -- that would be noise on
        # every line of the ordinary single-chat case.
        self.assertNotIn("(in the", lines[1])

    def test_a_lone_chat_transcript_is_unannotated(self):
        text = watcher.format_history(self.roster,
                                      self.roster.chats["stranger@lid"],
                                      self.pairs("stranger@lid"))
        self.assertNotIn("(in the", text)

    def test_media_is_downloaded_from_the_chat_it_was_sent_in(self):
        self.store["num@s.whatsapp.net"].append(
            row("m5", "2026-09-01 12:00:00+00:00", "here it is",
                media_type="document", filename="claim.pdf"))
        asked = []

        def fake_download(msg_id, jid):
            asked.append((msg_id, jid))
            return {"success": True, "path": "/tmp/claim.pdf"}

        with unittest.mock.patch.object(watcher, "download_media", fake_download), \
             unittest.mock.patch.object(watcher, "describe_media",
                                        lambda *a, **k: "a claim form"):
            note = watcher.maybe_fetch_referenced_media(
                self.roster.chats["new@lid"],
                "what was in that document you sent?",
                self.pairs("new@lid"))
        self.assertEqual(asked, [("m5", "num@s.whatsapp.net")])
        self.assertIn("a claim form", note)


if __name__ == "__main__":
    unittest.main()
