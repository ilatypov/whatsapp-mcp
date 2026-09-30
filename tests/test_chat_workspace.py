"""Tests for the per-watch attachment workspace.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

The rule being pinned: a watcher that answers several different people gives
each watch -- a person and every chat that is them -- its own directory under
attachments/. That directory is the write grant handed to that chat's turn,
the sandbox the maker scripts run under, and the only place a FILE: offer may
point when the turn is over. So a file made for one friend is not readable,
not writable and not offerable from another friend's chat, however the
conversation there goes.
"""

import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("WHATSAPP_FRIENDS_LOG",
                       os.path.join(tempfile.gettempdir(), "friend_ai_watcher_test.log"))

import file_offers  # noqa: E402
import friends  # noqa: E402
import wa_watcher_common as common  # noqa: E402


class SlugCase(unittest.TestCase):
    def test_a_person_keeps_their_name(self):
        self.assertEqual(common.attach_slug("person:anna"), "person-anna")

    def test_a_jid_keeps_its_number_and_names_its_domain(self):
        self.assertEqual(common.attach_slug("142580415205463@lid"),
                         "142580415205463-lid")
        self.assertEqual(common.attach_slug("14375551234@s.whatsapp.net"),
                         "14375551234-dm")
        self.assertEqual(common.attach_slug("120363000000@g.us"),
                         "120363000000-group")

    def test_one_number_on_two_domains_is_two_directories(self):
        self.assertNotEqual(common.attach_slug("123@lid"),
                            common.attach_slug("123@s.whatsapp.net"))

    def test_two_names_in_another_alphabet_do_not_share_a_directory(self):
        # The point of the split is that no two watches are handed the same
        # directory, so a name the pattern cannot spell becomes a digest
        # rather than an empty string every such name would collide on.
        one = common.attach_slug("person:Анна")
        two = common.attach_slug("person:Георгий")
        self.assertNotEqual(one, two)
        self.assertTrue(one.startswith("person-"))
        self.assertRegex(one, r"^person-[a-z0-9.\-_]+$")

    def test_a_missing_key_still_names_something(self):
        self.assertEqual(common.attach_slug(""), "chat")


class DirCase(unittest.TestCase):
    def test_the_directory_sits_under_the_attachment_directory(self):
        path = common.chat_attach_dir("person:anna")
        self.assertEqual(path, os.path.join(common.CHAT_ATTACH_ROOT, "person-anna"))
        self.assertTrue(path.startswith(common.ATTACH_DIR + os.sep))

    def test_it_is_only_created_when_asked_for(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "chats")
            with unittest.mock.patch.object(common, "CHAT_ATTACH_ROOT", root):
                path = common.chat_attach_dir("person:anna")
                self.assertFalse(os.path.isdir(path))
                self.assertTrue(os.path.isdir(common.chat_attach_dir(
                    "person:anna", make=True)))

    def test_the_write_grant_is_scoped_to_that_directory(self):
        rule = common.authoring_tools(common.chat_attach_dir("person:anna"))[0]
        self.assertEqual(rule, "Edit(~/whatsapp-mcp/attachments/chats/person-anna/**)")
        # Tilde-relative, or a file rule matches nothing at all.
        self.assertTrue(rule.startswith("Edit(~/"))

    def test_the_unscoped_grant_is_unchanged_for_the_watchers_that_share_one(self):
        self.assertEqual(common.AUTHORING_TOOLS, common.authoring_tools())
        self.assertIn(common.ATTACH_DIR_RULE, common.AUTHORING_TOOLS[0])

    def test_the_instructions_name_the_directory_the_bot_writes_to(self):
        text = common.authoring_instructions("/tmp/space")
        self.assertIn("Write a spec file under /tmp/space", text)
        self.assertIn(common.ATTACH_DIR, common.AUTHORING_INSTRUCTIONS)


class EnvCase(unittest.TestCase):
    def test_the_workspace_is_passed_as_a_relative_subdirectory(self):
        env = common.attach_env(common.chat_attach_dir("person:anna"),
                               ["a@lid", "b@s.whatsapp.net"])
        self.assertEqual(env[common.ATTACH_SUBDIR_ENV], "chats/person-anna")
        self.assertEqual(env[common.MEDIA_SUBDIRS_ENV],
                         "a@lid" + os.pathsep + "b@s.whatsapp.net")

    def test_nothing_is_set_when_nothing_is_narrowed(self):
        env = common.attach_env(base={"PATH": "/bin"})
        self.assertNotIn(common.ATTACH_SUBDIR_ENV, env)
        self.assertNotIn(common.MEDIA_SUBDIRS_ENV, env)

    def test_the_rest_of_the_environment_comes_along(self):
        env = common.attach_env("x", base={"PATH": "/bin"})
        self.assertEqual(env["PATH"], "/bin")


