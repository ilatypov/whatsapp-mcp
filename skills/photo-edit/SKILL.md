---
name: photo-edit
description: This skill should be used when a picture that already exists has to be changed before anyone sees it -- "crop this", "rotate it", "brighten this photo", "circle the broken part", "point an arrow at it", "label this screenshot", "blur his face", "black out the address/number", "make it smaller", "add a caption", "straighten this scan" -- or when a photo is about to be sent on and something in it should not be. Covers retouching, annotating and hiding, from a local script; no browser, no upload to anything.
---

# Changing a picture that already exists

One script does all of it: retouch (crop, straighten, scale, brighten,
sharpen, grey out), annotate (box, circle, arrow, text, caption) and hide
(blur, pixelate, redact, faces). Everything else in `attachment_tools/`
starts from nothing and draws; this one starts from an image somebody sent.

```
~/whatsapp-mcp/attachment_tools/make-photo --info <image>
~/whatsapp-mcp/attachment_tools/make-photo <spec.json> <output-name>
```

Call it by a path that starts at the home directory, as written: the
watchers' permission rules match the command as typed, so a relative path is
refused. A checkout somewhere other than `~/whatsapp-mcp` is called by its
own absolute path instead.

## The shape of a job

Ask for the size first, write the spec, run it, then **Read the result and
look at it** — a spec is written blind, and an arrow pointing at the wrong
thing is worse than no arrow.

```
make-photo --info photo.jpg      ->  3024x4032
```

Then a spec file under `attachments/`, and the finished file lands in that
same directory with its path printed, which is what an `ATTACH:` line or a
`FILE:` line points at. See [[file-handoff]] for which of those two to use.

Percentages save a round trip: `"box": ["10%", "40%", "80%", "12%"]` needs
no `--info` at all, and survives the picture being resized later.

## Hiding is the one with a wrong answer

`redact` is opaque, `pixelate` and `blur` are not — a lightly blurred phone
number can be read back, so use `redact` for anything that has to be gone.
`faces` finds every face and hides all of them, which is the safe default
here, unlike `make-morph`, which refuses when a picture holds more than one.
When it finds nothing it says so and writes nothing rather than handing
back a picture that looks censored but is not.

A screenshot of a conversation almost always carries a name, a number or an
address that the person asking has stopped seeing. Say what is in it before
sending it on.

## make-photo

<!-- help: attachment_tools/make-photo --help -->
```
make-photo <spec.json> <output-name>

Retouch and annotate a picture that already exists: a photo somebody posted,
a screenshot, a chart this directory made a minute ago. Every other maker
here starts from nothing and draws; this one starts from an image and
changes it.

Two jobs, one list of operations applied in the order written:

  retouch   straighten, crop, scale, brighten, sharpen, warm up, grey out
  annotate  circle the thing being talked about, point an arrow at it, put
            a word next to it, hide a face or an address

The annotating half is the one that earns its keep in a chat: "the dent is
here" is a sentence and an arrow, not a paragraph. The hiding half matters
for the same reason in reverse -- a screenshot of a conversation usually has
someone's number in it, and `redact` or `faces` takes it out before the
picture goes anywhere.

Run `make-photo --info <image>` first when the coordinates matter: it prints
the pixel size, which is what every number below is measured in. Nothing is
guessed from an image you have not looked at.

Spec (JSON object):
  source    the picture to change: a path under the attachment directory or
            under the bridge's media store (a file somebody sent)
  ops       the list of operations, applied in order (may be empty: then
            this is just a resize and a re-encode)
  format    png or jpg                    (default: jpg for a jpg source)
  max       longest side in pixels, applied last  (default 2400)
  quality   jpg quality 1-100                     (default 88)

Coordinates are pixels with y measured DOWN from the top-left, the same
convention as an image viewer, as make-drawing and as find-eyes. Anywhere a
number is wanted a string ending in `%` also works, measured against the
width for x and the height for y -- `"box": ["10%", "10%", "30%", "20%"]`
is a rectangle in the top-left corner whatever the picture's size.

A `box` is always [x, y, width, height].

Retouch operations:
  {"op": "auto"}                    stretch the histogram; `cutoff` (default
                                    1) is the percent ignored at each end
  {"op": "brightness", "amount": 1.2}   1.0 changes nothing, below 1 darkens
  {"op": "contrast", "amount": 1.3}
  {"op": "color", "amount": 0.6}    saturation; 0 is grey
  {"op": "sharpen", "amount": 1.6}
  {"op": "denoise", "amount": 1.0}  slow on a big picture; scale first
  {"op": "grayscale"}
  {"op": "rotate", "angle": 90}     positive turns clockwise; `expand`
                                    (default true) grows the canvas rather
                                    than cropping the corners off, and
                                    `background` fills what opens up. A
                                    small angle straightens a crooked scan.
  {"op": "flip", "axis": "h"}       h mirrors left to right, v top to bottom
  {"op": "crop", "box": [x, y, w, h]}
  {"op": "scale", "width": 1280}    or "height", or "scale": 0.5 -- aspect
                                    ratio is always kept
  {"op": "pad", "size": 40}         a border; `color` sets it, or `top`,
                                    `right`, `bottom`, `left` individually

Annotating operations, all taking `color` (default "#e02d2d") and, where a
line is drawn, `width` in pixels (default scales with the picture):
  {"op": "box", "box": [x, y, w, h]}        `fill` and `alpha` shade it in
  {"op": "circle", "xy": [x, y], "r": 60}   `fill`, `alpha`
  {"op": "ellipse", "box": [x, y, w, h]}
  {"op": "arrow", "from": [x, y], "to": [x, y]}    head is at `to`
  {"op": "line", "points": [[x, y], [x, y], ...]}  `dash` [on, off]
  {"op": "text", "xy": [x, y], "text": "..."}
                                    `size` (default scales with the
                                    picture), `weight` (normal|bold),
                                    `align` (left|center|right), `valign`
                                    (top|center|bottom), `background` draws
                                    a plate behind it so the words stay
                                    readable over a busy photo
  {"op": "caption", "text": "..."}  a bar across the bottom with the text in
                                    it, added below the picture rather than
                                    over it; `position`: bottom or top
  {"op": "blur", "box": [...], "radius": 12}    blur one region
  {"op": "pixelate", "box": [...], "size": 12}  coarse blocks instead
  {"op": "redact", "box": [...]}    a solid bar; nothing shows through, which
                                    is the difference from a light blur
  {"op": "faces", "do": "blur"}     find every face and blur it; `do` may be
                                    blur, pixelate or box, `pad` widens the
                                    region (default 0.15 of the face), and
                                    it says how many it found. Unlike
                                    make-morph this takes every face rather
                                    than refusing when there are several --
                                    hiding all of them is the safe default.

Cyrillic renders fine: the text is set in DejaVu.

Both halves compose, and order matters: crop first and the coordinates of an
arrow are measured in the cropped picture. Draw, then Read the result and
look at it -- an arrow pointing at the wrong thing is worse than no arrow.
```
<!-- /help -->

