---
name: whatsapp-drafts
description: This skill should be used when the user asks about the friend/group watcher or the replies it writes for other people's chats -- "any drafts?", "what did the watcher write to X", "show me that draft", "send it", "fix it and send", "which chats are watched", "watch this chat", "stop watching", "put X on autopilot", "turn autopilot off", "what did <name> say", "answer <name>", or names a person and asks where to reply to them. Covers the draft queue, the watched-chat roster, per-chat language and autopilot, and looking a conversation up by the other party's name.
---

# Friend-chat drafts

The friend watcher (`friend_ai_watcher.py`) reads the chats on its roster and
writes a reply for each message worth answering. In a chat on **draft** mode —
the default — it does not send: it queues the reply here and posts a short
notice in the self-chat. In a chat on **autopilot** it sends immediately.
Autopilot is refused for groups, and that refusal is not negotiable from here.

Everything is driven by one command. Always call it by the path below,
leading `~` and all — the shell expands it, and a relative path is
refused:

```
~/whatsapp-mcp/bin/wadraft
```

## Running it

Run the subcommand you mean and read the error if one comes. Every command
here names what it wanted when it is given something else, so `--help` or a
look at the source beforehand costs a call on every use and buys nothing;
read the usage after something has actually failed unexplained.

## The commands

```
wadraft chats
wadraft drafts [--chat <name>] [--all]
wadraft show <id>
wadraft edit <id> "new text"
wadraft send <id> [--reply|--no-reply] [--no-file]
wadraft drop <id> [reason]
wadraft held [<name>]
wadraft redraft <name> [-m N]
wadraft who <name>
wadraft read <name> [-n 30] [--days N]
wadraft find <text>
wadraft watch <jid|text> [--label L] [--mode draft|auto] [--lang ru] [--person Name]
                         [--days 14] [--no-brief]
wadraft unwatch <name>
wadraft brief <name> [--rebuild] [--days 60]
wadraft mode <name> off|draft|auto
wadraft lang <name> auto|ru|uk|en
wadraft person <name> [--phone N] [--alias A] [--dm <jid>] [--from-chat <name>]
wadraft link <name> <chat> [<chat>...] [--unlink]
```

## One draft at a time

A chat gets one waiting draft, never two. While it waits, messages that
arrive are *held*: not answered, not lost, listed by `wadraft held`. The rule
is there because a second unsent reply is a second message to the same
person, and because the session that would write it has the first one in its
transcript as already sent -- so it answers as a follow-up to something the
other side never received. Held messages are per human, not per chat: a draft
waiting in either of somebody's two identities holds both.

Sending or dropping the draft frees the chat for whatever comes next, and
says so if anything is being held. It does not answer the held ones -- they
are already behind the watcher's cursor. That is what `redraft` is for:

```
wadraft held Anna              # numbers what is waiting unanswered
wadraft redraft Anna           # answer the newest held one instead
wadraft redraft Anna -m 2      # or a particular one, by that number
```

`redraft` drops the waiting draft (keeping it would just hold the chat again)
and rewinds the watcher to just before the chosen message, so the new draft
is written against it and everything after it. It lands on the next poll, not
immediately -- say so rather than reporting a draft that is not there yet.

So when the user has read a draft and wants a different one, the question to
settle first is which message the reply should answer: the same one (`edit`
the draft), or a newer one (`redraft`).

## What a newly watched chat knows

Watching a chat reads its last 14 days once -- the few newest attachments
opened and described along the way -- and keeps a couple of hundred words of
background that ride along in every later draft for that chat. A thin
fortnight is widened automatically (up to four months) rather than briefed on
two messages, and the read is capped by message count, attachments opened and
raw size, so a busy group cannot run away with it.

The window is deliberately small: reading a chat's past is the one thing here
that spends real money in a single go, and an attachment is a model call
apiece. Pass `--days N` for a wider first read when a particular chat is worth
it, or `--no-brief` to skip it. The caps themselves are environment variables
(`WHATSAPP_BRIEF_DAYS`, `_MAX_MESSAGES`, `_MAX_MEDIA`, `_MAX_CHARS`,
`_MAX_DAYS`, `_THIN`, `_WORDS`, `_STALE_DAYS`), so the defaults can move
without a code change; `WHATSAPP_BRIEF_MAX_MEDIA=0` names attachments without
opening any.

