#!/usr/bin/env python3
"""Transcribes a single audio file with faster-whisper. Invoked as a
subprocess (via the dedicated .whisper-venv interpreter) by
wa_watcher_common.transcribe_audio, since the system python doesn't have
faster-whisper or its dependencies installed. Prints the transcript to
stdout, and one line of JSON diagnostics to stderr.

    whisper_transcribe.py FILE [--lang ru]

--prompt is a comma-separated list of words the recording is likely to
contain -- names, acronyms, the jargon of whatever the chat is about. It
is fed to whisper as the text supposedly preceding the audio, which biases
decoding toward those spellings. The model here is "base", the only size
this machine's memory will hold, and a small model mishears an unfamiliar
acronym as the nearest common word it knows: CUAET becomes "quiet", ODSP
becomes "the organ". The vocabulary is the fix that costs nothing, where a
bigger model is not available. Whisper caps the prompt at 224 tokens and
keeps the tail, so these files are short on purpose.

--lang is a hint, not an order. Whisper picks the language itself from the
first half-minute of audio and then applies that one choice to the whole
recording, so a note that opens with a cough or a name gets the rest of it
transcribed in whatever language that opening sounded like -- the failure
the hint exists to prevent. The hint is what the chat is actually conducted
in, which is known before the audio is opened.

It is still only a hint because the chat's language is not always the
note's: somebody in a Russian conversation forwards thirty seconds of
English. So the language is detected anyway, and a confident detection
(>= OVERRIDE_PROB) that disagrees with the hint wins -- the audio is better
evidence about itself than the roster is, once it is sure.

The diagnostics say how sure any of this was, since neither the caller nor
the owner can hear the file: which language was detected and with what
probability, whether the hint was taken, and the model's own average
log-probability over the words it emitted (roughly -0.2 confident, below
about -0.8 poor). They are per recording and per segment, not per word --
whisper has no fidelity score for an individual guess.
"""

import argparse
import json
import os
import shutil
import sys

# A long recording decodes into memory whole, and whoever runs this -- the
# watcher for a voice note, or a lane's resident from a Bash call -- would
# otherwise share its cgroup: on 2026-10-13 two background transcriptions of
# an hour-long hearing grew past the watcher's MemoryMax and the OOM killer
# took the watcher with them. So the script re-runs itself in a transient
# scope of its own, capped below the machine's 2GB, where running out of
# memory kills the transcription and nothing else. Before the heavy imports,
# so the hop costs the exec and not a model load.
SCOPE_ENV = "WHISPER_SCOPED"
SCOPE_LIMITS = ("MemoryHigh=600M", "MemoryMax=800M", "MemorySwapMax=200M")


def own_scope():
    if os.environ.get(SCOPE_ENV) or not os.environ.get("XDG_RUNTIME_DIR"):
        return
    run = shutil.which("systemd-run")
    if not run:
        return
    os.environ[SCOPE_ENV] = "1"
    cmd = [run, "--user", "--scope", "--quiet", "--collect",
           f"--unit=whisper-{os.getpid()}"]
    cmd += [f"--property={p}" for p in SCOPE_LIMITS]
    os.execv(run, cmd + [sys.executable] + sys.argv)


if __name__ == "__main__":
    own_scope()

import numpy as np  # noqa: E402
from faster_whisper import WhisperModel, decode_audio  # noqa: E402
from faster_whisper.tokenizer import _LANGUAGE_CODES  # noqa: E402
from faster_whisper.vad import VadOptions, get_speech_timestamps  # noqa: E402

MODEL = "base"
# A detected language this sure overrides the hint it disagrees with.
OVERRIDE_PROB = 0.85
# Whisper windows (30s each) the language is detected from.
DETECT_SEGMENTS = 2

# transcribe() turns the whole array it is given into a log-mel spectrogram
# before decoding a word, and that spectrogram (complex STFT, then magnitudes)
# is the allocation that grows with the recording: a 22-minute call peaked
# near 700MB, an hour would not fit this machine. So a long recording goes in
# slices of about SLICE_SECONDS, each cut at the quietest moment within
# SLICE_SEARCH seconds of the nominal boundary so no word is split, and the
# peak is the model plus the decoded audio plus one slice's features however
# long the file is. A remainder under SLICE_MIN joins the slice before it.
SAMPLE_RATE = 16000
SLICE_SECONDS = 300
SLICE_SEARCH = 15
SLICE_MIN = 60
# Loudness is measured in frames this long when looking for the quiet cut.
QUIET_FRAME = 0.1
# How much of the previous slice's text is carried as the next one's prompt,
# so a name spelled one way before a cut is spelled the same way after it.
CARRY_CHARS = 200


