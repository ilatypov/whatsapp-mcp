"""Tests for the words put back in a chat when a voice note is read.

A voice message reaches the database with empty content, so Whisper's text is
the only written record of it anywhere. It used to exist only inside the
prompt a lane was handed, which the owner never sees -- these cover the echo
that now puts it in the chat under the lane the note was routed to.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.
"""

import os
import sqlite3
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "test@s.whatsapp.net")
os.environ.setdefault("WHATSAPP_FAMILY_CHAT_JID", "test@g.us")

import direct_session_watcher as watcher  # noqa: E402
import family_ai_watcher as family  # noqa: E402
import wa_watcher_common  # noqa: E402


class FakeLane:
    def __init__(self, prefix):
        self.prefix = prefix
        self.dir = f"/tmp/{prefix}"
        self.session = "0" * 8
        self.label = prefix

    @property
    def tag(self):
        return f"[{self.prefix}]"


class Sent:
    """Every send_reply the echo made, in order."""

    def __init__(self):
        self.calls = []

    def __call__(self, text, media_path=None, gif=False,
                 reply_to_message_id=None):
        self.calls.append((text, reply_to_message_id))
        return {"success": True}


def echo(tag="[o] ", desc='transcript: "call the office"', lane=None,
         media_type="audio", transcripts=True, download=None,
         describe=None, sent=None, already=False, claimed=True):
    """Run echo_transcript against fakes, returning (words, sent)."""
    sent = sent if sent is not None else Sent()
    download = download or (lambda msg_id, jid: {"success": True,
                                                 "path": "/tmp/note.ogg"})
    describe = describe or (lambda *a, **k: desc)
    with unittest.mock.patch.object(watcher, "TRANSCRIPTS", transcripts), \
            unittest.mock.patch.object(watcher, "transcript_already_echoed",
                                       lambda jid, mid: already), \
            unittest.mock.patch.object(watcher, "claim_transcript_echo",
                                       lambda jid, mid: claimed), \
            unittest.mock.patch.object(watcher, "download_media", download), \
            unittest.mock.patch.object(watcher, "describe_media", describe), \
            unittest.mock.patch.object(watcher, "send_reply", sent), \
            unittest.mock.patch.object(watcher, "log", lambda *a: None):
        words = watcher.echo_transcript("m1", media_type, "note.ogg", tag,
                                        lane=lane)
    return words, sent