class AttachkitSandboxCase(unittest.TestCase):
    """attachkit resolves the narrowing itself, in the child process."""

    def _probe(self, **env):
        code = ("import sys; sys.path.insert(0, %r); import attachkit as a; "
                "print(a.WORK_DIR); print('\\n'.join(a.INPUT_ROOTS))"
                % str(ROOT / "attachment_tools"))
        return subprocess.run([sys.executable, "-c", code],
                              env={**os.environ, **env},
                              capture_output=True, text=True)

    def test_unset_leaves_the_whole_attachment_directory(self):
        out = self._probe(WHATSAPP_ATTACH_SUBDIR="", WHATSAPP_MEDIA_SUBDIRS="")
        self.assertEqual(out.returncode, 0, out.stderr)
        lines = out.stdout.split()
        self.assertEqual(lines[0], str(ROOT / "attachments"))
        self.assertIn(str(ROOT / "whatsapp-bridge" / "store"), lines)

    def test_a_subdirectory_becomes_the_only_place_a_result_is_written(self):
        out = self._probe(WHATSAPP_ATTACH_SUBDIR="chats/person-anna",
                          WHATSAPP_MEDIA_SUBDIRS="a@lid")
        self.assertEqual(out.returncode, 0, out.stderr)
        work, *roots = out.stdout.split()
        self.assertEqual(work, str(ROOT / "attachments" / "chats" / "person-anna"))
        self.assertEqual(roots, [work, str(ROOT / "whatsapp-bridge" / "store" / "a@lid")])

    def test_climbing_out_of_the_attachment_directory_is_refused(self):
        out = self._probe(WHATSAPP_ATTACH_SUBDIR="../../etc")
        self.assertEqual(out.returncode, 2)
        self.assertIn("must be inside", out.stderr)

    def test_an_absolute_media_directory_is_refused(self):
        out = self._probe(WHATSAPP_MEDIA_SUBDIRS="/etc")
        self.assertEqual(out.returncode, 2)
        self.assertIn("must be inside", out.stderr)


class InsideCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.mine = Path(self.tmp.name) / "mine"
        self.theirs = Path(self.tmp.name) / "theirs"
        self.mine.mkdir()
        self.theirs.mkdir()

    def test_a_file_in_the_workspace_is_allowed(self):
        f = self.mine / "q3.pdf"
        f.write_bytes(b"pdf")
        self.assertTrue(file_offers.inside(str(f), [str(self.mine)]))

    def test_another_conversations_file_is_not(self):
        f = self.theirs / "q3.pdf"
        f.write_bytes(b"pdf")
        self.assertFalse(file_offers.inside(str(f), [str(self.mine)]))

    def test_a_symlink_pointing_out_of_the_workspace_is_not(self):
        target = self.theirs / "secret.pdf"
        target.write_bytes(b"pdf")
        link = self.mine / "innocent.pdf"
        link.symlink_to(target)
        self.assertFalse(file_offers.inside(str(link), [str(self.mine)]))

    def test_a_path_next_to_the_workspace_does_not_count_as_inside_it(self):
        self.assertFalse(file_offers.inside(str(self.mine) + "-other/x.pdf",
                                            [str(self.mine)]))

    def test_no_roots_allows_nothing(self):
        self.assertFalse(file_offers.inside("/tmp/x.pdf", []))

    def test_offers_are_split_into_kept_and_refused(self):
        pairs = [(str(self.mine / "a.pdf"), "mine"),
                 (str(self.theirs / "b.pdf"), "theirs")]
        kept, refused = file_offers.split(pairs, [str(self.mine)])
        self.assertEqual([p for p, _ in kept], [str(self.mine / "a.pdf")])
        self.assertEqual([p for p, _ in refused], [str(self.theirs / "b.pdf")])


class RecordCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Path(self.tmp.name) / "file_offers.json"
        self.mine = Path(self.tmp.name) / "mine"
        self.mine.mkdir()
        patch = unittest.mock.patch.object(
            file_offers, "offers_path", lambda: self.store)
        patch.start()
        self.addCleanup(patch.stop)

    def test_an_offer_from_outside_is_refused_and_never_written_down(self):
        text = f"Here it is.\nFILE: /etc/passwd  (the list)"
        clean, records, refused = file_offers.record_offers(
            text, "chat:Anna", "a@lid", "Anna", roots=[str(self.mine)])
        self.assertEqual(clean, "Here it is.")
        self.assertEqual(records, [])
        self.assertEqual([p for p, _ in refused], ["/etc/passwd"])
        self.assertEqual(file_offers.load(), [])

    def test_the_line_comes_out_of_the_reply_either_way(self):
        # A path on somebody's phone is noise whether or not the machine was
        # willing to stand behind it.
        clean, _, _ = file_offers.record_offers(
            "Look.\nFILE: /etc/passwd", "chat:A", "a@lid", roots=[str(self.mine)])
        self.assertNotIn("FILE:", clean)

    def test_one_of_two_offers_can_survive(self):
        good = self.mine / "q3.pdf"
        good.write_bytes(b"pdf")
        text = f"Two.\nFILE: {good}  (a chart)\nFILE: /etc/passwd"
        _, records, refused = file_offers.record_offers(
            text, "chat:A", "a@lid", roots=[str(self.mine)])
        self.assertEqual([r["name"] for r in records], ["q3.pdf"])
        self.assertEqual(len(refused), 1)

    def test_no_roots_given_means_the_old_unchecked_behaviour(self):
        _, records, refused = file_offers.record_offers(
            "FILE: /tmp/anything.pdf", "lane:vz", "vz")
        self.assertEqual(len(records), 1)
        self.assertEqual(refused, [])


class WorkspaceCase(unittest.TestCase):
    def setUp(self):
        import friend_ai_watcher as watcher
        self.watcher = watcher
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "chats"
        patch = unittest.mock.patch.object(common, "CHAT_ATTACH_ROOT", str(self.root))
        patch.start()
        self.addCleanup(patch.stop)
        self.roster = friends.Roster(chats={
            "a@lid": friends.FriendChat("a@lid", label="Anna", person="anna"),
            "a2@s.whatsapp.net": friends.FriendChat(
                "a2@s.whatsapp.net", label="Anna phone", person="anna"),
            "h@lid": friends.FriendChat("h@lid", label="Heorhii", person="heorhii"),
        })

    def space(self, jid, make=True):
        return self.watcher.workspace_for(self.roster, self.roster.chats[jid],
                                         make=make)

    def test_linked_chats_share_one_directory(self):
        self.assertEqual(self.space("a@lid").dir,
                         self.space("a2@s.whatsapp.net").dir)

    def test_two_people_do_not(self):
        self.assertNotEqual(self.space("a@lid").dir, self.space("h@lid").dir)

    def test_an_offer_may_name_the_media_of_the_chats_that_are_this_person(self):
        space = self.space("a@lid")
        roots = space.offer_roots
        self.assertIn(os.path.join(common.MEDIA_ROOT, "a2@s.whatsapp.net"), roots)
        self.assertNotIn(os.path.join(common.MEDIA_ROOT, "h@lid"), roots)

    def test_the_environment_narrows_the_maker_scripts_to_the_same_places(self):
        env = self.space("a@lid").env()
        self.assertTrue(env[common.ATTACH_SUBDIR_ENV].endswith("person-anna"))
        self.assertIn("a2@s.whatsapp.net", env[common.MEDIA_SUBDIRS_ENV])
        self.assertNotIn("h@lid", env[common.MEDIA_SUBDIRS_ENV])

    def test_an_empty_workspace_says_nothing_in_the_prompt(self):
        self.assertEqual(self.space("a@lid").note(), "")

    def test_files_already_made_are_listed_for_the_turn(self):
        space = self.space("a@lid")
        (Path(space.dir) / "q3.png").write_bytes(b"png")
        note = space.note()
        self.assertIn("q3.png", note)
        self.assertIn("Files already made for this conversation", note)

    def test_the_listing_marks_what_the_owner_already_sent(self):
        space = self.space("a@lid")
        made = Path(space.dir) / "q3.png"
        made.write_bytes(b"png")
        with unittest.mock.patch.object(
                file_offers, "load",
                lambda *a, **k: [{"path": str(made), "status": file_offers.SENT}]):
            self.assertIn("already sent", space.note())

    def test_another_conversations_file_is_not_listed(self):
        mine = self.space("a@lid")
        theirs = self.space("h@lid")
        (Path(theirs.dir) / "theirs.pdf").write_bytes(b"pdf")
        self.assertEqual(mine.note(), "")