def slice_bounds(audio, sr=SAMPLE_RATE):
    """(start, end) sample ranges covering `audio`, cut at quiet moments."""
    n = len(audio)
    step, search = SLICE_SECONDS * sr, SLICE_SEARCH * sr
    frame = int(QUIET_FRAME * sr)
    bounds, start = [], 0
    while n - start > step + SLICE_MIN * sr:
        lo, hi = start + step - search, start + step + search
        window = audio[lo:hi]
        frames = len(window) // frame
        rms = np.sqrt(np.mean(
            window[:frames * frame].reshape(frames, frame) ** 2, axis=1))
        cut = lo + int(np.argmin(rms)) * frame + frame // 2
        bounds.append((start, cut))
        start = cut
    bounds.append((start, n))
    return bounds


# A recording in more than one language (--langs en,ru: a call that moves
# between them) gets two chances to switch. At a pause: the speech between
# pauses (Silero VAD, bundled with faster-whisper) is grouped into stretches
# of at least SWITCH_MIN_SPEECH seconds, each stretch's language is detected,
# and a confident (>= SWITCH_PROB) change starts a new run at that pause --
# a short "da" or "okay" is too little to judge and never switches anything.
# And every 30s window: each run is transcribed with whisper's multilingual
# mode, which re-detects at each window, for a switch with no pause before
# it. Either way the choice is confined to the languages named, since a
# noisy window otherwise wanders off to Portuguese or Latin.
PAUSE_MS = 500
# get_speech_timestamps pads a copy of the whole array and Silero batches
# another, so on a 69-minute call the VAD alone wanted ~550MB on top of the
# decoded audio and the model, and the 800MB scope killed it. It runs over
# pieces this long instead; a speech chunk cut at a piece boundary only
# shows up as one more pause there.
VAD_PIECE = 300
SWITCH_MIN_SPEECH = 8
SWITCH_PROB = 0.8


class Restricted:
    """The model's language detector, confined to `langs`.

    faster-whisper asks the CTranslate2 model for language probabilities
    both in detect_language and, in multilingual mode, at every window; this
    stands in for that model, keeps only the named languages and
    renormalizes, and passes everything else through."""

    def __init__(self, inner, langs):
        self._inner = inner
        self._tokens = {f"<|{lang}|>" for lang in langs}

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def detect_language(self, *args, **kwargs):
        out = []
        for result in self._inner.detect_language(*args, **kwargs):
            kept = [(t, p) for t, p in result if t in self._tokens]
            total = sum(p for _t, p in kept)
            out.append([(t, p / total) for t, p in kept] if total else result)
        return out


def language_runs(model, audio, first, sr=SAMPLE_RATE):
    """[(start, end, language)] covering `audio`, changing only at pauses."""
    opts = VadOptions(min_silence_duration_ms=PAUSE_MS)
    speech = []
    for at in range(0, len(audio), VAD_PIECE * sr):
        for chunk in get_speech_timestamps(
                audio[at:at + VAD_PIECE * sr], opts, sampling_rate=sr):
            speech.append({"start": at + chunk["start"],
                           "end": at + chunk["end"]})
    stretches, cur = [], None
    for chunk in speech:
        if cur is None:
            cur = [chunk["start"], chunk["end"], 0]
        cur[1] = chunk["end"]
        cur[2] += chunk["end"] - chunk["start"]
        if cur[2] >= SWITCH_MIN_SPEECH * sr:
            stretches.append(cur)
            cur = None
    if cur is not None:
        stretches.append(cur)
    runs, language = [[0, len(audio), first]], first
    for i, (start, end, _spoken) in enumerate(stretches):
        detected, prob, _all = model.detect_language(
            audio=audio[start:end], language_detection_segments=1)
        if detected != language and prob >= SWITCH_PROB:
            # Cut in the middle of the pause before this stretch.
            cut = (stretches[i - 1][1] + start) // 2 if i else 0
            if cut > runs[-1][0]:
                runs[-1][1] = cut
                runs.append([cut, len(audio), detected])
            else:
                runs[-1][2] = detected
            language = detected
    return [tuple(r) for r in runs]


