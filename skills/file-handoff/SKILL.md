---
name: file-handoff
description: This skill should be used whenever a file crosses between a person, a watcher and an agent -- when a reply should carry a picture, chart, PDF or document; when the user or a chat member says "the file X sent", "that photo", "the PDF from yesterday", "use the screenshot I sent"; when a tool writes an output file that someone else will need; or when deciding whether to attach a file, name a path, or upload it to WhatsApp. Applies in every project, not just whatsapp-mcp.
---

# Handing a file to the other side

One rule decides everything: **machines get a reference, people get an upload.**
A path is free and exact; an upload is the only thing a person can open. Copying
a file into a second place to hand it over is always wrong -- the copy goes stale
and nobody knows which is the real one.

## The reference

One line, wherever a file is mentioned in text a machine will read:

```
FILE: <ref>  (<byline>, <name>)
```

`<ref>` is either an absolute path on this machine, or a WhatsApp coordinate:

```
/home/user/whatsapp-mcp/attachments/q3.pdf
wa:<chat_jid>/<message_id>
wa:<message_id>
```

`<byline>` says who put it there, so the reader knows what it is and whom to ask
if it is missing: `direct-watcher`, `friend-watcher`, `family-watcher`,
`agent:<lane>` (`agent:vz`), or a person's name. `<name>` is the original
filename -- a `wa:` ref is opaque on its own and the name is what a human will
recognise it by.

Never paste a file's bytes, base64 or a data URL into a message. Never rewrite
someone else's ref into a path of your own.

## Which direction you are going

**Machine to machine** -- agent to agent, watcher to agent, one lane to another.
Pass the ref. Nothing is uploaded, nothing is copied, no tokens are spent
describing what a `Read` call can see for itself.

**Machine to person** -- a watcher answering a chat member, or answering the
owner in the self-chat. Upload it: a `FILE:` line reaching a stranger's phone
is a bug, because they cannot open a path.

But an agent does not get to upload into somebody else's chat on its own.
Handing a person a document is the owner's act. A file leaves this machine by
exactly two routes:

```
ATTACH: /abs/path/to/file        the direct watcher, to the owner only
ATTACH-GIF: /abs/path/clip.mp4   short, silent -- plays as a GIF
wadraft attach <draft> <offer>   then: wadraft send <draft>
wadraft say <name> --draft --raw --attach <offer|path> "..."
```

Anywhere else, name the file and stop -- see *Offering* below.

**Person to machine** -- someone sends a photo or a document. WhatsApp already
kept it. The watcher hands the agent the local path (and, for media it was worth
describing, a sentence about what is in it). Take that path as the ref and carry
it forward.

## Offering a file you made

In a chat that is not the owner's own, write the file on a line of its own and
send the text without it. The watcher takes that line out of the reply, writes
the path down as an *offer*, and tells the owner:

```
FILE: /home/user/whatsapp-mcp/attachments/q3.pdf  (a chart of the case)
```

So the answer has to stand on its own without the file -- assume the person
reads the words now and may never get the attachment. The owner releases it:

```
~/whatsapp-mcp/bin/wadraft offers            what is waiting, with handles
~/whatsapp-mcp/bin/wadraft attach d7 f3      put f3 on draft d7
~/whatsapp-mcp/bin/wadraft send d7
```

A project lane offers the same way and is read from the same register, which
is how something made in a project reaches a friend's chat without either side
touching the other:

```
~/whatsapp-mcp/bin/wadraft offers vz --last  the newest file the vz lane made
~/whatsapp-mcp/bin/wadraft attach d7 lane:vz put it on a draft
~/whatsapp-mcp/bin/wadraft say Anna --draft --raw --attach lane:vz "..."
```

An agent writing that line itself keeps `--draft --raw`: the message waits in
the queue for the owner, in the words it was written in, since a composing
pass would otherwise rewrite them or refuse the note as an aside.

`lane:<prefix>` is a standing reference rather than a handle: it means whatever
that lane offered last, so it stays right when the lane offers a second file.

