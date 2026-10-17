# Attachment makers

Five scripts a watcher's bot can run so it can *produce* a file to attach to a
WhatsApp reply -- a chart, a diagram, a PDF, a face morph, a free-hand
drawing -- one, `find-eyes`, that measures a picture so a morph can be aimed,
and one, `mail-attach`, that *fetches* a file out of the mail archive.

They exist so that making a file does not have to mean handing out a shell.
The allowlist for that is `AUTHORING_TOOLS` in `wa_watcher_common.py`: it
names these six paths and nothing else -- no `python`, no `sh`, no `pip`.
That distinction is the whole point -- an interpreter invoked with a
free-form argument is arbitrary code execution, because the argument is the
program, so allowlisting one would have been no narrower than allowing plain
`Bash`. These take a JSON or Markdown spec file and nothing else, choose
their own output path inside `attachments/`, and refuse to read input from
outside the directories the bot already reads (`attachkit.py` enforces both).

The bot writes a spec with its Write tool -- scoped to `attachments/` by the
`Edit(~/whatsapp-mcp/attachments/**)` rule in the same list -- then runs one
of these to turn it into a file.

### One directory per conversation

A watcher answering several different people cannot give them all the same
directory: everything a bot writes there it can read back, so a file made for
one friend would be readable from another friend's chat, and a person who can
post in a chat can try to talk its bot into fetching one. So the friend
watcher gives each *watch* -- a person and every chat that is them, the same
unit the memory is keyed by -- a directory of its own:

```
attachments/chats/person-anna/
attachments/chats/142580415205463-lid/
```

Two environment variables narrow the sandbox to it, both set by the watcher
that launches the bot and never by the bot (which has no shell):

```
WHATSAPP_ATTACH_SUBDIR   chats/person-anna
WHATSAPP_MEDIA_SUBDIRS   <jid>[:<jid>...]
```

The first moves where a result is written; the second limits which chats'
media may be read as input. Both are resolved *inside* `attachments/` and the
media store respectively -- an absolute path, or one climbing out with `..`,
exits 2 rather than being followed -- so the worst a wrong value can do is
pick the wrong workspace. Unset, both leave the old behaviour: the whole
attachment directory, the whole media store. The matching `Edit(...)` rule is
scoped the same way, via `authoring_tools(work_dir)`.

That is the input half. The output half is the watcher's: a `FILE:` line
pointing outside the workspace and its own chats' media is refused after the
turn, nothing is recorded, and the owner is told it was tried
(`file_offers.inside`).

The prompt text that teaches a bot to do that -- what each script makes, what
its spec holds, and how the finished path gets into a reply -- sits next to
the list as `AUTHORING_INSTRUCTIONS`, the same pairing as `MAIL_TOOLS` and
`MAIL_INSTRUCTIONS`. It is mechanics only: when a picture is worth sending,
and whose face may be in one, depends on who can read the chat, so a granting
watcher says that part in its own prompt.

A watcher whose chat is trusted does not need any of that: `direct_session_watcher.py`
runs its turns under `--permission-mode bypassPermissions` (the self-chat is
the user talking to their own machine), so it has a real shell and can call
these scripts, or matplotlib directly, without an allowlist entry. The
narrowing matters for the watchers where the people who can type into the
chat are not the person who owns the machine.

## Usage

    make-chart   <spec.json> <output-name>    # bar/barh/line/scatter/pie PNG
    make-diagram <spec.json> <output-name>    # boxes-and-arrows PNG
    make-pdf     <source.md> <output-name>    # PDF, DejaVu-set so Cyrillic works
    make-morph   <spec.json> <output-name>    # one face warped into another, MP4
    make-drawing <spec.json> <output-name>    # a picture drawn shape by shape
    make-photo   <spec.json> <output-name>    # a picture that already exists,
                                              # retouched, annotated or redacted
    make-scan    <spec.json> <output-name>    # photos of paper pages, one OCR'd PDF
    find-eyes    <image> [--points] [--check <name>]   # where the faces are
    mail-attach  <sha256|cid> [output-name]   # a file out of the mail archive

