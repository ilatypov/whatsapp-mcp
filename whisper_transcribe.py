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

from faster_whisper import WhisperModel, decode_audio  # noqa: E402
from faster_whisper.tokenizer import _LANGUAGE_CODES

MODEL = "base"
# A detected language this sure overrides the hint it disagrees with.
OVERRIDE_PROB = 0.85
# Whisper windows (30s each) the language is detected from.
DETECT_SEGMENTS = 2


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--lang", default="",
                    help="language the chat is held in, as a hint")
    ap.add_argument("--prompt", default="",
                    help="names and jargon the recording is likely to use")
    args = ap.parse_args()

    hint = args.lang.strip().lower() or None
    if hint and hint not in _LANGUAGE_CODES:
        hint = None
    model = WhisperModel(MODEL, device="cpu", compute_type="int8")

    language, detected, probability = hint, None, None
    if hint:
        try:
            detected, probability, _all = model.detect_language(
                audio=decode_audio(args.path),
                language_detection_segments=DETECT_SEGMENTS,
            )
            if detected != hint and probability >= OVERRIDE_PROB:
                language = detected
        except Exception as e:
            print(json.dumps({"detect_failed": str(e)[:200]}), file=sys.stderr)

    segments, info = model.transcribe(args.path, language=language,
                                      initial_prompt=args.prompt.strip() or None)
    segments = list(segments)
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
        "duration": round(info.duration, 1),
    }
    if segments:
        diag["avg_logprob"] = round(
            sum(seg.avg_logprob * (seg.end - seg.start) for seg in segments) / spoken, 3)
        diag["worst_logprob"] = round(min(seg.avg_logprob for seg in segments), 3)
        diag["max_no_speech"] = round(max(seg.no_speech_prob for seg in segments), 3)
    print(json.dumps(diag), file=sys.stderr)


if __name__ == "__main__":
    main()
