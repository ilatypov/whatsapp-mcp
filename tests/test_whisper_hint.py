"""The language hint whisper is given, and what it reports back about it.

Whisper decides a language from the opening seconds and then transcribes the
whole recording as that language, so an opening it mishears costs every word
after it. The chat's own language is known before the file is opened, which
is what the hint carries -- and because a chat's language is not always a
particular note's, the helper still detects, and a confident detection wins.

Nobody reading a transcript can hear the file to judge it, so what the helper
was sure of goes to the log: which language it settled on, the detection
probability, and the model's own average log-probability over the words.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "self@s.whatsapp.net")

import wa_watcher_common as common  # noqa: E402
import friends  # noqa: E402
import friend_ai_watcher as w  # noqa: E402

DIAG = json.dumps({"language": "ru", "hint": "ru", "hint_taken": True,
                   "detect_prob": 0.95, "avg_logprob": -0.31})


class Ran:
    """Stands in for the whisper subprocess, remembering its argv."""

    def __init__(self, out="привет", err=DIAG, code=0):
        self.argv = None
        self.out, self.err, self.code = out, err, code

    def __call__(self, argv, **kw):
        self.argv = argv
        return subprocess.CompletedProcess(argv, self.code, self.out, self.err)


class HintTests(unittest.TestCase):
    def setUp(self):
        self.logged = []
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.log = os.path.join(d.name, "w.log")
        p = unittest.mock.patch.object(
            common, "log", lambda path, msg: self.logged.append(msg))
        p.start()
        self.addCleanup(p.stop)

    def run_with(self, ran, **kw):
        with unittest.mock.patch.object(common.subprocess, "run", ran):
            return common.transcribe_audio("/tmp/a.ogg", self.log, **kw)

    def test_the_chat_s_language_reaches_whisper(self):
        ran = Ran()
        self.assertEqual(self.run_with(ran, language="ru"), "привет")
        self.assertEqual(ran.argv[-2:], ["--lang", "ru"])

    def test_no_language_means_no_flag(self):
        # Whisper detects on its own, which is what it did before the hint.
        ran = Ran()
        self.run_with(ran)
        self.assertNotIn("--lang", ran.argv)

    def test_an_empty_language_is_not_passed_as_one(self):
        for blank in ("", None):
            ran = Ran()
            self.run_with(ran, language=blank)
            self.assertNotIn("--lang", ran.argv)

    def test_what_whisper_was_sure_of_is_logged(self):
        self.run_with(Ran(), language="ru")
        self.assertTrue(any("avg_logprob" in m and "0.95" in m
                            for m in self.logged),
                        f"diagnostics missing from {self.logged}")

    def test_the_diagnostics_are_not_mistaken_for_the_words(self):
        # They go to stderr, and stderr on a good run is not the transcript.
        self.assertEqual(self.run_with(Ran(), language="ru"), "привет")

    def test_a_failed_run_still_reports_the_failure(self):
        self.assertIsNone(self.run_with(Ran(out="", err="boom", code=1)))
        self.assertTrue(any("failed" in m for m in self.logged))

    def test_a_run_with_nothing_to_say_is_no_transcript(self):
        self.assertIsNone(self.run_with(Ran(out="   ")))


class TimeoutTests(unittest.TestCase):
    """Whisper is given time in proportion to the recording, not a flat cap."""

    def timeout_for(self, seconds):
        with unittest.mock.patch.object(common, "audio_seconds",
                                        lambda path: seconds):
            return common.whisper_timeout("/tmp/a.ogg")

    def test_a_short_note_keeps_the_old_two_minutes(self):
        self.assertEqual(self.timeout_for(48), 120)

    def test_a_long_recording_gets_half_its_length_plus_a_minute(self):
        self.assertEqual(self.timeout_for(600), 360)
        self.assertEqual(self.timeout_for(4147), 2133)

    def test_an_unmeasurable_file_gets_two_minutes(self):
        self.assertEqual(self.timeout_for(None), 120)

    def test_ffprobe_failing_reads_as_unknown(self):
        def boom(*a, **k):
            raise FileNotFoundError("ffprobe")
        with unittest.mock.patch.object(common.subprocess, "run", boom):
            self.assertIsNone(common.audio_seconds("/tmp/a.ogg"))

    def test_transcribe_uses_the_estimate_unless_given_a_cap(self):
        seen = []

        def ran(argv, **kw):
            seen.append(kw["timeout"])
            return subprocess.CompletedProcess(argv, 0, "hi", DIAG)

        with unittest.mock.patch.object(common.subprocess, "run", ran), \
                unittest.mock.patch.object(common, "whisper_timeout",
                                           lambda path: 900), \
                unittest.mock.patch.object(common, "log", lambda *a: None):
            common.transcribe_audio("/tmp/a.ogg", "/tmp/w.log")
            common.transcribe_audio("/tmp/a.ogg", "/tmp/w.log", timeout=45)
        self.assertEqual(seen, [900, 45])


class DescribeMediaTests(unittest.TestCase):
    """The hint travels with the file through the shared description path."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self._cache = common.MEDIA_CACHE_PATH
        common.MEDIA_CACHE_PATH = os.path.join(d.name, "desc.json")
        self.addCleanup(setattr, common, "MEDIA_CACHE_PATH", self._cache)
        self.log = os.path.join(d.name, "w.log")

    def test_audio_is_transcribed_in_the_language_it_was_given(self):
        seen = {}

        def fake(path, log_path, timeout=None, language=None, vocab=None):
            seen["language"] = language
            return "привет"

        with unittest.mock.patch.object(common, "transcribe_audio", fake):
            desc = common.describe_media("M1", "/tmp/a.ogg", "audio", self.log,
                                         language="ru")
        self.assertIn("привет", desc)
        self.assertEqual(seen["language"], "ru")

    def test_a_caller_that_names_no_language_still_works(self):
        with unittest.mock.patch.object(common, "transcribe_audio",
                                        lambda *a, **k: "привет"):
            self.assertIn("привет",
                          common.describe_media("M2", "/tmp/a.ogg", "audio",
                                                self.log))


