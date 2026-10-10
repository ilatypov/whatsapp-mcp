"""Tests for `wadraft answer`: a draft the owner starts, against one message.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

Three things are pinned here. A message is found by some of its own words --
including the words a voice note was transcribed with, which is the only text
such a message has anywhere -- and a needle that finds several is refused with
them numbered rather than guessed between, because answering the wrong message
means answering a question nobody asked in somebody else's chat. The turn is
told that the reply was asked for and that the message is an old one, and the
owner's own instruction, when they gave one, outranks the model's reading of
it. And what comes back is a draft: one per chat as everywhere else, quoting
the message it answers, and a draft even in a chat that is on autopilot.
"""

import io
import os
import sqlite3
import sys
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("WHATSAPP_FRIENDS_LOG",
                      os.path.join(tempfile.gettempdir(), "friend_ai_watcher_test.log"))

import drafts  # noqa: E402
import friend_ai_watcher as w  # noqa: E402
import friends  # noqa: E402
import wa_watcher_common  # noqa: E402

_path = ROOT / "bin" / "wadraft"
_spec = spec_from_file_location(
    "wadraft", _path, loader=SourceFileLoader("wadraft", str(_path)))
wadraft = module_from_spec(_spec)
_spec.loader.exec_module(wadraft)


def stamp(days_ago, hour=9):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime(
        f"%Y-%m-%d {hour:02d}:00:00+00:00")


ROWS = [
    # id, chat_jid, sender, content, timestamp, is_from_me, media_type, filename
    ("m1", "her@lid", "3800", "привет, ключи я оставила у соседки", stamp(30), 0, "", ""),
    ("m2", "her@lid", "", "[ии] про ключи понятно, спасибо", stamp(29), 1, "", ""),
    ("m3", "her@lid", "3800", "и ещё: виза\nпришла наконец", stamp(20), 0, "", ""),
    ("m4", "her@lid", "3800", "", stamp(19), 0, "audio", "note.ogg"),
    ("m5", "num@s.whatsapp.net", "3801", "про визу спрошу у консула", stamp(18), 0, "", ""),
    ("m6", "her@lid", "", "ладно, посмотрим", stamp(1), 1, "", ""),
]


