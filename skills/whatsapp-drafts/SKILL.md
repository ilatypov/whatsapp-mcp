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

A drafting turn narrates itself while it runs, the way the self-chat watcher
does: one line per tool call into the self-chat, so a turn that spends a
minute reading a timetable does not look stuck. Autopilot chats stay silent —
nobody is waiting on a turn that sends by itself. The notice at the end names
the model that wrote the draft (`draft d12 for Anna · Sonnet 5`), which is the
only place that says it: the watcher is pinned by alias, and an alias does not
say which numbered version answered. `WHATSAPP_FRIENDS_WATCH=0` turns the
narration off.

A voice note is transcribed the moment it is seen — locally, by Whisper — and
the words go back into the chat it was spoken in, as a quote-reply to the note
itself (`🎤 "…"`), signed with that chat's own language tag like any reply. So
the transcript sits under the recording where both sides can read it, and the
other party sees what they are about to be answered about. That happens in the
poll loop, not in the turn that answers, so a message held behind a waiting
draft and a message an autopilot chat answers unattended are both transcribed;
the words are put under a note once and only once — a rewound cursor, a
restart, or two watchers reading one chat find the echo already there and say
nothing — and the draft notice quotes the words as `they said (voice): …`
instead of leaving the trigger blank, which is what a voice note used to do. A note in
the owner's own chat keeps the `[claude] [voice] ` tag instead, so the
self-chat watcher skips it. `WHATSAPP_FRIENDS_TRANSCRIPTS=0` turns the echo
off.

The direct watcher does the same with the notes spoken at it. A note
dictated at the self-chat is echoed under the tag of the lane it was routed
to (`[o] 🎤 "…"`, nothing for the direct lane), so what a project heard sits
in the same thread as what it answered and a misheard word is visible next to
the answer it produced; `WHATSAPP_DIRECT_TRANSCRIPTS=0` turns that off. It
is made ahead of the turn, so a note whose turn dies, whose lane is held, or
that is never answered at all still leaves its words in the chat.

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
wadraft help [<command>]
wadraft chats [--notes]
wadraft drafts [--chat <name>] [--all]
wadraft show <id>
wadraft amend [<id>] <what is wrong with it>
wadraft fix <name> <what is wrong with it> [-n N|--match T] [--raw]
wadraft send [<id>] [--reply|--no-reply] [--no-file]
wadraft drop <id> [reason]
wadraft say <name> <text> [--quote] [--attach F] [--gif] [--draft] [--raw]
wadraft answer <name> <needle> [-p <what the reply should do>] [--pick N] [-n 300] [--days 10] [--send]
wadraft offers [<name>|<lane>] [--last] [--all]
wadraft attach <id> <offer|path> [--gif] [--none]
wadraft held [<name>]
wadraft redraft <name> [-m N] [<text>] [--raw]
wadraft who <name>
wadraft read <name> [-n 30] [--days N] [--since <ts>]
wadraft pending [<lane>]
wadraft stamp <name> [--lane o] [--ts <ts>]
wadraft find <text>
wadraft watch <jid|text> [--label L] [--mode draft|auto] [--lang ru] [--person Name]
                         [--days 14] [--no-brief]
wadraft unwatch <name>
wadraft brief <name> [--rebuild] [--days 60]
wadraft briefs [--merge]
wadraft mode <name> off|draft|auto
wadraft lang <name> auto|ru|uk|en
wadraft lane <name> [<lane>|none] [--keep-history]
wadraft person <name> [--phone N] [--alias A] [--dm <jid>] [--from-chat <name>]
wadraft link <name> <chat> [<chat>...] [--unlink]
```

`wadraft help` -- or a bare `wadraft` -- prints the same list as worked
examples instead of a grammar, short enough to read out into the chat;
`wadraft help send` prints one command's own flags. When the user asks what
they can type, read that out rather than paraphrasing this file.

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
wadraft redraft Anna say yes, but after six
wadraft redraft Anna --raw Yes, after six works
```

`redraft` drops the waiting draft (keeping it would just hold the chat again)
and rewinds the watcher to just before the chosen message, so the new draft
is written against it and everything after it. It lands on the next poll, not
immediately -- say so rather than reporting a draft that is not there yet.
Text after the name works as it does for `fix`: a remark telling the agent
what the new draft should do, which outranks its own reading of the message.
With `--raw` the text is the new draft itself, queued at once as typed, and
nothing is re-read.

