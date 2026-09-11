#!/usr/bin/env python3
"""Transcribes a single audio file with faster-whisper. Invoked as a
subprocess (via the dedicated .whisper-venv interpreter) by
wa_watcher_common.transcribe_audio, since the system python doesn't have
faster-whisper or its dependencies installed. Prints the transcript to
stdout and nothing else."""

import sys

from faster_whisper import WhisperModel


def main():
    path = sys.argv[1]
    model = WhisperModel("base", device="cpu", compute_type="int8")
    segments, _info = model.transcribe(path)
    text = " ".join(seg.text.strip() for seg in segments)
    print(text.strip())


if __name__ == "__main__":
    main()