## Faces, measured rather than guessed

`find-eyes` reads a picture and prints where the faces are, which is how a
morph spec gets its landmarks and how to check what `faces` will hide.

<!-- help: attachment_tools/find-eyes --help -->
```
find-eyes <image> [--face N] [--min-score S] [--points] [--check <output-name>]

Find the faces in a picture and print where their eyes are, so a morph spec
can line two pictures up instead of guessing.

Everything else in this directory takes a spec and makes a file; this one
reads a picture and answers a question, because the alternative is a bot
typing eye coordinates out of a photo it can only squint at. `make-morph`
takes those numbers in its `align` block and puts both pairs of eyes at the
same place on the canvas, which fixes scale, rotation and position in one
step and leaves the landmarks to describe shape alone.

With `--points` it also prints the 68-point outline of each face -- jaw,
brows, eye rims, nose, lips -- which is the `points` list a morph wants,
measured rather than typed. `make-morph` can do all of this itself with
`"auto": true`; run this by hand when you want to *see* what was found, or
when one of the two pictures needs a face chosen and the other does not.

It refuses rather than guesses. No face, several faces, or a weak detection
all exit non-zero with a message saying which, because a wrong eye position
is worse than none: the morph silently warps around the wrong point and the
result looks like a smear rather than an error.

Output is JSON on stdout:

  {"image": ..., "width": W, "height": H,
   "faces": [{"index": 0, "score": 0.99, "box": [x, y, w, h],
              "right_eye": [x, y], "left_eye": [x, y], "nose": [x, y],
              "mouth_right": [x, y], "mouth_left": [x, y],
              "points": [[x, y], ...]}]}      # "points" only with --points

`left_eye` and `right_eye` are the *subject's* left and right, which is how
the detector names them, so `right_eye` is usually the one nearer the left
edge of the picture. It only matters that both pictures are described the
same way, and they are.

Options:
  --face N            pick one face when the picture has several (0-based,
                      in the order printed by the refusal)
  --min-score S       confidence floor, default 0.6
  --points            also print the 68-point outline of each face
  --check <name>      also draw the box and the landmarks onto a copy of the
                      picture, written into the attachment directory, so the
                      numbers can be checked by looking rather than trusted
```
<!-- /help -->

## The rest of the makers

A picture drawn from nothing is `make-drawing`, a chart is `make-chart`, a
boxes-and-arrows picture is `make-diagram`, a document is `make-pdf`, and one
face becoming another is `make-morph`. All of them take `--help` the same
way, and all of them write into the same attachment directory.

The watchers reach these scripts through their own prompts rather than
through this skill, so anything changed here has to be changed in
`wa_watcher_common.AUTHORING_INSTRUCTIONS` too — that is the copy a watcher
reads.
