"""voipmail_router: the deterministic routes, which spend no model call."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import voipmail_router as vr  # noqa: E402

CFG = {"own_numbers": ["2265550100"], "music_callers": ["CONSERVATORY"],
       "care_people": [], "inreach_numbers": ["4385550199"],
       "self_jid": "self", "family_jid": "family",
       "caller_chats": {"4165550123": "friend@lid"},
       "family_callers": ["4085550100"], "family_words": ["Azat", "Азат"]}


def sms(text, caller="4385550199"):
    return {"cid": "x" * 64, "kind": "sms", "caller": caller,
            "caller_name": "", "text": text, "when": "", "duration": "",
            "audio": None}


class InreachTest(unittest.TestCase):
    def test_plain_message_keeps_words_and_map(self):
        out = vr.inreach_extract("Group Message: Departing inreachlink.com/gAbC (41.17, -123.38) - JOHN DOE")
        self.assertEqual(out, "John Doe (inReach): Departing\nmap: https://inreachlink.com/gAbC")

    def test_two_segments_in_one_mail(self):
        out = vr.inreach_extract("end of one. inreachlink.com/gX (41.1, -123.3) - JOHN DOEGroup Message: start of next")
        self.assertTrue(out.startswith("John Doe (inReach): end of one. / start of next"))

    def test_cut_coordinates_are_dropped(self):
        out = vr.inreach_extract("4178) - JOHN DOEGroup Message: Going to bed inreachlink.com/gY (41.16, -123.")
        self.assertTrue(out.startswith("John Doe (inReach): Going to bed"))

    def test_garmin_mail(self):
        body = ("Made it to camp. \n\nView the location or send a reply to Required Name:\n"
                "https://inreachlink.com/gQ9\n\nRequired Name sent this message from: Lat 41.1 Lon -123.4\n")
        msg = vr.parse_garmin('"Required Name (via inReach)" <no.reply.inreach@garmin.com>', body)
        self.assertEqual(msg["kind"], "inreach")
        self.assertEqual(msg["text"], "inReach: Made it to camp.\nmap: https://inreachlink.com/gQ9")
        self.assertEqual(vr.classify(msg, {})[0], "inreach")

    def test_sms_and_mail_share_a_key(self):
        sms = vr.inreach_extract("Group Message: Made it to camp. inreachlink.com/gQ9 (41.1, -123.4) - JOHN DOE")
        self.assertEqual(vr.inreach_key(sms), vr.inreach_key("x\nmap: https://inreachlink.com/gQ9"))

    def test_media_notice(self):
        self.assertIn("Garmin Messenger", vr.inreach_extract("You have been sent a photo. Download the Garmin Messenger app to view the photo. messenger.garmin.com/app"))

    def test_ordinary_text_is_not_inreach(self):
        self.assertIsNone(vr.inreach_extract("call me back"))

    def test_routes_to_family_without_a_model(self):
        route, essential = vr.classify(sms("Group Message: Hi inreachlink.com/gZ (1.0, 2.0) - JOHN DOE"), CFG)
        self.assertEqual(route, "inreach")
        self.assertEqual(vr.render(sms(""), route, essential), essential)

    def test_gateway_fragment_without_markers_still_goes(self):
        route, _ = vr.classify(sms("tion: some words"), CFG)
        self.assertEqual(route, "inreach")

    def test_own_number_wins(self):
        self.assertEqual(vr.classify(sms("note", caller="+1 226 555 0100"), CFG)[0], "own")

    def test_caller_chat_goes_to_its_chat(self):
        msg = sms("привет", caller="+1 416-555-0123")
        self.assertEqual(vr.classify(msg, CFG)[0], "chat")
        self.assertEqual(vr.caller_chat(msg, CFG), "friend@lid")

    def test_family_caller_by_number(self):
        msg = sms("hi", caller="+1 408-555-0100")
        self.assertEqual(vr.classify(msg, CFG)[0], "family")

    def test_family_caller_by_name_in_text(self):
        for text in ("Привет, это Азат", "azat here", "передай Азату"):
            msg = sms(text, caller="Anonymous")
            self.assertEqual(vr.classify(msg, CFG)[0], "family", text)

    def test_family_number_read_out_in_text(self):
        for text in ("please call us back at 408-555-0100", "at 555 0100."):
            msg = sms(text, caller="Anonymous")
            self.assertEqual(vr.classify(msg, CFG)[0], "family", text)

    def test_family_word_needs_a_word_start(self):
        self.assertFalse(vr.family_caller(sms("Hazat", caller="1"), CFG))


if __name__ == "__main__":
    unittest.main()
