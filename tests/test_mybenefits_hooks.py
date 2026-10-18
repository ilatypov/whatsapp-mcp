"""Tests for the MyBenefits hooks (mybenefits_hooks.py, the asked kinds in
chat_outbox.py, bin/chat-benefits decline, ~/spells/bin/mybenefits.py's
attachments and declaration).

What is pinned: a notification mail triggers exactly one read; each new item
is said exactly once; the monthly paystub question goes once a month, and its
second asking is dropped once the month is reported; a waiting declaration
asks the one-line "were you outside Ontario" question; a yes to the paystubs
builds exactly one submission of only the last 30 days' GigHound stubs, and
other income or no stubs build none; and nothing ever sends for real.

Nothing here reads a real mailbox, MyBenefits, the bridge or the real queue:
the state, outbox, draft queue and log are temp files, the roster is in
memory, and every command goes to a fake.

Plain unittest. Run with:
    python3 -m unittest discover -s tests
"""

import base64
import email.message
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stdout
from datetime import datetime, timezone
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "attachment_tools"))

os.environ.setdefault("WHATSAPP_FRIENDS_LOG",
                      os.path.join(tempfile.gettempdir(), "friend_ai_watcher_test.log"))
os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "test@s.whatsapp.net")

import chat_outbox as ob  # noqa: E402
import drafts  # noqa: E402
import friends  # noqa: E402
import friend_ai_watcher as fw  # noqa: E402
import mybenefits_hooks as hooks  # noqa: E402


def _load(name, path):
    spec = spec_from_file_location(name, str(path), loader=SourceFileLoader(name, str(path)))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


chat_benefits = _load("chat_benefits_hooks", ROOT / "bin" / "chat-benefits")
MYB_PATH = Path(os.path.expanduser(os.environ.get("WHATSAPP_MYBENEFITS")
                                   or "~/spells/bin/mybenefits.py"))

# 10:00 in Toronto on the 2nd and the 8th: daytime, and past the first and
# second reminder days.
NOV2 = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)
NOV8 = datetime(2026, 11, 8, 15, 0, tzinfo=timezone.utc)
NIGHT = datetime(2026, 11, 2, 7, 0, tzinfo=timezone.utc)   # 02:00 in Toronto


def snap(messages=(), letters=(), attest=False, start="2026-10-01", end="2026-10-31"):
    return {"context": {"attestationInd": attest, "startDate": start, "endDate": end,
                        "householdMemberList": [{"memberId": "M1", "name": "Pat Example",
                                                 "attestationStatus": "ATTSTYN0"}]},
            "messages": list(messages), "letters": list(letters), "documents": [],
            "declarations": [], "applications": []}


def staff_message(mid, text="Please call the office."):
    return {"id": mid, "from": "staff-uuid", "attr3": "M1", "sender": "Ms Worker",
            "subject": "Your file", "created": "2026-11-01T12:00:00+00:00", "text": text}


def income_message(month_name, year, created):
    return {"id": 900, "from": "M1", "attr3": "M1", "sender": "client",
            "subject": f"Gig work income for {month_name} {year}", "created": created,
            "attachments": [{"documentType": "Income Information",
                             "id": {"fileName": "GigHound Pay Stub - Job 5 - Pat - "
                                                f"{month_name} 3, {year}_1.pdf"}}]}


