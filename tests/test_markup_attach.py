"""An ungranted chat may send back an edit of its own picture, and nothing else."""
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import friend_ai_watcher as f


class RerenderMarkup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.media = os.path.join(self.tmp, "store")
        self.jid = "111@lid"
        os.makedirs(os.path.join(self.media, self.jid))
        self.src = os.path.join(self.media, self.jid, "shot.png")
        open(self.src, "wb").write(b"chat picture")
        self.ws = f.Workspace(os.path.join(self.tmp, "ws"), [self.jid])
        os.makedirs(self.ws.dir)
        self.pic = os.path.join(self.ws.dir, "tap.png")
        open(self.pic, "wb").write(b"agent file")
        patch = mock.patch.object(f, "MEDIA_ROOT", self.media)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(shutil.rmtree, self.tmp)

    def recipe(self, source):
        with open(self.pic + f.RECIPE_SUFFIX, "w") as fh:
            json.dump({"source": source, "ops": []}, fh)

    def fake_run(self, argv, **kw):
        spec = json.load(open(argv[1]))
        out = os.path.join(self.ws.dir, f.MARKUP_DIR, argv[2])
        shutil.copy(spec["source"], out)
        return mock.Mock(returncode=0, stdout=out + "\n", stderr="")

    def test_no_recipe_is_offered(self):
        self.assertIsNone(f.rerender_markup(self.pic, self.ws))

    def test_source_outside_chat_media_is_offered(self):
        other = os.path.join(self.ws.dir, "drawn.png")
        open(other, "wb").write(b"drawn")
        self.recipe(other)
        self.assertIsNone(f.rerender_markup(self.pic, self.ws))

    def test_chat_picture_is_rendered_again(self):
        self.recipe(self.src)
        with mock.patch.object(f.subprocess, "run", side_effect=self.fake_run):
            out, source = f.rerender_markup(self.pic, self.ws)
        self.assertEqual(source, os.path.realpath(self.src))
        self.assertTrue(out.startswith(os.path.join(self.ws.dir, f.MARKUP_DIR)))
        # the watcher's rendering, not the file the agent named
        self.assertEqual(open(out, "rb").read(), b"chat picture")


if __name__ == "__main__":
    unittest.main()
