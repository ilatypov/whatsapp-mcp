---
name: audio-transcribe
description: This skill should be used when the user asks to transcribe a recording -- a voice note, a phone call, a meeting, an MP3/MP4/OGG/WAV file -- or to turn speech into text, including recordings that mix languages (English and Russian in one call, through an interpreter). Covers the local faster-whisper script, its language and vocabulary options, how long it takes and what its diagnostics mean, and shrinking a large recording with ffmpeg.
---

# Transcribing audio locally

One script does it, offline, with faster-whisper's `base` model on the CPU:

```
~/whatsapp-mcp/.whisper-venv/bin/python ~/whatsapp-mcp/whisper_transcribe.py FILE \
    [--lang ru] [--langs en,ru] [--prompt "Name, ACRONYM, jargon"] \
    > out.txt 2> out.diag
```

Always call it by these home-relative paths; the venv interpreter is the
only one with faster-whisper installed. Anything ffmpeg/PyAV can decode
works, video included (the audio track is used).

- **stdout** is the transcript, one line per segment.
- **stderr** ends with one line of JSON diagnostics (see below).

## Options

- `--lang XX` -- the language the conversation is held in, as a *hint*.
  Without it Whisper decides from the first 30 s and applies that to the
  whole file, so a recording that opens with a greeting in the "wrong"
  language comes out wholly in it. A confident detection (>= 0.85) that
  disagrees still wins.
- `--langs en,ru` -- the recording switches between these languages
  (an interpreted call, a bilingual family chat). The language is then
  re-detected at every pause of 0.5 s or more between stretches of at least
  8 s of speech, and again in every 30 s window, restricted to the listed
  languages. **Without it, a mixed recording comes out with one language
  invented over the other** -- Russian speech rendered as made-up English.
  Use it whenever more than one language may be spoken.
- `--prompt "a, b, c"` -- names, acronyms and jargon the recording is likely
  to use. The small model hears unfamiliar words as the nearest common ones
  (CUAET -> "quiet", ODSP -> "the organ"); listing them fixes the spelling.
  Keep it short: Whisper keeps only the last 224 tokens. Shared words live
  in `~/whatsapp-mcp/whisper-vocab.txt`; a project's own in a `.whisper-vocab`
  file in its directory (one word or phrase per line, `#` comments) --
  join both into `--prompt` when transcribing for that project.

## Time and memory

The script puts itself in its own systemd scope (MemoryMax 800M), so it
cannot take a watcher down with it, and cuts long audio into ~5 minute
slices at quiet points, so memory stays near 600 MB whatever the length.
It runs at roughly a third of real time: **a 69-minute call took 24 min**.
Anything over a few minutes should be run in the background
(`run_in_background`, or `nohup ... &`) and its output files read when it
finishes -- not inside a short tool timeout.

## Reading the diagnostics

```
{"language": "en", "hint": null, "hint_taken": false, "detected": null,
 "detect_prob": 1, "segments": 1015, "slices": 35,
 "seconds_by_language": {"en": 1402, "ru": 2744}, "duration": 4147.1,
 "avg_logprob": -0.6, "worst_logprob": -4.474, "max_no_speech": 0.856}
```

- `avg_logprob`: about -0.2 is confident, below about -0.8 is poor. Say so
  when quoting a poor transcript; nobody else can hear the file.
- `seconds_by_language` (with `--langs`): how much was transcribed in each.
- `language`, `detected`, `detect_prob`, `hint_taken`: what was chosen and
  how sure the detection was.

Known weaknesses of the `base` model: proper nouns misspelt (use
`--prompt`), and short phrases ("Hello.", "Okay.") repeated over hold music
or silence. Treat runs of identical lines as filler, not speech.

## Shrinking a recording first

Whisper resamples everything to 16 kHz mono, so a smaller copy transcribes
identically and is easier to send or attach:

```
ffmpeg -i in.mp3 -ac 1 -ar 16000 -b:a 32k out.32k.mp3
```

(A 69-minute 192 kbps stereo MP3 went from 99.5 MB to 16.6 MB.) Keep the
original beside it; never overwrite it.