def stub_mail(job, work_day):
    msg = email.message.EmailMessage()
    msg["Subject"] = "GigHound Pay Stub Notification"
    msg.set_content("Your pay stub is attached.")
    msg.add_attachment(b"%PDF-1.4 stub " + job.encode(), maintype="application",
                       subtype="pdf",
                       filename=f"GigHound Pay Stub - Job {job} - Pat Example - {work_day}.pdf")
    return msg


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        env = {"MYB_HOOKS_STATE": "state.json", "MYB_HOOKS_TURN_READS": "reads.jsonl",
               "MYB_HOOKS_LOG": "hooks.log", "WHATSAPP_OUTBOX_FILE": "outbox.json",
               "WHATSAPP_OUTBOX_LOG": "outbox.log", "WHATSAPP_DRAFTS_FILE": "drafts.json"}
        p = unittest.mock.patch.dict(os.environ, {k: str(self.tmp / v) for k, v in env.items()})
        p.start()
        self.addCleanup(p.stop)
        # Anything that would reach a real command fails the test instead.
        self.real = []
        p = unittest.mock.patch.object(ob.subprocess, "run", self.no_real_run)
        p.start()
        self.addCleanup(p.stop)
        p = unittest.mock.patch.object(hooks.subprocess, "run", self.no_real_run)
        p.start()
        self.addCleanup(p.stop)
        self.chat = friends.FriendChat("p@lid", label="Pat", person="Pat Example",
                                       mode="auto", lang="ru",
                                       grants=["mailbox:rx", "mybenefits"])
        self.roster = friends.Roster(
            chats={"p@lid": self.chat,
                   "other@lid": friends.FriendChat("other@lid", label="Sam", mode="auto")},
            people={"Pat Example": friends.Person("Pat Example", dm="p@lid")},
            path=Path(os.devnull))
        self.said = []
        self.reads = 0
        self.mail = []
        self.snapshot = snap()
        if self.QUIET_MONTH:
            # October's paystub question already asked twice, so only what
            # the test is about gets said.
            with hooks.locked_state() as state:
                state["asked"] = {"2026-10": {"first": "x", "second": "x"}}
        else:
            # Installed before the month began: its questions are due.
            with hooks.locked_state() as state:
                state["seeded"] = True

    QUIET_MONTH = True

    def no_real_run(self, cmd, **kw):
        self.real.append(cmd)
        raise AssertionError(f"a real command was run: {cmd}")

    def search(self, acct, query):
        self.assertEqual(acct, "rx")
        if query == hooks.NOTIFY_QUERY:
            return [(uid, "Mon, 02 Nov 2026 12:00:00 +0000", "mybenefits@ontario.ca",
                     "MyBenefits – New message available") for uid in self.mail]
        return []

    def take(self):
        self.reads += 1
        return self.snapshot

    def say(self, chat, text, raw):
        self.said.append((text, raw))
        record = drafts.add(chat.jid, chat.label, text)
        drafts.mark_sent(record["id"], "w1")
        return record["id"], True

    def run_at(self, now, **kw):
        return hooks.run_once(self.roster, now=now, search=self.search,
                              take_snapshot=self.take,
                              summarise_fn=lambda person, text: "A note about it.",
                              say_fn=self.say, letter_fn=lambda lid: "", **kw)


class TriggerTests(Case):
    def test_the_account_and_mailbox_come_from_the_grant(self):
        chat, acct = hooks.target(self.roster)
        self.assertEqual((chat.label, acct), ("Pat", "rx"))

    def test_a_notification_mail_triggers_exactly_one_read(self):
        self.run_at(NOV2)                      # seeds; the daily read
        self.assertEqual(self.reads, 1)
        self.run_at(NOV2.replace(minute=15))   # nothing new: no read
        self.assertEqual(self.reads, 1)
        self.mail = [41]
        self.run_at(NOV2.replace(minute=30))
        self.assertEqual(self.reads, 2)
        self.run_at(NOV2.replace(minute=45))   # the same mail again
        self.assertEqual(self.reads, 2)

    def test_a_failed_read_is_retried_on_the_same_mail(self):
        self.run_at(NOV2)
        self.mail = [41]

        def broken():
            raise RuntimeError("kr: strike")
        out = hooks.run_once(self.roster, now=NOV2.replace(minute=30), search=self.search,
                             take_snapshot=broken, say_fn=self.say)
        self.assertTrue(any("read failed" in line for line in out))
        self.run_at(NOV2.replace(minute=45))
        self.assertEqual(self.reads, 2)

    def test_a_turns_read_triggers_a_read_and_is_not_said_again(self):
        self.run_at(NOV2)
        self.snapshot = snap(messages=[staff_message(7)])
        hooks.turn_reads_path().write_text(json.dumps(
            {"ts": NOV2.replace(minute=10).isoformat(), "cmd": "messages"}) + "\n")
        self.run_at(NOV2.replace(minute=15))
        self.assertEqual(self.reads, 2)
        self.assertEqual(self.said, [])

    def test_the_wrapper_notes_a_read(self):
        chat_benefits.note_read("letters")
        rows = hooks.turn_reads(None)
        self.assertEqual([c for _, c in rows], ["letters"])


