---
name: whatsapp-reactions
description: This skill should be used when a WhatsApp reply would only acknowledge something ("ok", "done", "thanks", "noted", "you're welcome"), when reacting to a message with an emoji instead of writing one, when a lane agent wants to react in somebody's chat ("react to Anna's message", "give it a thumbs-up"), when queuing or sending a reaction draft, or when deciding what the user's own reaction on a watcher reply means (a 👍 on a "Reply GO" question, on a draft notice, on a question, or on anything else).
---

# WhatsApp reactions

A reaction is the cheapest answer WhatsApp has. A reply that only says "ok", "done", "thanks" or "noted" costs the reader a notification and a line of scroll and tells them nothing a 👍 would not; a reaction says the same thing and stays out of the way. The watchers both send reactions and read them.

## Reacting instead of replying

When everything a reply would say is an acknowledgement, answer with one line on its own:

```
REACT: 👍
```

and nothing else. The watcher strips the line, puts the emoji on the message being answered, and sends no text at all. ✅ reads as "done", ❤️ as thanks received, 😂 for a joke, 🙏 for gratitude; 👍 for everything else. A REACT: line can go with a normal reply too, when both fit -- the emoji lands on their message and the text goes as usual. Only the first REACT: line counts.

This works the same in every reply path: the direct session (d:), every project lane (o:, p:, vz: ...), and the friend watcher's answers in other people's chats. In a friend chat on draft mode the reaction is queued as a reaction draft for the user to approve, like any other draft; on autopilot it is put on straight away.

A reaction from the other person on its own -- a 👍 on what was said -- is their acknowledgement. It needs no answer and never starts a turn in a friend chat; it is shown in the next prompt (and in `wadraft read`) so the next answer knows what landed.

## Reacting in somebody else's chat

From the self-chat or a lane agent, the command is:

```
wadraft react <name> <emoji> [<message-id>]
```

It reacts to that person's newest message in their chat unless a message id is given; `none` as the emoji takes the reaction off. A lane agent always adds `--draft`, the same rule as `wadraft say --draft`: the reaction is queued under the user's name for them to send, never put on unreviewed. Say in the reply that it is waiting.

A reaction draft shows in `wadraft drafts` as `[react 👍]`, `wadraft show <id>` says what it would react to, and `wadraft send <id>` performs it. It cannot be amended -- drop it and react again with a different emoji.

## What the user's own reactions mean

The direct watcher reads the user's reactions in the self-chat on its own replies and acts on them without a model call where it can:

- 👍, ✅ or 👌 on a reply that asked "Reply GO to allow this command" is GO, exactly as if they had typed it.
- 👍 on any reply that reports a draft being made or changed sends the latest waiting version of it. That covers the friend watcher's notice ("send it with: wadraft send d7"), a lane's "queued as d7" or "replaced d5 with d6", and a [w] result from say, amend or answer. A reply counts as a report when a draft it names was created or changed in the hour before it went out, so a reply naming an old draft in passing is only acknowledged. If the named draft was dropped since (redraft, replace), the newest waiting draft for the same chat made after it is sent instead; if it was already sent, nothing happens. Success shows as a ✅ on the reply; a failure is posted as wadraft's own output. A lane that queues a draft should therefore name its id in the reply, so the user can send it with a thumbs-up.
- Any reaction on a reply that ended with a question (or "Reply ...") is the user's answer: the lane that asked gets a turn with "(reacted 👍 to your message: ...)" as its prompt. Read the emoji as the answer -- 👍 yes, 👎 no -- and carry on.
- Anything else is an acknowledgement. It costs no turn; the lane's next prompt starts with "Since your last reply the user reacted: ..." so it knows what landed. Do not reply to that line itself.

Reactions the watchers put on themselves are recorded as the bridge's own and never read back as the user's.

## Under the hood

The bridge keeps a `reactions` table in messages.db, one row per message and reactor, rewritten on every change so pollers can follow it by rowid; a removed reaction stays as an empty emoji. `POST /api/react {recipient, message_id, emoji}` sends one. `wa_watcher_common` has `react_to`, `fetch_reactions`, `reactions_on` and `extract_reaction`.