class EchoTest(unittest.TestCase):
    def test_the_words_go_back_under_the_lanes_own_tag(self):
        words, sent = echo(tag="[o] ")
        self.assertEqual(words, "call the office")
        self.assertEqual(len(sent.calls), 1)
        text, quoted = sent.calls[0]
        self.assertEqual(text, '[o] \U0001f3a4 "call the office"')
        # Quoting the recording, so the words sit under the audio.
        self.assertEqual(quoted, "m1")

    def test_the_direct_lane_wears_no_tag_of_its_own(self):
        _words, sent = echo(tag="")
        self.assertEqual(sent.calls[0][0], '\U0001f3a4 "call the office"')

    def test_a_transcript_is_unwrapped_for_a_person_to_read(self):
        # 'transcript: "..."' is the shape a prompt wants, not a chat.
        _words, sent = echo(desc='transcript: "да, я дома"')
        self.assertEqual(sent.calls[0][0], '[o] \U0001f3a4 "да, я дома"')

    def test_a_description_in_another_shape_is_taken_as_the_words(self):
        words, sent = echo(desc="just the words")
        self.assertEqual(words, "just the words")
        self.assertIn("just the words", sent.calls[0][0])

    def test_newlines_are_collapsed_into_one_line(self):
        _words, sent = echo(desc='transcript: "first part\n  second part"')
        self.assertEqual(sent.calls[0][0],
                         '[o] \U0001f3a4 "first part second part"')

    def test_a_lecture_is_cut_rather_than_pasted_whole(self):
        long = "word " * 400
        _words, sent = echo(desc=f'transcript: "{long}"')
        body = sent.calls[0][0]
        self.assertTrue(body.endswith('…"'))
        self.assertLessEqual(len(body), watcher.TRANSCRIPT_LIMIT + 20)

    def test_nothing_is_echoed_when_whisper_had_nothing(self):
        words, sent = echo(describe=lambda *a, **k: None)
        self.assertEqual(words, "")
        self.assertEqual(sent.calls, [])

    def test_a_photo_is_not_a_voice_note(self):
        def boom(*a, **k):
            raise AssertionError("downloaded a photo for the transcript echo")
        words, sent = echo(media_type="image", download=boom)
        self.assertEqual(words, "")
        self.assertEqual(sent.calls, [])

    def test_the_echo_can_be_turned_off(self):
        def boom(*a, **k):
            raise AssertionError("transcribed with the echo off")
        words, sent = echo(transcripts=False, download=boom)
        self.assertEqual(words, "")
        self.assertEqual(sent.calls, [])

    def test_a_failed_download_is_survived(self):
        words, sent = echo(download=lambda *a: {"success": False,
                                                "message": "no key"})
        self.assertEqual(words, "")
        self.assertEqual(sent.calls, [])

    def test_a_thrown_describe_is_survived(self):
        def boom(*a, **k):
            raise RuntimeError("whisper died")
        words, sent = echo(describe=boom)
        self.assertEqual(words, "")
        self.assertEqual(sent.calls, [])

    def test_a_failed_send_still_returns_the_words(self):
        # The transcript is wanted by the turn even if the chat never got it.
        class Broken(Sent):
            def __call__(self, *a, **k):
                raise RuntimeError("bridge down")
        words, _sent = echo(sent=Broken())
        self.assertEqual(words, "call the office")

    def test_the_lanes_vocabulary_is_the_hint_whisper_gets(self):
        seen = {}

        def describe(msg_id, path, media_type, log_path, **kw):
            seen.update(kw)
            return 'transcript: "ODSP letter"'

        with unittest.mock.patch.object(watcher, "whisper_vocab",
                                        lambda d=None: [f"vocab:{d}"]):
            echo(lane=FakeLane("o"), describe=describe)
        self.assertEqual(seen.get("vocab"), ["vocab:/tmp/o"])


class TurnTest(unittest.TestCase):
    """The echo happens ahead of the turn, and the turn pays nothing for it."""

    def test_the_turn_reads_the_same_text_out_of_the_cache(self):
        calls = []

        def describe(msg_id, path, media_type, log_path, **kw):
            calls.append(msg_id)
            return 'transcript: "the words"'

        sent = Sent()
        with unittest.mock.patch.object(watcher, "download_media",
                                        lambda *a: {"success": True,
                                                    "path": "/tmp/n.ogg"}), \
                unittest.mock.patch.object(watcher, "describe_media", describe), \
                unittest.mock.patch.object(watcher, "claim_transcript_echo",
                                           lambda jid, mid: True), \
                unittest.mock.patch.object(watcher, "send_reply", sent), \
                unittest.mock.patch.object(watcher, "log", lambda *a: None):
            watcher.echo_transcript("m1", "audio", "n.ogg", "[o] ")
            note = watcher.media_note("m1", "audio", "n.ogg")
        # Two describe_media calls, one cache key: the second is free (the
        # cache lives inside describe_media, which is faked here).
        self.assertEqual(calls, ["m1", "m1"])
        # And the prompt still gets the shape that tells the model what it is.
        self.assertIn('transcript: "the words"', note)


def row(msg_id, content, ts=1, media_type=""):
    """One messages-table row in the shape fetch_new_messages returns."""
    return (msg_id, content, ts, 0, media_type, "note.ogg", "")