class ItemTests(Case):
    def test_a_new_item_is_said_once_and_a_repeat_says_nothing(self):
        self.run_at(NOV2)                                  # seeded, nothing said
        self.assertEqual(self.said, [])
        self.snapshot = snap(messages=[staff_message(7)])
        self.mail = [41]
        self.run_at(NOV2.replace(minute=15))
        self.assertEqual(self.said, [("A note about it.", False)])
        self.mail = [41, 42]
        self.run_at(NOV2.replace(minute=30))
        self.assertEqual(len(self.said), 1)

    def test_the_first_read_seeds_rather_than_floods(self):
        self.snapshot = snap(messages=[staff_message(1), staff_message(2)])
        self.run_at(NOV2)
        self.assertEqual(self.said, [])

    def test_the_first_run_does_not_ask_about_a_month_already_under_way(self):
        with hooks.locked_state() as state:
            state["asked"] = {}
        self.run_at(NOV8)
        self.assertEqual(self.said, [])
        self.run_at(NOV8.replace(day=9))
        self.assertEqual(self.said, [])

    def test_their_own_messages_are_not_news(self):
        self.run_at(NOV2)
        self.snapshot = snap(messages=[income_message("October", 2026, "2026-11-01T10:00:00")])
        self.mail = [41]
        self.run_at(NOV2.replace(minute=15))
        self.assertEqual(self.said, [])

    def test_nothing_is_said_at_night(self):
        self.run_at(NOV2)
        self.snapshot = snap(messages=[staff_message(7)])
        self.mail = [41]
        self.run_at(NIGHT.replace(day=3))
        self.assertEqual(self.said, [])
        self.run_at(NOV2.replace(day=3))
        self.assertEqual(len(self.said), 1)


