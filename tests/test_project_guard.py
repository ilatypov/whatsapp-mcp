"""Tests for the fence that keeps a chat's turn out of the project lanes.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

The rule being pinned: a friend's or the family's turn writes its own
attachment workspace and nothing else. Every lane's project directory, every
lane's transcript, and this checkout are read-only to it -- in the mount
namespace the child runs in, and again in the permission deny list for a host
that cannot make one. The one route a file made in a chat has into a project
is an offer the owner releases by hand, and an offer is not a write.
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

import wa_watcher_common as common  # noqa: E402


class GuardedDirsCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def lanes_file(self, dirs):
        path = Path(self.tmp.name) / "lanes.json"
        rows = {f"l{i}": {"dir": d, "session": f"sess-{i}"}
                for i, d in enumerate(dirs)}
        path.write_text('{"lanes": %s}' % __import__("json").dumps(rows))
        return path

    def test_the_lanes_and_the_checkout_are_guarded(self):
        project = Path(self.tmp.name) / "medical"
        project.mkdir()
        path = self.lanes_file([str(project)])
        with unittest.mock.patch.dict(os.environ,
                                      {"WHATSAPP_LANES_FILE": str(path)}):
            dirs = common.project_dirs()
        self.assertIn(str(project.resolve()), dirs)
        self.assertIn(os.path.realpath(common.PROJECT_DIR), dirs)

    def test_a_lane_directory_that_is_gone_is_skipped(self):
        path = self.lanes_file([str(Path(self.tmp.name) / "never-existed")])
        with unittest.mock.patch.dict(os.environ,
                                      {"WHATSAPP_LANES_FILE": str(path)}):
            dirs = common.project_dirs()
        self.assertFalse([d for d in dirs if "never-existed" in d])

    def test_an_unreadable_lane_map_still_guards_the_checkout(self):
        with unittest.mock.patch.dict(
                os.environ, {"WHATSAPP_LANES_FILE": "/nonexistent/lanes.json"}):
            dirs = common.project_dirs()
        self.assertEqual(dirs[0], os.path.realpath(common.PROJECT_DIR))

    def test_an_extra_directory_can_be_named_in_the_environment(self):
        extra = Path(self.tmp.name) / "elsewhere"
        extra.mkdir()
        with unittest.mock.patch.dict(
                os.environ, {common.GUARDED_DIRS_ENV: str(extra)}):
            dirs = common.project_dirs()
        self.assertIn(str(extra.resolve()), dirs)

    def test_no_duplicates(self):
        dirs = common.project_dirs()
        self.assertEqual(len(dirs), len(set(dirs)))


class GuardRulesCase(unittest.TestCase):
    def test_a_project_becomes_a_deny_rule(self):
        home = os.path.expanduser("~")
        rules = common.guard_rules([os.path.join(home, "medical")])
        self.assertEqual(rules, ["Edit(~/medical/**)"])

    def test_the_directory_holding_the_workspace_is_left_to_the_mount(self):
        # A rule denying the checkout would deny the workspace inside it, and
        # deny beats allow -- so the checkout is not in the rule list at all.
        self.assertEqual(common.guard_rules([common.PROJECT_DIR]), [])

    def test_the_rules_never_cover_the_attachment_directory(self):
        for rule in common.guard_rules():
            prefix = rule[len("Edit("):-len("/**)")]
            expanded = os.path.expanduser(prefix) + os.sep
            self.assertFalse(common.ATTACH_DIR.startswith(expanded), rule)

    def test_both_watchers_deny_the_projects(self):
        import friend_ai_watcher
        import family_ai_watcher
        for watcher in (friend_ai_watcher, family_ai_watcher):
            self.assertIn("Bash(sudo *)", watcher.DISALLOWED_TOOLS)
            for rule in common.guard_rules():
                self.assertIn(rule, watcher.DISALLOWED_TOOLS)


class SandboxCmdCase(unittest.TestCase):
    def test_the_command_is_the_tail_of_the_wrapper(self):
        cmd = ["claude", "-p", "--model", "sonnet"]
        wrapped = common.sandbox_cmd(cmd, write_dirs=[common.ATTACH_DIR])
        self.assertEqual(wrapped[-len(cmd):], cmd)

    def test_the_projects_are_bound_read_only(self):
        wrapped = common.sandbox_cmd(["claude"])
        if wrapped[0] != "bwrap":
            self.skipTest("no mount namespace on this host")
        for d in common.project_dirs():
            self.assertIn("--ro-bind", wrapped)
            self.assertIn(d, wrapped)

    def test_the_workspace_is_bound_after_the_read_only_parent(self):
        # Order is the whole trick: bwrap applies binds as given, so the
        # writable workspace has to come after the read-only checkout that
        # holds it.
        with tempfile.TemporaryDirectory() as tmp:
            wrapped = common.sandbox_cmd(["claude"], write_dirs=[tmp])
            if wrapped[0] != "bwrap":
                self.skipTest("no mount namespace on this host")
            self.assertLess(wrapped.index("--ro-bind"), wrapped.index("--bind"))
            self.assertEqual(wrapped[wrapped.index("--bind") + 1], tmp)

    def test_a_write_directory_that_does_not_exist_is_not_bound(self):
        wrapped = common.sandbox_cmd(["claude"], write_dirs=["/nonexistent/ws"])
        self.assertNotIn("/nonexistent/ws", wrapped)

    def test_the_guard_can_be_turned_off(self):
        with unittest.mock.patch.object(common, "SANDBOX", False):
            self.assertEqual(common.sandbox_cmd(["claude", "-p"]),
                             ["claude", "-p"])

    def test_a_host_without_bwrap_returns_the_command_unchanged(self):
        with unittest.mock.patch.object(common, "bwrap_ok", lambda: True):
            self.assertEqual(common.sandbox_cmd(["claude"])[0], "bwrap")
        with unittest.mock.patch.object(common, "bwrap_ok", lambda: False):
            self.assertEqual(common.sandbox_cmd(["claude"]), ["claude"])

    def test_the_wrapper_dies_with_the_watcher(self):
        wrapped = common.sandbox_cmd(["claude"])
        if wrapped[0] != "bwrap":
            self.skipTest("no mount namespace on this host")
        self.assertIn("--die-with-parent", wrapped)


class RealFenceCase(unittest.TestCase):
    """The fence as the kernel sees it, not as the argument list reads."""

    def setUp(self):
        if not (common.SANDBOX and common.bwrap_ok()):
            self.skipTest("no mount namespace on this host")

    def run_in_fence(self, script, write_dirs=()):
        cmd = common.sandbox_cmd(["/bin/sh", "-c", script],
                                 write_dirs=write_dirs)
        return subprocess.run(cmd, capture_output=True, text=True, timeout=60)

    def test_a_project_cannot_be_written(self):
        target = os.path.join(common.project_dirs()[0], ".guard-probe")
        out = self.run_in_fence(f"touch {target} 2>&1")
        self.assertIn("Read-only", out.stdout)
        self.assertFalse(os.path.exists(target))

    def test_a_project_can_still_be_read(self):
        out = self.run_in_fence(f"ls {common.project_dirs()[0]} >/dev/null"
                                f" && echo read-ok")
        self.assertIn("read-ok", out.stdout)

    def test_the_workspace_can_be_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self.run_in_fence(f"touch {tmp}/made && echo write-ok",
                                    write_dirs=[tmp])
            self.assertIn("write-ok", out.stdout)


if __name__ == "__main__":
    unittest.main()
