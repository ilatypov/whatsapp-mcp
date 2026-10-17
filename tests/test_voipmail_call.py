"""voipmail_router: voip.ms call transcriptions and quoted voicemail text."""

import os
import sys
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import voipmail_router as v  # noqa: E402

SUBJECT = "Your call transcription from 437-555-0142 to 226-555-0100"
BODY = """Your call transcription
Hello,
This email contains the transcription of the following call:
Date: 01/26/26 16:26:45
Duration: 75 s
Speakers:
1: "JANE Q PUBLIC" <4375550142>
2: 2265550100
Locale: ru-RU
Confidence: 58.0
Transcription
TimeDurationSpeakerPhrase
16:26:454 s2да
16:26:485 s1спасибо всё в автобусе тридцатый
16:26:5112 s1спасибо
16:26:540 s2Пожалуйста.
"""


class CallTest(unittest.TestCase):

    def test_rows_are_split_and_turns_merged(self):
        m = v.parse_call(BODY, SUBJECT)
        self.assertEqual(m["turns"], [
            ("me", "да"),
            ("Jane", "спасибо всё в автобусе тридцатый спасибо"),
            ("me", "Пожалуйста."),
        ])
        self.assertEqual((m["caller"], m["caller_name"], m["duration"]),
                         ("4375550142", "JANE Q PUBLIC", "1:15"))

    def test_a_two_digit_duration_is_not_read_as_the_speaker(self):
        # "16:26:5112 s1" is 12 seconds by speaker 1, not 1 s by speaker 2.
        m = v.parse_call(BODY, SUBJECT)
        self.assertIn("тридцатый спасибо", m["turns"][1][1])

    def test_an_unnamed_caller_is_its_last_digits(self):
        body = BODY.replace('1: "JANE Q PUBLIC" <4375550142>', "1: 4375550142")
        self.assertEqual(v.parse_call(body, SUBJECT)["turns"][1][0], "…0142")

    def test_render_quotes_one_turn_per_line(self):
        m = {"cid": "x", "audio": None, **v.parse_call(BODY, SUBJECT)}
        text = v.render(m, "self", "")
        self.assertTrue(text.startswith("call from JANE Q PUBLIC 437-555-0142"))
        self.assertIn("\n> *me:* да\n> *Jane:* спасибо", text)

    def test_a_voicemail_transcript_is_quoted_line_by_line(self):
        m = {"kind": "voicemail", "caller_name": "", "caller": "5195550100",
             "when": "today", "duration": "0:00:11", "text": "hi there\nbye"}
        self.assertTrue(v.render(m, "self", "").endswith("\n\n> hi there\n> bye"))


if __name__ == "__main__":
    unittest.main()


class LocalTimeTest(unittest.TestCase):
    """Every relayed time reads the same way, in the local zone."""

    def test_sms_header_in_utc_is_converted(self):
        self.assertEqual(v.local_time("Thu, 15 Oct 2026 19:11:47 +0000"),
                         "Thu 15 Oct 2026 15:11")

    def test_voicemail_and_call_times_are_already_local(self):
        self.assertEqual(v.local_time("October 14, 2026 at 10:22:43 AM"),
                         "Wed 14 Oct 2026 10:22")
        self.assertEqual(v.local_time("09/06/26 12:32:05"),
                         "Sun 6 Sep 2026 12:32")

    def test_anything_else_passes_through(self):
        self.assertEqual(v.local_time("today"), "today")


class UntranscribedRelayTest(unittest.TestCase):
    """A relayed recording is whispered only when its mail had no text."""

    def _check(self, relay_text):
        import sqlite3
        import tempfile
        import wa_watcher_common as common
        db = os.path.join(tempfile.mkdtemp(), "m.db")
        conn = sqlite3.connect(db)
        conn.execute("create table messages (id, chat_jid, content)")
        conn.execute("insert into messages values ('q', 'c', ?)", (relay_text,))
        conn.commit()
        conn.close()
        with unittest.mock.patch.object(common, "DB_PATH", db):
            return (common.is_relayed_audio("c", "audio", "q"),
                    common.relay_untranscribed("c", "audio", "q"))

    def test_with_the_services_transcript_it_is_not_whispered(self):
        self.assertEqual(self._check(
            v.wa_common.RELAY_PREFIX
            + "voicemail from 416-555-0100\nmeta\n\n> hello"),
            (True, False))

    def test_without_one_it_is(self):
        # A relay from before the loudspeaker tag still counts as one.
        self.assertEqual(self._check(
            "[voicemail] voicemail from 416-555-0100\n09/06/26 12:32:05, 0:14"),
            (True, True))
