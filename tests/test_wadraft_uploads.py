"""Tests for listing the owner's own WhatsApp uploads as offers.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root, or this file on its own.

A file the owner sent from their phone is the likeliest thing to want in a
second chat, so it is offered back beside the files the agents made, under
handles of its own. What is pinned here: the handles are numbered over
everything sent rather than over whatever slice is being shown, so narrowing
the list to one chat does not renumber it; an upload is not in the offer
register and so is never marked sent there; and attaching one goes through
waref, because the file is on WhatsApp's servers and not on this disk.
"""

import io
import sys
import unittest
import unittest.mock
from argparse import Namespace
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import friends  # noqa: E402

_path = ROOT / "bin" / "wadraft"
_spec = spec_from_file_location(
    "wadraft", _path, loader=SourceFileLoader("wadraft", str(_path)))
wadraft = module_from_spec(_spec)
_spec.loader.exec_module(wadraft)


def hours_ago(n):
    return (datetime.now(timezone.utc)
            - timedelta(hours=n)).strftime("%Y-%m-%d %H:%M:%S+00:00")


UPLOADS = [
    {"id": "A1", "chat_jid": "anna@lid", "ts": hours_ago(1),
     "media_type": "document", "filename": "offer-letter.pdf"},
    {"id": "A2", "chat_jid": "group@g.us", "ts": hours_ago(5),
     "media_type": "image", "filename": "image_20260924_033015.jpg"},
    {"id": "A3", "chat_jid": "anna@lid", "ts": hours_ago(50),
     "media_type": "document", "filename": "a-rather-long-summary-name.pdf"},
]
NAMES = {"anna@lid": "Anna", "group@g.us": "mamma, papà e altri"}


def roster_with_anna():
    roster = friends.Roster(chats={}, people={})
    roster.chats["anna@lid"] = friends.FriendChat(
        jid="anna@lid", label="Anna", kind="dm")
    return roster


class UploadOffersCase(unittest.TestCase):
    def setUp(self):
        self.patches = [
            unittest.mock.patch.object(wadraft.friend_lookup, "recent_uploads",
                                       return_value=UPLOADS),
            unittest.mock.patch.object(wadraft.friend_lookup, "display_names",
                                       return_value=NAMES),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_handles_run_newest_first_and_name_the_chat_it_went_to(self):
        recs = wadraft.upload_offers()
        self.assertEqual([r["id"] for r in recs], ["u1", "u2", "u3"])
        self.assertEqual(recs[0]["name"], "offer-letter.pdf")
        self.assertEqual(recs[1]["origin_label"], "mamma, papà e altri")

    def test_narrowing_to_one_chat_keeps_the_numbering(self):
        # u3 has to mean the same file whether or not the group's upload is
        # being shown -- a handle read off a narrowed list is still typed
        # into an attach that knows nothing about the narrowing.
        recs = wadraft.upload_offers("anna@lid")
        self.assertEqual([r["id"] for r in recs], ["u1", "u3"])

    def test_an_upload_carries_a_reference_not_a_path(self):
        rec = wadraft.upload_offers()[0]
        self.assertEqual(rec["ref"], "wa:anna@lid/A1")
        self.assertNotIn("path", rec)
        self.assertTrue(rec["upload"])

    def test_listed_lines_stay_narrow_and_keep_the_extension(self):
        lines = wadraft.offer_lines(wadraft.upload_offers()[2])
        self.assertTrue(lines[0].endswith(".pdf"), lines[0])
        for line in lines:
            self.assertLessEqual(len(line), 40, line)

    def test_a_reference_is_not_reported_as_gone_from_disk(self):
        # offer_lines warns when an agent's file has been cleaned up; an
        # upload has no local path to miss in the first place.
        lines = wadraft.offer_lines(wadraft.upload_offers()[0])
        self.assertNotIn("  (gone from disk)", lines)


class OffersListingCase(unittest.TestCase):
    def setUp(self):
        self.patches = [
            unittest.mock.patch.object(wadraft.friend_lookup, "recent_uploads",
                                       return_value=UPLOADS),
            unittest.mock.patch.object(wadraft.friend_lookup, "display_names",
                                       return_value=NAMES),
            unittest.mock.patch.object(wadraft.file_offers, "load",
                                       return_value=[]),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def run_offers(self, **flags):
        args = Namespace(**{"target": None, "lane": None, "last": False,
                            "all": False, "limit": 20, "uploads": 5, **flags})
        out = io.StringIO()
        with redirect_stdout(out):
            wadraft.cmd_offers(args, roster_with_anna())
        return out.getvalue()

    def test_uploads_are_listed_when_no_agent_has_offered_anything(self):
        said = self.run_offers()
        self.assertIn("you sent:", said)
        self.assertIn("u1  offer-letter.pdf", said)
        self.assertIn("attach: wadraft attach d7 u1", said)

    def test_a_named_chat_narrows_the_list_to_that_chat(self):
        said = self.run_offers(target="Anna")
        self.assertIn("you sent to Anna:", said)
        self.assertIn("u3", said)
        self.assertNotIn("u2", said)

    def test_uploads_zero_asks_for_nothing(self):
        said = self.run_offers(uploads=0)
        self.assertNotIn("u1", said)
        self.assertIn("No files offered", said)

    def test_a_lane_is_asked_only_about_what_it_made(self):
        lane = unittest.mock.Mock(prefix="vz")
        with unittest.mock.patch.object(wadraft.lanes, "load_lanes",
                                        return_value={"vz": lane}):
            said = self.run_offers(target="vz")
        self.assertNotIn("you sent", said)
        self.assertIn("No files offered from vz", said)


class AttachingAnUploadCase(unittest.TestCase):
    def setUp(self):
        self.patches = [
            unittest.mock.patch.object(wadraft.friend_lookup, "recent_uploads",
                                       return_value=UPLOADS),
            unittest.mock.patch.object(wadraft.friend_lookup, "display_names",
                                       return_value=NAMES),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_a_handle_is_fetched_back_through_waref(self):
        with unittest.mock.patch.object(wadraft, "waref_path",
                                        return_value="/tmp/shot.jpg") as get:
            path, rec = wadraft.resolve_attachment("u2")
        get.assert_called_once_with("wa:group@g.us/A2")
        self.assertEqual(path, "/tmp/shot.jpg")
        self.assertEqual(rec["id"], "u2")

    def test_a_bare_reference_is_taken_as_written(self):
        with unittest.mock.patch.object(wadraft, "waref_path",
                                        return_value="/tmp/x.pdf") as get:
            path, rec = wadraft.resolve_attachment("wa:other@lid/ZZ")
        get.assert_called_once_with("wa:other@lid/ZZ")
        self.assertEqual((path, rec), ("/tmp/x.pdf", None))

    def test_a_handle_past_the_end_says_so_rather_than_sending_something_else(self):
        out = io.StringIO()
        with self.assertRaises(SystemExit), redirect_stdout(out):
            wadraft.resolve_attachment("u9")
        self.assertIn("No upload called u9", out.getvalue())

    def test_the_offer_register_is_never_consulted_for_an_upload(self):
        # Uploads are not in it, and a loose name match there could quietly
        # attach a different file that happens to be called the same thing.
        with unittest.mock.patch.object(wadraft.file_offers, "find") as find, \
             unittest.mock.patch.object(wadraft, "waref_path",
                                        return_value="/tmp/shot.jpg"):
            wadraft.resolve_attachment("u1")
        find.assert_not_called()


if __name__ == "__main__":
    unittest.main()
