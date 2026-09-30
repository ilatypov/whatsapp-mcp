#!/usr/bin/env python3
"""Retouching and annotating a picture, and the help every maker now prints.

Three things are checked here. The script itself, run the way a watcher runs
it -- a spec file in, a finished picture out -- since every op is written
blind by a model that cannot see the result. The `--help` convention, which
the skill files are generated from, so a script that stops printing its own
usage fails here rather than silently emptying a skill. And the grant, since
a maker nobody allowed is a maker nobody can run.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

os.environ.setdefault("WHATSAPP_FRIENDS_LOG",
                       os.path.join(tempfile.gettempdir(), "friend_ai_watcher_test.log"))
os.environ.setdefault("WHATSAPP_SELF_CHAT_JID", "test@s.whatsapp.net")

TOOLS = os.path.join(ROOT, "attachment_tools")
ATTACH = os.path.join(ROOT, "attachments")
MAKE_PHOTO = os.path.join(TOOLS, "make-photo")
MAKERS = ("make-chart", "make-diagram", "make-drawing", "make-pdf",
          "make-morph", "make-photo", "find-eyes")

# The interpreter the scripts exec onto themselves: Pillow lives in that
# virtualenv, not in whatever python is running the tests, and the polyglot
# header at the top of each maker exists so nothing else has to care. The
# test borrows it for the two things it needs pictures for -- drawing a
# source and reading a pixel back.
VENV_PYTHON = os.environ.get("WHATSAPP_ATTACH_PYTHON",
                             os.path.expanduser("~/.venvs/pdf/bin/python"))


def in_venv(code, *args):
    return subprocess.run([VENV_PYTHON, "-c", code, *args],
                          capture_output=True, text=True, timeout=120)


def run(*args):
    return subprocess.run([MAKE_PHOTO, *args], capture_output=True, text=True,
                          timeout=180)


def pixel(path, x, y):
    """One pixel of a finished picture."""
    done = in_venv(
        "import sys; from PIL import Image\n"
        "img = Image.open(sys.argv[1]).convert('RGB')\n"
        "print(*img.getpixel((int(sys.argv[2]), int(sys.argv[3]))))",
        path, str(x), str(y))
    if done.returncode != 0:                         # pragma: no cover
        raise AssertionError(done.stderr.strip())
    return tuple(int(v) for v in done.stdout.split())


class MakePhoto(unittest.TestCase):
    """Runs the real script against a real picture: the ops are numeric and a
    mock would only prove the mock works."""

    @classmethod
    def setUpClass(cls):
        cls.made = []
        cls.source = os.path.join(ATTACH, "test-make-photo-source.png")
        done = in_venv(
            "import sys; from PIL import Image\n"
            "img = Image.new('RGB', (400, 300), '#3a6ea5')\n"
            "[img.putpixel((x, y), (255, 255, 0))\n"
            " for x in range(0, 400, 40) for y in range(0, 300, 40)]\n"
            "img.save(sys.argv[1])", cls.source)
        if done.returncode != 0:                     # pragma: no cover
            raise unittest.SkipTest(done.stderr.strip() or "no test source")

    @classmethod
    def tearDownClass(cls):
        for path in [cls.source, *cls.made]:
            if os.path.exists(path):
                os.unlink(path)

    def make(self, spec, name):
        """Write a spec next to the picture and run it, the way a watcher
        does -- the script only reads from its own two directories."""
        spec.setdefault("source", self.source)
        path = os.path.join(ATTACH, f"test-{name}-spec.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(spec, f)
        self.made.append(path)
        done = run(path, f"test-{name}")
        out = done.stdout.strip().splitlines()
        if done.returncode == 0:
            self.made.append(out[-1])
        return done

    def test_info_prints_the_size_coordinates_are_in(self):
        done = run("--info", self.source)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "400x300")

    def size_of(self, path):
        """Read a size back through the script rather than through Pillow, for
        the same reason the source is drawn by it."""
        done = run("--info", path)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def test_crop_and_scale_change_the_size(self):
        done = self.make({"ops": [{"op": "crop", "box": [0, 0, 200, 100]},
                                  {"op": "scale", "width": 100}],
                          "format": "png"}, "crop")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.size_of(done.stdout.strip()), "100x50")

    def test_percentages_measure_against_the_current_picture(self):
        """A percentage after a crop is a percentage of the crop, not of the
        original -- the ops run in order and each one sees the last."""
        done = self.make({"ops": [{"op": "crop", "box": ["0%", "0%",
                                                         "50%", "50%"]},
                                  {"op": "crop", "box": ["0%", "0%",
                                                         "50%", "100%"]}],
                          "format": "png"}, "percent")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.size_of(done.stdout.strip()), "100x150")

    def test_max_bounds_the_longest_side(self):
        done = self.make({"ops": [], "max": 120, "format": "png"}, "max")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.size_of(done.stdout.strip()), "120x90")

    def test_redact_leaves_nothing_showing_through(self):
        done = self.make({"ops": [{"op": "redact", "box": [10, 10, 100, 50]}],
                          "format": "png"}, "redact")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(pixel(done.stdout.strip(), 40, 40), (0, 0, 0))
        self.assertNotEqual(pixel(done.stdout.strip(), 300, 200), (0, 0, 0))

    def test_annotations_only_touch_where_they_were_put(self):
        done = self.make({"ops": [{"op": "arrow", "from": [10, 10],
                                   "to": [100, 100]},
                                  {"op": "text", "xy": [200, 250],
                                   "text": "вот здесь"}],
                          "format": "png"}, "annotate")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(pixel(done.stdout.strip(), 390, 10), (58, 110, 165))

    def test_caption_is_added_below_rather_than_drawn_over(self):
        done = self.make({"ops": [{"op": "caption", "text": "a caption"}],
                          "format": "png"}, "caption")
        self.assertEqual(done.returncode, 0, done.stderr)
        width, height = self.size_of(done.stdout.strip()).split("x")
        self.assertEqual(width, "400")
        self.assertGreater(int(height), 300)

    def test_a_region_off_the_edge_is_trimmed_not_refused(self):
        done = self.make({"ops": [{"op": "blur", "box": [350, 250, 400, 400],
                                   "radius": 5}], "format": "png"}, "edge")
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_region_entirely_outside_says_the_size(self):
        done = self.make({"ops": [{"op": "redact", "box": [900, 900, 50, 50]}]},
                         "outside")
        self.assertEqual(done.returncode, 2)
        self.assertIn("400x300", done.stderr)

    def test_an_unknown_op_lists_the_ones_there_are(self):
        done = self.make({"ops": [{"op": "enhance"}]}, "unknown")
        self.assertEqual(done.returncode, 2)
        self.assertIn("pixelate", done.stderr)
        self.assertIn("op 1", done.stderr)

    def test_a_bad_number_names_the_key_and_the_op(self):
        done = self.make({"ops": [{"op": "circle", "xy": [10, 10],
                                   "r": "big"}]}, "badnum")
        self.assertEqual(done.returncode, 2)
        self.assertIn("`r`", done.stderr)
        self.assertIn("circle", done.stderr)

    def test_it_will_not_read_outside_its_own_directories(self):
        """The whole point of the maker scripts: a spec cannot name a file the
        bot was never allowed to open."""
        done = self.make({"source": "/etc/hostname", "ops": []}, "escape")
        self.assertEqual(done.returncode, 2)
        self.assertIn("must be under", done.stderr)

    def test_it_will_not_write_outside_the_attachment_directory(self):
        done = self.make({"ops": [], "format": "png"}, "escape-out")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(done.stdout.strip().startswith(ATTACH + os.sep))

    def test_faces_says_so_rather_than_handing_back_a_clean_picture(self):
        """A picture with no face in it must fail loudly: a silent pass is a
        photo sent on as though somebody had been hidden in it."""
        done = self.make({"ops": [{"op": "faces", "do": "blur"}]}, "nofaces")
        self.assertEqual(done.returncode, 2)
        self.assertIn("no face", done.stderr.lower())


class HelpConvention(unittest.TestCase):
    """Every tool in attachment_tools answers --help with its own usage, which
    is what bin/skill-help copies into the skills."""

    def test_each_maker_prints_its_own_name_first(self):
        for name in MAKERS:
            path = os.path.join(TOOLS, name)
            with self.subTest(name):
                done = subprocess.run([path, "--help"], capture_output=True,
                                      text=True, timeout=60)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertTrue(done.stdout.startswith(name),
                                f"{name} --help began {done.stdout[:40]!r}")

    def test_help_is_the_real_docstring_not_the_shell_polyglot(self):
        """The two-line `exec` header is itself a string literal, so __doc__ is
        that line rather than the usage -- the reason help is parsed out of the
        source instead of read off __doc__."""
        sys.path.insert(0, TOOLS)
        import attachkit
        text = attachkit.script_help(MAKE_PHOTO)
        self.assertTrue(text.startswith("make-photo <spec.json>"))
        self.assertNotIn("WHATSAPP_ATTACH_PYTHON", text.splitlines()[0])


class Granted(unittest.TestCase):
    def test_the_watchers_may_run_it_and_are_told_how(self):
        import wa_watcher_common as common
        self.assertIn("make-photo", common.ATTACH_MAKERS)
        self.assertTrue(any("make-photo" in rule
                            for rule in common.AUTHORING_TOOLS))
        for word in ("make-photo", "redact", "faces", "--info"):
            self.assertIn(word, common.AUTHORING_INSTRUCTIONS)

    def test_every_watcher_that_can_draw_can_also_retouch(self):
        """Uniformity is the point: the grant is one shared constant, so a
        watcher cannot end up with half the makers."""
        import family_ai_watcher
        import friend_ai_watcher
        for watcher in (family_ai_watcher, friend_ai_watcher):
            with self.subTest(watcher.__name__):
                self.assertIn("make-photo", watcher.ALLOWED_TOOLS)


class SkillsAreGenerated(unittest.TestCase):
    """The skill files carry the tools' own help, copied by bin/skill-help.
    Committed rather than built at load time, so this is the drift check."""

    def test_no_skill_is_stale(self):
        done = subprocess.run([os.path.join(ROOT, "bin", "skill-help"),
                               "--check"], capture_output=True, text=True,
                              cwd=ROOT, timeout=300)
        self.assertEqual(done.returncode, 0,
                         f"{done.stdout}{done.stderr}".strip())

    def test_check_notices_an_edited_block(self):
        skill = os.path.join(ROOT, "skills", "photo-edit", "SKILL.md")
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy(skill, os.path.join(tmp, "SKILL.md"))
            with open(skill, encoding="utf-8") as f:
                text = f.read()
            try:
                with open(skill, "w", encoding="utf-8") as f:
                    f.write(text.replace("A `box` is always",
                                         "A `box` used to be", 1))
                done = subprocess.run(
                    [os.path.join(ROOT, "bin", "skill-help"), "--check",
                     "photo-edit"], capture_output=True, text=True, cwd=ROOT,
                    timeout=120)
                self.assertEqual(done.returncode, 1)
                self.assertIn("stale", done.stderr)
            finally:
                with open(skill, "w", encoding="utf-8") as f:
                    f.write(text)

    def test_the_photo_skill_describes_itself_to_the_loader(self):
        skill = os.path.join(ROOT, "skills", "photo-edit", "SKILL.md")
        with open(skill, encoding="utf-8") as f:
            head = f.read()
        self.assertIn("name: photo-edit", head)
        for trigger in ("blur", "crop", "arrow", "screenshot"):
            self.assertIn(trigger, head.split("---")[1])


if __name__ == "__main__":
    unittest.main()
