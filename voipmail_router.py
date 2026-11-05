#!/usr/bin/env python3
"""Route voip.ms voicemail and SMS mail from the local mail store to WhatsApp.

voip.ms mails each voicemail with the recording attached as a WAV and its own
speech-to-text in the body, mails each SMS to the DID as a short text, and
mails a transcribed call as an HTML table of phrases, one row per phrase,
each tagged with the digit of the speaker who said it.
mail-sync pulls these into ~/mail; this reads what arrived since the last run,
asks the voip.ms API for the texts on the numbers in sms_numbers (and so
ignores the mail copies of those), and posts each to the chat it belongs in:

  own      a call from one of the user's own numbers: transcript + audio to
           the self-chat (a note dictated to voicemail)
  music    the music school, or the children's school leaving a message:
           transcript + audio to the family chat
  inreach  a Garmin inReach text relayed by SMS: the message itself, who
           sent it and its map link, to the family chat, no model call
  bulletin a school bus cancellation or weather closure: only the essential
           sentence, extracted by a model, to the family chat
  family   any call or text naming or about the people in family_people
           (the children): transcript + audio to the family chat
  care     medical or care business for the people named in the config:
           transcript + audio to the care chat
  chat     a caller listed in caller_chats: transcript + audio to the
           chat named for that number, no model call
  family   also, with no model call, a caller in family_callers or a
           message whose words or caller name contain one of family_words
           (matched at the start of a word, so inflected forms count)
  self     everything else: transcript + audio to the self-chat

own, chat, inreach and music are decided by caller id where the config names it; the rest
by one tool-less model call, which falls back to "self" on any doubt or
failure, so a misread costs a message in the user's own chat rather than a
private one in somebody else's.

Who is who lives outside the repo, in ~/.config/voipmail/routes.json:

  {"care_jid": "...@lid", "care_people": ["..."],
   "family_people": ["the children"],
   "own_numbers": ["2265550100"], "music_callers": ["CONSERVATORY", "519..."],
   "sms_numbers": ["our numbers whose texts are polled and relayed"],
   "inreach_numbers": ["the Garmin gateway number the texts come from"],
   "caller_chats": {"4165550100": "...@lid"},
   "family_callers": ["4085550100"], "family_words": ["Name", "Имя"]}

The self and family chats come from WHATSAPP_DIRECT_CHAT_JID and
WHATSAPP_FAMILY_CHAT_JID, the same .env the watchers read.

  voipmail_router.py            route what is new
  voipmail_router.py --seed     mark everything already stored as seen
  voipmail_router.py --dry-run  print the routing, send nothing
"""

import argparse
import datetime as dt
import email.utils
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
MAIL = Path.home() / "mail"
sys.path.insert(0, str(MAIL))
sys.path.insert(0, str(HERE))

import wa_watcher_common as wa_common  # noqa: E402
from wa_watcher_common import quote_lines  # noqa: E402

CONFIG = Path.home() / ".config" / "voipmail" / "routes.json"
STATE = Path.home() / ".local" / "state" / "voipmail" / "seen.json"
WHISPER_PY = HERE / ".whisper-venv" / "bin" / "python"
FROM_RE = (r"noreply@voipinterface\.net|sms@voip\.ms|noreply@voip\.ms"
           r"|no\.reply\.inreach@garmin\.com")
# Garmin mails each inReach message to the addresses on the sender's
# contact list, alongside (or, once they text people's own phones, in place
# of) the SMS through the voip.ms gateway.
GARMIN_FROM = "no.reply.inreach@garmin.com"
# What Garmin puts in the From name when the device has no name set.
GARMIN_NO_NAME = "Required Name"
# noreply@voip.ms also sends account notices; only these are messages.
CALL_SUBJECT = "Your call transcription"
# The mail copy of a text, which the poll of the API replaces.
SMS_COPY_SUBJECT = re.compile(r"Message received from number \d+ to number (\d+)")
SMS_TOOL = Path.home() / "spells" / "bin" / "voipms-sms"
# In the seen list while the poll is failing, so the owner is told once.
SMS_FAILING = "sms-poll-failing"
LOOKBACK_DAYS = 14
# The zone a relayed time is shown in. voip.ms writes voicemail and call
# times in the account's own zone, which is this one; an SMS carries only
# the mail's Date header, in UTC.
try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo(os.environ.get("VOIPMAIL_TZ", "America/Toronto"))
except Exception:
    LOCAL_TZ = None


