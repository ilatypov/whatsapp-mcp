"""A voice note's words, echoed as it arrives rather than when it is answered.

A voice message reaches the database with empty `content`: whatever Whisper
hears is the only written record of what was said. That is why the transcript
is made in the poll loop and not in the drafting turn -- the turn may be slow,
may be held behind a waiting draft, may run unattended on autopilot, or may
never run at all, and in every one of those cases the words still have to
reach the chat the note was spoken in.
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

os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "self@s.whatsapp.net")

import drafts  # noqa: E402
import friends  # noqa: E402
import friend_ai_watcher as w  # noqa: E402

SAID = 'это сильно срочно или как'


def voice_row(msg_id="M1", ts="2026-09-21 10:05:00+00:00"):
    # content is empty, which is what a voice note actually looks like here.
    return (msg_id, "", ts, 0, "audio", "note.ogg", None)


class TranscriptTextTests(unittest.TestCase):
    """Unwrapping what describe_media hands back."""

    def test_the_prompt_shaped_transcript_is_unwrapped(self):
        self.assertEqual(w.transcript_text(f'transcript: "{SAID}"'), SAID)

    def test_a_bare_result_is_taken_as_the_words(self):
        self.assertEqual(w.transcript_text(SAID), SAID)

    def test_nothing_heard_is_nothing_reported(self):
        for empty in (None, "", '  ', 'transcript: ""'):
            self.assertIsNone(w.transcript_text(empty))


class EchoTests(unittest.TestCase):
    """echo_transcript: download, transcribe, echo it into the chat itself."""

    def setUp(self):
        self.sent = []
        self.chat = friends.FriendChat("a@lid", label="Anna", kind="dm",
                                       mode="draft", lang="ru")

        def send(jid, prefix, text, **kw):
            self.sent.append((jid, prefix, text, kw))
            return {"message_id": "M"}

        for name, fn in {
            "log": lambda msg: None,
            "_send_reply": send,
            "language_samples": lambda chat, extra=(): list(extra),
            "download_media": lambda mid, jid: {"success": True, "path": "/tmp/a.ogg"},
            "describe_media": lambda *a, **k: f'transcript: "{SAID}"',
            "transcript_already_echoed": lambda jid, mid: False,
            "claim_transcript_echo": lambda jid, mid: True,
        }.items():
            p = unittest.mock.patch.object(w, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def test_the_words_go_back_to_the_chat_they_were_spoken_in(self):
        self.assertEqual(w.echo_transcript(None, self.chat, voice_row()), SAID)
        self.assertEqual(len(self.sent), 1)
        jid, _prefix, text, _kw = self.sent[0]
        self.assertEqual(jid, self.chat.jid)
        self.assertNotEqual(jid, w.NOTIFY_JID)
        self.assertIn(SAID, text)

    def test_it_quotes_the_voice_note_it_transcribes(self):
        # In a chat where several things are being said, the quote is what
        # ties the words to the recording they came out of.
        w.echo_transcript(None, self.chat, voice_row(msg_id="V9"))
        self.assertEqual(self.sent[0][3].get("reply_to_message_id"), "V9")

    def test_it_goes_untagged_but_still_reads_as_ours(self):
        # The words are the speaker's, so no "[ии] " in front of them -- the
        # microphone that opens the echo is what makes the watcher skip it.
        w.echo_transcript(None, self.chat, voice_row())
        prefix, text = self.sent[0][1], self.sent[0][2]
        self.assertEqual(prefix, "")
        self.assertTrue(text.startswith(w.VOICE_MARK))
        self.assertTrue(friends.is_ai_message(text))

    def test_the_owner_s_own_chat_is_untagged_too(self):
        # The direct watcher skips a message that opens with the mark.
        mine = friends.FriendChat(w.NOTIFY_JID, label="me", kind="dm")
        w.echo_transcript(None, mine, voice_row())
        self.assertEqual(self.sent[0][1], "")
        import direct_session_watcher as d
        self.assertTrue(self.sent[0][2].startswith(d.OWN_PREFIXES))

    def test_a_person_s_own_microphone_emoji_is_still_theirs(self):
        self.assertFalse(friends.is_ai_message(w.VOICE_MARK))
        self.assertFalse(friends.is_ai_message(w.VOICE_MARK + " sing it"))

    def test_the_spoken_mark_says_it_was_said_and_not_written(self):
        w.echo_transcript(None, self.chat, voice_row())
        self.assertIn(w.VOICE_MARK, self.sent[0][2])

    def test_an_autopilot_chat_is_echoed_too(self):
        # Its reply went without the owner; the transcript is what shows them
        # both sides. Deliberately unlike the tool notes, which an autopilot
        # chat never sends.
        auto = friends.FriendChat("b@lid", label="Bob", kind="dm", mode="auto",
                                  lang="en")
        self.assertEqual(w.echo_transcript(None, auto, voice_row()), SAID)
        self.assertEqual(self.sent[0][0], "b@lid")

    def test_words_already_under_the_note_are_not_said_twice(self):
        # A redraft rewinds the cursor and the same row is read again; while a
        # chat is handed from one watcher to another, both read it at once.
        with unittest.mock.patch.object(w, "transcript_already_echoed",
                                        lambda jid, mid: True):
            self.assertEqual(w.echo_transcript(None, self.chat, voice_row()),
                             SAID)
        self.assertEqual(self.sent, [])

    def test_a_second_watcher_on_the_chat_loses_the_claim(self):
        # Two watchers transcribe the same note at the same moment and both
        # find the chat still quiet; exactly one gets to say it.
        with unittest.mock.patch.object(w, "claim_transcript_echo",
                                        lambda jid, mid: False):
            self.assertEqual(w.echo_transcript(None, self.chat, voice_row()),
                             SAID)
        self.assertEqual(self.sent, [])

    def test_a_download_that_fails_costs_nothing_and_says_nothing(self):
        with unittest.mock.patch.object(
                w, "download_media",
                lambda *a: {"success": False, "message": "no key"}):
            self.assertEqual(w.echo_transcript(None, self.chat, voice_row()), "")
        self.assertEqual(self.sent, [])

    def test_a_bridge_that_throws_does_not_take_the_poll_down(self):
        with unittest.mock.patch.object(
                w, "download_media", side_effect=RuntimeError("bridge down")):
            self.assertEqual(w.echo_transcript(None, self.chat, voice_row()), "")

    def test_a_failed_echo_still_hands_the_words_back(self):
        # The draft it belongs to is worth more than the echo about it.
        with unittest.mock.patch.object(
                w, "_send_reply", side_effect=RuntimeError("bridge down")):
            self.assertEqual(w.echo_transcript(None, self.chat, voice_row()), SAID)

    def test_the_echo_can_be_turned_off(self):
        with unittest.mock.patch.object(w, "TRANSCRIPTS", False):
            self.assertEqual(w.echo_transcript(None, self.chat, voice_row()), SAID)
        self.assertEqual(self.sent, [])

    def test_a_long_transcript_is_trimmed_rather_than_sent_whole(self):
        with unittest.mock.patch.object(
                w, "describe_media", lambda *a, **k: 'transcript: "' + "да " * 500 + '"'):
            w.echo_transcript(None, self.chat, voice_row())
        self.assertLess(len(self.sent[0][2]), 700)


class PollLoopTests(unittest.TestCase):
    """Where in the loop the transcript is made: before anything else decides."""

    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "drafts.json"
        os.environ["WHATSAPP_DRAFTS_FILE"] = str(self.path)
        self.addCleanup(lambda: os.environ.pop("WHATSAPP_DRAFTS_FILE", None))
        self.rows = [voice_row()]
        self.echoed, self.handled = [], []
        for name, fn in {
            "log": lambda msg: None,
            "save_state": lambda state: None,
            "fetch_new_messages": lambda jid, ts: list(self.rows),
            "message_speaker": lambda *a, **k: "Anna",
            "echo_transcript": lambda roster, chat, row: (
                self.echoed.append(row[0]) or SAID),
            "handle_message": lambda roster, chat, row, cursor, spoken="": (
                self.handled.append((row[0], spoken))),
        }.items():
            p = unittest.mock.patch.object(w, name, fn)
            p.start()
            self.addCleanup(p.stop)
        self.chat = friends.FriendChat("a@lid", label="Anna", kind="dm", mode="draft")
        self.roster = friends.Roster(path=self.path)
        self.roster.chats[self.chat.jid] = self.chat
        self.state = {"chats": {self.chat.jid: {
            "last_timestamp": "2026-09-21 10:00:00+00:00", "attempts": {}}}}

    def poll(self):
        w.poll_chat(self.state, self.roster, self.chat)

    def test_the_turn_that_answers_is_handed_the_words(self):
        self.poll()
        self.assertEqual(self.echoed, ["M1"])
        self.assertEqual(self.handled, [("M1", SAID)])

    def test_a_held_message_is_transcribed_even_though_nobody_answers_it(self):
        # The case that went missing: two of four voice notes arrived behind a
        # waiting draft and were never opened by anything.
        drafts.add(self.chat.jid, "Anna", "да, дома")
        self.poll()
        self.assertEqual(self.echoed, ["M1"])
        self.assertEqual(self.handled, [])
        held = drafts.held(self.chat.jid)
        self.assertEqual(held[0]["excerpt"], SAID)

    def test_a_text_message_is_not_run_through_whisper(self):
        self.rows = [("M2", "ты дома?", "2026-09-21 10:06:00+00:00", 0, None, None, None)]
        self.poll()
        self.assertEqual(self.echoed, [])
        self.assertEqual(self.handled, [("M2", "")])


class DraftNoticeTests(unittest.TestCase):
    """The draft notice says what was said, even when nothing was typed."""

    def setUp(self):
        self.sent = []
        p = unittest.mock.patch.object(
            w, "_send_reply",
            lambda *a, **k: self.sent.append(a) or {"message_id": "M1"})
        p.start()
        self.addCleanup(p.stop)

    def notify(self, trigger):
        w.notify_owner({"id": "d57", "chat_label": "Георгий", "text": "перезвоню",
                        "trigger": trigger}, model="Sonnet 5")
        return self.sent[0][2]

    def test_a_voice_note_is_quoted_as_spoken(self):
        text = self.notify({"excerpt": SAID, "voice": True})
        self.assertIn("they said (voice):", text)
        self.assertIn(SAID, text)

    def test_a_typed_message_reads_as_before(self):
        text = self.notify({"excerpt": "ты дома?"})
        self.assertIn("they said: ты дома?", text)

    def test_a_voice_note_no_longer_arrives_with_the_trigger_blank(self):
        # What d57 and d58 looked like: Whisper had the words, the notice had
        # no line for them at all.
        self.assertNotIn("they said", self.notify({"excerpt": ""}))


if __name__ == "__main__":
    unittest.main()