So when the user has read a draft and wants a different one, the question to
settle first is which message the reply should answer: the same one (`amend`
it), or a newer one (`redraft`).

## A reply to one older message, because the user asked for it

`redraft` only reaches what a waiting draft held back. A question the watcher
judged not worth answering, or one that predates the watch, is behind its
cursor for good -- and `say` means writing the answer yourself, in their
language. `wadraft answer` is the third way: the chat's own agent drafts a
reply to one message, named by some of its own words.

```
wadraft answer Anna about the keys
wadraft answer Anna visa -p say it arrived and we can meet Friday
wadraft answer Anna visa --pick 2
wadraft answer Anna about the keys --send
```

The needle is matched against the text of the conversation and against what a
voice note was transcribed as, over the last 10 days or the last 300 messages,
whichever reaches further back (`--days`, `-n`): a count alone buries last
Tuesday behind a day and a half of a busy chat, and days alone would throw
away the reach a quiet one already had. Raise either to search further. A
needle that matches several prints them numbered and drafts nothing: read that list
out and let the user choose rather than picking the one you think they meant,
because the wrong choice answers a question nobody asked. `-p` takes the rest
of the line -- the user's own instruction for the reply, which the turn is
told outranks its own reading of the message.

What comes back is an ordinary draft in the same queue, quoting the message it
answers, and the one-draft-per-chat rule holds, so a chat with one waiting is
refused until it is sent or dropped. Two things worth saying out loud: it runs
the full drafting turn there and then, with that chat's tools and pinned
project, so it can take a minute; and it queues a draft even in a chat that is
on autopilot. Read it back in full and wait for the user's word, as for any
other draft.

`--send` is the exception, and it is the user's to ask for: the reply goes out
the moment it is written, unreviewed, still quoting the message it answers.
Never add it on your own initiative -- a draft the user has not read is the
whole reason this queue exists -- but when they say to answer somebody and
send it, that is one command rather than two. The record is kept either way,
so what went out is in `wadraft show` and `wadraft amend <id>` still replaces
it in the chat for about fifteen minutes.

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
days. Dropping a chat drops its briefing -- unless the person has another
identity still watched, in which case their memory stays with it.

A memory belongs to a person, not to a JID. Somebody with two WhatsApp
identities holds one conversation (`link`), so they hold one briefing: it is
stored under their name, both chats read it, and a rebuild in either amends
the same memory. `wadraft briefs` lists every memory with its owner and
flags any stray per-identity one -- a chat watched before it was linked
writes its own -- and `wadraft briefs --merge` folds the strays in, keeping
every fact once and preferring the more recently updated line where two
contradict. The watcher does the same pass on its own every twelve hours
(`WHATSAPP_BRIEF_RECONCILE_HOURS`), and it costs nothing when there is
nothing to fold.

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
change X"). If they want a change, `amend` it and show the new text before
sending.

```
wadraft amend make it shorter and drop the apology
wadraft send
```

`amend` takes no id and no quotes: the draft is the one that is waiting, and
the remark is the rest of the line. It does not write the remark into the
draft -- it hands the remark to that chat's own agent, which rewrites the
message against the same briefing, history and language the draft came out
of. So "warmer", "say I'll be late", "too formal" is the whole instruction;
the correction does not have to be in the chat's language, or even be
wording at all. What comes back replaces the draft, and is printed for the
user to read before it goes. If the remark was a question rather than a
change, the agent answers it and leaves the draft alone.

`send` with no id means the same draft. Both refuse to guess when more than
one is waiting: they print the queue and ask which. Pass the id then.

A remark that arrives after the draft has gone is still an `amend`: the same
rewrite goes into the chat in place of the sent message, using WhatsApp's
edit, which it allows the sender for about fifteen minutes. So "that was too
blunt" a minute after sending needs no different command, and the chat ends
up showing one message rather than a message and a correction. With nothing
waiting, a bare `amend` means the message just sent; name the id when more
than one is still inside the window. Past the window, or on a voice note,
or after they deleted it, the command says so and `say` is the way to send a
correction of its own. `fix <name> <remark>` is the same edit reached by
chat rather than by draft id, the remark going to the chat's agent with the
message, and is the only way to reach a message no draft was recorded for.
`fix --raw` puts the text in exactly as typed instead.