def load_config():
    cfg = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
    cfg.setdefault("self_jid", os.environ.get("WHATSAPP_DIRECT_CHAT_JID"))
    cfg.setdefault("family_jid", os.environ.get("WHATSAPP_FAMILY_CHAT_JID"))
    for k in ("own_numbers", "music_callers", "care_people", "family_people",
              "inreach_numbers", "family_callers", "family_words", "sms_numbers"):
        cfg.setdefault(k, [])
    cfg.setdefault("caller_chats", {})
    return cfg


def load_seen():
    try:
        return set(json.loads(STATE.read_text()))
    except (OSError, ValueError):
        return set()


def save_seen(seen):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(sorted(seen)))
    tmp.replace(STATE)


def is_sms_copy(subject, numbers):
    """True for the mail copy of a text to one of the polled numbers."""
    m = SMS_COPY_SUBJECT.match(subject)
    return bool(m) and any(same_number(m.group(1), n) for n in numbers)


def list_mail(days, sms_numbers=()):
    since = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    out = subprocess.run(
        [str(MAIL / "bin" / "mail-search"), "--from", FROM_RE, "--since", since,
         "--headers-only", "--format", "tsv", "--limit", "1000"],
        capture_output=True, text=True, check=True).stdout
    rows = []
    for line in out.splitlines():
        f = line.split("\t")
        if len(f) >= 4 and re.fullmatch(r"[0-9a-f]{64}", f[0]):
            if "noreply@voip.ms" in f[2] and not f[3].startswith(CALL_SUBJECT):
                continue
            if is_sms_copy(f[3], sms_numbers):
                continue
            rows.append({"cid": f[0], "date": f[1], "from": f[2], "subject": f[3]})
    rows.sort(key=lambda r: r["date"])
    return rows


def poll_sms(days, numbers):
    """The texts received on `numbers` over `days`, as rows carrying their
    message, oldest first. Raises if the API cannot be read; the script's
    stderr is the reason."""
    out = subprocess.run(
        [str(SMS_TOOL), "read", "--json", "--received", "--days", str(days),
         "--limit", "1000"],
        capture_output=True, text=True, timeout=180)
    if out.returncode:
        raise RuntimeError(out.stderr.strip() or f"exit {out.returncode}")
    rows = [{"cid": f"sms:{s['id']}", "date": s["date"], "msg": sms_message(s)}
            for s in json.loads(out.stdout)
            if any(same_number(s["did"], n) for n in numbers)]
    rows.sort(key=lambda r: r["date"])
    return rows


def sms_message(rec):
    """One record from the API -> the router's fields. An MMS has no words of
    its own to spare, so its media links go along as text."""
    text = "\n".join([rec.get("message") or ""] + list(rec.get("media") or []))
    return {"cid": f"sms:{rec['id']}", "subject": "", "audio": None,
            "kind": "sms", "caller_name": "", "caller": rec["contact"],
            "when": local_time(rec["date"]), "duration": "",
            "text": text.strip()}


def sms_rows(days, seen, cfg, dry):
    """poll_sms, telling the owner once when it starts failing: the mail
    copies are ignored, so a poll that stays broken is otherwise silence.
    What it missed is still relayed once it recovers, inside the lookback."""
    if not cfg["sms_numbers"]:
        return []
    try:
        rows = poll_sms(days, cfg["sms_numbers"])
    except Exception as e:
        print(f"{dt.datetime.now():%F %T} SMS poll failed: {e}", file=sys.stderr,
              flush=True)
        if SMS_FAILING not in seen and not dry:
            from wa_watcher_common import RELAY_PREFIX, send_reply
            send_reply(cfg["self_jid"], RELAY_PREFIX,
                       f"SMS polling is failing, texts are not being relayed: {e}")
            seen.add(SMS_FAILING)
            save_seen(seen)
        return []
    if SMS_FAILING in seen and not dry:
        seen.discard(SMS_FAILING)
        save_seen(seen)
    return rows


def local_time(raw):
    """Any of the ways voip.ms writes a time -> "Wed 14 Oct 2026 10:22" in
    LOCAL_TZ. A time with an offset (the SMS Date header) is converted; one
    without (voicemail, call, the API) is already local. Anything
    unrecognised is passed through as written."""
    raw = (raw or "").strip()
    t = None
    for f in ("%B %d, %Y at %I:%M:%S %p", "%m/%d/%y %H:%M:%S",
              "%Y-%m-%d %H:%M:%S"):
        try:
            t = dt.datetime.strptime(raw, f)
            break
        except ValueError:
            pass
    if t is None:
        try:
            t = email.utils.parsedate_to_datetime(raw)
        except (TypeError, ValueError, IndexError):
            return raw
    if t.tzinfo and LOCAL_TZ:
        t = t.astimezone(LOCAL_TZ)
    return f"{t:%a} {t.day} {t:%b %Y %H:%M}"