class EchoHintTests(unittest.TestCase):
    """The friend watcher hints with the language it would reply in."""

    def setUp(self):
        self.seen = {}

        def describe(msg_id, path, media_type, log_path, **kw):
            self.seen = kw
            return 'transcript: "привет"'

        for name, fn in {
            "log": lambda msg: None,
            "_send_reply": lambda *a, **k: {"message_id": "M"},
            "language_samples": lambda chat, extra=(): ["привет, как дела"],
            "download_media": lambda mid, jid: {"success": True,
                                                "path": "/tmp/a.ogg"},
            "describe_media": describe,
            # Neither the live message store nor the claim directory is this
            # test's business -- it is only watching the hint go down.
            "transcript_already_echoed": lambda jid, mid: False,
            "claim_transcript_echo": lambda jid, mid: True,
        }.items():
            p = unittest.mock.patch.object(w, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def row(self):
        return ("V1", "", "2026-09-26 22:13:00+00:00", 0, "audio", "n.ogg", None)

    def test_a_pinned_language_is_the_hint(self):
        chat = friends.FriendChat("a@lid", label="Anna", lang="ru")
        w.echo_transcript(None, chat, self.row())
        self.assertEqual(self.seen.get("language"), "ru")

    def test_an_auto_chat_hints_with_what_it_reads_off_the_chat(self):
        # Same guess the reply's own tag is chosen from -- so a chat the
        # watcher would answer in Russian is heard as Russian too.
        chat = friends.FriendChat("b@lid", label="Bob", lang="auto")
        w.echo_transcript(None, chat, self.row())
        self.assertEqual(self.seen.get("language"),
                         chat.language(["привет, как дела"]))

    def test_the_turn_that_answers_hints_the_same_way(self):
        # Normally a cache hit, but not when the echo is off or the note is
        # an older one being referred to.
        chat = friends.FriendChat("c@lid", label="Cid", lang="ru")
        w.build_media_note(chat.jid, "V1", "audio",
                           language=chat.language(["привет"]))
        self.assertEqual(self.seen.get("language"), "ru")

    def test_a_picture_is_not_given_a_language(self):
        chat = friends.FriendChat("d@lid", label="Dan", lang="ru")
        w.build_media_note(chat.jid, "P1", "image")
        self.assertIsNone(self.seen.get("language"))


VENV = ROOT / ".whisper-venv" / "bin" / "python"


@unittest.skipUnless(VENV.exists(), "the whisper venv is not installed here")
class HelperTests(unittest.TestCase):
    """The helper itself, on a second of silence."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.path = os.path.join(cls.dir.name, "quiet.wav")
        with wave.open(cls.path, "wb") as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(16000)
            f.writeframes(b"\0\0" * 16000)

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def run_helper(self, *args):
        r = subprocess.run([str(VENV), str(ROOT / "whisper_transcribe.py"),
                            self.path] + list(args),
                           capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stderr[-500:])
        return json.loads(r.stderr.strip().splitlines()[-1])

    def test_it_reports_what_it_settled_on(self):
        diag = self.run_helper()
        self.assertIn("language", diag)
        self.assertIn("duration", diag)

    def test_a_language_that_does_not_exist_is_dropped_not_fatal(self):
        # The roster could hold anything; a bad code must not cost the
        # transcript. Whisper's own detection takes over.
        self.assertIsNone(self.run_helper("--lang", "zzz")["hint"])


SLICE_CHECK = """
import json, sys
import numpy as np
sys.path.insert(0, sys.argv[1])
import whisper_transcribe as w
sr = w.SAMPLE_RATE
rng = np.random.default_rng(0)
audio = rng.normal(0, 0.3, 700 * sr).astype(np.float32)
for gap in (290, 595):
    audio[gap * sr:(gap + 1) * sr] = 0
short = rng.normal(0, 0.3, 340 * sr).astype(np.float32)
print(json.dumps({"long": [[a / sr, b / sr] for a, b in w.slice_bounds(audio)],
                  "short": len(w.slice_bounds(short)),
                  "prompt": w.slice_prompt("ODSP, CUAET", "x " * 300)}))
"""


@unittest.skipUnless(VENV.exists(), "the whisper venv is not installed here")
class SliceTests(unittest.TestCase):
    """Where a long recording is cut (whisper_transcribe.slice_bounds)."""

    @classmethod
    def setUpClass(cls):
        r = subprocess.run([str(VENV), "-c", SLICE_CHECK, str(ROOT)],
                           capture_output=True, text=True, timeout=120,
                           env={**os.environ, "WHISPER_SCOPED": "1"})
        assert r.returncode == 0, r.stderr[-500:]
        cls.out = json.loads(r.stdout)

    def test_a_cut_lands_in_the_quiet_near_the_boundary(self):
        cuts = [b for _a, b in self.out["long"][:-1]]
        self.assertEqual(len(cuts), 2)
        self.assertTrue(290 <= cuts[0] <= 291, cuts)
        self.assertTrue(595 <= cuts[1] <= 596, cuts)

    def test_the_slices_cover_the_recording_without_gaps(self):
        long = self.out["long"]
        self.assertEqual(long[0][0], 0)
        self.assertEqual(long[-1][1], 700)
        for (_a, b), (c, _d) in zip(long, long[1:]):
            self.assertEqual(b, c)

    def test_a_short_remainder_joins_the_slice_before_it(self):
        self.assertEqual(self.out["short"], 1)

    def test_the_vocabulary_survives_a_long_carry(self):
        prompt = self.out["prompt"]
        self.assertTrue(prompt.endswith("ODSP, CUAET"), prompt)
        self.assertLessEqual(len(prompt), 200 + 1 + len("ODSP, CUAET"))


LANG_CHECK = """
import json, sys
import numpy as np
sys.path.insert(0, sys.argv[1])
import whisper_transcribe as w
sr = w.SAMPLE_RATE

class Inner:
    is_multilingual = True
    def detect_language(self, enc):
        return [[("<|pt|>", 0.5), ("<|ru|>", 0.3), ("<|en|>", 0.2)]]
r = w.Restricted(Inner(), ["en", "ru"])
restricted = r.detect_language(None)[0]

# Ten-second stretches of speech with a one-second pause after each; the
# fake detector reads each stretch's language off a table by start time.
speech = [{"start": i * 11 * sr, "end": (i * 11 + 10) * sr} for i in range(5)]
said = {0: ("en", 0.9), 11: ("ru", 0.95), 22: ("en", 0.6), 33: ("ru", 0.9),
        44: ("en", 0.99)}
w.get_speech_timestamps = lambda audio, opts, sampling_rate: speech
class Model:
    # Stretches are detected in order, so the n-th call is the n-th one.
    calls = 0
    def detect_language(self, audio, language_detection_segments):
        lang, p = said[sorted(said)[Model.calls]]
        Model.calls += 1
        return lang, p, []
audio = np.zeros(55 * sr, dtype=np.float32)
runs = w.language_runs(Model(), audio, "en")
print(json.dumps({"restricted": restricted,
                  "runs": [[a / sr, b / sr, l] for a, b, l in runs]}))
"""


@unittest.skipUnless(VENV.exists(), "the whisper venv is not installed here")
class LanguageSwitchTests(unittest.TestCase):
    """A recording that moves between languages (--langs)."""

    @classmethod
    def setUpClass(cls):
        r = subprocess.run([str(VENV), "-c", LANG_CHECK, str(ROOT)],
                           capture_output=True, text=True, timeout=120,
                           env={**os.environ, "WHISPER_SCOPED": "1"})
        assert r.returncode == 0, r.stderr[-800:]
        cls.out = json.loads(r.stdout)

    def test_only_the_named_languages_are_left_and_they_sum_to_one(self):
        got = dict(self.out["restricted"])
        self.assertEqual(set(got), {"<|ru|>", "<|en|>"})
        self.assertAlmostEqual(sum(got.values()), 1.0)
        self.assertAlmostEqual(got["<|ru|>"], 0.6)

    def test_a_confident_change_switches_at_the_pause_before_it(self):
        runs = self.out["runs"]
        self.assertEqual([lang for _a, _b, lang in runs], ["en", "ru", "en"])
        # ru starts mid-pause between 10s and 11s; the 22s stretch is only
        # 0.6 sure of en, so ru holds until 44s, mid-pause at 43.5s.
        self.assertEqual(runs[1][0], 10.5)
        self.assertEqual(runs[2][0], 43.5)

    def test_the_runs_cover_the_recording_without_gaps(self):
        runs = self.out["runs"]
        self.assertEqual(runs[0][0], 0)
        self.assertEqual(runs[-1][1], 55)
        for (_a, b, _l), (c, _d, _m) in zip(runs, runs[1:]):
            self.assertEqual(b, c)


if __name__ == "__main__":
    unittest.main()