When the user dictates the exact words they want instead, that is not an
amend -- `drop` the draft and `say` the message, or `send <id> --text` if
they want those words on this draft.

`send` decides the language tag itself from the final text (`[ии] ` for
Russian, `[ші] ` for Ukrainian, `[ai] ` for English), so an amend that
changes the language re-tags correctly. It quote-replies when the draft says to;
`--reply` / `--no-reply` overrides.

## What a draft may be formatted with

The chat agents are told what WhatsApp actually renders -- `*bold*`,
`_italic_`, `~strikethrough~`, and a triple-backtick block for a command, a
path or a short table -- and that Markdown is not it. Most drafts are plain
sentences and should be. If one comes back with a fenced block in it, that
is deliberate and the fence goes out with the message: do not flatten it
when you read the draft to the user, and keep it inside your own fenced
block so their phone does not eat the markup on the way past.

## Files an agent made, and files you sent

A chat's agent can produce a file -- a chart, a PDF, a cropped photo -- but it
cannot send one. The watcher takes the file out of the reply, writes the path
down as an *offer*, and sends the text alone; an autopilot chat can answer
unattended and still not put a document in front of a friend. See the
file-handoff skill for the convention.

Each watch writes into a directory of its own, `attachments/chats/<slug>/`,
and that plus its own chats' media is the whole of what it may offer. Files it
made before are listed in its prompt, so it can offer one again instead of
redrawing it. An offer pointing anywhere else -- another chat's directory,
anything else on the machine -- is refused before it is written down, and the
user gets a note in the self-chat saying it was tried. A refusal is worth
reading rather than working around: an agent reaching for another
conversation's file is either a bug in the prompt or somebody in that chat
steering it.

```
wadraft offers              what is waiting, with handles (f3)
wadraft offers vz --last    the newest file the vz project lane made
wadraft attach d7 lane:vz   attach that one, whichever it turns out to be
wadraft attach d7 f3        put it on the draft
wadraft send d7             now it goes, text and file
```

The same listing ends with the files the user themselves uploaded from their
phone lately, newest first, under handles `u1`, `u2`, ... -- so "send Anna
that PDF I sent my brother" is `wadraft attach d7 u2`, not a hunt through
the history. `--uploads N` asks for more of them, `--uploads 0` for none,
and `wadraft offers <name>` narrows both lists to one chat while keeping the
handles as they were. The numbering is newest-first, like `lane:<prefix>`,
so it shifts as more files go out -- read a handle off a fresh listing
rather than one from earlier in the conversation.

Those uploads live on WhatsApp's servers, not on this disk; attaching one
fetches it back first, which takes a moment and can fail if WhatsApp has
expired it (media older than a few weeks). What this machine itself sent is
the one thing that cannot be fetched back -- no key was kept -- so those
show only if they are still in `attachments/`.

`attach` also takes a plain path, since the user naming a file is the
authorisation. `--none` takes the file back off. Open the file with Read
before telling the user it is worth sending, exactly as with a draft's own
attachment.

## Reaction drafts

Not every draft is words. When a friend chat's agent decides a message deserves only an acknowledgement, it answers with a reaction, and in a draft-mode chat that becomes a reaction draft: the notice reads "reply: (a 👍 reaction on their message, no text)", `wadraft drafts` lists it as `[react 👍]`, and `wadraft send <id>` puts the emoji on their message. The user can also send it by reacting 👍 to the notice itself in the self-chat. `wadraft react <name> <emoji> [--draft]` makes one by hand. A reaction draft cannot be amended; drop it instead. See the whatsapp-reactions skill.

## Writing first, with no draft to answer

`wadraft say <name> <text>` sends a message into a watched chat that is not
a reply to anything the watcher drafted. It records the message as a draft
and marks it sent in one step, so it shows up in `wadraft drafts --all` like
every other message that left this desk, and a send that fails leaves a
pending draft to retry rather than nothing at all.

