"""Tests for the MyBenefits hooks (mybenefits_hooks.py, the asked kinds in
chat_outbox.py, bin/chat-benefits decline, ~/spells/bin/mybenefits.py's
attachments and declaration).

What is pinned: a notification mail triggers exactly one read; each new item
is said exactly once; the monthly paystub question goes once a month, and its
second asking is dropped once the month is reported; a waiting declaration
asks the one-line "were you outside Ontario" question; a yes to the paystubs
builds exactly one submission of the GigHound stubs not yet filed, and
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
from datetime import date, timedelta, datetime, timezone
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


def myb_check(subject, body, paths):
    sys.path.insert(0, str(MYB_PATH.parent))
    M = _load("mybenefits_check", MYB_PATH)
    try:
        M.check_text(subject, body)
        M.attachments(paths, "income", None)
    except SystemExit as e:
        raise hooks.Refused(str(e))


chat_benefits = _load("chat_benefits_hooks", ROOT / "bin" / "chat-benefits")
MYB_PATH = Path(os.path.expanduser(os.environ.get("WHATSAPP_MYBENEFITS")
                                   or "~/spells/bin/mybenefits.py"))

# 10:00 in Toronto on the 2nd and the 8th: daytime, and past the first and
# second reminder days.
NOV2 = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)
OCT17 = datetime(2026, 10, 17, 15, 0, tzinfo=timezone.utc)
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
        # mybenefits.py's own checks, run in-process rather than as `check`.
        p = unittest.mock.patch.object(hooks, "check_upload", myb_check)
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
        self.reported = []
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
        kw.setdefault("owed_fn", lambda *a: True)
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

    def test_a_late_first_asking_is_not_followed_by_a_second_the_same_day(self):
        self.run_at(OCT17.replace(day=18))
        self.run_at(OCT17.replace(day=18, hour=18))
        self.assertEqual(len(self.income_asks()), 1)
        self.run_at(OCT17.replace(day=20))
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
                       say_fn=say, summarise_fn=lambda p, t: "x", letter_fn=lambda i: "",
                       owed_fn=lambda *a: True)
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
    """The yes: every GigHound stub not yet filed, one submission."""
    QUIET_MONTH = False

    MAILS = {  # uid: (mailed, job, work day)
        10: ("Sat, 26 Sep 2026 06:00:00 +0000", "100", "September 25, 2026"),
        11: ("Fri, 09 Oct 2026 06:00:00 +0000", "101", "October 8, 2026"),
        12: ("Fri, 16 Oct 2026 06:00:00 +0000", "102", "October 15, 2026"),
        13: ("Sun, 01 Nov 2026 06:00:00 +0000", "103", "October 31, 2026"),
    }

    def stub_search(self, acct, query):
        if query.startswith(hooks.PAYSTUB_QUERY.split(" newer_than")[0]):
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

    def owed(self, now=NOV2, **state_kw):
        with hooks.locked_state() as state:
            state.update(state_kw)
        return hooks.owed_stubs("rx", hooks.load_state(), now, search=self.stub_search,
                                fetch=self.fetch)

    def test_stubs_filed_by_job_number_are_left_out(self):
        self.assertEqual([s["job"] for s in self.owed(reported_jobs=["102"])], ["101", "103"])

    def test_stubs_renamed_after_their_work_date_are_left_out(self):
        # heorhii-2026-10-08-gighound.pdf: no job number, the work date only.
        snapshot = snap(messages=[{"sender": "client", "subject": "gigs",
                                   "created": "2026-10-10T10:00:00+00:00",
                                   "attachments": [{"documentType": "Income Information",
                                                    "id": {"fileName": "heorhii-2026-10-08-gighound_1.pdf"}},
                                                   {"documentType": "Income Information",
                                                    "id": {"fileName": "heorhii-2026-10-01-cpp-declined_2.pdf"}}]}])
        months, jobs, loose = hooks.reported(snapshot)
        self.assertEqual((months, jobs, loose), (set(), set(), {"2026-10-08": 1}))
        self.assertEqual([s["job"] for s in self.owed(reported_loose=loose)], ["102", "103"])

    def test_a_stub_older_than_30_days_is_not_omitted(self):
        # Reporting began with job 100 on 25 Sep; on 20 Nov the 8 Oct stub
        # was mailed 42 days ago and still owed.
        got = self.owed(now=NOV2.replace(day=20), reported_jobs=["100"],
                        reported_job_dates={"100": "2026-09-25"})
        self.assertEqual([s["job"] for s in got], ["101", "102", "103"])

    def test_nothing_before_the_first_filed_stub_is_owed(self):
        got = self.owed(reported_jobs=["101"], reported_job_dates={"101": "2026-10-08"})
        self.assertEqual([s["job"] for s in got], ["102", "103"])

    def test_fewer_renamed_files_than_stubs_on_a_day_is_held(self):
        mails = {**self.MAILS, 14: ("Fri, 09 Oct 2026 07:00:00 +0000", "104", "October 8, 2026")}
        with unittest.mock.patch.object(self, "MAILS", mails), self.assertRaises(hooks.Refused):
            self.owed(reported_loose={"2026-10-08": 1})

    def test_a_job_on_its_way_is_not_sent_twice(self):
        r = ob.confirm(self.asked()["id"], hooks.watch_of(self.chat), "2099-01-01 00:00:00+00:00")
        r = hooks.take_answer(r, self.chat, now=NOV2.replace(hour=16),
                              search=self.stub_search, fetch=self.fetch)
        ob._update(None, lambda x: x["id"] == r["id"], status=ob.CONFIRMED)
        self.assertEqual(self.owed(), [])

    def test_months_in_a_run_are_named_in_the_title(self):
        self.assertEqual(hooks.income_subject(["2026-08", "2026-09"]),
                         "Gig work income for Aug and Sep 2026")
        self.assertEqual(hooks.income_subject(["2025-12", "2026-01", "2026-02"]),
                         "Gig work income for Dec 2025 to Feb 2026")

    def test_half_months_are_named_by_their_days(self):
        D = date
        self.assertEqual(hooks.period_subject(D(2026, 10, 1), D(2026, 10, 15)),
                         "Gig work income for October 1 to 15 2026")
        self.assertEqual(hooks.period_subject(D(2026, 10, 16), D(2026, 10, 31)),
                         "Gig work income for Oct 16 to 31 2026")
        self.assertEqual(hooks.period_subject(D(2026, 9, 16), D(2026, 10, 15)),
                         "Gig income Sep 16 to Oct 15 2026")
        self.assertEqual(hooks.period_subject(D(2026, 9, 1), D(2026, 10, 31)),
                         "Gig work income for Sep and Oct 2026")

    def test_every_title_passes_the_subject_check(self):
        sys.path.insert(0, str(MYB_PATH.parent))
        M = _load("mybenefits_subject_check", MYB_PATH)
        D = date
        for y in (2025, 2026):
            for mo in range(1, 13):
                start = D(y, mo, 1)
                for a, b in ((start, D(y, mo, 15)), (D(y, mo, 16), hooks.month_end(start)),
                             (D(y, mo, 16), hooks.month_end(hooks.month_end(start) + timedelta(days=20)))):
                    M.check_text(hooks.period_subject(a, b), "Attached.")
        M.check_text(hooks.income_subject(["2025-09", "2025-10", "2025-11", "2025-12", "2026-01"]), "x")
        # A short title still reads back as the month it covers.
        months, _, _ = hooks.reported({"messages": [{"subject": "Gig income Sep 2026",
                                                     "sender": "client", "attachments": []}]})
        self.assertEqual(months, {"2026-09"})

    def test_the_mid_month_yes_sends_the_first_half_and_the_next_the_rest(self):
        with hooks.locked_state() as state:
            state.update(reported_jobs=["100"], reported_job_dates={"100": "2026-09-25"})
        self.run_at(OCT17)
        [r] = [r for r in ob.load() if r["kind"] == ob.MYB_INCOME]
        self.assertEqual(r["asked_month"], "2026-10-H1")
        r = ob.confirm(r["id"], hooks.watch_of(self.chat), "2099-01-01 00:00:00+00:00")
        r = hooks.take_answer(r, self.chat, now=OCT17, search=self.stub_search, fetch=self.fetch)
        self.assertEqual(r["subject"], "Gig work income for October 1 to 15 2026")
        self.assertEqual([s["job"] for s in r["stubs"]], ["101", "102"])
        self.assertEqual((r["month"], r["months"]), ("2026-10-H1", []))
        ob._update(None, lambda x: x["id"] == r["id"], status=ob.SENT)
        # The first half sent does not count October as reported.
        self.run_at(NOV2)
        [r2] = [x for x in ob.load() if x["kind"] == ob.MYB_INCOME and x["id"] != r["id"]]
        self.assertEqual(r2["asked_month"], "2026-10")
        r2 = ob.confirm(r2["id"], hooks.watch_of(self.chat), "2099-01-01 00:00:00+00:00")
        r2 = hooks.take_answer(r2, self.chat, now=NOV2, search=self.stub_search, fetch=self.fetch)
        self.assertEqual(r2["subject"], "Gig work income for Oct 16 to 31 2026")
        self.assertEqual([s["job"] for s in r2["stubs"]], ["103"])
        self.assertEqual((r2["month"], r2["months"]), ("2026-10", []))

    def test_no_question_when_nothing_is_owed(self):
        self.run_at(NOV2, owed_fn=lambda *a: False)
        self.assertEqual([r for r in ob.load() if r["kind"] == ob.MYB_INCOME], [])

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
        self.assertRegex(Path(fields["attachments"][0]).name, r"^[A-Za-z0-9._-]+$")

    def test_stubs_go_under_plain_names_that_read_back(self):
        fields = hooks.prepare_income({"id": "i000001"}, "rx", hooks.load_state(),
                                      now=NOV2, search=self.stub_search, fetch=self.fetch)
        for p in fields["attachments"]:
            name = Path(p).name
            self.assertRegex(name, r"^[A-Za-z0-9._-]+$")
            self.assertNotIn("Pat", name)
            # As the message centre hands it back, with its "_1".
            back = name.replace(".pdf", "_1.pdf")
            s = next(s for s in fields["stubs"] if s["job"] in name)
            self.assertEqual(hooks.JOB_RE.search(back).group(1), s["job"])
            self.assertEqual(hooks.stub_date(back).isoformat(), s["work_date"])
            self.assertTrue(hooks.is_stub_file(back))

    def test_upload_names_never_collide(self):
        a = {"job": "", "work_date": "2026-10-03"}
        first = hooks.upload_name(a)
        self.assertEqual(first, "gighound-2026-10-03.pdf")
        self.assertEqual(hooks.upload_name(a, ["/x/" + first]), "gighound-2026-10-03-2.pdf")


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
                unittest.mock.patch.object(hooks, "clock", lambda: NOV2.replace(hour=16)), \
                unittest.mock.patch.object(friends, "load_roster", lambda: self.roster), \
                unittest.mock.patch.object(hooks, "say", self.say_report):
            self.turn("Отправляю.")
        kinds = [k for k, _ in self.calls]
        self.assertEqual(kinds, ["whatsapp", "execute"])
        cmd = self.calls[-1][1]
        self.assertIn("Gig work income for October 2026", cmd)
        self.assertEqual(sum(1 for c in cmd if c == "--attach"), 3)
        self.assertEqual(ob.get(rid)["status"], ob.SENT)
        # And then they are told it went, in their own language.
        [(chat, text)] = self.reported
        self.assertEqual(chat.jid, "p@lid")
        self.assertIn("отправлены в MyBenefits", text)
        self.assertIn("Gig work income for October 2026", text)

    def say_report(self, chat, text, raw):
        self.reported.append((chat, text))
        return "d99", True

    def test_the_report_without_an_id_says_it_may_show_later(self):
        rec = {"kind": ob.MYB_INCOME, "chat_jid": "p@lid", "subject": "S",
               "attachments": ["a"], "listed": False}
        self.reported = []
        hooks.report_to_chat(rec, True, roster=self.roster, say_fn=self.say_report)
        [(_, text)] = self.reported
        self.assertIn("1 файл", text)
        self.assertIn("чуть позже", text)
        hooks.report_to_chat(dict(rec, listed=True), False, roster=self.roster,
                             say_fn=self.say_report)
        self.assertIn("Не получилось", self.reported[-1][1])
        self.assertIsNone(hooks.report_to_chat({"kind": ob.EMAIL}, True, roster=self.roster,
                                               say_fn=self.say_report))

    def test_other_income_declined_sends_nothing_and_tells_the_owner(self):
        rid = self.asked()[ob.MYB_INCOME]["id"]
        rc = chat_benefits.decline([rid, "also", "cash", "work"], wd=str(self.work))
        self.assertEqual(rc, 0)
        self.turn("Понял, ничего не отправлено.")
        self.assertEqual([k for k, _ in self.calls], ["whatsapp"])
        self.assertEqual(ob.get(rid)["status"], ob.DROPPED)
        self.assertTrue(any("cash work" in line for line in self.owner))

    def test_a_first_away_is_asked_again_and_only_the_second_closes_it(self):
        rid = self.asked(attest=True)[ob.MYB_DECLARE]["id"]
        chat_benefits.decline([rid, "was", "in", "Quebec"], wd=str(self.work))
        self.turn("Вы точно были за пределами Онтарио? Это может остановить доплаты.")
        r = ob.get(rid)
        self.assertEqual(r["status"], ob.SHOWN)
        self.assertEqual(r["doubted"], "was in Quebec")
        self.assertFalse(any("Quebec" in line for line in self.owner))
        chat_benefits.decline([rid, "yes,", "Quebec", "a", "week"], wd=str(self.work))
        self.turn("Понял, передам Ильгизу.")
        self.assertEqual(ob.get(rid)["status"], ob.DROPPED)
        self.assertTrue(any("Quebec a week" in line for line in self.owner))
        self.assertEqual([k for k, _ in self.calls], ["whatsapp", "whatsapp"])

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

    class FakeM:
        def __init__(self, lists):
            self.lists = list(lists)

            self.paths = []

        def ok(self, path, default=None):
            self.paths.append(path)
            if not path.startswith("2wm/messages?"):
                return {}
            return self.lists.pop(0) if len(self.lists) > 1 else self.lists[0]

    def test_a_send_without_an_id_is_found_in_the_list_after_a_wait(self):
        old = {"id": "o1", "from": "C", "attr3": "C", "subject": "S"}
        new = {"id": "n1", "from": "C", "attr3": "C", "subject": "S", "conversationId": "c9"}
        m = self.FakeM([[old], [new, old]])
        looks = []
        row, _ = self.M.find_sent(m, {"o1"}, None, "S", None,
                                  waits=(0, 0), sleep=lambda s: None, looks=looks)
        self.assertEqual(row["id"], "n1")
        self.assertEqual([x["found"] for x in looks], [None, "n1"])
        # Each look opens the folder as the browser does, permission first.
        self.assertEqual(m.paths[0], self.M.PERMISSION)

    def test_a_send_never_listed_returns_the_list_instead(self):
        staff = {"id": "s1", "from": "W", "attr3": "C", "subject": "S"}
        m = self.FakeM([[staff]])
        row, rows = self.M.find_sent(m, set(), None, "S", None,
                                     waits=(0, 0, 0), sleep=lambda s: None)
        self.assertIsNone(row)
        self.assertEqual(self.M.folder_row(rows[0])["client"], False)

    def test_names_with_special_characters_are_refused(self):
        d = Path(tempfile.mkdtemp())
        for bad in ("GigHound Pay Stub - Job 5 - October 3, 2026.pdf", "квитанция.pdf",
                    "a&b.pdf", "-x.pdf"):
            (d / bad).write_bytes(b"%PDF-1.4 x")
            with self.assertRaises(SystemExit):
                self.M.attachments([d / bad], "income", "ONW")
        (d / "gighound-job5-2026-10-03.pdf").write_bytes(b"%PDF-1.4 x")
        self.M.attachments([d / "gighound-job5-2026-10-03.pdf"], "income", "ONW")

    def test_the_upload_forms_limits_are_kept(self):
        d = Path(tempfile.mkdtemp())
        (d / "a.doc").write_bytes(b"x")
        with self.assertRaises(SystemExit):
            self.M.attachments([d / "a.doc"], "income", "ONW")
        with self.assertRaises(SystemExit):
            self.M.attachments([d / "a.doc"] * 11, "income", "ONW")

    def test_a_declaration_is_listed_once_submitted(self):
        rows = [{"startDate": "2026-09-01", "endDate": "2026-09-30", "submittedDate": None},
                {"startDate": "2026-08-01", "endDate": "2026-08-31", "submittedDate": "2026-09-02"}]
        self.assertIsNone(self.M.match_declared(rows, "2026-09-01"))
        self.assertIs(self.M.match_declared(rows, "2026-08-01"), rows[1])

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


class ChaseUnlisted(Case):
    """A send the folder did not list is looked for again in working hours."""

    def put(self, **kw):
        rec = dict(id="i1", kind=ob.MYB_INCOME, status=ob.SENT, subject="Gig work income for October 1 to 15 2026",
                   sent_at="2026-10-19 14:29:00+00:00", sent_id="", listed=False, send_log="/x/log.json")
        rec.update(kw)
        ob._write(Path(os.environ["WHATSAPP_OUTBOX_FILE"]), {"records": [rec]})

    def record(self):
        return ob.load()[0]

    def answer(self, text):
        calls = []
        def run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, text, "")
        return run, calls

    def test_work_end(self):
        # Monday 10:29 local: that day's 16:30. Friday 17:00: Monday's.
        self.assertEqual(hooks.work_end(datetime(2026, 10, 19, 14, 29, tzinfo=timezone.utc)),
                         datetime(2026, 10, 19, 20, 30, tzinfo=timezone.utc))
        self.assertEqual(hooks.work_end(datetime(2026, 10, 23, 21, 0, tzinfo=timezone.utc)),
                         datetime(2026, 10, 26, 20, 30, tzinfo=timezone.utc))

    def test_found_sets_the_id(self):
        self.put()
        run, calls = self.answer("sent  id: 26565823  conversation: c9\nlisted: yes\n")
        did = hooks.chase_unlisted(datetime(2026, 10, 19, 15, 0, tzinfo=timezone.utc), run=run)
        self.assertEqual(did, ["found i1 as 26565823"])
        self.assertIn("--after", calls[0])
        self.assertEqual(calls[0][calls[0].index("--log") + 1], "/x/log.json")
        r = self.record()
        self.assertEqual((r["sent_id"], r["listed"], r["chases"]), ("26565823", True, 1))

    def test_every_half_hour_in_working_hours_only(self):
        self.put(chased_at="2026-10-19T14:45:00+00:00", chases=1)
        run, calls = self.answer("listed: no\nfolder: []\n")
        hooks.chase_unlisted(datetime(2026, 10, 19, 15, 0, tzinfo=timezone.utc), run=run)
        self.assertEqual(calls, [])
        hooks.chase_unlisted(datetime(2026, 10, 19, 15, 16, tzinfo=timezone.utc), run=run)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.record()["chases"], 2)
        # Sent after hours, it waits for 8:30 the next working morning.
        self.put(sent_at="2026-10-19 23:00:00+00:00")
        hooks.chase_unlisted(datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc), run=run)
        self.assertEqual(len(calls), 1)

    def test_gives_up_after_the_working_day(self):
        self.put(chases=12)
        run, calls = self.answer("")
        did = hooks.chase_unlisted(datetime(2026, 10, 19, 21, 0, tzinfo=timezone.utc), run=run)
        self.assertEqual(did, ["gave up looking for i1"])
        self.assertEqual(calls, [])
        self.assertTrue(self.record()["chase_gave_up"])
        self.assertEqual(hooks.chase_unlisted(datetime(2026, 10, 20, 15, 0, tzinfo=timezone.utc), run=run), [])

    def test_a_declaration_is_looked_for_by_its_period(self):
        self.put(kind=ob.MYB_DECLARE, period_start="2026-09-01")
        run, calls = self.answer("sent  id: declaration:2026-09-01:2026-09-30  "
                                 "submitted: 2026-10-19\nlisted: yes\n")
        hooks.chase_unlisted(datetime(2026, 10, 19, 15, 0, tzinfo=timezone.utc), run=run)
        self.assertEqual(calls[0][calls[0].index("--declaration") + 1], "2026-09-01")
        self.assertEqual(self.record()["sent_id"], "declaration:2026-09-01:2026-09-30")

    def test_listed_or_with_an_id_is_left_alone(self):
        run, calls = self.answer("")
        for kw in ({"listed": True}, {"sent_id": "5"}, {"kind": ob.EMAIL}):
            self.put(**kw)
            hooks.chase_unlisted(datetime(2026, 10, 19, 15, 0, tzinfo=timezone.utc), run=run)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
