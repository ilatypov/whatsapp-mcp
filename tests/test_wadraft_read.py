"""Tests for `wadraft read`, the self-chat's way into a watched conversation.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

These go through a real sqlite file rather than a stubbed fetch, because the
bug this command had was in SQL and not in Python: `timestamp` is declared
TIMESTAMP, which gives the column numeric affinity, so an upper bound that
looks like a number is cast to one and compares below every stored text
timestamp -- a silent empty transcript rather than an error.
"""

import io
import os
import sqlite3
import sys
import unittest
import unittest.mock
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import friends  # noqa: E402
import wa_watcher_common  # noqa: E402

# bin/wadraft has no .py suffix, so it is loaded by path rather than imported.
_path = ROOT / "bin" / "wadraft"
_spec = spec_from_file_location(
    "wadraft", _path, loader=SourceFileLoader("wadraft", str(_path)))
wadraft = module_from_spec(_spec)
_spec.loader.exec_module(wadraft)


def stamp(days_ago):
    return (datetime.now(timezone.utc)
            - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S+00:00")


class ReadTests(unittest.TestCase):
    def setUp(self):
        self.db = Path(os.environ.get("TMPDIR", "/tmp")) / f"wadraft-read-{os.getpid()}.db"
        con = sqlite3.connect(self.db)
        con.execute("create table messages (id TEXT, chat_jid TEXT, sender TEXT, "
                    "content TEXT, timestamp TIMESTAMP, is_from_me BOOLEAN, "
                    "media_type TEXT, filename TEXT)")
        con.executemany(
            "insert into messages values (?,?,?,?,?,?,?,?)",
            [("m1", "num@s.whatsapp.net", "3800", "old chat, long ago", stamp(40), 0, "", ""),
             ("m2", "num@s.whatsapp.net", "", "my answer there", stamp(3), 1, "", ""),
             ("m3", "new@lid", "3801", "and she replied here", stamp(2), 0, "", ""),
             ("m4", "stranger@lid", "3802", "nothing to do with Zed", stamp(1), 0, "", "")],
        )
        con.commit()
        con.close()
        self.addCleanup(self.db.unlink)
        p = unittest.mock.patch.object(wa_watcher_common, "DB_PATH", str(self.db))
        p.start()
        self.addCleanup(p.stop)
        self.roster = friends.Roster(chats={
            "num@s.whatsapp.net": friends.FriendChat(
                "num@s.whatsapp.net", label="Zed-num", person="Zed"),
            "new@lid": friends.FriendChat("new@lid", label="Zed", person="Zed"),
            "stranger@lid": friends.FriendChat("stranger@lid", label="Other"),
        }, path=Path(os.devnull))

    def read(self, target, limit=30, days=None, since=""):
        args = unittest.mock.Mock(target=target, limit=limit, days=days,
                                  since=since)
        out = io.StringIO()
        with redirect_stdout(out):
            wadraft.cmd_read(args, self.roster)
        return out.getvalue()

    def test_reads_the_chat_rather_than_an_empty_transcript(self):
        # The affinity trap: a bound that is not date-shaped returns nothing.
        out = self.read("Zed")
        self.assertIn("and she replied here", out)
        self.assertNotIn("no earlier history available", out)

    def test_linked_identities_arrive_as_one_thread(self):
        out = self.read("Zed")
        self.assertIn("my answer there", out)
        self.assertIn("(in the Zed-num chat)", out)
        self.assertIn("merged with Zed-num", out)
        self.assertNotIn("nothing to do with Zed", out)

    def test_days_narrows_the_window(self):
        out = self.read("Zed", days=7)
        self.assertIn("my answer there", out)
        self.assertNotIn("old chat, long ago", out)

    def test_a_window_is_the_window_and_not_a_count_of_messages(self):
        # Asked for everything since a watermark and given -n 2: the two are
        # printed, but the line says how many there are, where before the
        # other two were simply never fetched and nothing said so.
        out = self.read("Zed", limit=2, since=stamp(50))
        self.assertIn("since", out)
        self.assertIn("3 in the window", out)
        self.assertIn("-n 3", out)
        self.assertIn("and she replied here", out)

    def test_nothing_is_added_when_the_count_already_covers_it(self):
        out = self.read("Zed", since=stamp(50))
        self.assertNotIn("in the window", out)

    def test_unlinked_chat_has_no_merge_note(self):
        out = self.read("Other")
        self.assertIn("nothing to do with Zed", out)
        self.assertNotIn("merged with", out)


if __name__ == "__main__":
    unittest.main()
