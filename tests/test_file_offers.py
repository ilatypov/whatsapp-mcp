"""Tests for the offer list -- files an agent made and proposed.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

The rule being pinned: a watcher writing into somebody else's chat records a
file and sends the text without it, so no file reaches a friend unless the
owner releases it with a wadraft command. Offers are an allowlist for that
second step, not a log of files received -- that record is messages.db, and
bin/waref reads it (tests/test_waref.py).
"""

import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import file_offers  # noqa: E402


class ParseCase(unittest.TestCase):
    def test_a_file_line_is_read_off_its_own_line(self):
        self.assertEqual(
            file_offers.parse("here it is\nFILE: /tmp/q3.pdf  (agent:vz, q3.pdf)"),
            [("/tmp/q3.pdf", "agent:vz, q3.pdf")])

    def test_a_bare_path_needs_no_parenthesis(self):
        self.assertEqual(file_offers.parse("FILE: /tmp/a.png"), [("/tmp/a.png", "")])

    def test_a_relative_path_is_not_an_offer(self):
        # Almost always the model naming a file mid-sentence, and nothing
        # downstream could resolve it anyway.
        self.assertEqual(file_offers.parse("FILE: out/chart.png"), [])

    def test_a_path_mentioned_in_prose_is_not_an_offer(self):
        self.assertEqual(file_offers.parse("I wrote it to /tmp/q3.pdf today"), [])

    def test_the_line_comes_out_of_what_a_person_reads(self):
        text = "Here is the chart.\n\nFILE: /tmp/q3.pdf  (agent:vz)\n\nTell me."
        self.assertEqual(file_offers.strip(text), "Here is the chart.\n\nTell me.")

    def test_stripping_leaves_an_answer_without_offers_alone(self):
        self.assertEqual(file_offers.strip("just words"), "just words")


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Path(self.tmp.name) / "file_offers.json"
        self.file = Path(self.tmp.name) / "q3.pdf"
        self.file.write_bytes(b"pdf")
        patch = unittest.mock.patch.object(
            file_offers, "offers_path", lambda: self.store)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_an_offer_gets_a_handle_and_keeps_the_path(self):
        rec = file_offers.offer(str(self.file), "chat:Anna", "a@lid", "Anna", "the chart")
        self.assertEqual(rec["id"], "f1")
        self.assertEqual(rec["path"], str(self.file))
        self.assertEqual(rec["name"], "q3.pdf")
        self.assertEqual(rec["status"], file_offers.OFFERED)
        self.assertEqual(rec["origin_label"], "Anna")

    def test_offering_the_same_file_twice_refreshes_one_record(self):
        file_offers.offer(str(self.file), "chat:Anna", "a@lid", "Anna")
        again = file_offers.offer(str(self.file), "chat:Anna", "a@lid", "Anna", "now with a note")
        self.assertEqual(again["id"], "f1")
        self.assertEqual(len(file_offers.load()), 1)
        self.assertEqual(again["note"], "now with a note")

    def test_the_same_file_from_another_chat_is_a_separate_offer(self):
        file_offers.offer(str(self.file), "chat:Anna", "a@lid", "Anna")
        other = file_offers.offer(str(self.file), "chat:Bob", "v@lid", "Bob")
        self.assertEqual(other["id"], "f2")

    def test_find_takes_a_handle_a_name_or_a_path(self):
        rec = file_offers.offer(str(self.file), "chat:Anna", "a@lid", "Anna")
        for key in (rec["id"], "q3.pdf", str(self.file), "q3"):
            self.assertEqual(file_offers.find(key)["id"], rec["id"], key)

    def test_find_comes_back_empty_for_something_never_offered(self):
        self.assertIsNone(file_offers.find("nothing.pdf"))

    def test_releasing_an_offer_records_where_it_went(self):
        rec = file_offers.offer(str(self.file), "chat:Anna", "a@lid", "Anna")
        file_offers.mark_sent(rec["id"], "Anna")
        after = file_offers.get(rec["id"])
        self.assertEqual(after["status"], file_offers.SENT)
        self.assertEqual(after["sent_to"], "Anna")

    def test_recording_an_answer_writes_the_offer_and_cleans_the_text(self):
        text = f"Here you go.\nFILE: {self.file}  (a chart of the case)"
        clean, records, refused = file_offers.record_offers(
            text, "chat:Anna", "a@lid", "Anna")
        self.assertEqual(refused, [])
        self.assertEqual(clean, "Here you go.")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["note"], "a chart of the case")
        self.assertEqual(file_offers.load()[0]["id"], records[0]["id"])

    def test_an_answer_with_no_offer_is_untouched(self):
        clean, records, _ = file_offers.record_offers("just words", "x", "a@lid")
        self.assertEqual(clean, "just words")
        self.assertEqual(records, [])

    def test_the_list_is_pruned_rather_than_growing_forever(self):
        with unittest.mock.patch.object(file_offers, "KEEP", 3):
            for i in range(5):
                file_offers.offer(f"/tmp/f{i}.pdf", "chat:A", "a@lid")
        kept = [r["name"] for r in file_offers.load()]
        self.assertEqual(kept, ["f2.pdf", "f3.pdf", "f4.pdf"])


class WatcherCase(unittest.TestCase):
    """The friend watcher turns a file into an offer instead of sending it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Path(self.tmp.name) / "file_offers.json"
        patch = unittest.mock.patch.object(
            file_offers, "offers_path", lambda: self.store)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_an_attach_line_from_a_friend_chat_becomes_an_offer(self):
        import wa_watcher_common
        made = Path(self.tmp.name) / "chart.png"
        made.write_bytes(b"png")
        reply = f"Here is the chart.\nATTACH: {made}"
        path, gif, text = wa_watcher_common.extract_attachment(
            reply, lambda *a, **k: None)
        self.assertEqual(path, str(made))
        # What the watcher does with it: record, then send the text alone.
        rec = file_offers.offer(path, "chat:Anna", "a@lid", "Anna")
        path, gif = None, False
        self.assertEqual(text, "Here is the chart.")
        self.assertIsNone(path)
        self.assertEqual(file_offers.get(rec["id"])["status"], file_offers.OFFERED)

    def test_every_attach_line_comes_out_of_the_text(self):
        # Serhii, 2026-10-21: the second of two ATTACH: lines went to him as
        # text, path and all, because only the first was taken out.
        import wa_watcher_common
        one = Path(self.tmp.name) / "form1.jpg"
        two = Path(self.tmp.name) / "form2.jpg"
        one.write_bytes(b"jpg")
        two.write_bytes(b"jpg")
        reply = (f"1. Tap Country.\n2. Scroll down.\n\nATTACH: {one}\n"
                 f"ATTACH: {two}\nATTACH: {one}\nATTACH: /nowhere/x.jpg")
        found, text = wa_watcher_common.extract_attachments(reply, lambda *a: None)
        self.assertEqual(found, [(str(one), False), (str(two), False)])
        self.assertEqual(text, "1. Tap Country.\n2. Scroll down.")
        path, gif, text = wa_watcher_common.extract_attachment(reply, lambda *a: None)
        self.assertEqual(path, str(one))
        self.assertNotIn("ATTACH", text)


if __name__ == "__main__":
    unittest.main()
