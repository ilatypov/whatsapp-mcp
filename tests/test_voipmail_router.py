"""voipmail_router: the deterministic routes, which spend no model call."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import voipmail_router as vr  # noqa: E402

CFG = {"own_numbers": ["2265550100"], "music_callers": ["CONSERVATORY"],
       "care_people": [], "inreach_numbers": ["4385550199"],
       "sms_numbers": ["2265550100"],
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



class SmsPollTest(unittest.TestCase):
    REC = {"id": "114144943", "date": "2026-11-05 13:25:29", "type": "1",
           "did": "2265550100", "contact": "8555550199", "message": "hello",
           "media": []}

    def run_tool(self, returncode=0, stdout="[]", stderr=""):
        done = subprocess.CompletedProcess([], returncode, stdout, stderr)
        return mock.patch.object(vr.subprocess, "run", return_value=done)

    def test_mail_copies_of_texts_are_dropped(self):
        tsv = "\n".join("\t".join([c * 64, "2026-11-05T18:00:00Z", who, subject])
                        for c, who, subject in (
            ("a", "8555550199 <sms@voip.ms>",
             "Message received from number 8555550199 to number 2265550100 [#CAQ]"),
            ("c", "8555550199 <sms@voip.ms>",
             "Message received from number 8555550199 to number 5195550111 [#CAR]"),
            ("b", "Voicemail System <noreply@voipinterface.net>",
             'New voicemail in mailbox 1 from "X" <8555550199>')))
        with self.run_tool(stdout=tsv):
            rows = vr.list_mail(14, CFG["sms_numbers"])
        self.assertEqual(sorted(r["cid"][0] for r in rows), ["b", "c"])

    def test_record_becomes_a_message(self):
        msg = vr.sms_message(dict(self.REC, media=["https://x/a.jpg"]))
        self.assertEqual(msg["cid"], "sms:114144943")
        self.assertEqual(msg["caller"], "8555550199")
        self.assertEqual(msg["when"], "Thu 5 Nov 2026 13:25")
        self.assertEqual(msg["text"], "hello\nhttps://x/a.jpg")
        self.assertIn("SMS from 855-555-0199", vr.render(msg, "self", ""))

    def test_rows_come_oldest_first(self):
        newer = dict(self.REC, id="2", date="2026-11-05 14:00:00")
        with self.run_tool(stdout=json.dumps([newer, self.REC])):
            rows = vr.poll_sms(14, CFG["sms_numbers"])
        self.assertEqual([r["cid"] for r in rows], ["sms:114144943", "sms:2"])

    def test_only_the_configured_numbers_are_relayed(self):
        other = dict(self.REC, id="3", did="5195550111")
        with self.run_tool(stdout=json.dumps([other, self.REC])):
            rows = vr.poll_sms(14, CFG["sms_numbers"])
        self.assertEqual([r["cid"] for r in rows], ["sms:114144943"])

    def test_no_numbers_means_no_poll(self):
        with self.run_tool() as run:
            self.assertEqual(vr.sms_rows(14, set(), dict(CFG, sms_numbers=[]), False), [])
        run.assert_not_called()

    def test_gateway_text_still_routes_as_inreach(self):
        msg = vr.sms_message(dict(self.REC, contact="4385550199",
                                  message="Group Message: Camp inreachlink.com/gAb (41.1, -123.3) - JOHN DOE"))
        route, essential = vr.classify(msg, CFG)
        self.assertEqual(route, "inreach")
        self.assertEqual(vr.inreach_key(essential), "inreach:gAb")

    def test_failure_tells_the_owner_once_then_recovery_rearms(self):
        import wa_watcher_common as common
        seen = set()
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(vr, "STATE", Path(d) / "seen.json"), \
                mock.patch.object(common, "send_reply") as send:
            with self.run_tool(returncode=1, stderr="voipms-sms: getMMS: ip_not_enabled"):
                self.assertEqual(vr.sms_rows(14, seen, CFG, False), [])
                self.assertEqual(vr.sms_rows(14, seen, CFG, False), [])
            send.assert_called_once()
            self.assertIn("ip_not_enabled", send.call_args.args[2])
            with self.run_tool():
                vr.sms_rows(14, seen, CFG, False)
            self.assertNotIn(vr.SMS_FAILING, seen)

    def test_dry_run_tells_nobody(self):
        import wa_watcher_common as common
        with mock.patch.object(common, "send_reply") as send, \
                self.run_tool(returncode=1, stderr="x"):
            vr.sms_rows(14, set(), CFG, True)
        send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
