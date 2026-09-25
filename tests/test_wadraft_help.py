"""Tests for `wadraft help`, the page a phone reads to find a command.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

What is pinned: a bare `wadraft` prints the examples rather than an argparse
error, `help <command>` prints that command's own flags, every example line
is short enough to survive a WhatsApp fence, and each command named in the
page is one that really exists.
"""

import io
import re
import sys
import unittest
import unittest.mock
from contextlib import redirect_stdout
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_path = ROOT / "bin" / "wadraft"
_spec = spec_from_file_location(
    "wadraft", _path, loader=SourceFileLoader("wadraft", str(_path)))
wadraft = module_from_spec(_spec)
_spec.loader.exec_module(wadraft)


class HelpCase(unittest.TestCase):
    def parse(self, *argv):
        return wadraft.build_parser().parse_args(list(argv))

    def run_argv(self, *argv):
        args = self.parse(*argv)
        out = io.StringIO()
        with redirect_stdout(out):
            args.fn(args, None)
        return out.getvalue()

    def test_bare_wadraft_prints_the_examples(self):
        args = self.parse()
        self.assertIs(args.fn, wadraft.cmd_help)
        self.assertIn("wadraft drafts", self.run_argv())

    def test_help_prints_the_examples(self):
        out = self.run_argv("help")
        self.assertIn("wadraft send", out)
        self.assertIn("wadraft say Anna", out)
        self.assertIn("wadraft attach d7", out)

    def test_help_explains_the_unguessable_rules(self):
        # Wrapped for a phone, so the prose is matched flattened.
        out = " ".join(self.run_argv("help").split())
        # The three things no command line shows on its face.
        self.assertIn("rest of the line", out)
        self.assertIn("waiting", out)
        self.assertIn("--raw", out)
        self.assertIn("w: send d7", out)

    def test_help_of_one_command_prints_its_flags(self):
        out = self.run_argv("help", "send")
        self.assertIn("usage: wadraft send", out)
        self.assertIn("--no-file", out)

    def test_help_of_an_unknown_command_refuses(self):
        with self.assertRaises(SystemExit):
            with redirect_stdout(io.StringIO()):
                self.run_argv("help", "nonesuch")

    def test_every_example_line_fits_a_phone(self):
        for line in wadraft.HELP_TEXT.splitlines():
            self.assertLessEqual(len(line), 41, line)

    def test_every_command_named_exists(self):
        wadraft.build_parser()
        named = set(re.findall(r"^\s*wadraft (\w+)", wadraft.HELP_TEXT, re.M))
        self.assertTrue(named)
        for name in named:
            self.assertIn(name, wadraft.SUBPARSERS, name)


if __name__ == "__main__":
    unittest.main()