class InterjectionEchoTest(unittest.TestCase):
    """A voice note that lands mid-turn is echoed too -- that is the case
    that went silent most often, since the turn it steers is already running.
    """

    def collect(self, rows, key="o", table=None):
        table = table if table is not None else {"o": FakeLane("o")}
        state = {"last_timestamp": 0, "last_lane": key}
        sent = Sent()
        with unittest.mock.patch.object(watcher, "fetch_new_messages",
                                        lambda jid, since: rows), \
                unittest.mock.patch.object(watcher, "claim_transcript_echo",
                                           lambda jid, mid: True), \
                unittest.mock.patch.object(watcher, "media_note",
                                           lambda *a, **k: "[a voice note]"), \
                unittest.mock.patch.object(watcher, "download_media",
                                           lambda *a: {"success": True,
                                                       "path": "/tmp/n.ogg"}), \
                unittest.mock.patch.object(
                    watcher, "describe_media",
                    lambda *a, **k: 'transcript: "and the exhibits"'), \
                unittest.mock.patch.object(watcher, "send_reply", sent), \
                unittest.mock.patch.object(watcher, "log", lambda *a: None):
            extra = watcher.collect_interjections(key, state, table, set())
        return extra, sent

    def test_a_mid_turn_voice_note_is_echoed_under_the_running_lane(self):
        extra, sent = self.collect([row("m1", "", media_type="audio")])
        self.assertEqual(extra, ["[a voice note]"])
        self.assertEqual(sent.calls,
                         [('[o] \U0001f3a4 "and the exhibits"', "m1")])

    def test_another_lanes_voice_note_is_not_echoed_either(self):
        # Nothing about it is ours to answer, and the main loop will echo it
        # when it takes it.
        table = {"o": FakeLane("o"), "ym": FakeLane("ym")}
        extra, sent = self.collect([row("m1", "ym: listen to this",
                                        media_type="audio")], table=table)
        self.assertEqual(extra, [])
        self.assertEqual(sent.calls, [])


class DeletedVoiceNoteTest(unittest.TestCase):
    """Delete the recording and the words go with it.

    A voice note has two of ours hanging off it -- the echoed transcript and
    the answer -- so revoking only the newest would leave the transcript
    standing as the one exposed copy of what was said.
    """

    def revoke(self, links):
        revoked = []
        state = {"last_deleted_ts": "0"}
        rows = [("m1", "", "1", 0, watcher.CHAT_JID, "2")]
        with unittest.mock.patch.object(watcher, "fetch_deleted_messages",
                                        lambda jid, since: rows), \
                unittest.mock.patch.object(watcher,
                                           "fetch_ai_replies_for_question",
                                           lambda jid, q: links), \
                unittest.mock.patch.object(
                    watcher, "revoke_message",
                    lambda jid, mid: revoked.append(mid)), \
                unittest.mock.patch.object(watcher, "save_state",
                                           lambda s: None), \
                unittest.mock.patch.object(watcher, "log", lambda *a: None):
            watcher.process_deleted_messages(state)
        return revoked

    def test_both_the_answer_and_the_transcript_are_revoked(self):
        self.assertEqual(self.revoke(["answer", "echo"]), ["answer", "echo"])

    def test_a_question_we_never_answered_costs_nothing(self):
        self.assertEqual(self.revoke([]), [])

    def test_one_failed_revoke_does_not_strand_the_other(self):
        revoked = []
        state = {"last_deleted_ts": "0"}
        rows = [("m1", "", "1", 0, watcher.CHAT_JID, "2")]

        def flaky(jid, mid):
            if mid == "answer":
                raise RuntimeError("bridge down")
            revoked.append(mid)

        with unittest.mock.patch.object(watcher, "fetch_deleted_messages",
                                        lambda jid, since: rows), \
                unittest.mock.patch.object(watcher,
                                           "fetch_ai_replies_for_question",
                                           lambda jid, q: ["answer", "echo"]), \
                unittest.mock.patch.object(watcher, "revoke_message", flaky), \
                unittest.mock.patch.object(watcher, "save_state",
                                           lambda s: None), \
                unittest.mock.patch.object(watcher, "log", lambda *a: None):
            watcher.process_deleted_messages(state)
        self.assertEqual(revoked, ["echo"])


class ReplyLinksTest(unittest.TestCase):
    def links(self, rows):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "messages.db")
            con = sqlite3.connect(path)
            if rows is not None:
                con.execute("create table ai_reply_links (question_id text, "
                            "chat_jid text, reply_id text, created_at text)")
                con.executemany("insert into ai_reply_links values (?,?,?,?)",
                                rows)
                con.commit()
            con.close()
            with unittest.mock.patch.object(wa_watcher_common, "DB_PATH", path):
                return wa_watcher_common.fetch_ai_replies_for_question(
                    "chat@s.whatsapp.net", "m1")

    def test_newest_first(self):
        rows = [("m1", "chat@s.whatsapp.net", "echo", "1"),
                ("m1", "chat@s.whatsapp.net", "answer", "2"),
                ("m2", "chat@s.whatsapp.net", "other", "3")]
        self.assertEqual(self.links(rows), ["answer", "echo"])

    def test_a_database_without_the_table_is_not_an_error(self):
        self.assertEqual(self.links(None), [])


