"""Tests for sending on a person's behalf: email from their own mailbox and
messages to their MyBenefits caseworker (chat_outbox.py, bin/chat-mail
email|reply|confirm, bin/chat-benefits, ~/spells/bin/mybenefits.py send).

What is pinned here is the rule the owner set: nothing goes without the
person having been shown the whole of it and saying yes in a later message;
nothing goes from any account but the one the chat was granted; and nothing
goes ahead of the chat's own reply -- in a draft chat, not until the owner
sends the draft that carries it. Also that MyBenefits stays on the one chat
whose mailbox that account signs in as, and the exact request a MyBenefits
send would make.

Nothing here talks to a mail server, the bridge or MyBenefits: every command
the outbox would run goes to a fake runner, the store and log are temp
files, and the roster is built in memory.

Plain unittest. Run with:
    python3 -m unittest discover -s tests
"""

import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import urllib.parse
from contextlib import redirect_stdout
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
import wa_watcher_common as common  # noqa: E402
import friend_ai_watcher as fw  # noqa: E402


def _load(name, path):
    spec = spec_from_file_location(name, str(path), loader=SourceFileLoader(name, str(path)))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


chat_mail = _load("chat_mail", ROOT / "bin" / "chat-mail")
chat_benefits = _load("chat_benefits", ROOT / "bin" / "chat-benefits")
wadraft = _load("wadraft_outbox", ROOT / "bin" / "wadraft")

SIGNED = "Hello,\n\nPlease see the attached form.\n\nPat Example (AI-drafted)"
LATER = "2099-01-01 00:00:00+00:00"
EARLIER = "2000-01-01 00:00:00+00:00"


class FakeRunner:
    """Stands in for subprocess.run: a dry run renders, an --execute sends.
    `calls` is shared with the bridge fake so their order can be checked."""

    def __init__(self, calls=None, fail=False):
        self.calls = calls if calls is not None else []
        self.fail = fail

    def __call__(self, cmd, **kw):
        execute = "--execute" in cmd
        self.calls.append(("execute" if execute else "dry-run", list(cmd)))
        if self.fail and execute:
            return subprocess.CompletedProcess(cmd, 1, "", "smtp said no")
        if execute:
            return subprocess.CompletedProcess(cmd, 0, "sent  Message-ID: <m1@example.com>\n", "")
        to = cmd[cmd.index("--to") + 1] if "--to" in cmd else "office@example.com"
        subject = cmd[cmd.index("--subject") + 1] if "--subject" in cmd else "Re: Your letter"
        out = ("---- composed message (dry-run) ----\n"
               f"From: box@example.com\nTo: {to}\nSubject: {subject}\n\nbody\n"
               "---- envelope recipients ----\n")
        return subprocess.CompletedProcess(cmd, 0, out, "")

    def executed(self):
        return [c for kind, c in self.calls if kind == "execute"]


