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
        self.assertIn("AI (you): " + watcher.REPLY_PREFIX + "at seven", out)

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


if __name__ == "__main__":
    unittest.main()