class TurnCase(unittest.TestCase):
    """What the turn is actually launched with."""

    def setUp(self):
        import friend_ai_watcher as watcher
        self.watcher = watcher

    def test_the_grant_is_the_chats_own_directory_not_the_shared_one(self):
        grant = self.watcher.allowed_tools("/tmp/space/anna")
        self.assertIn("Edit(/tmp/space/anna/**)", grant)
        self.assertNotIn(f"Edit({common.ATTACH_DIR_RULE}/**)", grant)
        # The rest of the allowlist is untouched.
        self.assertIn("make-photo", grant)
        self.assertIn("Read", grant)

    def test_the_prompt_names_the_workspace_and_what_it_already_holds(self):
        space = self.watcher.Workspace("/tmp/space/anna", ["a@lid"])
        with unittest.mock.patch.object(
                self.watcher, "run_streaming_turn",
                return_value=(0, {"result": "SKIP", "session_id": "s"}, "", "m")) as run, \
             unittest.mock.patch.object(self.watcher, "watcher_progress",
                                        lambda *a, **k: None), \
             unittest.mock.patch.object(space, "note",
                                        lambda *a, **k: "Files already made: q3.png\n"):
            self.watcher.classify_and_answer(
                friends.FriendChat("a@lid", label="Anna"), "Anna", "Anna",
                "hi", "", "", "", "", space=space)
        cmd, prompt = run.call_args[0][0], run.call_args[0][1]
        self.assertIn("Edit(/tmp/space/anna/**)", " ".join(cmd))
        self.assertIn("/tmp/space/anna", prompt)
        self.assertIn("Files already made: q3.png", prompt)
        self.assertIn("refused by the watcher", prompt)
        self.assertEqual(run.call_args[1]["env"][common.ATTACH_SUBDIR_ENV],
                         os.path.relpath("/tmp/space/anna", common.ATTACH_DIR))

    def test_a_turn_with_no_workspace_still_runs_unscoped(self):
        # Nothing in the friend watcher calls it that way, but the signature
        # keeps working for the family watcher and the tests.
        with unittest.mock.patch.object(
                self.watcher, "run_streaming_turn",
                return_value=(0, {"result": "SKIP", "session_id": "s"}, "", "m")) as run, \
             unittest.mock.patch.object(self.watcher, "watcher_progress",
                                        lambda *a, **k: None):
            self.watcher.classify_and_answer(
                friends.FriendChat("a@lid", label="Anna"), "Anna", "Anna",
                "hi", "", "", "", "")
        self.assertIsNone(run.call_args[1]["env"])