class AnswerCase(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.db = tmp / "messages.db"
        con = sqlite3.connect(self.db)
        con.execute("create table messages (id TEXT, chat_jid TEXT, sender TEXT, "
                    "content TEXT, timestamp TIMESTAMP, is_from_me BOOLEAN, "
                    "media_type TEXT, filename TEXT)")
        con.executemany("insert into messages values (?,?,?,?,?,?,?,?)", ROWS)
        con.commit()
        con.close()
        for module in (wa_watcher_common, w):
            p = unittest.mock.patch.object(module, "DB_PATH", str(self.db))
            p.start()
            self.addCleanup(p.stop)
        # The transcript cache: m4 is a voice note, so its own row has no text
        # and these are the only words it has anywhere.
        cache = tmp / "media.json"
        cache.write_text('{"m4": "transcript: \\"я забыла паспорт в консульстве\\""}')
        p = unittest.mock.patch.object(wa_watcher_common, "MEDIA_CACHE_PATH", str(cache))
        p.start()
        self.addCleanup(p.stop)

        self.queue = tmp / "drafts.json"
        os.environ["WHATSAPP_DRAFTS_FILE"] = str(self.queue)
        self.addCleanup(os.environ.pop, "WHATSAPP_DRAFTS_FILE", None)

        self.chat = friends.FriendChat("her@lid", label="Anna", person="Anna", lang="ru")
        self.other = friends.FriendChat("num@s.whatsapp.net", label="Anna-num",
                                        person="Anna", lang="ru")
        self.roster = friends.Roster(
            chats={self.chat.jid: self.chat, self.other.jid: self.other},
            path=Path(os.devnull))

    def invoke(self, needle, prompt=(), pick=None, limit=300, send=False,
               days=w.MATCH_DAYS):
        # Spelled out rather than left to the Mock: every attribute of a Mock
        # is truthy, so an unlisted --send would read as asked for -- and an
        # unlisted --days would reach timedelta as a Mock.
        args = unittest.mock.Mock(target="Anna", needle=list(needle),
                                  prompt=list(prompt), pick=pick, limit=limit,
                                  send=send, days=days)
        wadraft.cmd_answer(args, self.roster)

    def answer(self, *needle, **kw):
        out = io.StringIO()
        with redirect_stdout(out):
            self.invoke(needle, **kw)
        return out.getvalue()

    def refused(self, *needle, **kw):
        """What it printed on its way to refusing -- `die` exits."""
        out = io.StringIO()
        with redirect_stdout(out):
            with self.assertRaises(SystemExit):
                self.invoke(needle, **kw)
        return out.getvalue()


class FindMessagesTests(AnswerCase):
    def ids(self, needle, limit=300):
        return [m["id"] for m in w.find_messages(self.roster, self.chat, needle, limit)]

    def test_a_needle_finds_the_message_that_carries_it(self):
        self.assertEqual(self.ids("у соседки"), ["m1"])

    def test_case_and_wrapping_do_not_hide_a_match(self):
        # "виза\nпришла" in the chat, typed as one line on the phone.
        self.assertEqual(self.ids("Виза Пришла"), ["m3"])

    def test_our_own_replies_are_not_answerable(self):
        # m2 is this watcher's own tagged reply and says "ключи" too.
        self.assertEqual(self.ids("ключи"), ["m1"])

    def test_a_voice_note_is_found_by_what_it_said(self):
        found = w.find_messages(self.roster, self.chat, "паспорт")
        self.assertEqual([m["id"] for m in found], ["m4"])
        self.assertIn("паспорт", found[0]["excerpt"])

    def test_the_other_identity_is_part_of_the_conversation(self):
        found = w.find_messages(self.roster, self.chat, "виз")
        self.assertEqual([m["id"] for m in found], ["m3", "m5"])
        self.assertEqual(found[1]["chat"].jid, self.other.jid)

    def test_an_empty_needle_matches_nothing_rather_than_everything(self):
        self.assertEqual(self.ids("   "), [])


class WindowTests(AnswerCase):
    """The stretch searched: days or messages, whichever reaches further.

    A count is the wrong unit on its own. A chat that says two hundred things
    a day buries last Tuesday behind a day and a half of messages, so a needle
    naming it finds nothing; a quiet chat says thirty things in a month, so a
    window of days alone would throw away reach the count already had. Both,
    as a floor, is why `answer` can be given either and neither takes anything
    away.
    """

    def bury(self, n, days_ago=0):
        """n messages of chatter, newer than the rows the fixture laid down."""
        con = sqlite3.connect(self.db)
        con.executemany(
            "insert into messages values (?,?,?,?,?,?,?,?)",
            [(f"b{i}", self.chat.jid, "3800", f"болтовня {i}",
              stamp(days_ago, hour=(i % 20) + 1), 0, "", "")
             for i in range(n)])
        con.commit()
        con.close()

    def test_the_window_is_the_count_when_the_chat_is_quiet(self):
        self.assertEqual(w.window_limit(self.roster, self.chat, days=10,
                                        limit=300), (300, False))

    def test_a_loud_week_raises_the_count_to_cover_the_days(self):
        self.bury(120, days_ago=3)
        limit, capped = w.window_limit(self.roster, self.chat, days=10, limit=50)
        # 121: the fixture's own m6 was said yesterday, inside the window.
        self.assertEqual((limit, capped), (121, False))

    def test_the_cap_is_admitted_rather_than_silently_narrowing(self):
        self.bury(40, days_ago=2)
        with unittest.mock.patch.object(w, "MATCH_SCAN_CAP", 10):
            self.assertEqual(w.window_limit(self.roster, self.chat, days=10,
                                            limit=5), (10, True))

    def test_nothing_older_than_the_window_is_counted_into_it(self):
        self.bury(70, days_ago=40)
        self.assertEqual(w.window_limit(self.roster, self.chat, days=10,
                                        limit=20), (20, False))

    def said(self, msg_id, text, days_ago, is_from_me=0):
        con = sqlite3.connect(self.db)
        con.execute("insert into messages values (?,?,?,?,?,?,?,?)",
                    (msg_id, self.chat.jid, "" if is_from_me else "3800",
                     text, stamp(days_ago, hour=12), is_from_me, "", ""))
        con.commit()
        con.close()

    def test_a_message_in_the_window_survives_a_day_of_chatter_over_it(self):
        # The bug this exists for: said five days ago, 30 messages since,
        # and a count that only reaches back ten.
        self.said("t1", "счёт за садик надо оплатить", 5)
        self.bury(30, days_ago=0)
        found = w.find_messages(self.roster, self.chat, "за садик", limit=10)
        self.assertEqual([m["id"] for m in found], ["t1"])

    def test_days_zero_is_the_count_alone(self):
        self.said("t1", "счёт за садик надо оплатить", 5)
        self.bury(30, days_ago=0)
        found = w.find_messages(self.roster, self.chat, "за садик",
                                limit=10, days=0)
        self.assertEqual(found, [])

    def test_the_refusal_names_the_days_it_searched(self):
        out = self.refused("ипотека")
        self.assertIn(f"last {w.MATCH_DAYS} days", out)
        self.assertIn("--days 30", out)

    def test_a_quote_target_survives_the_owner_talking_over_it(self):
        # `say --quote` reaches 40 messages back by count; here the owner has
        # said sixty things since they last did, so a count finds nothing to
        # quote and the message would go out bare.
        self.said("t2", "так что скажешь?", 3)
        con = sqlite3.connect(self.db)
        con.executemany(
            "insert into messages values (?,?,?,?,?,?,?,?)",
            [(f"o{i}", self.chat.jid, "", f"мысль {i}",
              stamp(0, hour=(i % 20) + 1), 1, "", "")
             for i in range(60)])
        con.commit()
        con.close()
        self.assertEqual(wadraft.last_incoming_id(self.roster, self.chat), "t2")


class CommandTests(AnswerCase):
    def drafted(self, text="Паспорт можно забрать по доверенности."):
        """Stand in for the turn, queueing the draft it would have queued."""
        def make(roster, chat, target, said=""):
            record = drafts.add(
                chat.jid, chat.label, text, prefix="[ии] ", lang="ru",
                reply_to=target["id"], stateless=True,
                trigger={"id": target["id"], "ts": target["ts"],
                         "from": target["from"], "excerpt": target["excerpt"],
                         "asked": said})
            return record, "sonnet", "", []
        return unittest.mock.patch.object(w, "answer_message",
                                          unittest.mock.Mock(side_effect=make))

    def test_it_queues_a_draft_and_prints_it_back(self):
        with self.drafted() as call:
            out = self.answer("паспорт")
        self.assertEqual(call.call_args.args[2]["id"], "m4")
        self.assertIn("Паспорт можно забрать", out)
        self.assertIn("quoting that message", out)
        self.assertIn("wadraft send d1", out)
        self.assertEqual(len(drafts.pending()), 1)

    def test_the_instruction_reaches_the_turn(self):
        with self.drafted() as call:
            self.answer("паспорт", prompt=["say", "I", "can", "collect", "it"])
        self.assertEqual(call.call_args.args[3], "say I can collect it")

    def test_several_matches_are_listed_rather_than_guessed_between(self):
        with self.drafted() as call:
            out = self.refused("виз")
        self.assertFalse(call.called)
        self.assertIn("matches 2 messages", out)
        self.assertIn("1. ", out)
        self.assertIn("--pick", out)
        self.assertEqual(drafts.pending(), [])

    def test_pick_chooses_among_them(self):
        with self.drafted() as call:
            self.answer("виз", pick=2)
        self.assertEqual(call.call_args.args[2]["id"], "m5")

    def test_a_needle_that_matches_nothing_says_so(self):
        with self.drafted() as call:
            out = self.refused("ипотека")
        self.assertFalse(call.called)
        self.assertIn("wadraft read", out)
        self.assertFalse(call.called)

    def test_no_needle_at_all_asks_for_one(self):
        out = self.refused()
        self.assertIn("words from it", out)

    def test_a_waiting_draft_still_holds_the_chat(self):
        waiting = drafts.add(self.other.jid, "Anna-num", "уже написано", lang="ru")
        with self.drafted() as call:
            out = self.refused("паспорт")
        self.assertFalse(call.called)
        self.assertIn(waiting["id"], out)
        self.assertIn("One draft per chat", out)

    def test_nothing_to_say_leaves_no_draft(self):
        with unittest.mock.patch.object(
                w, "answer_message",
                unittest.mock.Mock(return_value=(None, "sonnet", "it had nothing to add", []))):
            out = self.refused("паспорт")
        self.assertIn("nothing to add", out)
        self.assertEqual(drafts.pending(), [])


class SendNowTests(AnswerCase):
    """`--send`: the answer goes as written, and still leaves a record."""

    def setUp(self):
        super().setUp()
        self.sent, self.dropped = [], []
        for target, name, value in (
                (wadraft, "send_reply",
                 lambda *a, **k: self.sent.append((a, k)) or {"message_id": "w1"}),
                (w, "invalidate_session",
                 lambda roster, chat: self.dropped.append(chat.jid))):
            p = unittest.mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def drafted(self, text="Паспорт можно забрать по доверенности."):
        return CommandTests.drafted(self, text)

    def test_the_default_is_still_a_draft_and_nothing_is_sent(self):
        with self.drafted():
            self.answer("паспорт")
        self.assertEqual(self.sent, [])
        self.assertEqual(len(drafts.pending()), 1)

    def test_send_puts_it_in_the_chat_quoting_the_message(self):
        with self.drafted():
            out = self.answer("паспорт", send=True)
        (jid, prefix, text), kw = self.sent[0]
        self.assertEqual(jid, self.chat.jid)
        self.assertEqual(prefix, "[ии] ")
        self.assertIn("Паспорт можно забрать", text)
        self.assertEqual(kw["reply_to_message_id"], "m4")
        self.assertIn("Sent to Anna", out)
        self.assertIn("quoting their message", out)

    def test_the_text_is_printed_before_it_goes(self):
        with self.drafted():
            out = self.answer("паспорт", send=True)
        self.assertLess(out.index("Паспорт можно забрать"), out.index("Sent to Anna"))

    def test_the_record_is_kept_and_marked_sent(self):
        with self.drafted():
            out = self.answer("паспорт", send=True)
        self.assertEqual(drafts.pending(), [])
        d = drafts.get("d1")
        self.assertEqual(d["status"], drafts.SENT)
        self.assertEqual(d["sent_id"], "w1")
        self.assertIn("wadraft amend d1", out)

    def test_the_live_session_is_dropped_because_it_never_saw_this(self):
        with self.drafted():
            self.answer("паспорт", send=True)
        # Both identities of the one person, as invalidate_session does.
        self.assertEqual(self.dropped, [self.chat.jid])

    def test_a_failed_send_keeps_the_draft_to_retry(self):
        def boom(*a, **k):
            raise RuntimeError("bridge is down")
        with self.drafted():
            with unittest.mock.patch.object(wadraft, "send_reply", boom):
                out = self.refused("паспорт", send=True)
        self.assertIn("bridge is down", out)
        self.assertIn("wadraft send d1", out)
        self.assertEqual(len(drafts.pending()), 1)

    def test_sending_the_queued_one_later_drops_the_session_too(self):
        with self.drafted():
            self.answer("паспорт")
        self.assertEqual(self.dropped, [])
        out = io.StringIO()
        with redirect_stdout(out):
            wadraft.cmd_send(unittest.mock.Mock(
                id="d1", text=None, reply=False, no_reply=False,
                no_file=False, again=False), self.roster)
        self.assertEqual(self.dropped, [self.chat.jid])
        self.assertEqual(self.sent[0][1]["reply_to_message_id"], "m4")

    def test_a_waiting_draft_refuses_a_send_too(self):
        drafts.add(self.other.jid, "Anna-num", "уже написано", lang="ru")
        with self.drafted() as call:
            out = self.refused("паспорт", send=True)
        self.assertFalse(call.called)
        self.assertEqual(self.sent, [])
        self.assertIn("One draft per chat", out)


class AnswerMessageTests(AnswerCase):
    """The turn itself: what it is told, and what it leaves behind."""

    def classified(self, answer="Заберу паспорт сам."):
        return unittest.mock.patch.object(
            w, "classify_and_answer",
            unittest.mock.Mock(return_value=(answer, None, "sonnet")))

    def target(self, needle="паспорт"):
        return w.find_messages(self.roster, self.chat, needle)[0]

    def run_answer(self, needle="паспорт", said="", chat=None):
        with self.classified() as call:
            record, model, err, offered = w.answer_message(
                self.roster, chat or self.chat, self.target(needle), said)
        return record, call

    def test_it_queues_a_pending_draft_quoting_the_message(self):
        record, _call = self.run_answer()
        self.assertEqual(record["status"], drafts.PENDING)
        # Written outside the chat's live session, so whoever sends it drops
        # that session rather than leave it writing as though nothing went.
        self.assertTrue(record["stateless"])
        self.assertEqual(record["reply_to"], "m4")
        self.assertEqual(record["trigger"]["id"], "m4")
        self.assertIn("паспорт", record["trigger"]["excerpt"])

    def test_the_turn_is_told_the_reply_was_asked_for(self):
        _record, call = self.run_answer()
        ask = call.call_args.kwargs["ask_note"]
        self.assertIn("picked this message", ask)
        self.assertIn("not the newest message", ask)
        self.assertIn("SKIP", ask)

    def test_an_instruction_is_quoted_and_outranks_the_message(self):
        _record, call = self.run_answer(said="say  I can  collect it")
        ask = call.call_args.kwargs["ask_note"]
        self.assertIn("say I can collect it", ask)
        self.assertIn("outranks", ask)

    def test_without_an_instruction_nothing_is_invented(self):
        _record, call = self.run_answer()
        self.assertNotIn("outranks", call.call_args.kwargs["ask_note"])

    def test_the_live_session_is_neither_resumed_nor_narrated(self):
        _record, call = self.run_answer()
        self.assertIsNone(call.call_args.kwargs["resume_id"])
        self.assertFalse(call.call_args.kwargs["progress"])

    def test_the_ask_note_renders_inside_the_reply_prompt(self):
        _record, call = self.run_answer()
        rendered = w.CLASSIFY_PROMPT.format(
            owner="Owner", audience="Anna", who="Anna", content="hi", history="",
            media_note="", past_media_note="", quoted_note="", chat_note="",
            brief_note="", audience_note="", tools_note="", project_note="",
            edit_note="", prior_reply_note="", markup_note="", voice_note="",
            scope_note="", purpose_note="", persona_note="You are a helper.",
            ask_note=call.call_args.kwargs["ask_note"])
        self.assertIn("picked this message", rendered)

    def test_a_message_in_the_other_identity_is_not_quoted(self):
        # The bridge cannot quote a message that lives in the other thread.
        target = w.find_messages(self.roster, self.chat, "консула")[0]
        with self.classified():
            record, _model, _err, _offered = w.answer_message(
                self.roster, self.chat, target)
        self.assertIsNone(record["reply_to"])

    def test_autopilot_drafts_rather_than_sending(self):
        auto = friends.FriendChat("her@lid", label="Anna", person="Anna",
                                  lang="ru", mode="auto")
        roster = friends.Roster(chats={auto.jid: auto, self.other.jid: self.other},
                                path=Path(os.devnull))
        with unittest.mock.patch.object(w, "_send_reply") as sent:
            with self.classified():
                record, _model, _err, _offered = w.answer_message(
                    roster, auto, w.find_messages(roster, auto, "паспорт")[0])
        self.assertFalse(sent.called)
        self.assertEqual(record["status"], drafts.PENDING)

    def test_a_skip_leaves_no_draft_and_says_why(self):
        with unittest.mock.patch.object(
                w, "classify_and_answer",
                unittest.mock.Mock(return_value=(None, None, "sonnet"))):
            record, _model, err, _offered = w.answer_message(
                self.roster, self.chat, self.target())
        self.assertIsNone(record)
        self.assertIn("nothing to add", err)
        self.assertEqual(drafts.pending(), [])

    def test_a_failed_call_leaves_no_draft(self):
        with unittest.mock.patch.object(
                w, "classify_and_answer",
                unittest.mock.Mock(return_value=(w.CLASSIFY_FAILED, None, ""))):
            record, _model, err, _offered = w.answer_message(
                self.roster, self.chat, self.target())
        self.assertIsNone(record)
        self.assertIn("failed", err)
        self.assertEqual(drafts.pending(), [])


if __name__ == "__main__":
    unittest.main()
