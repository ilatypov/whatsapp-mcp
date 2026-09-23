"""Tests for bin/install-claude.sh -- lending a project's skills to Claude Code.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root, or this file on its own.

Nothing here touches the real ~/.claude: the script takes the config
directory from CLAUDE_CONFIG_DIR and the project from its argument, so a whole
install runs inside a temporary directory.

What is pinned is the part that is easy to get wrong by hand: a skill has one
copy and two possible homes (everyone's ~/.claude, or this project's own
.claude), an undeclared link is cleaned up, and another installer's links --
~/spells/bin/install.sh writes into the same directory -- are never touched.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "bin" / "install-claude.sh"

MANIFEST = """\
# a comment, and a blank line follow
global   skills/alpha
project  skills/beta
memory   var/memory
"""


class InstallCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.project = base / "proj"
        self.claude = base / "dot-claude"
        for name in ("alpha", "beta"):
            (self.project / "skills" / name).mkdir(parents=True)
            (self.project / "skills" / name / "SKILL.md").write_text("x\n")
        self.write_manifest(MANIFEST)
        self.slug = str(self.project).replace("/", "-")

    def write_manifest(self, text):
        (self.project / "claude-assets.conf").write_text(text)

    def run_install(self, *flags):
        env = dict(os.environ, CLAUDE_CONFIG_DIR=str(self.claude))
        # Warnings go to stderr, the rest to stdout; the tests read both,
        # since what matters is that the script says what it did or refused.
        done = subprocess.run([str(SCRIPT), *flags, str(self.project)],
                              env=env, capture_output=True, text=True,
                              check=True)
        return done.stdout + done.stderr

    @property
    def global_link(self):
        return self.claude / "skills" / "alpha"

    @property
    def project_link(self):
        return self.project / ".claude" / "skills" / "beta"

    @property
    def memory_link(self):
        return self.claude / "projects" / self.slug / "memory"

    def test_a_dry_run_changes_nothing(self):
        out = self.run_install("--dry-run")
        self.assertIn("would link", out)
        self.assertFalse(self.global_link.exists())
        self.assertFalse(self.project_link.exists())

    def test_scope_decides_which_claude_directory_it_lands_in(self):
        self.run_install()
        self.assertTrue(self.global_link.is_symlink())
        self.assertTrue(self.project_link.is_symlink())
        self.assertEqual(os.readlink(self.global_link),
                         str(self.project / "skills" / "alpha"))
        self.assertEqual(os.readlink(self.project_link),
                         str(self.project / "skills" / "beta"))

    def test_nothing_is_copied_so_an_edit_is_seen_through_the_link(self):
        self.run_install()
        (self.project / "skills" / "alpha" / "SKILL.md").write_text("edited\n")
        self.assertEqual((self.global_link / "SKILL.md").read_text(), "edited\n")

    def test_installing_twice_is_the_same_as_installing_once(self):
        self.run_install()
        self.run_install()
        self.assertTrue(self.global_link.is_symlink())

    def test_an_undeclared_skill_stops_being_installed(self):
        self.run_install()
        self.write_manifest("project  skills/beta\n")
        out = self.run_install()
        self.assertIn("removed stray link", out)
        self.assertFalse(self.global_link.is_symlink())
        self.assertTrue(self.project_link.is_symlink())

    def test_another_installers_links_are_left_alone(self):
        # ~/spells/bin/install.sh writes into the same directory; each
        # installer only removes links pointing into its own tree.
        elsewhere = Path(self.tmp.name) / "spells" / "skills" / "gamma"
        elsewhere.mkdir(parents=True)
        (self.claude / "skills").mkdir(parents=True)
        (self.claude / "skills" / "gamma").symlink_to(elsewhere)
        self.run_install()
        self.assertTrue((self.claude / "skills" / "gamma").is_symlink())

    def test_memory_moves_into_the_project_and_is_linked_back(self):
        real = self.memory_link
        real.mkdir(parents=True)
        (real / "MEMORY.md").write_text("- a fact\n")
        self.run_install()
        self.assertTrue(self.memory_link.is_symlink())
        self.assertEqual((self.project / "var" / "memory" / "MEMORY.md").read_text(),
                         "- a fact\n")
        # And the path Claude Code writes to still works through the link.
        (self.memory_link / "new.md").write_text("x\n")
        self.assertTrue((self.project / "var" / "memory" / "new.md").exists())

    def test_two_sets_of_memory_files_are_reported_rather_than_merged(self):
        real = self.memory_link
        real.mkdir(parents=True)
        (real / "MEMORY.md").write_text("- from ~/.claude\n")
        (self.project / "var" / "memory").mkdir(parents=True)
        (self.project / "var" / "memory" / "MEMORY.md").write_text("- from here\n")
        out = self.run_install()
        self.assertIn("not merging", out)
        self.assertFalse(self.memory_link.is_symlink())
        self.assertEqual((real / "MEMORY.md").read_text(), "- from ~/.claude\n")

    def test_a_declared_but_missing_skill_is_a_warning_not_a_failure(self):
        self.write_manifest("global   skills/nowhere\n")
        out = self.run_install()
        self.assertIn("missing", out)


if __name__ == "__main__":
    unittest.main()