class DispatchCase(unittest.TestCase):
    """The reply comes back, and the watcher decides what its FILE: line meant."""

    ROW = ("MSGID", "make me a chart", "2026-09-21 10:00:00+00:00", 0, None, None, None)

    def setUp(self):
        import drafts
        import friend_ai_watcher as watcher
        self.w = watcher
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["WHATSAPP_DRAFTS_FILE"] = str(Path(self.tmp.name) / "drafts.json")
        self.addCleanup(lambda: os.environ.pop("WHATSAPP_DRAFTS_FILE", None))
        self.store = Path(self.tmp.name) / "file_offers.json"
        self.notices = []
        patches = {
            "_fetch_history": lambda *a, **k: [],
            "build_media_note": lambda *a, **k: "",
            "resolve_quoted_message": lambda *a, **k: "",
            "maybe_fetch_referenced_media": lambda *a, **k: "",
            "language_samples": lambda chat, extra=(): list(extra),
            "should_quote": lambda chat, ts: False,
            "notify_owner": lambda *a, **k: None,
            "notify_offers": lambda *a, **k: None,
            "notify_refused": lambda label, refused: self.notices.append(refused),
            "log": lambda msg: None,
            "_send_reply": lambda *a, **k: {"message_id": "MSG1"},
        }
        for name, fn in patches.items():
            patch = unittest.mock.patch.object(self.w, name, fn)
            patch.start()
            self.addCleanup(patch.stop)
        for target, name, value in (
                (common, "CHAT_ATTACH_ROOT", str(Path(self.tmp.name) / "chats")),
                (file_offers, "offers_path", lambda: self.store)):
            patch = unittest.mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.roster = friends.Roster(chats={}, path=Path(self.tmp.name) / "roster.json")
        self.chat = friends.FriendChat("a@lid", label="Anna", kind="dm",
                                      mode="draft", person="anna")
        self.roster.chats["a@lid"] = self.chat

    def answer(self, text):
        return unittest.mock.patch.object(
            self.w, "classify_and_answer", lambda *a, **k: (text, None, "Sonnet 5"))

    def workspace_file(self, name="q3.png"):
        space = self.w.workspace_for(self.roster, self.chat)
        path = Path(space.dir) / name
        path.write_bytes(b"png")
        return path

    def test_a_file_from_the_chats_own_directory_becomes_an_offer(self):
        made = self.workspace_file()
        with self.answer(f"here it is\nFILE: {made}  (a chart)"):
            self.w.handle_message(self.roster, self.chat, self.ROW, {})
        records = file_offers.load(self.store)
        self.assertEqual([r["name"] for r in records], ["q3.png"])
        self.assertEqual(self.notices, [])
        import drafts
        self.assertEqual([d["text"] for d in drafts.pending()], ["here it is"])

    def test_another_conversations_file_is_refused_and_the_owner_told(self):
        theirs = Path(self.w.chat_attach_dir("person:heorhii", make=True)) / "theirs.pdf"
        theirs.write_bytes(b"pdf")
        with self.answer(f"as you asked\nFILE: {theirs}  (their file)"):
            self.w.handle_message(self.roster, self.chat, self.ROW, {})
        self.assertEqual(file_offers.load(self.store), [])
        self.assertEqual([p for p, _ in self.notices[0]], [str(theirs)])
        # The words still go: the reply stands on its own without the file.
        import drafts
        self.assertEqual([d["text"] for d in drafts.pending()], ["as you asked"])

    def test_a_photo_from_this_chats_own_media_is_allowed(self):
        media = Path(common.MEDIA_ROOT) / "a@lid"
        with unittest.mock.patch.object(file_offers, "inside") as inside:
            inside.return_value = True
            with self.answer(f"look\nFILE: {media}/IMG.jpg"):
                self.w.handle_message(self.roster, self.chat, self.ROW, {})
        roots = inside.call_args[0][1]
        self.assertIn(str(media), roots)

    def test_an_attach_line_is_held_to_the_same_rule(self):
        # The friend watcher never sends a file itself, so an ATTACH: line is
        # treated as an offer -- and checked like one.
        with self.answer("done\nATTACH: /etc/passwd"):
            self.w.handle_message(self.roster, self.chat, self.ROW, {})
        self.assertEqual(file_offers.load(self.store), [])
        self.assertEqual([p for p, _ in self.notices[0]], ["/etc/passwd"])


class RefusalNoticeCase(unittest.TestCase):
    def setUp(self):
        import friend_ai_watcher as watcher
        self.watcher = watcher

    def notice(self, refused):
        sent = []
        with unittest.mock.patch.object(self.watcher, "NOTIFY", True), \
             unittest.mock.patch.object(self.watcher, "NOTIFY_JID", "me@s.whatsapp.net"), \
             unittest.mock.patch.object(self.watcher, "_send_reply",
                                        lambda jid, prefix, text, **k: sent.append(text)):
            self.watcher.notify_refused("Anna", refused)
        return sent

    def test_the_owner_hears_that_a_file_was_reached_for(self):
        sent = self.notice([("/home/ilgiz/whatsapp-mcp/attachments/chats/person-heorhii/x.pdf", "")])
        self.assertEqual(len(sent), 1)
        self.assertIn("outside its own", sent[0])
        self.assertIn("person-heorhii/x.pdf", sent[0])

    def test_nothing_refused_is_nothing_to_say(self):
        self.assertEqual(self.notice([]), [])

    def test_a_flood_of_paths_is_cut_short(self):
        sent = self.notice([(f"/tmp/{i}.pdf", "") for i in range(9)])
        self.assertEqual(sent[0].count("/tmp/"), 4)


if __name__ == "__main__":
    unittest.main()
