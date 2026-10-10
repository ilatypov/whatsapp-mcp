#!/usr/bin/env python3
"""Route voip.ms voicemail and SMS mail from the local mail store to WhatsApp.

voip.ms mails each voicemail with the recording attached as a WAV and its own
speech-to-text in the body, and mails each SMS to the DID as a short text.
mail-sync pulls both into ~/mail; this reads what arrived since the last run
and posts it to the chat it belongs in:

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
  self     everything else: transcript + audio to the self-chat

The first two are decided by caller id where the config names it; the rest
by one tool-less model call, which falls back to "self" on any doubt or
failure, so a misread costs a message in the user's own chat rather than a
private one in somebody else's.

Who is who lives outside the repo, in ~/.config/voipmail/routes.json:

  {"care_jid": "...@lid", "care_people": ["..."],
   "family_people": ["the children"],
   "own_numbers": ["2265550100"], "music_callers": ["CONSERVATORY", "519..."],
   "inreach_numbers": ["the Garmin gateway number the texts come from"]}

The self and family chats come from WHATSAPP_DIRECT_CHAT_JID and
WHATSAPP_FAMILY_CHAT_JID, the same .env the watchers read.

  voipmail_router.py            route what is new
  voipmail_router.py --seed     mark everything already stored as seen
  voipmail_router.py --dry-run  print the routing, send nothing
"""

import argparse
import datetime as dt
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

CONFIG = Path.home() / ".config" / "voipmail" / "routes.json"
STATE = Path.home() / ".local" / "state" / "voipmail" / "seen.json"
WHISPER_PY = HERE / ".whisper-venv" / "bin" / "python"
FROM_RE = r"noreply@voipinterface\.net|sms@voip\.ms"
LOOKBACK_DAYS = 14


def load_config():
    cfg = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
    cfg.setdefault("self_jid", os.environ.get("WHATSAPP_DIRECT_CHAT_JID"))
    cfg.setdefault("family_jid", os.environ.get("WHATSAPP_FAMILY_CHAT_JID"))
    for k in ("own_numbers", "music_callers", "care_people", "family_people",
              "inreach_numbers"):
        cfg.setdefault(k, [])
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


def list_mail(days):
    since = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    out = subprocess.run(
        [str(MAIL / "bin" / "mail-search"), "--from", FROM_RE, "--since", since,
         "--headers-only", "--format", "tsv", "--limit", "1000"],
        capture_output=True, text=True, check=True).stdout
    rows = []
    for line in out.splitlines():
        f = line.split("\t")
        if len(f) >= 4 and re.fullmatch(r"[0-9a-f]{64}", f[0]):
            rows.append({"cid": f[0], "date": f[1], "from": f[2], "subject": f[3]})
    rows.sort(key=lambda r: r["date"])
    return rows


def parse(cid):
    """mail-show's rendered view -> the fields a router needs."""
    text = subprocess.run([str(MAIL / "bin" / "mail-show"), cid],
                          capture_output=True, text=True, check=True).stdout
    subject = re.search(r"^Subject:\s*(.*)$", text, re.M).group(1)
    body = text.split("--- part 1/", 1)[-1].split("\n", 1)[-1]
    body = body.split("\n--- part ", 1)[0].strip()
    msg = {"cid": cid, "subject": subject, "audio": None}
    m = re.search(r'from "([^"]*)" <([^>]*)>', subject)
    if "voicemail" in subject.lower() and m:
        msg["kind"] = "voicemail"
        msg["caller_name"], msg["caller"] = m.group(1), m.group(2)
        when = re.search(r"on \w+, (.+?), duration: ([\d:]+)", body)
        msg["when"] = when.group(1) if when else ""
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
        msg["when"] = re.search(r"^Date:\s*(.*)$", text, re.M).group(1)
        msg["duration"] = ""
        msg["text"] = body
    return msg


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
    parts = [p.strip(" -/") for p in re.split(r"Group Message:| / ", body)]
    body = " / ".join(p for p in parts if p)
    who = name.group(1).title() if name else "inReach"
    out = f"{who} (inReach): {body}"
    if link:
        out += f"\nmap: https://{link.group(0)}"
    return out


def classify(msg, cfg):
    """-> (route, essential). Caller id first, then one model call."""
    if any(same_number(msg["caller"], n) for n in cfg["own_numbers"]):
        return "own", ""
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
    label = "SMS" if msg["kind"] == "sms" else "voicemail"
    who = msg["caller_name"]
    num = fmt_number(msg["caller"])
    head = f"{label} from {who} {num}" if who and who != msg["caller"] else f"{label} from {num}"
    meta = ", ".join(x for x in (msg["when"], msg["duration"]) if x)
    return f"{head}\n{meta}\n\n{msg['text'] or '(no transcription)'}"


def deliver(msg, route, essential, cfg, dry):
    jid = {"own": cfg["self_jid"], "self": cfg["self_jid"],
           "music": cfg["family_jid"], "bulletin": cfg["family_jid"],
           "inreach": cfg["family_jid"], "family": cfg["family_jid"],
           "care": cfg.get("care_jid") or cfg["self_jid"]}[route]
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
    rows = [{"cid": a.cid}] if a.cid else list_mail(a.days)
    if a.seed:
        save_seen(seen | {r["cid"] for r in list_mail(3650)})
        print(f"seeded {len(load_seen())} as seen")
        return
    for r in rows:
        if r["cid"] in seen and not a.cid:
            continue
        msg = parse(r["cid"])
        route, essential = classify(msg, cfg)
        print(f"{dt.datetime.now():%F %T} {msg['cid'][:12]} {msg['kind']} "
              f"{msg['caller']} -> {route}", flush=True)
        deliver(msg, route, essential, cfg, a.dry_run)
        if not a.dry_run and not a.cid:
            seen.add(r["cid"])
            save_seen(seen)


if __name__ == "__main__":
    main()