It takes a minute at watch time, and `watch` says how much it read. Afterwards
`wadraft brief <name>` prints what it understood -- worth doing once, since
it is the only look at what the drafts are being grounded in -- and
`--rebuild` re-reads. A chat that was watched before this existed picks up a
briefing on its next message; so does one whose briefing has aged past 120
days. Dropping a chat drops its briefing.

The briefing is background, not news: it is the chat as of the day it was
read, and the drafting prompt says so.

## Reviewing a draft

Always `show` before sending — the one-line listing is not enough to approve
by. Then report it to the user in the reply, in full, inside a fenced block,
with who it is for and what they had said. Do not paraphrase the draft: they
are approving the exact words that will land in someone else's chat.

If the draft carries an attachment, `show` prints its path. Look at it with
Read before you say anything about it, and put the file in front of the user
too — a line `ATTACH: <that path>` in your reply sends it along. Never
describe an attachment you have not opened.

Then wait. Send only on a clear instruction ("send it", "yes", "send but
change X"). If they want a change, `edit` it and show the new text before
sending, unless the change they asked for is trivially exact.

`send` decides the language tag itself from the final text (`[ии] ` for
Russian, `[ші] ` for Ukrainian, `[ai] ` for English), so an edit that changes
the language re-tags correctly. It quote-replies when the draft says to;
`--reply` / `--no-reply` overrides.

## Reading what they actually said

`wadraft read <name>` prints that chat's recent messages as the watcher
itself reads them: the person's linked identities merged into one thread by
timestamp, each speaker named, lines from the other identity marked. `-n`
sets how many (30 by default, newest last), `--days N` narrows to a window.

This is the right way to answer "what did she say" or to check what a draft
is replying to. Do not go around it to `messages.db`: that means finding the
JID here and querying there, twice over for anyone with two identities, and
it reads a different transcript from the one the draft was written against.
The sqlite file is for what this has no subcommand for -- searching far
back, or a chat nobody watches.

## Answering a person by name

`wadraft who <name>` finds the latest message from that person across the
watched chats and prints, separately, the 1:1 with them — whether it is
watched, not watched, or not found at all. `read` then gives the thread around
that line when one message is not enough to answer from.

Use both halves. Where they last wrote is not always where the answer belongs:
**if the reply would embarrass, expose or upset them in front of a group —
money, health, a mistake, anything about another member, anything they said
in the group they would not want quoted back — answer in the 1:1 instead.**
If that 1:1 exists but is not on the roster, add it (`wadraft watch <jid>
--label <name>`) and say you did. If there is no 1:1 at all, say so and do
not answer in the group; that is the user's call to make.

## Autopilot

`wadraft mode <name> auto` puts a 1:1 on autopilot: every message worth
answering is answered without review. Say plainly what that means when the
user turns it on, and that a group cannot have it. `wadraft mode <name>
draft` turns it back off; `off` keeps the chat watched for context but
silent.

A chat on autopilot still records what it sent — `wadraft drafts --all
--chat <name>` shows those with a ✓, which is how "what has it been telling
her" gets answered.

## Adding a chat

`wadraft find <text>` searches the chats on the phone (group names match
well; a 1:1 is usually just a number, so search a phone fragment). Then
`wadraft watch <jid> --label <name> --person <name>`, which also records
that person's number so `who` can find them later.

New chats start on draft, and the watcher picks them up on its next poll —
no restart.

## One person, two WhatsApp identities

WhatsApp often gives the same human a second identity — a `@lid` JID beside
their number — and the two are separate chats in the store even though the
person sees one thread: they read a reply sent to the old chat and answer on
the new one. Searching by phone number will not find the `@lid` one, because
it carries no number; compare the recent messages instead.

`wadraft link <name> <chat> <chat>` declares them one human. The watcher then
reads their histories as a single conversation — the rows are merged by
timestamp into one transcript, lines from the other chat marked as such — so
an answer is never written blind to what was said on the other side.
`wadraft mode <name> <mode>` then moves every identity together, which
matters most for autopilot: half a person on auto answers some of what they
write and queues the rest. `--unlink` detaches. `watch --person <name>` links
as it adds, so a second identity of somebody already watched joins their
conversation immediately.

Nothing is guessed: two chats are one person only because it was typed. Ask
before linking if the evidence is a hunch rather than a match.

## Things to keep straight

- Nothing here is sent until `send` runs. A draft sitting in the queue has
  not been seen by anyone but the user.
- The watcher answers other people's chats. When in doubt about whether a
  reply should go at all, ask rather than send.
- The roster and the queue are the watcher's own files; do not hand-edit
  `friends.json` or `var/drafts.json` when a `wadraft` subcommand does it.
