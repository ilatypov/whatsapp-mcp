"""Tests for finding a conversation that the message mirror cannot see.

The case that prompted these: a chat was searched for by the name on the
owner's phone and not found, because the mirror only holds chats that have
received a message here and names a 1:1 by its number. The phone's own
address book and the lid map sit in the bridge's other database, and both
are needed -- one to match the name, the other to reach the @lid identity
the messages actually arrive on.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.
"""

import sqlite3
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import friend_lookup  # noqa: E402

LID = "900000000000001@lid"
PHONE = "12265550000@s.whatsapp.net"
NOW = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")
LAST_YEAR = (datetime.now(timezone.utc)
             - timedelta(days=400)).strftime("%Y-%m-%d %H:%M:%S+00:00")


class LookupTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)
        messages, contacts = tmp / "messages.db", tmp / "whatsapp.db"

        con = sqlite3.connect(messages)
        con.execute("create table chats (jid text primary key, name text, "
                    "last_message_time text)")
        con.execute("create table messages (id text, chat_jid text, sender text, "
                    "content text, timestamp text, is_from_me int, "
                    "media_type text, filename text)")
        # The live chat: a bare number for a name, which is all the mirror knows.
        con.executemany("insert into chats values (?,?,?)", [
            (LID, "900000000000001", "2026-09-22 16:00:00+00:00"),
            ("120363000000000001@g.us", "Кни Club", "2026-09-01 10:00:00+00:00"),
        ])
        con.executemany(
            "insert into messages (id, chat_jid, sender, content, timestamp, "
            "is_from_me, media_type, filename) values (?,?,?,?,?,?,?,?)", [
                ("m1", LID, "900000000000001", "hi",
                 "2026-09-22 16:00:00+00:00", 0, None, None),
                # What the owner handed over, what they were handed, and one
                # sent long enough ago to have fallen out of "recently".
                ("m2", LID, "", "", NOW, 1, "document", "offer.pdf"),
                ("m3", LID, "900000000000001", "", NOW, 0, "image", "theirs.jpg"),
                ("m4", "120363000000000001@g.us", "", "", LAST_YEAR, 1,
                 "image", "old.jpg"),
            ])
        con.commit()
        con.close()

        con = sqlite3.connect(contacts)
        con.execute("create table whatsmeow_contacts (our_jid text, their_jid text, "
                    "first_name text, full_name text, push_name text, "
                    "business_name text, redacted_phone text)")
        con.execute("create table whatsmeow_lid_map (lid text, pn text)")
        con.executemany("insert into whatsmeow_contacts values (?,?,?,?,?,?,?)", [
            ("me@s.whatsapp.net", PHONE, "", "Corner Books", "Corner Books", None, None),
            ("me@s.whatsapp.net", "380000000001@s.whatsapp.net", "", "Сергій", "", None, None),
        ])
        con.execute("insert into whatsmeow_lid_map values (?,?)",
                    (LID.split("@")[0], PHONE.split("@")[0]))
        con.commit()
        con.close()

        for name, value in (("DB_PATH", str(messages)),
                            ("CONTACTS_DB_PATH", str(contacts))):
            patch = unittest.mock.patch.object(friend_lookup, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_contact_with_no_stored_messages_is_still_found_by_name(self):
        jids = [h["jid"] for h in friend_lookup.search_chats("corner books")]
        self.assertIn(PHONE, jids)

    def test_a_name_search_surfaces_the_lid_chat_the_messages_arrive_on(self):
        hits = {h["jid"]: h for h in friend_lookup.search_chats("Corner")}
        self.assertIn(LID, hits)
        self.assertTrue(hits[LID]["known"])
        self.assertEqual(hits[LID]["name"], "Corner Books")
        self.assertEqual(hits[LID]["other"], PHONE)
        # The chat with history sorts first, ahead of the silent half.
        self.assertEqual([h["jid"] for h in friend_lookup.search_chats("Corner")][0], LID)

    def test_the_half_with_no_history_is_marked_as_having_none(self):
        hits = {h["jid"]: h for h in friend_lookup.search_chats("Corner")}
        self.assertFalse(hits[PHONE]["known"])
        self.assertEqual(hits[PHONE]["last"], "")

    def test_a_cyrillic_name_matches_whatever_its_case(self):
        self.assertTrue(friend_lookup.search_chats("сергій"))
        self.assertTrue(friend_lookup.search_chats("СЕРГІЙ"))
        self.assertTrue(friend_lookup.search_chats("кни club"))

    def test_recent_chats_name_a_bare_number_from_the_address_book(self):
        recent = {h["jid"]: h for h in friend_lookup.recent_chats()}
        self.assertEqual(recent[LID]["name"], "Corner Books")

    def test_both_identities_numbers_count_as_the_persons_phones(self):
        phones = friend_lookup.counterpart_phones(LID)
        self.assertIn("900000000000001", phones)
        self.assertIn("12265550000", phones)

    def test_uploads_list_what_the_owner_sent_and_nothing_else(self):
        got = friend_lookup.recent_uploads()
        # Their photo is theirs, and last year is not "recently".
        self.assertEqual([(u["id"], u["filename"]) for u in got],
                         [("m2", "offer.pdf")])
        self.assertEqual(got[0]["chat_jid"], LID)

    def test_uploads_can_be_asked_for_one_chat(self):
        self.assertEqual(friend_lookup.recent_uploads(jids=[LID])[0]["id"], "m2")
        self.assertEqual(friend_lookup.recent_uploads(jids=["nobody@lid"]), [])

    def test_a_chat_is_named_from_the_address_book_not_its_number(self):
        # The mirror calls this chat by its bare number; the phone knows it
        # as a person, through the other half of the lid pairing.
        self.assertEqual(friend_lookup.display_names([LID]),
                         {LID: "Corner Books"})

    def test_a_missing_contacts_database_is_not_fatal(self):
        with unittest.mock.patch.object(friend_lookup, "CONTACTS_DB_PATH",
                                        "/nonexistent/whatsapp.db"):
            self.assertEqual(friend_lookup.address_book(), {})
            self.assertEqual(friend_lookup.identity_map(), {})
            self.assertTrue(friend_lookup.search_chats("900000"))


if __name__ == "__main__":
    unittest.main()