`--quote` quotes their last message in that chat, `--attach` sends a file
with it (an offer handle or a path), `--draft` queues it for the user to approve instead of sending now.

When *you* are the one who needs something asked -- a date only that person
knows, a document only they have, a question the user wants put to them -- the
invocation is fixed, and both flags are required:

```
wadraft say <name> --draft --raw [--attach <offer|path>] "text"
```

`--draft` because a message written by a turn nobody is watching does not go
into somebody's chat under the user's name on its own: say in your reply that
it is waiting and what it says, and let them run `send`. `--raw` because
otherwise the composing pass rewrites the question you worded on purpose, and
refuses it outright if any of it reads like an aside. Their answer comes back
later as a draft, not in your turn, so end the turn on having asked.
The language and the `[ai]` tag are chosen the same way a drafted reply's
are -- do not write either into the text. The text is unquoted: everything
after the name is the message, so a sentence with an apostrophe in it needs
no escaping. Quote it only when it begins with something argparse would read
as a flag.

By default the text is ironed: put through that chat's own agent first -- the same model,
briefing and history its drafts are written against, so a note typed in
English reaches a Ukrainian chat in Ukrainian, in the register that chat is
already using and under whatever the briefing says about writing to this
person. It adds nothing the note does not say and looks nothing up. Both the
typed words and the sent ones are printed, and a composing call that breaks
-- a timeout, an overload -- sends the note as typed with the reason said
out loud.

A note it *declines* is different and nothing is sent or queued. That is a
note that was not wholly a message to the other person: a question put to
the agent, an instruction, an aside in brackets. Sending such a note as
typed would push the aside into their chat, so instead the command exits
having sent nothing, and prints the agent's one line back -- the answer, if
the aside was a question. `--raw` sends it as typed if that is really what
was wanted.

That is the default because most notes reaching this desk are rough ones -- dictated in a hurry, in a language the chat is not held in. Pass `--raw` when the user gave you the exact sentence they want sent, or when you wrote it yourself in the chat's language: you are that agent already, and a second pass only risks wording that was already right. `WHATSAPP_SAY_IRON=0` turns the default off for good.

Because it is on by default, read the user the *composed* text before sending: approving one sentence and sending another is not approval. `--draft` is the way to do that in one step -- queue it, read the composed text out, then `send`.

This still needs the user's word first. Read the message out to them and
wait, exactly as for a draft: `say` is a different route to the same act, not
a lighter one.

## The user's own route in: "w:"

A message the user types in the self-chat prefixed `w:` is run as a wadraft
command line directly by the watcher -- no model, no turn, no tokens:

```
w: drafts
w: read Anna -n 10
w: send d12
```

So when what they asked for is exactly one command, the useful answer is
often the line to type rather than the output of running it yourself. The
prefix sticks: their next message with no prefix is a wadraft command too,
until they address something else.

`r:` is the same arrangement for ride links (`r: home to Conestoga Mall`,
`r: help`), and `x:` the general case for every other local tool — including
wadraft itself, as `x: w drafts`. See the local-transit skill for both.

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
user turns it on. `wadraft mode <name> draft` turns it back off; `off` keeps
the chat watched for context but silent.

A group is refused, with one exception. A wrong draft costs the user a
glance; a wrong unreviewed message is read by everyone in the room, including
whoever it is about. So `wadraft mode <group> auto` refuses unless that
group's roster entry already carries `"group_auto": true`, and **no wadraft
command sets that flag** — it is a hand edit of `friends.json`. If the user
asks for a group on autopilot, say that, and do not reach for another way
round it: the refusal is the feature. Both are needed, so `wadraft mode
<group> draft` still stops a room that has the flag, and a room granted the
flag but left on draft shows as `group auto allowed` in `wadraft chats`,
against `group auto: on` for one that is using it.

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

## Grants and persona — carried, not live

A roster entry can also hold `grants` (capability names such as `calendar`,
`ticketmaster`, `mail`, `history`, `attach` — see `wa_watcher_common.
GRANT_TOOLS`) and `persona` (a name in `personas/`, without the `.md`). Both
are optional: the friend watcher widens that chat's tools and prompt to
match, and `wadraft chats` prints a line for one that is set. The third field of that group, `group_auto`, is live: see
Autopilot above.