class TranscriptTextTest(unittest.TestCase):
    def test_the_shapes_it_unwraps(self):
        f = wa_watcher_common.transcript_text
        self.assertEqual(f('transcript: "hello"'), "hello")
        self.assertEqual(f('TRANSCRIPT: "hello"'), "hello")
        self.assertEqual(f("hello"), "hello")
        self.assertIsNone(f(""))
        self.assertIsNone(f(None))
        self.assertIsNone(f('transcript: ""'))


class FamilyEchoTest(unittest.TestCase):
    """The same echo in the family group, where a transcript saves everyone
    playing the recording to learn one sentence."""

    def setUp(self):
        family._echoed.clear()
        family._echo_ids.clear()

    def echo(self, desc='transcript: "we are on the 7:40"', msg_id="m1",
             sent=None, already=False, claimed=True):
        sent = sent if sent is not None else Sent()
        with unittest.mock.patch.object(family, "transcript_already_echoed",
                                        lambda jid, mid: already), \
                unittest.mock.patch.object(family, "claim_transcript_echo",
                                           lambda jid, mid: claimed), \
                unittest.mock.patch.object(family, "download_media",
                                        lambda *a: {"success": True,
                                                    "path": "/tmp/n.ogg"}), \
                unittest.mock.patch.object(family, "describe_media",
                                           lambda *a, **k: desc), \
                unittest.mock.patch.object(family, "send_reply", sent), \
                unittest.mock.patch.object(family, "chat_language",
                                           lambda: "en"), \
                unittest.mock.patch.object(family, "log", lambda *a: None):
            words = family.echo_transcript(msg_id, "audio")
        return words, sent

    def test_the_words_go_into_the_group_quoting_the_note(self):
        words, sent = self.echo()
        self.assertEqual(words, "we are on the 7:40")
        self.assertEqual(sent.calls, [('\U0001f3a4 "we are on the 7:40"', "m1")])

    def test_a_note_is_echoed_once_however_often_it_is_read(self):
        self.echo()
        _words, sent = self.echo()
        self.assertEqual(sent.calls, [])

    def test_an_edit_does_not_rewrite_the_transcript(self):
        # The echo quotes the recording, so the bridge has it on record as
        # answering that message. An edit must find the answer, not this.
        class Sender(Sent):
            def __call__(self, text, **kw):
                super().__call__(text, **kw)
                return {"success": True, "message_id": "echo"}

        self.echo(sent=Sender())
        with unittest.mock.patch.object(family,
                                        "fetch_ai_replies_for_question",
                                        lambda jid, q: ["echo", "answer"]):
            self.assertEqual(family.prior_reply("m1"), "answer")

    def test_a_note_with_nothing_but_an_echo_has_no_prior_answer(self):
        class Sender(Sent):
            def __call__(self, text, **kw):
                super().__call__(text, **kw)
                return {"success": True, "message_id": "echo"}

        self.echo(sent=Sender())
        with unittest.mock.patch.object(family,
                                        "fetch_ai_replies_for_question",
                                        lambda jid, q: ["echo"]):
            self.assertIsNone(family.prior_reply("m1"))

    def test_the_echo_can_be_turned_off(self):
        def boom(*a, **k):
            raise AssertionError("transcribed with the echo off")
        with unittest.mock.patch.object(family, "TRANSCRIPTS", False), \
                unittest.mock.patch.object(family, "download_media", boom):
            self.assertEqual(family.echo_transcript("m1", "audio"), "")

    def test_the_words_already_under_the_note_are_not_said_again(self):
        # Another watcher, or this one before a restart, has said them.
        words, sent = self.echo(already=True)
        self.assertEqual(sent.calls, [])
        self.assertEqual(words, "we are on the 7:40")

    def test_a_photo_is_not_a_voice_note(self):
        def boom(*a, **k):
            raise AssertionError("downloaded a photo for the transcript echo")
        with unittest.mock.patch.object(family, "download_media", boom):
            self.assertEqual(family.echo_transcript("m1", "image"), "")


