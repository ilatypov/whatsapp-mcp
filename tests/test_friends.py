"""Tests for friends.py -- the friend roster, the language tags, and the
rule that keeps autopilot out of group chats.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

Nothing here reads the real friends.json: every test builds its own roster
in a temporary directory, so a test never depends on who this machine
happens to be talking to.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import friends  # noqa: E402


def write_roster(tmp, data):
    path = Path(tmp) / "friends.json"
    path.write_text(json.dumps(data, ensure_ascii=False))
    return path


class LanguageDetectionTests(unittest.TestCase):
    def test_russian(self):
        self.assertEqual(friends.detect_language(["привет, как ты? всё хорошо"]), "ru")

    def test_ukrainian_by_its_own_letters(self):
        self.assertEqual(friends.detect_language(["привіт, як справи? їдемо разом"]), "uk")

    def test_ukrainian_by_vocabulary_without_marker_letters(self):
        # "дякую" shares no letters that Russian lacks, so this only passes
        # via the word list -- which is the case it exists for.
        self.assertEqual(friends.detect_language(["дякую вам за все"]), "uk")

    def test_latin_text_is_english(self):
        self.assertEqual(friends.detect_language(["hey, are you around tonight?"]), "en")

    def test_empty_falls_back_to_the_default(self):
        self.assertEqual(friends.detect_language([]), friends.DEFAULT_LANG)
        self.assertEqual(friends.detect_language(["", None]), friends.DEFAULT_LANG)

    def test_a_stray_cyrillic_word_does_not_flip_an_english_chat(self):
        self.assertEqual(
            friends.detect_language(["see you at the place, привет to your mum"]), "en")

    def test_prefixes_differ_per_language(self):
        self.assertEqual(friends.prefix_for("ru"), "[ии] ")
        self.assertEqual(friends.prefix_for("uk"), "[ші] ")
        self.assertEqual(friends.prefix_for("en"), "[ai] ")
        self.assertEqual(friends.prefix_for("klingon"), "[ai] ")


class AiTagTests(unittest.TestCase):
    """The filter that stops a watcher answering its own -- or another
    watcher's -- reply. It has to recognize every tag, not just its own."""

    def test_recognizes_every_watchers_tag(self):
        for text in ("[ai] hello", "[claude] hello", "[ии] привет",
                     "[ші] привіт", "[IA] ciao", "[KI] hallo",
                     # The tags were upper-case before; replies already sent
                     # with those are still the bot's own.
                     "[ИИ] привет", "[ШІ] привіт"):
            self.assertTrue(friends.is_ai_message(text), text)

    def test_leaves_ordinary_messages_alone(self):
        for text in ("hello", "[not a tag] hi", "ИИ это интересно", "", None,
                     "he said [ai] once"):
            self.assertFalse(friends.is_ai_message(text), repr(text))


class RosterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_missing_file_is_an_empty_roster_not_a_crash(self):
        roster = friends.load_roster(Path(self.tmp) / "nope.json")
        self.assertEqual(roster.chats, {})
        self.assertEqual(roster.active(), [])

    def test_malformed_file_is_an_empty_roster(self):
        path = Path(self.tmp) / "friends.json"
        path.write_text("{not json")
        self.assertEqual(friends.load_roster(path).chats, {})

    def test_round_trips_through_disk(self):
        path = write_roster(self.tmp, {"chats": {
            "a@lid": {"label": "Аня", "kind": "dm", "mode": "auto",
                      "lang": "ru", "aliases": ["anya"], "notes": "uni friend"}}})
        roster = friends.load_roster(path)
        chat = roster.chats["a@lid"]
        self.assertEqual((chat.label, chat.mode, chat.lang), ("Аня", "auto", "ru"))
        chat.mode = "draft"
        roster.save()
        self.assertEqual(friends.load_roster(path).chats["a@lid"].mode, "draft")

    def test_off_chats_are_not_polled(self):
        path = write_roster(self.tmp, {"chats": {
            "a@lid": {"label": "A", "mode": "off"},
            "b@lid": {"label": "B", "mode": "draft"}}})
        self.assertEqual([c.jid for c in friends.load_roster(path).active()], ["b@lid"])

    def test_autopilot_is_refused_for_a_group(self):
        path = write_roster(self.tmp, {"chats": {
            "g@g.us": {"label": "Crew", "kind": "group", "mode": "auto"},
            "a@lid": {"label": "A", "kind": "dm", "mode": "auto"}}})
        roster = friends.load_roster(path)
        self.assertFalse(roster.chats["g@g.us"].may_autopilot)
        self.assertTrue(roster.chats["a@lid"].may_autopilot)

    def test_finds_a_chat_by_label_alias_or_jid(self):
        path = write_roster(self.tmp, {"chats": {
            "a@lid": {"label": "Anna", "aliases": ["аня"]},
            "b@lid": {"label": "Annabel"}}})
        roster = friends.load_roster(path)
        self.assertEqual([c.jid for c in roster.find("аня")], ["a@lid"])
        self.assertEqual([c.jid for c in roster.find("a@lid")], ["a@lid"])
        # An exact label wins outright rather than dragging in the substring
        # match, which is what makes "Anna" usable when "Annabel" exists.
        self.assertEqual([c.jid for c in roster.find("Anna")], ["a@lid"])
        self.assertEqual(sorted(c.jid for c in roster.find("Anna", )), ["a@lid"])
        self.assertEqual(sorted(c.jid for c in roster.find("ann")), ["a@lid", "b@lid"])

    def test_pinned_language_beats_the_text(self):
        chat = friends.FriendChat("a@lid", label="A", lang="uk")
        self.assertEqual(chat.language(["привет как дела, всё хорошо"]), "uk")
        self.assertEqual(chat.prefix(["привет как дела"]), "[ші] ")

    def test_auto_language_reads_the_text(self):
        chat = friends.FriendChat("a@lid", label="A", lang="auto")
        self.assertEqual(chat.language(["привет, как дела? всё хорошо"]), "ru")

    def test_a_chat_with_no_person_stands_alone(self):
        path = write_roster(self.tmp, {"chats": {
            "a@lid": {"label": "A"}, "b@lid": {"label": "B"}}})
        roster = friends.load_roster(path)
        chat = roster.chats["a@lid"]
        self.assertEqual([c.jid for c in roster.identity_chats(chat)], ["a@lid"])

    def test_chats_naming_one_person_are_one_conversation(self):
        path = write_roster(self.tmp, {"chats": {
            "num@s.whatsapp.net": {"label": "Zed-num", "person": "Zed"},
            "lid@lid": {"label": "Zed", "person": "zed"},
            "other@lid": {"label": "Other", "person": "Someone else"}}})
        roster = friends.load_roster(path)
        linked = roster.identity_chats(roster.chats["lid@lid"])
        self.assertEqual([c.jid for c in linked],
                         ["lid@lid", "num@s.whatsapp.net"])
        # Case is not identity: "Zed" and "zed" are the same human.
        self.assertEqual(roster.identity_chats(roster.chats["num@s.whatsapp.net"]),
                         linked)
        self.assertEqual([c.jid for c in roster.identity_chats(roster.chats["other@lid"])],
                         ["other@lid"])

    def test_person_survives_a_save_and_finds_the_chat(self):
        path = write_roster(self.tmp, {"chats": {
            "lid@lid": {"label": "Z2", "person": "Zed"}}})
        roster = friends.load_roster(path)
        roster.save()
        roster = friends.load_roster(path)
        self.assertEqual(roster.chats["lid@lid"].person, "Zed")
        self.assertEqual([c.jid for c in roster.find("Zed")], ["lid@lid"])

    def test_people_match_by_name_alias_and_number(self):
        path = write_roster(self.tmp, {"people": {
            "Anna": {"phones": ["380951525525"], "aliases": ["аня"], "dm": "a@lid"}}})
        roster = friends.load_roster(path)
        self.assertEqual([p.name for p in roster.find_people("аня")], ["Anna"])
        self.assertEqual([p.name for p in roster.find_people("380951525525")], ["Anna"])
        self.assertEqual(roster.find_people("bob"), [])


if __name__ == "__main__":
    unittest.main()


class StripAiTagTest(unittest.TestCase):
    def test_leading_tag_is_dropped(self):
        for text in ("[ai] hello", "[ии] привет", "[claude] hi", "[IA] ciao"):
            self.assertNotIn("[", friends.strip_ai_tag(text))

    def test_untagged_text_is_untouched(self):
        self.assertEqual(friends.strip_ai_tag("[not a tag] hi"), "[not a tag] hi")
        self.assertEqual(friends.strip_ai_tag("hello"), "hello")
        self.assertEqual(friends.strip_ai_tag(""), "")
        self.assertEqual(friends.strip_ai_tag(None), "")

    def test_only_one_tag_is_dropped_per_call(self):
        """A doubled tag already in the store loses one layer, not both -- the
        call sites strip once and then sign once, which nets one tag."""
        self.assertEqual(friends.strip_ai_tag("[ai] [ai] hi"), "[ai] hi")

    def test_a_tag_later_in_the_text_survives(self):
        self.assertEqual(friends.strip_ai_tag("he wrote [ai] once"), "he wrote [ai] once")