class ReminderTests(Case):
    QUIET_MONTH = False

    def income_asks(self):
        return [t for t, raw in self.said if "GigHound" in t]

    def test_the_paystub_question_goes_once_a_month(self):
        self.run_at(NOV2)
        self.assertEqual(len(self.income_asks()), 1)
        text, raw = self.said[0]
        self.assertTrue(raw)
        self.assertNotIn("\n", text)                 # one short question
        self.run_at(NOV2.replace(hour=18))
        self.assertEqual(len(self.income_asks()), 1)
        [r] = [r for r in ob.load() if r["kind"] == ob.MYB_INCOME]
        self.assertEqual((r["status"], r["month"]), (ob.SHOWN, "2026-10"))

    def test_the_second_asking_waits_for_the_seventh(self):
        self.run_at(NOV2)
        self.run_at(NOV8)
        self.assertEqual(len(self.income_asks()), 2)
        self.run_at(NOV8.replace(hour=18))
        self.assertEqual(len(self.income_asks()), 2)

    def test_the_second_asking_is_dropped_once_the_month_is_reported(self):
        self.run_at(NOV2)
        self.snapshot = snap(messages=[income_message("October", 2026,
                                                      "2026-11-04T10:00:00+00:00")])
        self.run_at(NOV8)
        self.assertEqual(len(self.income_asks()), 1)

    def test_the_absence_question_is_one_line_suggesting_no(self):
        with hooks.locked_state() as state:
            state["asked"] = {"2026-10": {"first": "x", "second": "x"}}
        self.snapshot = snap(attest=True)
        self.run_at(NOV2)
        self.assertEqual(len(self.said), 1)
        absence = [t for t, _ in self.said if "Онтарио" in t]
        self.assertEqual(len(absence), 1)
        self.assertIn("в октябре", absence[0])
        self.assertIn("«Нет»", absence[0])
        [r] = [r for r in ob.load() if r["kind"] == ob.MYB_DECLARE]
        self.assertEqual(r["period_start"], "2026-10-01")

    def test_both_questions_go_as_one_message(self):
        self.snapshot = snap(attest=True)
        self.run_at(NOV2)
        self.assertEqual(len(self.said), 1)
        text = self.said[0][0]
        self.assertTrue(text.startswith("1. "))
        self.assertIn("\n2. ", text)
        self.assertNotIn("ODSP", text)
        self.assertNotIn("10", text)        # no deadline lecture

    def test_a_draft_chat_gets_a_draft_shown_only_when_sent(self):
        self.chat.mode = "draft"

        def say(chat, text, raw):
            self.said.append((text, raw))
            return drafts.add(chat.jid, chat.label, text)["id"], False
        hooks.run_once(self.roster, now=NOV2, search=self.search, take_snapshot=self.take,
                       say_fn=say, summarise_fn=lambda p, t: "x", letter_fn=lambda i: "")
        [r] = [r for r in ob.load() if r["kind"] == ob.MYB_INCOME]
        self.assertEqual(r["status"], ob.PROPOSED)
        self.assertEqual(drafts.get(r["shown_by"])["outbox"], [r["id"]])


class SayTests(Case):
    def test_autopilot_says_through_the_queue_and_a_draft_chat_queues(self):
        calls = []

        def fake(cmd, **kw):
            calls.append(cmd)
            out = ("Queued d9 for Pat -- `wadraft send d9` sends it.\n" if "--draft" in cmd
                   else "Sent to Pat as [AI] -- d9.\nStill waiting in that chat: d3 ...\n")
            return subprocess.CompletedProcess(cmd, 0, out, "")
        self.assertEqual(hooks.say(self.chat, "hi", raw=True, run=fake), ("d9", True))
        self.assertIn("--raw", calls[-1])
        self.assertNotIn("--draft", calls[-1])
        self.chat.mode = "draft"
        self.assertEqual(hooks.say(self.chat, "hi", raw=False, run=fake), ("d9", False))
        self.assertIn("--draft", calls[-1])
        self.assertNotIn("--raw", calls[-1])
        self.assertTrue(all("send" not in c[2:4] for c in calls))