Each maker prints the path of the finished file; `find-eyes` prints JSON, and
`make-photo --info <image>` prints a size. The spec format for each is in that
script's docstring, which every one of them prints for `--help` -- that is the
text `bin/skill-help` copies into `skills/photo-edit` and `skills/local-transit`,
so a flag renamed here is renamed there by re-running it rather than by
remembering to.

## Install

The scripts run out of `~/.venvs/pdf`, which is not in the repo. That path is
only the default: set `WHATSAPP_ATTACH_BIN` (the directory the watchers type)
and `WHATSAPP_ATTACH_PYTHON` (the interpreter the scripts exec) in `.env` to
keep the venv somewhere else.

    python3 -m venv ~/.venvs/pdf
    ~/.venvs/pdf/bin/python -m pip install -r attachment_tools/requirements.txt
    for s in make-chart make-diagram make-pdf make-morph make-drawing make-photo make-scan find-eyes mail-attach; do
        ln -sf "$PWD/attachment_tools/$s" ~/.venvs/pdf/bin/$s
    done

One model is fetched rather than committed -- the 69 MB shape regressor
`find-eyes --points` and `make-morph`'s `auto` run on. It comes from the
OpenCV project's own model host, and once it is on disk nothing here touches
the network again:

    curl -sSL -o attachment_tools/models/face_landmark_model.dat \
      https://raw.githubusercontent.com/opencv/opencv_3rdparty/contrib_face_alignment_20170818/face_landmark_model.dat

The scripts name that command in their error message if it is missing, so a
fresh checkout fails with instructions rather than a traceback. The small
detector next to it (227 KB) is committed, because the repo can carry that.

The symlinks matter: the allowlist matches on the `WHATSAPP_ATTACH_BIN` path
the bot types, while the code stays here under version control. The scripts
find `attachkit.py` and both sandbox roots by resolving their own symlink
back to this directory, so the venv can sit anywhere. They begin with a
two-line shell/Python preamble rather than a hard-coded interpreter path, so
the tracked file names nobody's home directory: the shell execs
`WHATSAPP_ATTACH_PYTHON` (default `~/.venvs/pdf/bin/python`) onto the script
itself, and Python reads that line as a string literal and skips it.

`make-pdf` also needs the DejaVu TTFs (Debian: `fonts-dejavu-core`), which is
what lets a rendered PDF show Cyrillic instead of black boxes.

`make-drawing` is the one that looks like it should be dangerous and isn't.
It draws whatever shapes the spec lists -- ellipses, polygons, smoothed
paths, text -- so it is as open-ended as a drawing program, but the spec is
read key by key and dispatched through a fixed list of shape types. Nothing
is splatted into a matplotlib call, nothing is eval'd, and `text.usetex` is
forced off so no `latex` binary is ever invoked. The worst a hostile spec
draws is an ugly picture.

Note the corollary, which is why one-off drawing scripts that end up in
`attachments/` must *not* be allowlisted: that directory is the bot's own
write scope, so allowlisting anything inside it -- however harmless its
current contents -- would be write-then-run, which is a shell. These scripts
live here, outside that scope, and the bot supplies only JSON.

`make-morph` writes an MP4, which is also how a "GIF" reaches WhatsApp: the
app has no animated-image message type, so a real `.gif` arrives as a single
still frame. A reply attaches the clip with an `ATTACH-GIF:` line instead of
`ATTACH:`, and the bridge flags the video so the app autoplays and loops it
(see `gif_playback` in `wa_watcher_common.send_reply`). That is why `loops`
defaults to 1 -- repeating frames into the file was only ever a way to fake
a loop the player can do for free.

