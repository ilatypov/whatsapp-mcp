"""Tests for the "mailbox:<acct>" grant and bin/chat-mail behind it.

One chat may read exactly one person's mailbox -- the box the owner runs for
that person -- and nothing else: no other account, not the owner's archive,
no sending. What is pinned here is each of the places that could widen it:
the grant parser (an account the mail store does not know is refused, the
allowlist entry names the account), the wrapper (an override option, a ref
of another account or a bare archive cid is refused before anything runs),
and the prompt (the paragraph appears for a granted chat only, and a chat
sharing a lane without a grant of its own gets neither the tool nor the
pointer to anyone's files).

Nothing here talks to a mail server: the account list is patched and the
fetch is a fake.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root, or this file on its own.
"""

import email
import email.policy
import io
import json
import os
import sys
import tempfile
import unittest
import unittest.mock
from email.message import EmailMessage
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "attachment_tools"))

os.environ.setdefault("WHATSAPP_FRIENDS_LOG",
                      os.path.join(tempfile.gettempdir(), "friend_ai_watcher_test.log"))
os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "test@s.whatsapp.net")

import attachkit  # noqa: E402
import friends  # noqa: E402
import lanes  # noqa: E402
import wa_watcher_common as common  # noqa: E402
import friend_ai_watcher as w  # noqa: E402

_path = ROOT / "bin" / "chat-mail"
_spec = spec_from_file_location(
    "chat_mail", _path, loader=SourceFileLoader("chat_mail", str(_path)))
chat_mail = module_from_spec(_spec)
_spec.loader.exec_module(chat_mail)

ACCOUNTS = ("vz", "hm", "db")


class Accounts(unittest.TestCase):
    """The mail store's remote accounts, fixed for the test."""

    def setUp(self):
        for target in (common, chat_mail):
            name = "mailbox_accounts" if target is common else "remote_accounts"
            patcher = unittest.mock.patch.object(target, name, lambda: ACCOUNTS)
            patcher.start()
            self.addCleanup(patcher.stop)