def parse(cid):
    """mail-show's rendered view -> the fields a router needs."""
    text = subprocess.run([str(MAIL / "bin" / "mail-show"), cid],
                          capture_output=True, text=True, check=True).stdout
    subject = re.search(r"^Subject:\s*(.*)$", text, re.M).group(1)
    body = text.split("--- part 1/", 1)[-1].split("\n", 1)[-1]
    body = body.split("\n--- part ", 1)[0].strip()
    msg = {"cid": cid, "subject": subject, "audio": None}
    sender = re.search(r"^From:\s*(.*)$", text, re.M)
    if sender and GARMIN_FROM in sender.group(1):
        msg.update(parse_garmin(sender.group(1), body))
        msg["when"] = local_time(
            re.search(r"^Date:\s*(.*)$", text, re.M).group(1))
        return msg
    m = re.search(r'from "([^"]*)" <([^>]*)>', subject)
    if subject.startswith(CALL_SUBJECT):
        msg.update(parse_call(body, subject))
    elif "voicemail" in subject.lower() and m:
        msg["kind"] = "voicemail"
        msg["caller_name"], msg["caller"] = m.group(1), m.group(2)
        when = re.search(r"on \w+, (.+?), duration: ([\d:]+)", body)
        msg["when"] = local_time(when.group(1)) if when else ""
        msg["duration"] = when.group(2) if when else ""
        tr = re.search(r"\nMessage:\n(.*)", body, re.S)
        msg["text"] = tr.group(1).strip() if tr else ""
        wav = re.search(r"^\s+([0-9a-f]{64})\s+\d+\s+audio/\S+", text, re.M)
        msg["audio"] = wav.group(1) if wav else None
    else:
        m = re.search(r"from number (\d+) to number (\d+)", subject)
        msg["kind"] = "sms"
        msg["caller_name"] = ""
        msg["caller"] = m.group(1) if m else ""
        msg["when"] = local_time(
            re.search(r"^Date:\s*(.*)$", text, re.M).group(1))
        msg["duration"] = ""
        msg["text"] = body
    return msg


def parse_garmin(sender, body):
    """A Garmin inReach mail -> the router's fields, with `text` already the
    line the family chat gets: the words, then the map link."""
    name = re.match(r'\s*"?(.*?)\s*\(via inReach\)', sender)
    name = name.group(1).strip() if name else ""
    words = body.split("View the location or send a reply", 1)[0].strip()
    if "messenger.garmin.com" in body and not words:
        words = "a photo or voice message was sent, it opens only in the Garmin Messenger app"
    link = INREACH_LINK.search(body)
    who = name if name and name != GARMIN_NO_NAME else ""
    out = f"{who} (inReach): {' '.join(words.split())}" if who else \
        f"inReach: {' '.join(words.split())}"
    if link:
        out += f"\nmap: https://{link.group(0)}"
    return {"kind": "inreach", "caller_name": name, "caller": "",
            "duration": "", "text": out}


def inreach_key(text):
    """The inreachlink id a relay carries, the one thing the SMS and the
    mail of the same message share; None if it has none."""
    m = INREACH_LINK.search(text or "")
    return "inreach:" + m.group(0).rsplit("/", 1)[-1].rstrip(").,") if m else None


# One row of the phrase table as mail-show flattens it: the cells run
# together ("12:32:1312 s1я иду..."), so the fixed-width clock and the
# " s" after the duration are what separate them. The speaker is one
# digit, which keys the "Speakers:" list above the table.
CALL_ROW = re.compile(r"^(\d\d:\d\d:\d\d)\s*(\d+)\s*s\s*(\d)\s*(.*)$")


def speaker_label(name, number, mine):
    """A label short enough to lead a line on a phone: "me" for the line
    the call came in on, else the caller id's first word, else the last
    four digits of the number."""
    if mine:
        return "me"
    word = (name or "").split()[0] if (name or "").split() else ""
    if word and not word.isdigit():
        return word.capitalize()
    digits = re.sub(r"\D", "", number or name or "")
    return f"…{digits[-4:]}" if digits else "?"