def slice_prompt(vocab, previous):
    """The text whisper is told came before this slice.

    The tail of what was just said, then the vocabulary: whisper keeps the
    end of a prompt that is too long, so the vocabulary goes last, where a
    long carry cannot push it out."""
    carry = " ".join(previous.split())[-CARRY_CHARS:]
    return " ".join(p for p in (carry, vocab) if p) or None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--lang", default="",
                    help="language the chat is held in, as a hint")
    ap.add_argument("--langs", default="",
                    help="comma-separated languages the recording may "
                         "switch between, e.g. en,ru")
    ap.add_argument("--prompt", default="",
                    help="names and jargon the recording is likely to use")
    args = ap.parse_args()

    hint = args.lang.strip().lower() or None
    if hint and hint not in _LANGUAGE_CODES:
        hint = None
    langs = [c for c in (x.strip().lower() for x in args.langs.split(","))
             if c in _LANGUAGE_CODES]
    if hint and langs and hint not in langs:
        langs.append(hint)
    mixed = len(langs) >= 2
    model = WhisperModel(MODEL, device="cpu", compute_type="int8")
    if mixed:
        model.model = Restricted(model.model, langs)
    # Decoded once, for detection and every slice alike.
    audio = decode_audio(args.path, sampling_rate=SAMPLE_RATE)

    language, detected, probability = hint, None, None
    if hint:
        try:
            detected, probability, _all = model.detect_language(
                audio=audio,
                language_detection_segments=DETECT_SEGMENTS,
            )
            if detected != hint and probability >= OVERRIDE_PROB:
                language = detected
        except Exception as e:
            print(json.dumps({"detect_failed": str(e)[:200]}), file=sys.stderr)

    vocab = args.prompt.strip()
    if mixed:
        if language is None:
            language, _p, _all = model.detect_language(
                audio=audio, language_detection_segments=DETECT_SEGMENTS)
        runs = language_runs(model, audio, language)
    else:
        runs = [(0, len(audio), language)]
    bounds = [(start + a, start + b, lang)
              for start, end, lang in runs
              for a, b in slice_bounds(audio[start:end])]
    segments, info, previous, said = [], None, "", {}
    settled, before = None, None
    for start, end, lang in bounds:
        # The first slice settles the language for the rest, the way one
        # call over the whole file did: a later slice that opens with a name
        # must not re-guess it. A mixed recording names its own per run.
        lang = lang or settled
        if before is not None and lang != before:
            # The last words in the other language would pull the first
            # window back toward it.
            previous = ""
        part, part_info = model.transcribe(
            audio[start:end], language=lang, multilingual=mixed,
            initial_prompt=slice_prompt(vocab, previous))
        part = list(part)
        info = info or part_info
        settled = settled or part_info.language
        before = lang or part_info.language
        said[before] = said.get(before, 0) + round((end - start) / SAMPLE_RATE)
        segments += part
        previous = " ".join(seg.text.strip() for seg in part) or previous
    # A segment per line: whisper cuts at pauses, so the lines are short
    # phrases that an echo can quote one by one (see quote_lines).
    text = "\n".join(seg.text.strip() for seg in segments
                     if seg.text.strip()).strip()
    print(text)

    spoken = sum(seg.end - seg.start for seg in segments) or 1.0
    diag = {
        "language": info.language,
        "hint": hint,
        "hint_taken": bool(hint) and info.language == hint,
        "detected": detected,
        "detect_prob": round(probability, 3) if probability is not None else
                       (round(info.language_probability, 3)
                        if info.language_probability else None),
        "prompt_words": len(args.prompt.split(",")) if args.prompt.strip() else 0,
        "segments": len(segments),
        "slices": len(bounds),
        "seconds_by_language": said,
        "duration": round(len(audio) / SAMPLE_RATE, 1),
    }
    if segments:
        diag["avg_logprob"] = round(
            sum(seg.avg_logprob * (seg.end - seg.start) for seg in segments) / spoken, 3)
        diag["worst_logprob"] = round(min(seg.avg_logprob for seg in segments), 3)
        diag["max_no_speech"] = round(max(seg.no_speech_prob for seg in segments), 3)
    print(json.dumps(diag), file=sys.stderr)


if __name__ == "__main__":
    main()
