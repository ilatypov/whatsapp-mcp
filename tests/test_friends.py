"""Tests for friends.py -- the friend roster, the language tags, and the
rule that keeps autopilot out of group chats.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

Nothing here reads the real friends.json: every test builds its own roster
in a temporary directory, so a test never depends on who this machine
happens to be talking to.
"""

import io
import json
import sys
import tempfile
import unittest
import unittest.mock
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


class GrantsPersonaGroupAutoTests(unittest.TestCase):
    """The three fields this landing adds to a roster chat -- grants,
    persona, group_auto. None of them change what the watcher does; what is
    pinned here is that an absent field reads back as today's value, a
    present and valid one round-trips, and a bad one is refused at load
    time in favour of that same safe default -- one field at a time, never
    the whole roster."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_absent_fields_are_exactly_todays_defaults(self):
        path = write_roster(self.tmp, {"chats": {"a@lid": {"label": "A"}}})
        chat = friends.load_roster(path).chats["a@lid"]
        self.assertEqual(chat.grants, [])
        self.assertEqual(chat.persona, "")
        self.assertIs(chat.group_auto, False)

    def test_valid_values_round_trip(self):
        path = write_roster(self.tmp, {"chats": {"a@lid": {
            "label": "A", "grants": ["calendar", "attach"],
            "persona": "fam", "group_auto": True}}})
        chat = friends.load_roster(path).chats["a@lid"]
        self.assertEqual(chat.grants, ["calendar", "attach"])
        self.assertEqual(chat.persona, "fam")
        self.assertIs(chat.group_auto, True)

    def test_a_non_list_grants_falls_back_and_logs(self):
        path = write_roster(self.tmp, {"chats": {
            "a@lid": {"label": "A", "grants": "calendar"}}})
        with unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            chat = friends.load_roster(path).chats["a@lid"]
        self.assertEqual(chat.grants, [])
        self.assertIn("a@lid", err.getvalue())
        self.assertIn("grants", err.getvalue())

    def test_an_unknown_grant_name_falls_back_and_logs(self):
        path = write_roster(self.tmp, {"chats": {
            "a@lid": {"label": "A", "grants": ["calendar", "nonsense"]}}})
        with unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            chat = friends.load_roster(path).chats["a@lid"]
        # The whole field falls back, not just the bad entry -- a chat
        # never ends up with a grant list nobody actually wrote.
        self.assertEqual(chat.grants, [])
        self.assertIn("nonsense", err.getvalue())

    def test_attach_alone_is_a_valid_grants_list(self):
        # "attach" grants no tool, but it is a real capability -- it must
        # not be treated as an unknown name and refused.
        path = write_roster(self.tmp, {"chats": {
            "a@lid": {"label": "A", "grants": ["attach"]}}})
        chat = friends.load_roster(path).chats["a@lid"]
        self.assertEqual(chat.grants, ["attach"])

    def test_a_slash_in_persona_falls_back_and_logs(self):
        path = write_roster(self.tmp, {"chats": {
            "a@lid": {"label": "A", "persona": "../etc/passwd"}}})
        with unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            chat = friends.load_roster(path).chats["a@lid"]
        self.assertEqual(chat.persona, "")
        self.assertIn("a@lid", err.getvalue())

    def test_a_dot_in_persona_falls_back(self):
        path = write_roster(self.tmp, {"chats": {
            "a@lid": {"label": "A", "persona": "fam.md"}}})
        with unittest.mock.patch("sys.stderr", new_callable=io.StringIO):
            chat = friends.load_roster(path).chats["a@lid"]
        self.assertEqual(chat.persona, "")

    def test_a_bare_slug_persona_is_kept(self):
        path = write_roster(self.tmp, {"chats": {
            "a@lid": {"label": "A", "persona": "family-chat_2"}}})
        chat = friends.load_roster(path).chats["a@lid"]
        self.assertEqual(chat.persona, "family-chat_2")

    def test_a_non_bool_group_auto_falls_back_and_logs(self):
        for bad in ("yes", 1, "true"):
            path = write_roster(self.tmp, {"chats": {
                "a@lid": {"label": "A", "group_auto": bad}}})
            with unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                chat = friends.load_roster(path).chats["a@lid"]
            self.assertIs(chat.group_auto, False, bad)
            self.assertIn("a@lid", err.getvalue())

    def test_group_auto_plus_auto_mode_is_the_one_room_exception(self):
        path = write_roster(self.tmp, {"chats": {
            "g@g.us": {"label": "Fam", "kind": "group", "mode": "auto",
                       "group_auto": True}}})
        chat = friends.load_roster(path).chats["g@g.us"]
        self.assertTrue(chat.group_auto)
        self.assertTrue(chat.may_autopilot)

    def test_group_auto_alone_answers_nothing(self):
        # The flag is a standing permission, not a mode: a room granted it
        # and left on draft still only ever queues.
        for mode in ("draft", "off"):
            chat = friends.FriendChat("g@g.us", kind="group", mode=mode,
                                      group_auto=True)
            self.assertFalse(chat.may_autopilot, mode)

    def test_auto_mode_alone_still_refuses_a_room(self):
        chat = friends.FriendChat("g@g.us", kind="group", mode="auto")
        self.assertFalse(chat.may_autopilot)

    def test_group_auto_does_not_reach_a_dm(self):
        # Nothing about the flag should change a 1:1, in either direction.
        for flag in (True, False):
            self.assertTrue(friends.FriendChat(
                "a@lid", kind="dm", mode="auto", group_auto=flag).may_autopilot)
            self.assertFalse(friends.FriendChat(
                "a@lid", kind="dm", mode="draft", group_auto=flag).may_autopilot)

    def test_the_flag_survives_a_roster_rewrite(self):
        # bin/wadraft rewrites the whole file on any edit, so a hand-granted
        # flag has to come back out of to_json -- losing it silently would
        # turn the family group off at the next `wadraft lang`.
        path = write_roster(self.tmp, {"chats": {
            "g@g.us": {"label": "Fam", "kind": "group", "mode": "auto",
                       "group_auto": True}}})
        roster = friends.load_roster(path)
        roster.save()
        again = friends.load_roster(path).chats["g@g.us"]
        self.assertTrue(again.group_auto)
        self.assertTrue(again.may_autopilot)

    def test_one_bad_chat_does_not_take_down_the_roster(self):
        path = write_roster(self.tmp, {"chats": {
            "a@lid": {"label": "A", "grants": "oops"},
            "b@lid": {"label": "B", "grants": ["mail"]}}})
        with unittest.mock.patch("sys.stderr", new_callable=io.StringIO):
            roster = friends.load_roster(path)
        self.assertEqual(roster.chats["a@lid"].grants, [])
        self.assertEqual(roster.chats["b@lid"].grants, ["mail"])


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
