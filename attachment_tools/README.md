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
    find-eyes    <image> [--check <name>]     # where the faces and eyes are
    mail-attach  <sha256|cid> [output-name]   # a file out of the mail archive

Each maker prints the path of the finished file; `find-eyes` prints JSON. The
spec format for each is in that script's docstring.

## Install

The scripts run out of `~/.venvs/pdf`, which is not in the repo:

    python3 -m venv ~/.venvs/pdf
    ~/.venvs/pdf/bin/python -m pip install -r attachment_tools/requirements.txt
    for s in make-chart make-diagram make-pdf make-morph make-drawing find-eyes mail-attach; do
        ln -sf "$PWD/attachment_tools/$s" ~/.venvs/pdf/bin/$s
    done

The symlinks matter: the allowlist matches on the `~/.venvs/pdf/bin/...` path
the bot types, while the code stays here under version control. The scripts
find `attachkit.py` and both sandbox roots by resolving their own symlink
back to this directory, so the venv can sit anywhere.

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

`make-morph` needs the caller to have actually *looked* at both pictures --
the landmarks in its spec are typed out by whoever writes the spec. It
encodes with the ffmpeg binary that ships inside the `imageio-ffmpeg` wheel,
so no system ffmpeg is required.

What it no longer needs guessed at is *placement*. `find-eyes` runs the YuNet
detector over a picture and prints each face's box and its five landmarks;
paste the two eye positions into `make-morph`'s `align` block and both faces
are moved onto the same eye line at the same size and tilt. That is a
similarity transform, which is exactly what two points can determine and also
exactly what two portraits need -- after it, the hand-placed `points` only
have to describe the shape of a face, not where it is or how big it is. With
`align` in the spec, `points` may be left out entirely, which gives an
aligned dissolve rather than a warp.

`find-eyes` refuses rather than guesses: no face, several faces, or a
detection under `--min-score` each exit non-zero saying which, since a wrong
eye position produces a smeared video instead of an error anyone can see.
`--check <name>` draws the box and landmarks onto a copy of the picture so
the numbers can be checked by looking. Its model,
`models/face_detection_yunet_2023mar.onnx`, is vendored here (227 KB, MIT,
from [opencv_zoo](https://github.com/opencv/opencv_zoo)) rather than fetched
on demand -- a detector that needs the network is a detector that fails
mid-answer.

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
