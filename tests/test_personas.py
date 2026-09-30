"""Tests for wa_watcher_common.load_persona -- the loader for personas/*.md,
the per-persona voice/identity text a roster chat's `persona` field (see
friends.py's PERSONA_SLUG_RE) will one day be handed into a prompt.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

Nothing here reads the real personas/ directory: every test points
load_persona at a temporary one, so a test never depends on this machine's
own persona files (which, for personas/fam.md, name real people and are
gitignored for exactly that reason -- see .gitignore).

This landing wires nothing to load_persona -- no watcher's prompt reads a
persona yet -- so what is pinned here is the loader alone: a good slug with
a file on disk comes back as that file's text, an empty name is silently ""
(nothing to log), and everything else that could go wrong -- a bad slug, a
missing file, a slug that only looks safe until it is turned into a path --
comes back "" as well, with one line logged saying which file was wanted so
a typo is visible rather than a silently absent persona.
"""

import io
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import wa_watcher_common as common  # noqa: E402


class PersonaLoaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        patcher = unittest.mock.patch.object(common, "PERSONAS_DIR", str(self.dir))
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, name, text):
        (self.dir / f"{name}.md").write_text(text, encoding="utf-8")

    def test_a_bare_slug_with_a_file_returns_its_text(self):
        self.write("fam", "You are warm and grounded.\n")
        self.assertEqual(common.load_persona("fam"), "You are warm and grounded.\n")

    def test_an_underscore_and_hyphen_slug_is_fine_too(self):
        self.write("side-project_2", "hello")
        self.assertEqual(common.load_persona("side-project_2"), "hello")

    def test_an_empty_name_is_silently_empty(self):
        with unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(common.load_persona(""), "")
            self.assertEqual(common.load_persona(None), "")
            self.assertEqual(common.load_persona("   "), "")
        self.assertEqual(err.getvalue(), "")

    def test_a_missing_file_is_empty_and_logs_which_one_was_wanted(self):
        with unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            out = common.load_persona("nope")
        self.assertEqual(out, "")
        self.assertIn("nope.md", err.getvalue())

    def test_a_slash_is_refused_without_ever_touching_the_filesystem(self):
        # Would escape PERSONAS_DIR outright if it were ever opened.
        (self.dir.parent / "escaped.md").write_text("should never be read")
        with unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            out = common.load_persona("../escaped")
        self.assertEqual(out, "")
        self.assertIn("../escaped", err.getvalue())

    def test_a_dot_is_refused(self):
        # Blocks both ".." and a name that tries to name a different
        # extension than .md.
        for bad in ("..", "fam.md", "fam.", ".fam"):
            with self.subTest(bad=bad):
                with unittest.mock.patch("sys.stderr", new_callable=io.StringIO):
                    self.assertEqual(common.load_persona(bad), "")

    def test_other_punctuation_is_refused(self):
        for bad in ("fam/other", "fam other", "fam*", "~fam", "fam\x00"):
            with self.subTest(bad=bad):
                with unittest.mock.patch("sys.stderr", new_callable=io.StringIO):
                    self.assertEqual(common.load_persona(bad), "")

    def test_surrounding_whitespace_in_the_name_is_trimmed(self):
        self.write("fam", "text")
        self.assertEqual(common.load_persona("  fam  "), "text")

    def test_no_cache_a_later_edit_is_seen_on_the_next_call(self):
        self.write("fam", "first version")
        self.assertEqual(common.load_persona("fam"), "first version")
        self.write("fam", "second version")
        self.assertEqual(common.load_persona("fam"), "second version")

    def test_an_unreadable_file_is_empty_and_logs(self):
        path = self.dir / "locked.md"
        path.write_text("secret")
        path.chmod(0)
        self.addCleanup(path.chmod, 0o644)
        if os.access(path, os.R_OK):
            # Running as root, where chmod 0 does not actually block a read.
            self.skipTest("cannot deny read access as this user")
        with unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            out = common.load_persona("locked")
        self.assertEqual(out, "")
        self.assertIn("locked.md", err.getvalue())


if __name__ == "__main__":
    unittest.main()