def parse_call(body, subject):
    """A voip.ms call transcription -> the router's fields, with `turns`
    as (label, words) pairs: consecutive phrases from one speaker joined,
    since voip.ms cuts a sentence at every pause and a phone screen should
    not spend a line, let alone a clock and a duration, on each piece."""
    m = re.search(r"from ([\d-]+) to ([\d-]+)", subject)
    caller, line = (m.group(1), m.group(2)) if m else ("", "")
    speakers = {}
    names = {}
    head = body.split("\nTranscription", 1)[0]
    for d, rest in re.findall(r"^(\d): (.*)$", head, re.M):
        nm = re.match(r'"([^"]*)"\s*<([^>]*)>', rest)
        name, num = (nm.group(1), nm.group(2)) if nm else ("", rest.strip())
        names[d] = (name, num)
        speakers[d] = speaker_label(name, num, same_number(num, line))
    turns = []
    for row in body.splitlines():
        r = CALL_ROW.match(row.strip())
        if not r or not r.group(4).strip():
            continue
        who = speakers.get(r.group(3), r.group(3))
        if turns and turns[-1][0] == who:
            turns[-1][1] += " " + r.group(4).strip()
        else:
            turns.append([who, r.group(4).strip()])
    other = next((v for v in names.values() if not same_number(v[1], line)),
                 ("", caller))
    when = re.search(r"^Date:\s*(.*)$", body, re.M)
    secs = re.search(r"^Duration:\s*(\d+)\s*s", body, re.M)
    return {
        "kind": "call",
        "caller_name": other[0],
        "caller": re.sub(r"\D", "", other[1] or caller),
        "when": local_time(when.group(1)) if when else "",
        "duration": (f"{int(secs.group(1)) // 60}:{int(secs.group(1)) % 60:02d}"
                     if secs else ""),
        "turns": [tuple(t) for t in turns],
        "text": "\n".join(f"{w}: {s}" for w, s in turns),
    }


def same_number(a, b):
    a, b = re.sub(r"\D", "", a)[-10:], re.sub(r"\D", "", b)[-10:]
    return bool(a) and a == b


INREACH_LINK = re.compile(r"inreachlink\.com/\S+")
INREACH_TAIL = re.compile(
    r"inreachlink\.com/\S+\s*(?:\(-?[\d.]+,\s*-?[\d.]*\)?)?\s*-?\s*"
    r"(?:[A-Z]{2,}(?: [A-Z]{2,})+(?=Group Message:|\s|$))?")
INREACH_NAME = re.compile(
    r"(?:- |^|\s)([A-Z]{2,}(?: [A-Z]{2,})+)(?=Group Message:|\s*$)")


def inreach_extract(text, from_gateway=False):
    """A Garmin inReach SMS -> the lines worth reading, or None if not one.

    The gateway sends "Group Message: <words> inreachlink.com/<id> (lat, lon)
    - NAME" and cuts long ones into SMS segments that are mailed separately,
    so one mail can hold the end of one message and the start of the next,
    with the sender's name glued to the following "Group Message:". The
    words are kept, the coordinates and the name tag become a heading and a
    map link. Media arrive only as a notice to open Garmin Messenger.
    """
    t = " ".join(text.split())
    if "messenger.garmin.com" in t:
        kind = "voice message" if "voice message" in t else "photo"
        return f"inReach: a {kind} was sent, it opens only in the Garmin Messenger app"
    if "inreachlink.com/" not in t and "Group Message:" not in t:
        return f"inReach: {t}" if from_gateway else None
    t = re.sub(r"^[\d.,\s-]*\)\s*-?\s*", "", t)
    link = INREACH_LINK.search(t)
    name = INREACH_NAME.search(t)
    body = INREACH_TAIL.sub(" / ", t)
    if name:
        body = body.replace(name.group(1), " ")
    body = body.replace(GARMIN_NO_NAME, " ")
    parts = [p.strip(" -/") for p in re.split(r"Group Message:| / ", body)]
    body = " / ".join(p for p in parts if p)
    out = (f"{name.group(1).title()} (inReach): {body}" if name
           else f"inReach: {body}")
    if link:
        out += f"\nmap: https://{link.group(0)}"
    return out


def caller_chat(msg, cfg):
    """The chat caller_chats names for this caller's number, or None."""
    return next((jid for n, jid in cfg["caller_chats"].items()
                 if same_number(msg["caller"], n)), None)