class PaystubTests(Case):
    """The yes: only the last 30 days' GigHound stubs, one submission."""
    QUIET_MONTH = False

    MAILS = {  # uid: (mailed, job, work day)
        10: ("Sat, 26 Sep 2026 06:00:00 +0000", "100", "September 25, 2026"),
        11: ("Fri, 09 Oct 2026 06:00:00 +0000", "101", "October 8, 2026"),
        12: ("Fri, 16 Oct 2026 06:00:00 +0000", "102", "October 15, 2026"),
        13: ("Sun, 01 Nov 2026 06:00:00 +0000", "103", "October 31, 2026"),
    }

    def stub_search(self, acct, query):
        if query == hooks.PAYSTUB_QUERY:
            return [(uid, when, "pay@gighound.com", "GigHound Pay Stub Notification")
                    for uid, (when, _j, _d) in self.MAILS.items()]
        return self.search(acct, query)

    def fetch(self, acct, uid):
        _when, job, day = self.MAILS[uid]
        return stub_mail(job, day)

    def asked(self):
        self.run_at(NOV2)
        [r] = [r for r in ob.load() if r["kind"] == ob.MYB_INCOME]
        return r

    def test_a_yes_builds_one_submission_of_the_last_30_days(self):
        r = ob.confirm(self.asked()["id"], hooks.watch_of(self.chat), "2099-01-01 00:00:00+00:00")
        r = hooks.take_answer(r, self.chat, now=NOV2.replace(hour=16),
                              search=self.stub_search, fetch=self.fetch)
        self.assertEqual(r["subject"], "Gig work income for October 2026")
        self.assertEqual(r["body"], "Attached.")
        self.assertEqual([s["job"] for s in r["stubs"]], ["101", "102", "103"])
        self.assertEqual(len(r["attachments"]), 3)
        cmd = ob.income_command(r, "/tmp/body", execute=False)
        self.assertEqual(cmd[-1], "--dry-run")
        self.assertEqual(cmd[cmd.index("--category") + 1], "income")
        self.assertEqual(sum(1 for c in cmd if c == "--attach"), 3)
        self.assertFalse(any("Job 100" in c for c in cmd))
        self.assertEqual(self.real, [])

    def test_no_stubs_in_the_window_builds_nothing(self):
        r = self.asked()
        with self.assertRaises(hooks.Refused) as cm:
            hooks.take_answer(r, self.chat, now=NOV2, search=self.search, fetch=self.fetch)
        self.assertEqual(cm.exception.line, "no_stubs")
        self.assertEqual(ob.get(r["id"])["status"], ob.DROPPED)

    def test_stubs_overlapping_a_reported_month_build_nothing(self):
        with hooks.locked_state() as state:
            state["reported_jobs"] = ["102"]
        r = self.asked()
        with self.assertRaises(hooks.Refused):
            hooks.take_answer(r, self.chat, now=NOV2, search=self.stub_search,
                              fetch=self.fetch)
        self.assertNotIn("attachments", ob.get(r["id"]))

    def test_more_than_ten_stubs_go_as_one_merged_pdf(self):
        mails = {100 + n: (f"Fri, {n + 5:02d} Oct 2026 06:00:00 +0000", str(500 + n),
                           f"October {n + 4}, 2026") for n in range(11)}
        merged = []

        def merge(paths, out):
            merged.append(list(paths))
            Path(out).write_bytes(b"%PDF merged")
            return out
        with unittest.mock.patch.object(self, "MAILS", mails), \
                unittest.mock.patch.object(hooks, "merge_pdfs", merge):
            fields = hooks.prepare_income({"id": "i000001"}, "rx", hooks.load_state(),
                                          now=NOV2, search=self.stub_search, fetch=self.fetch)
        self.assertTrue(fields["merged"])
        self.assertEqual(len(fields["attachments"]), 1)
        self.assertEqual(len(merged[0]), 11)