Offers are kept because they are an allowlist for that second step, not
because anything needs a list of files. An autopilot chat can send text
unattended and still cannot put a document in front of a friend.

In the owner's own self-chat the rule relaxes: `ATTACH:` uploads straight to
them, and a `FILE:` line there is recorded as an offer *and* left in the
reply, since the owner can open a path perfectly well. Either line registers
the file, so a project lane asked to "offer" something can upload it and it
is still reachable later as `lane:<prefix>`; the choice only says whether the
owner sees it now. The reply comes back with the handle appended, so there is
nothing to look up:

```
offered: f4  q3-summary.pdf
```

## Picking up a reference

```
~/whatsapp-mcp/bin/waref resolve <ref>    absolute path, fetching if needed
~/whatsapp-mcp/bin/waref show <ref>       path, who sent it, when, how big
~/whatsapp-mcp/bin/waref find [text]      media that came through WhatsApp
  --chat <jid|label>  --type image|document  --days N  -n N
~/whatsapp-mcp/bin/waref ref <path|ref> --by <byline>
```

`resolve` is the only call that matters: reference in, path out. Inbound media is
downloaded on demand the first time anything asks, so calling it twice costs
nothing. Run it by that full path -- it works from any project directory.

"The photo she sent yesterday" is a `waref find --chat <name> --days 2`, not a
question back to the user.

## Where a new file goes

A file another program will read stays in the working tree it belongs to. A file
meant for a person goes in `~/whatsapp-mcp/attachments/` -- that is the one
directory the chart, diagram, PDF, morph and photo makers are allowed to write
to, and the one an `ATTACH:` line is expected to point at.

A bot answering somebody else's chat gets a subdirectory of it to itself --
`attachments/chats/person-anna/` -- and that is the whole of what it can write,
read back and offer, alongside the media of its own chats. Files it made
earlier for the same person are listed in its prompt, so "the chart you sent
last week" is a file it can crop or offer again rather than redraw. A path from
anywhere else is not its to name: an offer pointing outside is refused by the
watcher and the owner is told. See `attachment_tools/README.md`.

That workspace is also the only directory such a turn can write at all. The
projects on this machine -- every lane's directory, every lane's transcript,
and the whatsapp-mcp checkout itself -- are bound read-only in the mount
namespace the turn runs in, and named in its permission deny list as well, so
a write there fails on the mount rather than on anyone's reading of a
permission rule. Reading is untouched. The only route a file made in a chat
has into a project is the offer the owner releases by hand, which is not a
write. `WHATSAPP_TURN_SANDBOX=0` falls back to the deny list alone.

A picture that already exists is changed rather than re-sent: crop it, circle
the thing being asked about, or black out the number in the corner with
`make-photo`. See [[photo-edit]] for the spec, and prefer it to sending a
screenshot on untouched -- the part that matters is usually a tenth of what is
in the frame, and something else in there is usually somebody's address.

## There is no ledger of received files, deliberately

Offers are the one list kept, and they are about permission to send. Nothing
records "files we have received", and nothing should. `messages.db`
already stores every message's `filename` next to its id, sender, chat and
timestamp -- that *is* the record, written by the bridge before any watcher sees
the message. A second list would only be a copy that drifts. `waref` reads the
database; so should anything else that needs to find an old file.

Two limits worth knowing before promising a file:

- **What this machine sent is not kept.** A file the bridge uploaded stays
  wherever it was made, and no key was kept to fetch it back, so `resolve`
  falls back to `attachments/` by name and says so plainly when that is gone.
  A file the *owner* uploaded from their phone is different: it arrived here
  as an ordinary message, key and all, so it downloads on demand like inbound
  media. `wadraft offers` lists those under `u1`, `u2`, ... ready to attach.
- **WhatsApp expires media after a few weeks.** A file nobody downloaded at the
  time is gone, and the bridge returns a 403. Say it is gone; do not offer to
  re-fetch it.