def family_caller(msg, cfg):
    """True if family_callers has this number, or a family_words word starts
    a word of the caller name or the message (Azat, Азата, Азату...).
    A family_callers number read out in the message counts too, since some
    of those callers ring from withheld or rotating numbers."""
    if any(same_number(msg["caller"], n) for n in cfg["family_callers"]):
        return True
    digits = re.sub(r"\D", "", msg["text"])
    if any(len(n) >= 7 and re.sub(r"\D", "", n)[-7:] in digits
           for n in cfg["family_callers"]):
        return True
    said = f'{msg["caller_name"]} {msg["text"]}'
    return any(re.search(r"\b" + re.escape(w), said, re.IGNORECASE)
               for w in cfg["family_words"])


def classify(msg, cfg):
    """-> (route, essential). Caller id first, then one model call."""
    if msg["kind"] == "inreach":
        return "inreach", msg["text"]
    if any(same_number(msg["caller"], n) for n in cfg["own_numbers"]):
        return "own", ""
    if caller_chat(msg, cfg):
        return "chat", ""
    if family_caller(msg, cfg):
        return "family", ""
    gateway = any(same_number(msg["caller"], n) for n in cfg["inreach_numbers"])
    extract = (inreach_extract(msg["text"], gateway)
               if msg["kind"] == "sms" else None)
    if extract:
        return "inreach", extract
    who = f'{msg["caller_name"]} {msg["caller"]}'.upper()
    if any(c.upper() in who for c in cfg["music_callers"]):
        return "music", ""
    people = ", ".join(cfg["care_people"]) or "(nobody configured)"
    kids = ", ".join(cfg["family_people"])
    family = (f'''- "family": any message that names or is about one of these people: {kids}. Medical, school, activity or anything else; this wins over "care" and "self". Not a bus or weather notice, which is "bulletin", and not a music school, which is "music".
''' if kids else "")
    prompt = f"""Sort one phone message into a route. Reply with one JSON object and nothing else: {{"reason": "<a few words>", "route": "...", "essential": "<only for bulletin, else empty>"}}.

Routes:
- "music": a music school or conservatory, or a child's school (teacher, office, principal) speaking about a child. Not an automated bus or weather notice.
- "bulletin": ONLY an automated or mass notice from a school board, school or student transportation service saying school buses are cancelled or delayed, or schools are closed for weather. Put in "essential" the one or two sentences a parent needs (what is cancelled or closed, which day, which area or route), in plain words, with no commentary. Personal messages, travel updates, satellite or tracker messages, and anything not about school buses or school closures are never "bulletin".
{family}- "care": medical or care business clearly about one of these people: {people}. Appointments, results, prescriptions, clinics, pharmacies, therapists, home care. Only if the message names or plainly concerns one of them; a clinic call that does not say whose it is, or that names someone else, is not "care".
- "self": anything else, or when unsure.

Caller: {msg["caller_name"]} <{msg["caller"]}>
Kind: {msg["kind"]}
Text (machine transcript, may be garbled):
{msg["text"][:4000]}
"""
    try:
        out = subprocess.run(
            ["claude", "-p", "--model", "sonnet", "--tools", "",
             "--no-session-persistence", "--output-format", "text"],
            input=prompt, capture_output=True, text=True, timeout=120,
            cwd=tempfile.gettempdir()).stdout
        data = json.loads(re.search(r"\{.*\}", out, re.S).group(0))
        route = data.get("route")
        if route in ("music", "bulletin", "care", "self") or (
                route == "family" and kids):
            return route, (data.get("essential") or "").strip()
    except Exception as e:
        print(f"classify {msg['cid'][:12]}: {e!r}", file=sys.stderr)
    return "self", ""


def fmt_number(n):
    d = re.sub(r"\D", "", n)[-10:]
    return f"{d[:3]}-{d[3:6]}-{d[6:]}" if len(d) == 10 else n


def to_voice_note(sha):
    """WAV blob -> .ogg/opus file the bridge sends as a voice note."""
    from lib.blobs import read_attachment
    data = read_attachment(sha)
    if not data:
        return None
    d = Path(tempfile.mkdtemp(prefix="voipmail-"))
    wav, ogg = d / "in.wav", d / "voicemail.ogg"
    wav.write_bytes(data)
    code = (
        "import av,sys\n"
        "i=av.open(sys.argv[1]);o=av.open(sys.argv[2],'w',format='ogg')\n"
        "s=o.add_stream('libopus',rate=48000);s.layout='mono'\n"
        "r=av.AudioResampler(format='s16',layout='mono',rate=48000)\n"
        "for f in i.decode(audio=0):\n"
        " for g in r.resample(f):\n"
        "  for p in s.encode(g):o.mux(p)\n"
        "for g in r.resample(None):\n"
        " for p in s.encode(g):o.mux(p)\n"
        "for p in s.encode(None):o.mux(p)\n"
        "o.close()\n")
    subprocess.run([str(WHISPER_PY), "-I", "-c", code, str(wav), str(ogg)],
                   check=True, capture_output=True, timeout=120)
    wav.unlink()
    return ogg