class AnswerTests(Case):
    """Through the watcher: their yes, their other income, their No."""
    QUIET_MONTH = False

    def setUp(self):
        super().setUp()
        self.calls = []
        for name, value in (("lane_for", lambda chat: None),
                            ("notify_owner", lambda *a, **k: None),
                            ("notify_offers", lambda *a, **k: None),
                            ("notify_outbox", self.notified),
                            ("record_own_reply", lambda *a, **k: None),
                            ("amend_own_reply", lambda *a, **k: None),
                            ("language_samples", lambda *a, **k: []),
                            ("should_quote", lambda *a, **k: False),
                            ("settle_offers", lambda chat, answer, space: (answer, None, False, [])),
                            ("_send_reply", self.bridge),
                            ("LOG_PATH", str(self.tmp / "watcher.log"))):
            p = unittest.mock.patch.object(fw, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = unittest.mock.patch.object(ob.subprocess, "run", self.fake_mybenefits)
        p.start()
        self.addCleanup(p.stop)
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.space = fw.Workspace(str(self.work))
        self.chat.language = lambda samples=(): "ru"
        self.owner = []

    def notified(self, label, lines, problems=()):
        self.owner += list(lines) + list(problems)

    def bridge(self, jid, prefix, text, **kw):
        self.calls.append(("whatsapp", text))
        return {"message_id": f"w{len(self.calls)}"}

    def fake_mybenefits(self, cmd, **kw):
        self.calls.append(("execute" if "--execute" in cmd else "dry-run", list(cmd)))
        return subprocess.CompletedProcess(cmd, 0, "sent  id: 77\n", "")

    def turn(self, answer="Хорошо."):
        fw.dispatch_answer(None, self.chat, {}, "m1", "Pat", "2099-01-01 00:00:00+00:00",
                           "да", "да", "", answer, "", self.space)
        return drafts.load()[-1]

    def asked(self, attest=False):
        self.snapshot = snap(attest=attest)
        self.run_at(NOV2)
        return {r["kind"]: r for r in ob.load()}

    def test_their_yes_sends_the_stubs_after_the_reply(self):
        rid = self.asked()[ob.MYB_INCOME]["id"]
        ob.write_confirm(str(self.work), rid)
        stubs = PaystubTests.MAILS
        search = lambda acct, q: [(u, w, "pay@gighound.com", "s") for u, (w, _j, _d) in stubs.items()]
        fetch = lambda acct, uid: stub_mail(stubs[uid][1], stubs[uid][2])
        with unittest.mock.patch.object(hooks, "mail_search", search), \
                unittest.mock.patch.object(hooks, "mail_fetch", fetch), \
                unittest.mock.patch.object(hooks, "clock", lambda: NOV2.replace(hour=16)):
            self.turn("Отправляю.")
        kinds = [k for k, _ in self.calls]
        self.assertEqual(kinds, ["whatsapp", "execute"])
        cmd = self.calls[-1][1]
        self.assertIn("Gig work income for October 2026", cmd)
        self.assertEqual(sum(1 for c in cmd if c == "--attach"), 3)
        self.assertEqual(ob.get(rid)["status"], ob.SENT)

    def test_other_income_declined_sends_nothing_and_tells_the_owner(self):
        rid = self.asked()[ob.MYB_INCOME]["id"]
        rc = chat_benefits.decline([rid, "also", "cash", "work"], wd=str(self.work))
        self.assertEqual(rc, 0)
        self.turn("Понял, ничего не отправлено.")
        self.assertEqual([k for k, _ in self.calls], ["whatsapp"])
        self.assertEqual(ob.get(rid)["status"], ob.DROPPED)
        self.assertTrue(any("cash work" in line for line in self.owner))

    def test_no_stubs_tells_them_in_one_line(self):
        rid = self.asked()[ob.MYB_INCOME]["id"]
        ob.write_confirm(str(self.work), rid)
        with unittest.mock.patch.object(hooks, "mail_search", lambda acct, q: []):
            d = self.turn("Отправляю.")
        self.assertIn(hooks.QUESTIONS["ru"]["no_stubs"], d["text"])
        self.assertEqual([k for k, _ in self.calls], ["whatsapp"])

    def test_their_no_answers_the_declaration_after_the_reply(self):
        rid = self.asked(attest=True)[ob.MYB_DECLARE]["id"]
        ob.write_confirm(str(self.work), rid)
        self.turn("Записал: не выезжали.")
        self.assertEqual([k for k, _ in self.calls], ["whatsapp", "execute"])
        self.assertEqual(self.calls[-1][1][-3:], ["declare", "--not-absent", "--execute"])

    def test_the_turn_is_told_how_to_answer(self):
        self.asked(attest=True)
        note = ob.pending_note(hooks.watch_of(self.chat), fw.outbox_tools(self.chat))
        self.assertIn("decline", note)
        self.assertIn("outside Ontario", note)
        self.assertIn("other income", note)

    def test_a_turn_cannot_propose_an_asked_kind(self):
        with self.assertRaises(ob.Refused):
            ob.admit({"kind": ob.MYB_INCOME, "body": "x"}, "p@lid", "Pat", "w",
                     ["mybenefits"], lambda a: True)


@unittest.skipUnless(MYB_PATH.exists(), "~/spells/bin/mybenefits.py is not here")
class MyBenefitsRequestTests(unittest.TestCase):
    ITEM = {"memberId": "MEM1", "ownerOrgObjLinkID": "ORG1", "icCaseReference": "CASE1",
            "wm2LocationId": "LOC1", "loginType": "Mybenefit-Client", "programType": "ONW"}

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(MYB_PATH.parent))
        cls.M = _load("mybenefits_hooks_under_test", MYB_PATH)

    def test_attachments_have_the_upload_forms_shape(self):
        d = Path(tempfile.mkdtemp())
        (d / "a.pdf").write_bytes(b"%PDF-1.4 x")
        [a] = self.M.attachments([d / "a.pdf"], "income", "ONW")
        self.assertEqual((a["documentGroup"], a["documentType"]),
                         ("Application Materials and Ongoing Support", "Income Information"))
        self.assertEqual((a["contentType"], a["fileSize"], a["programType"]), ("pdf", "10", "ONW"))
        self.assertEqual(base64.b64decode(a["fileContentBase64"]), b"%PDF-1.4 x")

    def test_the_upload_forms_limits_are_kept(self):
        d = Path(tempfile.mkdtemp())
        (d / "a.doc").write_bytes(b"x")
        with self.assertRaises(SystemExit):
            self.M.attachments([d / "a.doc"], "income", "ONW")
        with self.assertRaises(SystemExit):
            self.M.attachments([d / "a.doc"] * 11, "income", "ONW")

    def test_the_declaration_answers_no_for_whoever_is_unanswered(self):
        ctx = {"attestationInd": True, "startDate": "2026-10-01", "endDate": "2026-10-31",
               "householdMemberList": [{"memberId": "1", "name": "A", "attestationStatus": "ATTSTYN0"},
                                       {"memberId": "2", "name": "B", "attestationStatus": "ATTSTYN1"}]}
        p = self.M.declaration(ctx)
        self.assertEqual(p, {"startDate": "2026-10-01", "endDate": "2026-10-31",
                             "members": [{"memberId": "1", "name": "A", "isConfirmInd": "false"}]})
        with self.assertRaises(SystemExit):
            self.M.declaration(dict(ctx, attestationInd=False))

    def test_the_live_profile_shape_is_read(self):
        m = unittest.mock.Mock()
        m.ok = lambda path, default=None: {"item": self.ITEM, "success": True}
        self.assertEqual(self.M.messaging_profile(m)["memberId"], "MEM1")

    def test_a_dry_run_with_files_posts_nothing_and_hides_the_content(self):
        d = Path(tempfile.mkdtemp())
        (d / "stub.pdf").write_bytes(b"%PDF-1.4 secret-bytes")
        (d / "body.txt").write_text("Attached.")
        session = unittest.mock.Mock()
        session.headers = {}
        m = self.M.Myb(session, {})
        m.ok = lambda path, default=None: {"item": self.ITEM}
        args = unittest.mock.Mock(subject="Gig work income for October 2026", reply=None,
                                  body_file=str(d / "body.txt"), attach=[str(d / "stub.pdf")],
                                  category="income", execute=False, force=False, verbose=False)
        out = io.StringIO()
        with unittest.mock.patch.object(self.M, "connect", lambda **kw: m), redirect_stdout(out):
            self.assertEqual(self.M.cmd_send(args), 0)
        text = out.getvalue()
        self.assertIn('"docAttached": true', text)
        self.assertIn("file: stub.pdf", text)
        self.assertNotIn(base64.b64encode(b"%PDF-1.4 secret-bytes").decode(), text)
        self.assertIn("DRY RUN", text)
        session.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