class StoreCase(unittest.TestCase):
    """A temp outbox store, log, draft queue and workspace."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        for var, name in (("WHATSAPP_OUTBOX_FILE", "outbox.json"),
                          ("WHATSAPP_OUTBOX_LOG", "outbox.log"),
                          ("WHATSAPP_DRAFTS_FILE", "drafts.json")):
            p = unittest.mock.patch.dict(os.environ, {var: str(self.tmp / name)})
            p.start()
            self.addCleanup(p.stop)
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.runner = FakeRunner()
        p = unittest.mock.patch.object(ob.subprocess, "run", self.runner)
        p.start()
        self.addCleanup(p.stop)

    def admit(self, proposal=None, grants=("mailbox:rx",), can_send=lambda a: True, **kw):
        proposal = proposal or {"kind": ob.EMAIL, "account": "rx",
                                "to": ["office@example.com"], "subject": "The form",
                                "body": SIGNED}
        return ob.admit(proposal, "p@lid", "Pat", "pat", list(grants), can_send,
                        roots=[str(self.work)], **kw)

    def show(self, record, draft="d1"):
        ob.bind(draft, shown=[record["id"]])
        ob.reply_went_out(draft)
        return ob.get(record["id"])


class ConfirmBeforeSendTests(StoreCase):
    def test_a_proposal_is_rendered_but_never_executed(self):
        r = self.admit()
        self.assertEqual(r["status"], ob.PROPOSED)
        self.assertEqual(r["from_addr"], "box@example.com")
        self.assertEqual(self.runner.executed(), [])

    def test_confirm_refused_before_the_showing_reply_went_out(self):
        r = self.admit()
        ob.bind("d1", shown=[r["id"]])
        with self.assertRaisesRegex(ob.Refused, "not reached them"):
            ob.confirm(r["id"], "pat", LATER)

    def test_confirm_refused_for_a_message_older_than_the_showing(self):
        r = self.show(self.admit())
        with self.assertRaisesRegex(ob.Refused, "shown after"):
            ob.confirm(r["id"], "pat", EARLIER)

    def test_confirm_refused_for_another_person_or_an_unknown_id(self):
        r = self.show(self.admit())
        with self.assertRaises(ob.Refused):
            ob.confirm(r["id"], "somebody-else", LATER)
        with self.assertRaises(ob.Refused):
            ob.confirm("e000000", "pat", LATER)

    def test_shown_and_confirmed_goes_only_with_its_own_reply(self):
        r = self.show(self.admit())
        self.assertEqual(r["status"], ob.SHOWN)
        ob.confirm(r["id"], "pat", LATER)
        ob.bind("d2", confirmed=[r["id"]])
        self.assertEqual(ob.reply_went_out("d1"), [])
        self.assertEqual(self.runner.executed(), [])
        lines = ob.reply_went_out("d2")
        self.assertEqual(len(self.runner.executed()), 1)
        self.assertIn("sent", lines[0])
        done = ob.get(r["id"])
        self.assertEqual(done["status"], ob.SENT)
        self.assertEqual(done["sent_id"], "<m1@example.com>")
        logged = [json.loads(x) for x in (self.tmp / "outbox.log").read_text().splitlines()]
        self.assertEqual(logged[-1]["outcome"], "sent")
        self.assertEqual(logged[-1]["chat"], "Pat")
        self.assertEqual(logged[-1]["account"], "rx")
        self.assertEqual(logged[-1]["to"], ["office@example.com"])
        self.assertEqual(logged[-1]["message_id"], "<m1@example.com>")

    def test_a_failed_send_is_logged_and_not_retried(self):
        self.runner.fail = True
        r = self.show(self.admit())
        ob.confirm(r["id"], "pat", LATER)
        ob.bind("d2", confirmed=[r["id"]])
        self.assertIn("FAILED", ob.reply_went_out("d2")[0])
        self.assertEqual(ob.get(r["id"])["status"], ob.FAILED)
        ob.reply_went_out("d2")
        self.assertEqual(len(self.runner.executed()), 1)

    def test_the_outcome_is_reported_both_ways(self):
        told = []
        r = self.show(self.admit())
        ob.confirm(r["id"], "pat", LATER)
        ob.bind("d2", confirmed=[r["id"]])
        ob.reply_went_out("d2", report=lambda rec, ok: told.append((rec["id"], ok)))
        self.assertEqual(told, [(r["id"], True)])

    def test_a_send_without_an_id_keeps_the_message_list(self):
        out = ('sent  id: none  conversation: ?\nlisted: no\n'
               'folder: [{"id": "a1", "subject": "Old", "client": true}]\n')
        self.assertEqual(ob.sent_listing(out),
                         {"listed": False,
                          "folder": [{"id": "a1", "subject": "Old", "client": True}]})
        self.assertEqual(ob.sent_listing("sent  id: x1  conversation: c\nlisted: yes\n"),
                         {"listed": True})

    def test_a_new_proposal_replaces_the_one_waiting(self):
        first = self.show(self.admit())
        second = self.admit()
        self.assertEqual(ob.get(first["id"])["status"], ob.DROPPED)
        with self.assertRaises(ob.Refused):
            ob.confirm(first["id"], "pat", LATER)
        self.assertEqual(second["status"], ob.PROPOSED)

    def test_dropping_the_draft_drops_what_it_carried(self):
        r = self.show(self.admit())
        ob.confirm(r["id"], "pat", LATER)
        ob.bind("d2", confirmed=[r["id"]])
        ob.draft_dropped("d2")
        ob.reply_went_out("d2")
        self.assertEqual(ob.get(r["id"])["status"], ob.DROPPED)
        self.assertEqual(self.runner.executed(), [])

    def test_unsigned_email_is_refused(self):
        with self.assertRaisesRegex(ob.Refused, "AI-drafted"):
            self.admit({"kind": ob.EMAIL, "account": "rx", "to": ["a@example.com"],
                        "subject": "x", "body": "hi"})


class AccountTests(StoreCase):
    def test_admit_refuses_an_account_the_chat_was_not_granted(self):
        with self.assertRaisesRegex(ob.Refused, "no mailbox"):
            self.admit({"kind": ob.EMAIL, "account": "other", "to": ["a@example.com"],
                        "subject": "x", "body": SIGNED})

    def test_admit_refuses_a_box_that_cannot_send(self):
        with self.assertRaisesRegex(ob.Refused, "cannot send"):
            self.admit(can_send=lambda a: False)

    def test_admit_refuses_a_reply_ref_of_another_box(self):
        with self.assertRaisesRegex(ob.Refused, "not a message of rx"):
            self.admit({"kind": ob.EMAIL, "account": "rx", "ref": "zz:5", "body": SIGNED})

    def test_the_send_command_is_pinned_to_the_records_account(self):
        r = self.admit()
        cmd = ob.email_command(r, "/tmp/body", execute=True)
        self.assertEqual(cmd[cmd.index("--account") + 1], "rx")
        reply = self.admit({"kind": ob.EMAIL, "account": "rx", "ref": "rx:5", "body": SIGNED})
        cmd = ob.email_command(reply, "/tmp/body", execute=True)
        self.assertIn("mail-reply", cmd[0])
        self.assertEqual(cmd[cmd.index("--ref") + 1], "rx:5")
        self.assertNotIn("--account", cmd)

    def test_an_attachment_from_outside_the_persons_files_is_refused(self):
        stray = self.tmp / "elsewhere.pdf"
        stray.write_bytes(b"%PDF")
        with self.assertRaisesRegex(ob.Refused, "not this person's file"):
            self.admit({"kind": ob.EMAIL, "account": "rx", "to": ["a@example.com"],
                        "subject": "x", "body": SIGNED, "attachments": [str(stray)]})

    def test_attachments_are_copied_out_of_the_turns_reach(self):
        mine = self.work / "form.pdf"
        mine.write_bytes(b"%PDF one")
        case = self.tmp / "lane"
        (case / "out").mkdir(parents=True)
        (case / "out" / "pat-letter.pdf").write_bytes(b"%PDF two")
        (case / "out" / "kim-letter.pdf").write_bytes(b"%PDF three")
        r = self.admit({"kind": ob.EMAIL, "account": "rx", "to": ["a@example.com"],
                        "subject": "x", "body": SIGNED,
                        "attachments": [str(mine), str(case / "out" / "pat-letter.pdf")]},
                       case_root=str(case), case_globs=["**/pat*"])
        self.assertEqual(len(r["attachments"]), 2)
        mine.write_bytes(b"swapped")
        self.assertEqual(Path(r["attachments"][0]).read_bytes(), b"%PDF one")
        with self.assertRaises(ob.Refused):
            self.admit({"kind": ob.EMAIL, "account": "rx", "to": ["a@example.com"],
                        "subject": "x", "body": SIGNED,
                        "attachments": [str(case / "out" / "kim-letter.pdf")]},
                       case_root=str(case), case_globs=["**/pat*"])


class ChatMailWrapperTests(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp()
        for name, value in (("remote_accounts", lambda: ("rx", "zz")),
                            ("can_send", lambda acct: True)):
            p = unittest.mock.patch.object(chat_mail, name, value)
            p.start()
            self.addCleanup(p.stop)

    def run_main(self, *argv):
        err = io.StringIO()
        with unittest.mock.patch.object(sys, "stderr", err), \
                unittest.mock.patch.object(chat_mail, "propose",
                                           lambda a, args, reply: chat_mail.__dict__[
                                               "_real_propose"](a, args, reply, self.work)):
            with redirect_stdout(io.StringIO()):
                rc = chat_mail.main(list(argv))
        return rc, err.getvalue()

    @classmethod
    def setUpClass(cls):
        chat_mail._real_propose = chat_mail.propose

    def test_account_overrides_are_refused(self):
        for flag in ("--account", "--from", "--remote", "--execute", "--acc"):
            with self.subTest(flag=flag):
                rc, err = self.run_main("rx", "email", flag, "zz", "--to", "a@example.com",
                                        "--subject", "s", "--body", SIGNED)
                self.assertEqual(rc, 2)
                self.assertIn("does not take", err)
        self.assertEqual(os.listdir(self.work), [])

    def test_reply_to_another_boxs_letter_is_refused(self):
        rc, err = self.run_main("rx", "reply", "zz:5", "--body", SIGNED)
        self.assertEqual(rc, 2)
        self.assertIn("another mailbox", err)

    def test_a_proposal_carries_the_pinned_account(self):
        rc, err = self.run_main("rx", "email", "--to", "a@example.com",
                                "--subject", "s", "--body", SIGNED)
        self.assertEqual(rc, 0, err)
        [p], _ = ob.take(self.work)
        self.assertEqual(p["account"], "rx")
        self.assertEqual(p["kind"], ob.EMAIL)

    def test_a_box_that_cannot_send_is_refused_up_front(self):
        with unittest.mock.patch.object(chat_mail, "can_send", lambda acct: False):
            rc, err = self.run_main("rx", "email", "--to", "a@example.com",
                                    "--subject", "s", "--body", SIGNED)
        self.assertEqual(rc, 2)
        self.assertIn("cannot send", err)


class DispatchTests(StoreCase):
    """The watcher's half: a proposal shown with the reply, a yes taken in a
    later turn, and the send held for the reply that carries it."""

    def setUp(self):
        super().setUp()
        self.calls = self.runner.calls
        for name, value in (("mailbox_can_send", lambda acct: True),
                            ("lane_for", lambda chat: None),
                            ("notify_owner", lambda *a, **k: None),
                            ("notify_offers", lambda *a, **k: None),
                            ("notify_outbox", lambda *a, **k: None),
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
        p = unittest.mock.patch.object(wadraft, "send_reply", self.bridge)
        p.start()
        self.addCleanup(p.stop)
        self.space = fw.Workspace(str(self.work))

    def bridge(self, jid, prefix, text, **kw):
        self.calls.append(("whatsapp", text))
        return {"message_id": f"w{len(self.calls)}"}

    def chat(self, mode):
        c = friends.FriendChat("p@lid", label="Pat", person="Pat", mode=mode,
                               grants=["mailbox:rx"])
        c.language = lambda samples=(): "en"
        return c

    def turn(self, chat, ts, answer="Here it is."):
        fw.dispatch_answer(None, chat, {}, "m1", "Pat", ts, "send it", "send it",
                           "", answer, "", self.space)
        return drafts.load()[-1]

    def propose(self):
        return ob.write_proposal(str(self.work), {
            "kind": ob.EMAIL, "account": "rx", "to": ["office@example.com"],
            "subject": "The form", "body": SIGNED})

    def roster(self, chat):
        return friends.Roster(chats={chat.jid: chat}, path=Path(os.devnull))

    def test_draft_mode_holds_the_email_until_wadraft_send(self):
        chat = self.chat("draft")
        rid = self.propose()
        d1 = self.turn(chat, EARLIER)
        self.assertIn("Email from box@example.com", d1["text"])
        self.assertIn(SIGNED, d1["text"])
        self.assertEqual(ob.get(rid)["status"], ob.PROPOSED)
        wadraft.deliver(self.roster(chat), d1, "", None, None)
        self.assertEqual(ob.get(rid)["status"], ob.SHOWN)

        ob.write_confirm(str(self.work), rid)
        d2 = self.turn(chat, LATER, answer="It is on its way.")
        self.assertEqual(ob.get(rid)["status"], ob.CONFIRMED)
        self.assertEqual(ob.get(rid)["carried_by"], d2["id"])
        self.assertEqual(self.runner.executed(), [])
        out = io.StringIO()
        with redirect_stdout(out):
            wadraft.cmd_show(unittest.mock.Mock(id=d2["id"]), self.roster(chat))
        self.assertIn("sends right after this draft", out.getvalue())

        before = len(self.calls)
        with redirect_stdout(io.StringIO()):
            wadraft.deliver(self.roster(chat), drafts.get(d2["id"]), "", None, None)
        kinds = [k for k, _ in self.calls[before:]]
        self.assertEqual(kinds, ["whatsapp", "execute"])
        self.assertEqual(ob.get(rid)["status"], ob.SENT)

    def test_autopilot_sends_right_after_the_reply(self):
        chat = self.chat("auto")
        rid = self.propose()
        self.turn(chat, EARLIER)
        self.assertEqual(ob.get(rid)["status"], ob.SHOWN)
        self.assertEqual(self.runner.executed(), [])
        ob.write_confirm(str(self.work), rid)
        before = len(self.calls)
        self.turn(chat, LATER, answer="It is on its way.")
        kinds = [k for k, _ in self.calls[before:]]
        self.assertEqual(kinds, ["whatsapp", "execute"])
        self.assertEqual(ob.get(rid)["status"], ob.SENT)

    def test_confirming_in_the_same_turn_sends_nothing(self):
        chat = self.chat("auto")
        rid = self.propose()
        ob.write_confirm(str(self.work), rid)
        d = self.turn(chat, LATER)
        self.assertEqual(ob.get(rid)["status"], ob.SHOWN)
        self.assertEqual(self.runner.executed(), [])
        self.assertIn("Email from", d["text"])

    def test_a_refused_confirm_says_nothing_was_sent(self):
        chat = self.chat("auto")
        ob.write_confirm(str(self.work), "e123456")
        d = self.turn(chat, LATER, answer="Sent!")
        self.assertIn(ob.not_sent("en"), d["text"])
        self.assertEqual(self.runner.executed(), [])


class MyBenefitsGrantTests(unittest.TestCase):
    def setUp(self):
        p = unittest.mock.patch.object(friends, "mybenefits_box", lambda: "rx")
        p.start()
        self.addCleanup(p.stop)
        p = unittest.mock.patch.object(common, "mailbox_accounts", lambda: ("rx", "zz"))
        p.start()
        self.addCleanup(p.stop)

    def test_kept_only_beside_the_mailbox_it_signs_in_as(self):
        with unittest.mock.patch.object(friends, "_row_warn", lambda *a: None):
            self.assertEqual(friends._valid_grants("a@lid", ["mailbox:rx", "mybenefits"]),
                             ["mailbox:rx", "mybenefits"])
            self.assertEqual(friends._valid_grants("b@lid", ["mailbox:zz", "mybenefits"]),
                             ["mailbox:zz"])
            self.assertEqual(friends._valid_grants("c@lid", ["mybenefits"]), [])

    def test_the_prompt_mentions_mybenefits_only_when_granted(self):
        with unittest.mock.patch.object(common, "mailbox_can_send", lambda a: True):
            granted = common.grant_notes(["mailbox:rx", "mybenefits"], owner="O")
            plain = common.grant_notes(["mailbox:zz"], owner="O")
            none = common.grant_notes([], owner="O")
        self.assertIn("MyBenefits", granted)
        self.assertIn(common.CHAT_BENEFITS, granted)
        self.assertNotIn("MyBenefits", plain)
        self.assertNotIn("MyBenefits", none)
        self.assertIn(f"Bash({common.CHAT_BENEFITS} *)",
                      common.tools_for_grants(["mailbox:rx", "mybenefits"]))
        self.assertNotIn(f"Bash({common.CHAT_BENEFITS} *)",
                         common.tools_for_grants(["mailbox:zz"]))

    def test_a_box_that_cannot_send_is_offered_for_reading_only(self):
        with unittest.mock.patch.object(common, "mailbox_can_send", lambda a: False):
            text = common.grant_notes(["mailbox:zz"], owner="O")
        self.assertIn("You can only read it", text)
        self.assertNotIn(" email --to", text)

    def test_the_wrapper_refuses_raw_and_force(self):
        err = io.StringIO()
        with unittest.mock.patch.object(sys, "stderr", err):
            self.assertEqual(chat_benefits.main(["raw", "v1/anything"]), 2)
            self.assertEqual(chat_benefits.main(["messages", "--force"]), 2)
            self.assertEqual(chat_benefits.main(["updates", "--force"]), 2)


MYB_PATH = Path(os.path.expanduser("~/spells/bin/mybenefits.py"))


@unittest.skipUnless(MYB_PATH.exists(), "~/spells/bin/mybenefits.py is not here")
class MyBenefitsDryRunTests(unittest.TestCase):
    """The request a send would make, built offline from a fake session."""

    ITEM = {"ownerOrgObjLinkID": "ORG1", "memberId": "MEM1", "icCaseReference": "CASE1",
            "wm2LocationId": "LOC1", "loginType": "Client"}
    THREAD = [{"id": "a", "created": "2026-01-01T10:00:00", "subject": "Your file",
               "conversationId": "conv1", "assignedOn": "x"},
              {"id": "b", "created": "2026-02-01T10:00:00", "subject": "Your file",
               "conversationId": "conv1", "assignedOn": "y", "forwardedTo": None}]

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(MYB_PATH.parent))
        cls.M = _load("mybenefits_under_test", MYB_PATH)

    def fake(self):
        M = self.M
        session = unittest.mock.Mock()
        session.headers = {"X-XSRF-TOKEN": "secret"}
        m = M.Myb(session, {})
        m.ok = lambda path, default=None: (
            {"content": {"item": self.ITEM}} if path == M.PROFILE_2WM
            else self.THREAD if "conversationId" in path else default)
        return m

    def decoded(self, payload):
        return urllib.parse.unquote(base64.b64decode(payload["body"]).decode())

    def test_a_new_message_has_the_apps_own_shape(self):
        p = self.M.new_message(self.ITEM, "Question about my letter", "Hello\n\nPat")
        self.assertEqual(p["messageKind"], "CUS")
        self.assertEqual(p["previousMessageId"], "0")
        self.assertEqual((p["to"], p["from"], p["attr1"], p["attr2"], p["attr4"]),
                         ("ORG1", "MEM1", "ORG1", "CASE1", "LOC1"))
        self.assertEqual(p["attr5"], "0")
        self.assertIs(p["isReadByClient"], True)
        self.assertIs(p["isReadByStaff"], False)
        self.assertEqual(self.decoded(p), "<p>Hello</p><p><br></p><p>Pat</p>")

    def test_a_reply_goes_on_the_newest_message_of_the_thread(self):
        p = self.M.reply_message(self.ITEM, self.THREAD, "Thank you")
        self.assertEqual(p["previousMessageId"], "b")
        self.assertEqual(p["conversationId"], "conv1")
        self.assertEqual(p["subject"], "Your file")
        self.assertEqual(p["assignedOn"], "y")

    def test_the_apps_limits_are_kept(self):
        with self.assertRaises(SystemExit):
            self.M.new_message(self.ITEM, "Питання", "text")
        with self.assertRaises(SystemExit):
            self.M.new_message(self.ITEM, "x" * 41, "text")
        with self.assertRaises(SystemExit):
            self.M.new_message(self.ITEM, "ok", "x" * 2001)

    def test_dry_run_prints_the_request_and_posts_nothing(self):
        m = self.fake()
        body = Path(tempfile.mkdtemp()) / "body.txt"
        body.write_text("Thank you for the letter.\nPat")
        args = unittest.mock.Mock(subject=None, reply="conv1", body_file=str(body),
                                  attach=[], execute=False, force=False, verbose=False)
        out = io.StringIO()
        with unittest.mock.patch.object(self.M, "connect", lambda **kw: m), \
                unittest.mock.patch.object(self.M, "inbox",
                                           lambda mm, conversation=None, since=None: self.THREAD), \
                redirect_stdout(out):
            self.assertEqual(self.M.cmd_send(args), 0)
        text = out.getvalue()
        self.assertTrue(text.startswith(f"POST {self.M.API}/{self.M.MESSAGES}"))
        self.assertIn('"previousMessageId": "b"', text)
        self.assertIn("Thank you for the letter.", text)
        self.assertIn("DRY RUN", text)
        self.assertNotIn("secret", text)
        m.s.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