`make-morph` used to need the caller to have actually *looked* at both
pictures: the landmarks in its spec were typed out by whoever wrote it. Now a
whole morph is three keys --

    {"from": "a.jpg", "to": "b.jpg", "auto": true}

-- and the hand-typed version is the fallback. It encodes with the ffmpeg
binary that ships inside the `imageio-ffmpeg` wheel, so no system ffmpeg is
required.

Two things stopped being guessed at, in that order. *Placement* came first:
`find-eyes` runs the YuNet detector over a picture and prints each face's box
and its five landmarks, and those two eye positions in `make-morph`'s `align`
block move both faces onto the same eye line at the same size and tilt. That
is a similarity transform, which is exactly what two points can determine and
also exactly what two portraits need -- after it, the `points` only have to
describe the shape of a face, not where it is or how big it is.

*Shape* came second, and is what `auto` adds. A second model, the Kazemi
ensemble-of-trees regressor, fills in the classic 68-point outline -- jaw,
brows, eye rims, nose, lips -- inside a box YuNet already found.
`facepoints.py` holds both, `find-eyes --points` prints them, and
`make-morph`'s `auto` writes them straight into the spec.

That is the expensive part of a morph, not the warping. Twenty-odd matching
coordinates per picture, typed out of a photo the writer can only squint at,
then a render, then a look, then a correction: each of those rounds re-reads
a model's entire context, and a morph that took a hundred steps was spending
nearly all of them aiming. The regressor does the same job in sixty
milliseconds. It also gets the pairing right for free -- point *i* is the
same feature on every face, so the two lists line up by construction, which
is the part hand-typed landmarks most often got subtly wrong.

`auto` fills in only what the spec does not already say, so either half can
still be written by hand: give `points` yourself and it measures just the eye
lines, give `align` and it measures just the shape. `{"face": {"from": N,
"to": N}}` picks between several faces, `{"parts": [...]}` narrows which
groups of the 68 are used.

Both refuse rather than guess: no face, several faces, or a detection under
the confidence floor each exit non-zero saying which, since a wrong landmark
produces a smeared video instead of an error anyone can see. `find-eyes
--check <name>` draws the box and the landmarks onto a copy of the picture so
the numbers can be checked by looking. The detector,
`models/face_detection_yunet_2023mar.onnx`, is vendored here (227 KB, MIT,
from [opencv_zoo](https://github.com/opencv/opencv_zoo)); the regressor is
the one file fetched at install time, being 69 MB. Neither touches the
network at run time -- a detector that needs the network is a detector that
fails mid-answer.

One thing both scripts now agree on: a photo's EXIF orientation. `find-eyes`
reads through OpenCV, which applies it; `make-morph` applies it too, so
coordinates measured on a sideways-stored phone photo mean the same thing in
both. Before that they did not, and a rotated original silently morphed
around the wrong point.

`mail-attach` is the odd one out: it makes nothing, it copies. The mail
archive at `~/mail` (`MAIL_ROOT` if it lives elsewhere) packs attachments
into per-year zstd bundles addressed by sha256, so `mail-show` can list a
photo -- name, size, sha -- while the bytes stay somewhere no Read tool can
reach. Without this script a bot answers "yes, those pictures exist" and
stops there. Given the sha256 it writes one file into `attachments/`; given
a message's cid it writes all of that message's attachments. It refuses to
write a blob the archive's own `wellformed()` check identifies as an
undecoded MIME part, since that file would open in nothing.

It is deliberately not part of `AUTHORING_TOOLS`: drawing a chart and
reaching into a personal mail archive are different grants, and a watcher
that wants the second should have to say so. It sits in `MAIL_TOOLS`
instead, alongside `mail-search` and `mail-show`, with `MAIL_INSTRUCTIONS`
next to it for a prompt to drop in. Granting that list widens a bot's reach
from the chat it is in to any attachment anyone ever mailed you, which is
worth a sentence in that watcher's own prompt about what it may re-send --
the shared text stops at the mechanics on purpose.