class AlreadyEchoedTest(unittest.TestCase):
    """transcript_already_echoed: the chat itself is the record of what has
    been said, so the same words are never put under a note twice."""

    def store(self, rows):
        """A messages table holding `rows` -- see the columns below."""
        d = tempfile.mkdtemp()
        path = os.path.join(d, "messages.db")
        con = sqlite3.connect(path)
        con.execute("create table messages (id text, chat_jid text, "
                    "content text, is_from_me integer, "
                    "quoted_message_id text)")
        con.executemany("insert into messages values (?,?,?,?,?)", rows)
        con.commit()
        con.close()
        return path

    def asked(self, rows, chat="c@g.us", note="note1"):
        with unittest.mock.patch.object(wa_watcher_common, "DB_PATH",
                                        self.store(rows)):
            return wa_watcher_common.transcript_already_echoed(chat, note)

    def test_our_own_transcript_under_the_note_is_the_record(self):
        mark = wa_watcher_common.VOICE_MARK
        self.assertTrue(self.asked([
            ("e1", "c@g.us", f'{mark} "call the office"', 1, "note1"),
        ]))

    def test_a_tagged_transcript_counts_the_same(self):
        # The friend watcher signs an echo in the chat's own language.
        mark = wa_watcher_common.VOICE_MARK
        self.assertTrue(self.asked([
            ("e1", "c@g.us", f'[\u0418\u0418] {mark} "\u0434\u0430"', 1, "note1"),
        ]))

    def test_an_ordinary_answer_to_the_note_is_not_a_transcript(self):
        self.assertFalse(self.asked([
            ("a1", "c@g.us", "I called them, it is booked", 1, "note1"),
        ]))

    def test_somebody_elses_microphone_emoji_is_not_ours(self):
        mark = wa_watcher_common.VOICE_MARK
        self.assertFalse(self.asked([
            ("x1", "c@g.us", f"{mark}", 0, "note1"),
        ]))

    def test_a_transcript_of_another_note_does_not_count(self):
        mark = wa_watcher_common.VOICE_MARK
        self.assertFalse(self.asked([
            ("e1", "c@g.us", f'{mark} "something else"', 1, "note2"),
        ]))

    def test_a_transcript_in_another_chat_does_not_count(self):
        mark = wa_watcher_common.VOICE_MARK
        self.assertFalse(self.asked([
            ("e1", "other@g.us", f'{mark} "call the office"', 1, "note1"),
        ]))

    def test_no_message_id_is_nothing_to_look_up(self):
        self.assertFalse(self.asked([], note=None))

    def test_a_store_without_the_column_is_not_an_error(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "messages.db")
        con = sqlite3.connect(path)
        con.execute("create table messages (id text, chat_jid text)")
        con.commit()
        con.close()
        with unittest.mock.patch.object(wa_watcher_common, "DB_PATH", path):
            self.assertFalse(
                wa_watcher_common.transcript_already_echoed("c@g.us", "note1"))


class EchoOnceTest(unittest.TestCase):
    """A note whose words are already in the chat is not echoed again --
    a rewound cursor, a restart, or two watchers on one chat."""

    def test_the_direct_lane_says_it_once(self):
        words, sent = echo(already=True)
        self.assertEqual(sent.calls, [])
        # Still the words, so the turn that follows reads what was said.
        self.assertEqual(words, "call the office")