class GrantParsingTests(Accounts):

    def test_a_mailbox_grant_allows_the_wrapper_for_that_account_only(self):
        self.assertEqual(common.tools_for_grants(["mailbox:hm"]),
                         [f"Bash({common.CHAT_MAIL} hm *)"])

    def test_two_boxes_are_two_entries(self):
        self.assertEqual(common.tools_for_grants(["mailbox:hm", "mailbox:vz", "mailbox:hm"]),
                         [f"Bash({common.CHAT_MAIL} hm *)",
                          f"Bash({common.CHAT_MAIL} vz *)"])

    def test_it_mixes_with_the_fixed_grants(self):
        out = common.tools_for_grants(["history", "mailbox:db"])
        self.assertEqual(out, common.GRANT_TOOLS["history"]
                         + [f"Bash({common.CHAT_MAIL} db *)"])

    def test_it_never_grants_the_owners_archive(self):
        out = " ".join(common.tools_for_grants(["mailbox:hm"]))
        self.assertNotIn("mail-search", out)
        self.assertNotIn("mail-attach", out)

    def test_an_unknown_account_is_refused(self):
        for bad in ("mailbox:gmail", "mailbox:yahoo", "mailbox:", "mailbox:hm db",
                    "mailbox:../hm"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                common.tools_for_grants([bad])

    def test_a_bare_mailbox_is_not_a_grant(self):
        with self.assertRaises(ValueError):
            common.tools_for_grants(["mailbox"])

    def test_grant_notes_refuses_the_same_names(self):
        with self.assertRaises(ValueError):
            common.grant_notes(["mailbox:gmail"], owner="O")

    def test_the_note_names_the_account_and_the_wrapper(self):
        note = common.grant_notes(["mailbox:hm"], owner="O")
        self.assertIn(f"{common.CHAT_MAIL} hm search", note)
        self.assertIn("hm:<uid>", note)
        self.assertIn("caseworker", note)
        self.assertNotIn(" db ", note)

    def test_no_mailbox_grant_no_mailbox_note(self):
        self.assertNotIn("chat-mail", common.grant_notes(["history"], owner="O",
                                                         lookup_script="x"))

    def test_a_store_that_will_not_load_grants_nothing(self):
        with unittest.mock.patch.object(common, "mailbox_accounts", lambda: ()):
            self.assertFalse(common.known_grant("mailbox:hm"))
            with self.assertRaises(ValueError):
                common.tools_for_grants(["mailbox:hm"])


class RosterTests(Accounts):

    def roster(self, row):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "friends.json"
        path.write_text(json.dumps({"chats": {"a@lid": row}, "people": {}}))
        with unittest.mock.patch.object(sys, "stderr", io.StringIO()):
            return friends.load_roster(path).chats["a@lid"]

    def test_a_mailbox_grant_loads(self):
        chat = self.roster({"label": "H", "grants": ["mailbox:hm", "history"]})
        self.assertEqual(chat.grants, ["mailbox:hm", "history"])

    def test_an_unknown_mailbox_costs_the_grants(self):
        chat = self.roster({"label": "H", "grants": ["mailbox:nobody"]})
        self.assertEqual(chat.grants, [])

    def test_case_files_round_trip(self):
        chat = self.roster({"label": "H", "case_files": ["notes/h.*", "out/h-*"]})
        self.assertEqual(chat.case_files, ["notes/h.*", "out/h-*"])
        self.assertEqual(chat.to_json()["case_files"], ["notes/h.*", "out/h-*"])

    def test_case_files_outside_the_lane_are_dropped(self):
        for bad in (["/etc/*"], ["../vz/*"], ["~/x"], "notes/h.*", [3]):
            with self.subTest(bad=bad):
                self.assertEqual(self.roster({"label": "H", "case_files": bad}).case_files, [])


class WrapperTests(Accounts):

    def refused(self, fn, *args):
        with self.assertRaises(chat_mail.Refused) as cm:
            fn(*args)
        return str(cm.exception)

    def test_search_pins_the_account_and_ends_the_options(self):
        cmd = chat_mail.search_cmd("hm", ["from:ontario.ca", "-newsletter", "--limit", "5"])
        self.assertEqual(cmd[1:], ["--remote", "hm", "--limit", "5", "--",
                                   "from:ontario.ca", "-newsletter"])

    def test_search_refuses_every_override(self):
        for extra in (["--remote", "db"], ["--remote=db"], ["--rem", "db"],
                      ["--account", "gmail"], ["--all"], ["--clear-remote-cache"],
                      ["--", "--remote", "db"]):
            with self.subTest(extra=extra):
                self.refused(chat_mail.search_cmd, "hm", ["x"] + extra)

    def test_search_caps_the_limit(self):
        cmd = chat_mail.search_cmd("hm", ["x", "--limit=999"])
        self.assertEqual(cmd[cmd.index("--limit") + 1], str(chat_mail.MAX_LIMIT))
        self.refused(chat_mail.search_cmd, "hm", ["x", "--limit", "many"])

    def test_search_needs_a_word(self):
        self.refused(chat_mail.search_cmd, "hm", ["--limit", "3"])

    def test_show_takes_its_own_ref(self):
        self.assertEqual(chat_mail.show_cmd("hm", ["hm:42"])[1:], ["hm:42"])
        self.assertEqual(chat_mail.show_cmd("hm", ["hm:42", "--refresh"])[1:],
                         ["hm:42", "--refresh"])

    def test_show_refuses_a_foreign_ref(self):
        self.assertIn("another mailbox", self.refused(chat_mail.show_cmd, "hm", ["db:42"]))

    def test_show_refuses_an_archive_cid(self):
        # mail-show would open the owner's archive for a bare cid prefix.
        for ref in ("4f623d6a", "hm:42:1", "hm:", "hm:abc", "HM:42"):
            with self.subTest(ref=ref):
                self.refused(chat_mail.show_cmd, "hm", [ref])

    def test_show_takes_one_ref_only(self):
        self.refused(chat_mail.show_cmd, "hm", ["hm:1", "hm:2"])
        self.refused(chat_mail.show_cmd, "hm", ["hm:1", "--raw"])

    def test_attach_refuses_a_foreign_ref(self):
        self.refused(chat_mail.parse_attach, "hm", ["vz:7"])
        self.refused(chat_mail.parse_attach, "hm", ["hm:7", "0"])
        self.refused(chat_mail.parse_attach, "hm", ["hm:7", "1", "2"])

    def test_main_refuses_an_account_not_in_the_store(self):
        err = io.StringIO()
        with unittest.mock.patch.object(sys, "stderr", err), \
             unittest.mock.patch.object(chat_mail.os, "execv") as execv:
            self.assertEqual(chat_mail.main(["gmail", "search", "x"]), 2)
            self.assertEqual(chat_mail.main(["hm", "send", "x"]), 2)
            self.assertEqual(chat_mail.main(["hm", "show", "db:1"]), 2)
        execv.assert_not_called()

    def test_main_execs_mail_search_for_the_pinned_box(self):
        with unittest.mock.patch.object(chat_mail.os, "execv") as execv:
            chat_mail.main(["hm", "search", "subject:ODSP"])
        argv = execv.call_args[0][1]
        self.assertTrue(argv[1].endswith("/bin/mail-search"))
        self.assertEqual(argv[2:5], ["--remote", "hm", "--limit"])

    def fake_message(self):
        msg = EmailMessage()
        msg["Subject"] = "letter"
        msg.set_content("see attached")
        msg.add_attachment(b"%PDF-1.4 one", maintype="application",
                           subtype="pdf", filename="decision letter.pdf")
        msg.add_attachment(b"\x89PNG two", maintype="image", subtype="png",
                           filename="scan.png")
        return email.message_from_bytes(msg.as_bytes(), policy=email.policy.default)

    def run_attach(self, *args):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        seen = []

        def fetch(acct, uid):
            seen.append((acct, uid))
            return self.fake_message(), None

        out, err = io.StringIO(), io.StringIO()
        with unittest.mock.patch.object(attachkit, "WORK_DIR", tmp.name), \
             unittest.mock.patch.object(sys, "stdout", out), \
             unittest.mock.patch.object(sys, "stderr", err):
            chat_mail.run_attach("hm", 9, *args, fetch=fetch)
        return seen, out.getvalue(), sorted(os.listdir(tmp.name))

    def test_attach_writes_into_the_workspace(self):
        seen, out, files = self.run_attach(False, None)
        self.assertEqual(seen, [("hm", 9)])
        self.assertEqual(files, ["decision-letter.pdf", "scan.png"])

    def test_attach_one_by_number(self):
        _, _, files = self.run_attach(False, 2)
        self.assertEqual(files, ["scan.png"])

    def test_attach_list_writes_nothing(self):
        _, out, files = self.run_attach(True, None)
        self.assertEqual(files, [])
        self.assertIn("decision letter.pdf", out)


class PromptTests(Accounts):
    """What a turn is told and allowed, for a granted chat and its neighbours."""

    def setUp(self):
        super().setUp()
        patcher = unittest.mock.patch.object(w, "RESUME", True)
        patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.project = root / "odsp"
        self.project.mkdir()
        (root / "projects").mkdir()
        lanes_file = root / "lanes.json"
        lanes_file.write_text(json.dumps({"lanes": {
            "o": {"dir": str(self.project), "session": "S", "label": "ODSP casework"},
        }}))
        for p in (unittest.mock.patch.dict(os.environ, {"WHATSAPP_LANES_FILE": str(lanes_file)}),
                  unittest.mock.patch.object(lanes, "PROJECTS_ROOT", root / "projects")):
            p.start()
            self.addCleanup(p.stop)

    def run_turn(self, chat):
        seen = {}

        def fake_run(cmd, prompt, timeout, on_tool=None, env=None, cwd=None):
            seen["tools"] = cmd[cmd.index("--allowedTools") + 1]
            seen["prompt"] = prompt
            return 0, {"result": "ok", "session_id": "NEW"}, "", "m"

        with unittest.mock.patch.object(w, "run_streaming_turn", fake_run), \
             unittest.mock.patch.object(w, "sandbox_cmd",
                                        lambda cmd, write_dirs=(): list(cmd)), \
             unittest.mock.patch.object(w.chat_brief, "brief_note", lambda *a, **k: ""), \
             unittest.mock.patch.object(w.usage_budget, "record", lambda *a, **k: None), \
             unittest.mock.patch.object(w.usage_budget, "summary", lambda *a, **k: None):
            w.classify_and_answer(chat, "Anna", "Anna", "що прийшло?",
                                  "HISTORY", "", "", "")
        return seen

    def test_a_granted_chat_is_told_and_allowed(self):
        chat = friends.FriendChat("a@lid", label="Anna", lane="o",
                                  grants=["mailbox:hm"],
                                  case_files=["notes/anna.*", "out/anna-*"])
        seen = self.run_turn(chat)
        self.assertIn(f"Bash({common.CHAT_MAIL} hm *)", seen["tools"])
        self.assertIn(f"{common.CHAT_MAIL} hm search", seen["prompt"])
        self.assertIn("`notes/anna.*`, `out/anna-*`", seen["prompt"])

    def test_a_neighbour_on_the_same_lane_gets_neither(self):
        # Somebody else's relative, pinned to the same case: no mailbox, no
        # pointer at anyone's files, and the project rule still there.
        chat = friends.FriendChat("k@lid", label="Daria", lane="o",
                                  person="Bohdan")
        seen = self.run_turn(chat)
        self.assertNotIn("chat-mail", seen["tools"])
        self.assertNotIn("chat-mail", seen["prompt"])
        self.assertNotIn("own files in it", seen["prompt"])
        self.assertIn("not only about", seen["prompt"])

    def test_case_files_need_a_lane(self):
        chat = friends.FriendChat("a@lid", label="Anna", case_files=["notes/anna.*"])
        self.assertNotIn("notes/anna", self.run_turn(chat)["prompt"])


if __name__ == "__main__":
    unittest.main()