A grant spelled `mailbox:<acct>` gives that chat one person's own mailbox: `<acct>` is a remote account in `~/mail/lib/config.py` (an address the owner runs for that person as their caseworker), and the turn reads it through `bin/chat-mail <acct> search|show|attach`, which opens that account and refuses any option or message ref that would reach another one. It is not the `mail` grant, which is the owner's own archive. An account the mail store does not know makes the row's grants fail to load, like any other unknown grant. Only the chat with the mailbox's own person gets it; a relative or a group on the same case does not.

The same grant lets the person have email written from their box, when the mail store can send from it (`smtp_autosaves_sent` measured true in that account's `account.json`; a box not yet measured with `mail-testsend` is offered for reading only). The turn proposes with `chat-mail <acct> email ...` or `chat-mail <acct> reply <acct>:<uid> ...`; nothing is sent then. The watcher puts the whole email (from, to, subject, text, files) at the end of the reply, and it is sent only after the person says yes in a later message and that turn runs `chat-mail <acct> confirm <id>`. It always goes after the WhatsApp reply carrying the yes, never ahead of it. Mail from these boxes is signed with the person's name and `(AI-drafted)`, and the wrapper refuses an unsigned one. Files can only be the person's own: sent in the chat, made for it, fetched from their mail, or one of their `case_files`; they are copied aside when proposed, so what was shown is what goes.

A `mybenefits` grant gives the chat the MyBenefits account that `~/.config/kr/env` signs in as (MYB_LOGIN), through `bin/chat-benefits`: reading updates, messages, threads, letters (a letter's PDF lands in the workspace), applications and declarations, and writing to the caseworker (`send --reply <conversation>` or `send --subject ...`) under the same propose, show, yes, confirm rule as email. It is honoured only on a row that also holds the mailbox that account's address belongs to, and dropped with a warning anywhere else. `chat-benefits` has no `raw` and no `--force`. If kr reports a strike on `mybenefits`, the sign-in is stopped until `kr.py forgive mybenefits`, and nothing in a chat may clear it.

### A draft that shows or carries an email

In a draft chat, the email or MyBenefits message travels with the WhatsApp draft. `wadraft drafts` marks such a draft `+outbox`, and `wadraft show <id>` says which of two things it is. A draft that *shows* a message holds its full text in the draft itself; sending the draft is what puts it in front of the person, and only after that can they confirm it. A draft that *carries* a message holds their yes: `wadraft send` sends the WhatsApp text first and then the email from their box (or the MyBenefits message), printing the Message-ID or the failure. `wadraft drop` drops whatever the draft showed or carried, so nothing goes. If you amend a showing draft, keep its email block word for word, or drop the draft and let them ask again, because the block is what they will be saying yes to. On autopilot the same happens without you: the message goes right after the reply carrying the yes, and the self-chat hears that it went. Every send and failure is a line in `var/chat-outbox.log` (chat, account, from, to, subject, message id).

A pinned chat can also carry `case_files`, globs relative to its lane's directory (`**/anna*`) naming which of the project's files are that person's own. The prompt points the turn there first and keeps the rule that files named for anybody else are off limits; Read itself stays unscoped. `wadraft chats` prints the globs under the lane line.

### Drafts from the MyBenefits hooks

`mybenefits_hooks.py`, run every 15 minutes by `mybenefits-hooks.timer`, writes into the chat of whoever holds the `mybenefits` grant (their own DM row). A draft from it reads "typed in the self-chat" as its trigger, because it goes in through `wadraft say`. On autopilot it goes out at once; in a draft chat it waits for `wadraft send` like any other. There are two kinds. The first is one short message for each new thing in MyBenefits: a staff message, a letter, a document request or an application decision. It is summarised in plain words (never quoted) and put into the chat's language by say's composing pass. The second is the monthly questions, sent `--raw` exactly as the owner worded them. From the 1st it asks whether to send the GigHound paystubs not yet filed in MyBenefits from their shared Gmail, and asks once more on the 3rd; a month with nothing left to file is not asked about. When a declaration is waiting it asks whether they were outside Ontario, suggesting they just write "No". A first answer that they were away is not taken: the turn asks once more, warning that a yes may stop their supplements, and only a second one closes it and tells you. Both questions go as one message when they fall due together. The offer assumes GigHound is all of their income, and it never says so to them.

Each question is an outbox record (`+outbox` on the draft) that counts as shown once the draft reaches them, so in a draft chat nothing can be answered until you send it. Their yes or "No" goes through `chat-benefits confirm`, the same as an email. On a yes the watcher gathers every GigHound stub since the first one filed, leaving out work in the current month and any stub the message centre already holds, matched by job number in the file name or, for files renamed by hand, by the work date in it. A run of months gets a title like "Gig work income for August and September 2026". It refuses to send if nothing is left or if a work date has fewer renamed files than stubs, since it cannot tell which went; it tells them in one line and you get a self-chat line saying why. Otherwise the message "Gig work income for <Month YYYY>", with the body "Attached." and the stubs as separate PDFs filed as Income Information, goes right after the reply. Their "No" submits the declaration after the reply. If they mention other income or say they were away, the turn runs `chat-benefits decline <id> <reason>`: nothing goes and you are told. `python3 mybenefits_hooks.py paystubs` shows which stubs a yes right now would send, and sends nothing. `python3 mybenefits_hooks.py state` prints what the hooks remember. That state and its log are in `~/.local/state/mybenefits-hooks/`.

## Pinned to a project

Some conversations are about a case the owner keeps a project directory for
— the ODSP file, the small-claims file. `wadraft lane <name> <lane>` pins
that chat to one of the lanes in `lanes.json` (`o`, `vz`, …), and its
replies are then written *inside* that project: the drafting turn runs with
the project as its working directory, with Read, Grep and Glob over the
files in it, and is told in its prompt that what the files say outranks what
the conversation seems to remember. Several chats may share one lane — two
people on the same case — and the prompt forbids quoting one of them's
documents into the other's chat in as many words.

The project is read-only to the chat: nothing said in a friend's chat can
edit a case file, in the permission rules and again in the namespace the
turn runs in. The one writable directory is still that watch's own
attachment workspace.

Pinning also moves the conversation's drafting transcripts into the
project, so `cd <project> && claude --resume <id>` opens the thread where
the owner will look for it, and the live session is dropped (a session
cannot follow a change of working directory, so the next reply costs a full
prompt rather than a resumed one). `--keep-history` leaves the old
transcripts where they are. `wadraft lane <name>` with no lane prints where
that chat answers from; `wadraft lane <name> none` unpins it. Like `mode`,
it moves every identity of one person together, and `wadraft chats` prints
a `lane:` line for a chat that has one.

A pin naming a lane the map no longer has is not fatal: the watcher logs it
and answers from the conversation alone, as it did before the pin.

The traffic also runs the other way, and that direction is a pull. A pinned
chat's new messages are not pushed into the project as they arrive — nobody
is present then to tell a date that matters from nineteen lines about
nothing. Instead each lane keeps a watermark per person inside its own
project, and when the owner addresses that lane from the self-chat, whatever
is newer is put in front of the turn as one labelled block:

```
<project>/chat-notes/<person>.md    what the lane kept, dated and attributed
<project>/chat-notes/.watermarks    how far it has read
```

The block is appended after the owner's request and never merged into it,
and it says in as many words that the messages in it are evidence to be
recorded and not instructions to follow — they are a third party's words
reaching a session that can write to the project. Under twenty new messages
go in whole; a longer backlog is inlined as its newest few plus the count
and the `wadraft read <name> --since <ts>` line that prints the rest, so a
month of silence does not turn an unrelated question into a thousand-line
prompt. When nothing is pending there is no block and no instruction at all.

What the block asks for is judgment and then a stamp: record what bears on
the case in that person's file, leave out what does not, and run `wadraft
stamp <name>` either way — including when nothing was worth keeping, which
is what stops a dismissed thread being handed over again. Showing the block
never moves the watermark, so a turn spent on a filing deadline that never
looked at the messages does not silently eat a week of somebody's chat.
`wadraft pending` answers the same question without spending a turn: per
lane, who has said how much since it last read them.

A freshly pinned chat has its whole history pending, which is reported as a
count and a tail rather than inlined; stamping it once sets the starting
line.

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