def render(msg, route, essential):
    if route == "inreach":
        return essential
    if route == "bulletin" and essential:
        return f"{essential}\n({msg['caller_name'] or fmt_number(msg['caller'])}, {msg['when']})"
    label = {"sms": "SMS", "call": "call"}.get(msg["kind"], "voicemail")
    who = msg["caller_name"]
    num = fmt_number(msg["caller"])
    head = f"{label} from {who} {num}" if who and who != msg["caller"] else f"{label} from {num}"
    meta = ", ".join(x for x in (msg["when"], msg["duration"]) if x)
    if msg.get("turns"):
        # A label per speaker turn and nothing else on the line: no
        # columns, so nothing to break when the phone wraps it.
        words = "\n".join(f"> *{w}:* {s}" for w, s in msg["turns"])
    elif msg["kind"] == "sms":
        words = msg["text"]
    else:
        # The service's transcript, not words anyone typed: quoted, so the
        # client draws it as a quote block (see quote_lines).
        words = quote_lines(msg["text"])
    # No words, no body: the watchers take a relay with no quoted line as
    # one whose recording still needs whispering (relay_untranscribed).
    return f"{head}\n{meta}\n\n{words}" if words else f"{head}\n{meta}"


def deliver(msg, route, essential, cfg, dry):
    jid = {"own": cfg["self_jid"], "self": cfg["self_jid"],
           "music": cfg["family_jid"], "bulletin": cfg["family_jid"],
           "inreach": cfg["family_jid"], "family": cfg["family_jid"],
           "care": cfg.get("care_jid") or cfg["self_jid"],
           "chat": caller_chat(msg, cfg)}[route]
    text = render(msg, route, essential)
    with_audio = route not in ("bulletin", "inreach") and msg["audio"]
    if dry:
        print(f"--- {msg['cid'][:12]} -> {route} {jid}{' +audio' if with_audio else ''}\n{text}\n")
        return
    from wa_watcher_common import RELAY_PREFIX, send_reply
    sent = send_reply(jid, RELAY_PREFIX, text)
    if with_audio:
        ogg = to_voice_note(msg["audio"])
        if ogg:
            # Quoting the text: it sits under its transcript in the chat, and
            # the quote is how the watchers know the recording is a relay.
            send_reply(jid, "", "", media_path=str(ogg),
                       reply_to_message_id=sent.get("message_id"))
            ogg.unlink()
            ogg.parent.rmdir()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--seed", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--days", type=int, default=LOOKBACK_DAYS)
    ap.add_argument("--cid", help="route this one message, seen or not")
    a = ap.parse_args()
    cfg = load_config()
    seen = load_seen()
    if a.seed:
        save_seen(seen | {r["cid"] for r in list_mail(3650)}
                  | {r["cid"] for r in poll_sms(a.days, cfg["sms_numbers"])})
        print(f"seeded {len(load_seen())} as seen")
        return
    rows = ([{"cid": a.cid}] if a.cid else
            list_mail(a.days, cfg["sms_numbers"])
            + sms_rows(a.days, seen, cfg, a.dry_run))
    for r in rows:
        if r["cid"] in seen and not a.cid:
            continue
        msg = r.get("msg") or parse(r["cid"])
        route, essential = classify(msg, cfg)
        # The same inReach message can come as an SMS and as a mail: the
        # first to arrive is relayed, the other only marked seen.
        key = inreach_key(essential) if route == "inreach" else None
        dup = key in seen and not a.cid
        print(f"{dt.datetime.now():%F %T} {msg['cid'][:12]} {msg['kind']} "
              f"{msg['caller']} -> {route}{' (already relayed)' if dup else ''}",
              flush=True)
        if not dup:
            deliver(msg, route, essential, cfg, a.dry_run)
        if not a.dry_run and not a.cid:
            seen.add(r["cid"])
            if key:
                seen.add(key)
            save_seen(seen)


if __name__ == "__main__":
    main()