class SentReplyIsTheRecordTest(unittest.TestCase):
    """A reply the bridge sent carries no quoted_message_id -- it is recorded
    in ai_reply_links instead, which is why the echo kept being said twice."""

    def store(self, messages, links):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "messages.db")
        con = sqlite3.connect(path)
        con.execute("create table messages (id text, chat_jid text, "
                    "content text, is_from_me integer, "
                    "quoted_message_id text)")
        con.executemany("insert into messages values (?,?,?,?,?)", messages)
        con.execute("create table ai_reply_links (reply_id text, "
                    "chat_jid text, question_id text, created_at text)")
        con.executemany("insert into ai_reply_links values (?,?,?,?)", links)
        con.commit()
        con.close()
        return path

    def asked(self, messages, links, chat="c@g.us", note="note1"):
        with unittest.mock.patch.object(wa_watcher_common, "DB_PATH",
                                        self.store(messages, links)):
            return wa_watcher_common.transcript_already_echoed(chat, note)

    def test_an_echo_the_bridge_sent_is_found_without_the_column(self):
        mark = wa_watcher_common.VOICE_MARK
        self.assertTrue(self.asked(
            [("e1", "c@g.us", f'[ai] {mark} "call the office"', 1, "")],
            [("e1", "c@g.us", "note1", "2026-10-01")]))

    def test_an_ordinary_answer_on_record_is_not_a_transcript(self):
        self.assertTrue(not self.asked(
            [("a1", "c@g.us", "I called them, it is booked", 1, "")],
            [("a1", "c@g.us", "note1", "2026-10-01")]))

    def test_a_link_to_another_note_does_not_count(self):
        mark = wa_watcher_common.VOICE_MARK
        self.assertFalse(self.asked(
            [("e1", "c@g.us", f'{mark} "something else"', 1, "")],
            [("e1", "c@g.us", "note2", "2026-10-01")]))

    def test_a_link_in_another_chat_does_not_count(self):
        mark = wa_watcher_common.VOICE_MARK
        self.assertFalse(self.asked(
            [("e1", "other@g.us", f'{mark} "call the office"', 1, "")],
            [("e1", "other@g.us", "note1", "2026-10-01")]))

    def test_a_quote_typed_on_the_phone_still_counts(self):
        # The column is still filled for a message that came in from a
        # device, so both records are consulted.
        mark = wa_watcher_common.VOICE_MARK
        self.assertTrue(self.asked(
            [("e1", "c@g.us", f'{mark} "call the office"', 1, "note1")],
            []))


class EchoClaimTest(unittest.TestCase):
    """claim_transcript_echo: the window between Whisper finishing in two
    processes and either send landing in the chat."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()) / "echoes"
        patch = unittest.mock.patch.object(wa_watcher_common,
                                           "ECHO_CLAIM_DIR", self.dir)
        patch.start()
        self.addCleanup(patch.stop)

    def claim(self, chat="c@g.us", note="note1"):
        return wa_watcher_common.claim_transcript_echo(chat, note)

    def test_the_first_caller_takes_it(self):
        self.assertTrue(self.claim())

    def test_the_second_caller_is_turned_away(self):
        self.claim()
        self.assertFalse(self.claim())

    def test_another_note_in_the_same_chat_is_its_own_claim(self):
        self.claim()
        self.assertTrue(self.claim(note="note2"))

    def test_the_same_note_id_in_another_chat_is_its_own_claim(self):
        self.claim()
        self.assertTrue(self.claim(chat="other@g.us"))

    def test_a_jid_is_not_a_path(self):
        self.claim(chat="../../etc", note="../passwd")
        self.assertEqual([p.parent for p in self.dir.iterdir()],
                         [self.dir])

    def test_nothing_to_claim_without_an_id(self):
        self.assertTrue(self.claim(note=None))
        self.assertFalse(self.dir.exists())

    def test_a_var_it_cannot_write_does_not_stop_the_echo(self):
        with unittest.mock.patch.object(wa_watcher_common.os, "open",
                                        side_effect=OSError("read-only")):
            self.assertTrue(self.claim())


class TwoWatchersTest(unittest.TestCase):
    """The family group was handed from one watcher to the other with both
    running, and the same sentence reached it twice."""

    def test_the_loser_of_the_claim_sends_nothing(self):
        words, sent = echo(already=False, claimed=False)
        self.assertEqual(sent.calls, [])
        # Still the words, so the turn that follows reads what was said.
        self.assertEqual(words, "call the office")

    def test_the_winner_of_the_claim_sends(self):
        words, sent = echo(already=False, claimed=True)
        self.assertEqual(len(sent.calls), 1)


if __name__ == "__main__":
    unittest.main()
