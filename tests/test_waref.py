"""Tests for `waref`, the file-reference resolver.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

What is being pinned: a reference resolves to a path without a ledger of its
own -- the message database is the record -- and the three ways a file can be
missing are told apart. Inbound media sits in the store; a file the
owner uploaded from their phone kept its key and is fetched back like any
other; a file this machine sent kept none and falls back to the attachments
directory by name; media WhatsApp has expired is gone, and the answer says
so instead of retrying.
"""

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import unittest.mock
import urllib.error
from contextlib import redirect_stdout
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_path = ROOT / "bin" / "waref"
_spec = spec_from_file_location(
    "waref", _path, loader=SourceFileLoader("waref", str(_path)))
waref = module_from_spec(_spec)
_spec.loader.exec_module(waref)

SCHEMA = """
CREATE TABLE messages (
    id TEXT, chat_jid TEXT, sender TEXT, content TEXT, timestamp TIMESTAMP,
    is_from_me INTEGER, media_type TEXT, filename TEXT, media_key BLOB,
    quoted_message_id TEXT, edited_at TIMESTAMP
)
"""

# The key column is the difference between the two outbound rows: PHONE1 was
# uploaded by the owner and reached this machine as a message, so WhatsApp can
# still be asked for it; OUT1 and OUT2 were sent by the bridge itself.
ROWS = [
    # id, chat, sender, content, ts, from_me, media_type, filename, media_key
    ("IN1", "friend@lid", "friend", "look", "2026-09-23 10:00:00+00:00",
     0, "image", "photo.jpg", b"k"),
    ("IN2", "friend@lid", "friend", "old one", "2026-08-01 10:00:00+00:00",
     0, "image", "gone.jpg", b"k"),
    ("OUT1", "friend@lid", "", "here", "2026-09-23 11:00:00+00:00",
     1, "document", "made.pdf", None),
    ("OUT2", "friend@lid", "", "here", "2026-09-23 11:30:00+00:00",
     1, "document", "vanished.pdf", None),
    ("PHONE1", "friend@lid", "", "from the phone",
     "2026-09-23 11:45:00+00:00", 1, "image", "shot.jpg", b"k"),
    ("TEXT1", "friend@lid", "friend", "just words", "2026-09-23 12:00:00+00:00",
     0, "", "", None),
    ("DUP", "a@lid", "a", "x", "2026-09-23 12:00:00+00:00", 0, "image",
     "d.jpg", b"k"),
    ("DUP", "b@lid", "b", "x", "2026-09-23 12:00:00+00:00", 0, "image",
     "d.jpg", b"k"),
]


class WarefCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        store = root / "whatsapp-bridge" / "store"
        (store / "friend@lid").mkdir(parents=True)
        attachments = root / "attachments"
        attachments.mkdir()

        db = store / "messages.db"
        con = sqlite3.connect(db)
        con.execute(SCHEMA)
        con.executemany(
            "INSERT INTO messages (id, chat_jid, sender, content, timestamp, "
            "is_from_me, media_type, filename, media_key) "
            "VALUES (?,?,?,?,?,?,?,?,?)", ROWS)
        con.commit()
        con.close()

        # One inbound file already downloaded, one outbound file still sitting
        # where it was made. Everything else is deliberately absent.
        (store / "friend@lid" / "photo.jpg").write_bytes(b"jpeg")
        (attachments / "made.pdf").write_bytes(b"pdf")

        roster = root / "friends.json"
        roster.write_text(json.dumps(
            {"chats": {"friend@lid": {"label": "Friend"}}, "people": {}}))

        self.patches = [
            unittest.mock.patch.object(waref, "DB_PATH", str(db)),
            unittest.mock.patch.object(waref, "STORE_DIR", str(store)),
            unittest.mock.patch.object(waref, "ATTACH_DIR", str(attachments)),
            unittest.mock.patch.object(waref, "ROSTER_PATH", str(roster)),
        ]
        for p in self.patches:
            p.start()
        self.root = root
        self.store = store
        self.attachments = attachments

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def run_cli(self, argv):
        out = io.StringIO()
        with redirect_stdout(out):
            waref.main(argv)
        return out.getvalue()

    def expect_exit(self, argv):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            waref.main(argv)
        self.assertEqual(cm.exception.code, 1)
        return out.getvalue()

    def test_downloaded_inbound_file_resolves_to_the_store(self):
        got = self.run_cli(["resolve", "wa:friend@lid/IN1"]).strip()
        self.assertEqual(got, str(self.store / "friend@lid" / "photo.jpg"))

    def test_chat_may_be_omitted_when_the_id_is_unique(self):
        got = self.run_cli(["resolve", "wa:IN1"]).strip()
        self.assertEqual(got, str(self.store / "friend@lid" / "photo.jpg"))

    def test_an_ambiguous_id_asks_for_the_chat_rather_than_guessing(self):
        said = self.expect_exit(["resolve", "wa:DUP"])
        self.assertIn("appears in 2 chats", said)

    def test_a_plain_path_passes_through(self):
        got = self.run_cli(["resolve", str(self.attachments / "made.pdf")]).strip()
        self.assertEqual(got, str(self.attachments / "made.pdf"))

    def test_a_missing_path_is_named(self):
        said = self.expect_exit(["resolve", str(self.root / "nope.txt")])
        self.assertIn("no such file", said)

    def test_media_we_sent_falls_back_to_where_it_was_made(self):
        got = self.run_cli(["resolve", "wa:friend@lid/OUT1"]).strip()
        self.assertEqual(got, str(self.attachments / "made.pdf"))

    def test_a_sent_file_that_is_gone_is_not_downloaded(self):
        with unittest.mock.patch.object(waref, "download") as dl:
            said = self.expect_exit(["resolve", "wa:friend@lid/OUT2"])
        dl.assert_not_called()
        self.assertIn("uploaded by this machine", said)

    def test_a_file_the_owner_uploaded_is_fetched_back(self):
        fetched = str(self.store / "friend@lid" / "shot.jpg")
        with unittest.mock.patch.object(
                waref, "download",
                return_value={"success": True, "path": fetched}) as dl:
            got = self.run_cli(["resolve", "wa:friend@lid/PHONE1"]).strip()
        dl.assert_called_once_with("PHONE1", "friend@lid")
        self.assertEqual(got, fetched)

    def test_an_undownloaded_inbound_file_is_fetched_once(self):
        fetched = str(self.store / "friend@lid" / "gone.jpg")
        with unittest.mock.patch.object(
                waref, "download",
                return_value={"success": True, "path": fetched}) as dl:
            got = self.run_cli(["resolve", "wa:friend@lid/IN2"]).strip()
        dl.assert_called_once_with("IN2", "friend@lid")
        self.assertEqual(got, fetched)

    def test_expired_media_says_it_is_gone(self):
        err = urllib.error.HTTPError(
            "u", 500, "err", {}, io.BytesIO(b'{"message":"403"}'))
        with unittest.mock.patch.object(waref, "download", side_effect=err):
            said = self.expect_exit(["resolve", "wa:friend@lid/IN2"])
        self.assertIn("after a few weeks", said)

    def test_a_text_message_carries_no_file(self):
        said = self.expect_exit(["resolve", "wa:friend@lid/TEXT1"])
        self.assertIn("text only", said)

    def test_an_unknown_id_is_reported(self):
        said = self.expect_exit(["resolve", "wa:NOPE"])
        self.assertIn("no message NOPE", said)

    def test_ref_prints_byline_and_original_name(self):
        line = self.run_cli(
            ["ref", "wa:friend@lid/IN1", "--by", "direct-watcher"]).strip()
        self.assertEqual(
            line, "FILE: wa:friend@lid/IN1  (direct-watcher, photo.jpg)")

    def test_ref_of_a_path_keeps_the_path(self):
        p = str(self.attachments / "made.pdf")
        line = self.run_cli(["ref", p, "--by", "agent:vz"]).strip()
        self.assertEqual(line, f"FILE: {p}  (agent:vz, made.pdf)")

    def test_find_lists_a_ref_per_file_and_names_the_chat(self):
        said = self.run_cli(["find", "--chat", "Friend", "--type", "image"])
        self.assertIn("wa:friend@lid/IN1", said)
        self.assertIn("Friend", said)
        self.assertNotIn("made.pdf", said)

    def test_find_matches_on_filename(self):
        said = self.run_cli(["find", "photo"])
        self.assertIn("wa:friend@lid/IN1", said)
        self.assertNotIn("wa:friend@lid/OUT1", said)

    def test_an_unknown_chat_name_is_refused(self):
        said = self.expect_exit(["find", "--chat", "Nobody"])
        self.assertIn("no chat called Nobody", said)

    def test_show_reads_the_database_rather_than_a_ledger(self):
        said = self.run_cli(["show", "wa:friend@lid/IN1"])
        self.assertIn("photo.jpg", said)
        self.assertIn("Friend", said)
        self.assertIn("2026-09-23 10:00", said)
        self.assertIn("4 bytes", said)


if __name__ == "__main__":
    unittest.main()
