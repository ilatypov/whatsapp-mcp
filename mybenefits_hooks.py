#!/usr/bin/env python3
"""MyBenefits hooks: what happens in one person's MyBenefits account, said in
their WhatsApp chat, and the two monthly questions put to them there.

Run by mybenefits-hooks.timer every 15 minutes (`mybenefits_hooks.py run`).
The person is whoever holds the "mybenefits" grant in the roster (the one
whose account ~/.config/kr/env signs in as), their chat is that person's own
DM row, and their mailbox is that row's "mailbox:<acct>" grant -- so nothing
personal is written here.

What triggers what:

  * Mail. Each run searches their shared mailbox on the server, cheaply, for
    MyBenefits notification mail ("MyBenefits – New message available", "New
    letter available") newer than the last one seen. A new one triggers a
    MyBenefits read. Without one, the account is read at most once a day
    (BLIND_EVERY), since a read can mean a fresh sign-in with an emailed code.
  * A turn's read. bin/chat-benefits leaves a line in TURN_READS for every
    read a friend turn makes; the next run reads too (the turn has just
    refreshed the session, so this costs no sign-in) and takes what the turn
    read -- its messages, its letters -- as already seen, since the turn has
    just told the person about them.
  * A read. Messages from staff, letters, document requests and application
    decisions are diffed against the seen set in STATE; each new one becomes
    one short message in their chat, written in plain words by a summarising
    call (never quoting the document) and put into the chat's own language
    and voice by `wadraft say` (its composing pass, not --raw: the summary is
    in English and has to land in theirs). Nothing is posted outside the day
    (DAY_HOURS); it waits for the morning.
  * The month. From the 1st (REMIND_DAY) they are asked, once, whether to
    send their GigHound paystubs of the last 30 days from the shared Gmail to
    MyBenefits; on the 7th (SECOND_DAY), once more, only if MyBenefits still
    shows the month unreported. The assumption behind the offer, stated here
    and never to them: GigHound is all of their income. Whenever MyBenefits
    has a declaration waiting (the "were you outside Ontario?" question) they
    are asked whether they were away and to write "No" if not; the two go as
    one message when they fall due together. These go --raw: they are fixed
    one-line questions the owner worded, and a rewrite could only add to them.

How the answers act: each question is a chat_outbox record (ask) bound to the
draft that carries it, so it is shown when that draft reaches them. A later
turn takes their yes, or their "No", with `chat-benefits confirm <id>`; for
the paystubs the watcher then gathers the stubs (prepare_income) and, if the
set is good, the message "Gig work income for <Month YYYY>" / "Attached." goes
with the stubs filed as Income Information right after the reply. Other
income, no stubs in the window, stubs that overlap a month already reported,
or stubs spanning two months: nothing goes, they are told in one line and
the owner is told why.

State lives in STATE (default ~/.local/state/mybenefits-hooks/state.json),
one JSON file under a lock; LOG beside it is one line per thing done.
"""

import argparse
import calendar
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_DIR))
import chat_outbox  # noqa: E402

STATE_DIR = Path(os.path.expanduser(os.environ.get("MYB_HOOKS_DIR")
                                    or "~/.local/state/mybenefits-hooks"))


def state_path():
    return Path(os.environ.get("MYB_HOOKS_STATE") or STATE_DIR / "state.json")


def turn_reads_path():
    return Path(os.environ.get("MYB_HOOKS_TURN_READS") or STATE_DIR / "turn-reads.jsonl")


def log_path():
    return Path(os.environ.get("MYB_HOOKS_LOG") or STATE_DIR / "hooks.log")


MAIL_ROOT = Path(os.path.expanduser(os.environ.get("MAIL_ROOT") or "~/mail"))
WADRAFT = PROJECT_DIR / "bin" / "wadraft"

# The notification mail, as it arrives in these boxes.
NOTIFY_QUERY = "from:mybenefits@ontario.ca newer_than:3d"
# GigHound's paystub mail: one PDF per job, the job number and work date in
# its file name ("GigHound Pay Stub - Job 189578 - <name> - October 15,
# 2026.pdf").
PAYSTUB_QUERY = 'from:pay@gighound.com subject:"Pay Stub" newer_than:32d'
PAYSTUB_DAYS = 30

BLIND_EVERY = timedelta(hours=23)
# A reminder needs a fresh look at whether the month is reported.
REMINDER_FRESH = timedelta(hours=6)
REMIND_DAY = 1
SECOND_DAY = 7      # three days before the 10th, when the month is due
DAY_HOURS = (9, 20)
LOCAL_TZ = "America/Toronto"
SUMMARY_TRIES = 3

INCOME_SUBJECT = "Gig work income for {month} {year}"
INCOME_BODY = "Attached."

# What a turn's read covers, by chat-benefits subcommand.
ABSORBS = {"messages": "message", "thread": "message", "letters": "letter",
           "letter": "letter", "applications": "application"}

MONTHS_IN = {
    "ru": ["январе", "феврале", "марте", "апреле", "мае", "июне", "июле",
           "августе", "сентябре", "октябре", "ноябре", "декабре"],
    "uk": ["січні", "лютому", "березні", "квітні", "травні", "червні", "липні",
           "серпні", "вересні", "жовтні", "листопаді", "грудні"],
    "en": list(calendar.month_name)[1:],
}
QUESTIONS = {
    "ru": {"absence": "Вы были за пределами Онтарио в {month}? Если нет, просто напишите «Нет».",
           "income": "Отправить в MyBenefits ваши квитанции GigHound за последние 30 дней "
                     "из общей почты Gmail? Если да, напишите «Да».",
           "no_stubs": "Квитанций GigHound за последние 30 дней не нашлось, поэтому ничего не отправлено.",
           "held": "Ничего не отправлено: квитанции нужно сначала проверить, я передал это Ильгизу."},
    "uk": {"absence": "Ви були за межами Онтаріо у {month}? Якщо ні, просто напишіть «Ні».",
           "income": "Надіслати в MyBenefits ваші квитанції GigHound за останні 30 днів "
                     "зі спільної пошти Gmail? Якщо так, напишіть «Так».",
           "no_stubs": "Квитанцій GigHound за останні 30 днів не знайшлося, тож нічого не надіслано.",
           "held": "Нічого не надіслано: квитанції треба спершу перевірити, я передав це Ільгізу."},
    "en": {"absence": "Were you outside Ontario in {month}? If not, just write \"No\".",
           "income": "Shall I send your GigHound paystubs from the last 30 days, from your "
                     "shared Gmail, to MyBenefits? If so, write \"Yes\".",
           "no_stubs": "No GigHound paystubs from the last 30 days were found, so nothing was sent.",
           "held": "Nothing was sent: the paystubs need checking first, and I have passed that on."},
}

SUMMARY_PROMPT = """You are writing a short note to {person} about something new in their MyBenefits (Ontario Works) account. The owner who helps them will send it in their chat, in their own language, so write it in plain English.

Write one to three short, plain sentences: what this is about, and what, if anything, {person} needs to do and by when. If nothing is needed, say so. Do not quote the item, do not copy its wording, do not name staff (say "your caseworker"), and leave out case numbers and other people's details. No greeting, no sign-off.

The new item:
\"\"\"
{item}
\"\"\"

Output ONLY the note."""


class Refused(chat_outbox.Refused):
    """An income submission that must not go; `line` is what the person is
    told, the message what the owner is."""

    def __init__(self, why, line="held"):
        super().__init__(why)
        self.line = line


# --- state -------------------------------------------------------------------

def _empty():
    return {"seeded": False, "mail_uid": 0, "last_read": None, "turn_read_at": None,
            "seen": {}, "pending_posts": [], "asked": {}, "declare_asked": None,
            "reported_months": [], "reported_jobs": [], "reported_dates": [],
            "context": {}}


@contextmanager
def locked_state(path=None):
    path = Path(path or state_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            state = dict(_empty(), **json.loads(path.read_text()))
        except (OSError, ValueError):
            state = _empty()
        yield state
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)


def load_state(path=None):
    try:
        return dict(_empty(), **json.loads(Path(path or state_path()).read_text()))
    except (OSError, ValueError):
        return _empty()


def log(line):
    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {line}\n")


def _iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse(ts):
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def local(now):
    from zoneinfo import ZoneInfo
    return now.astimezone(ZoneInfo(LOCAL_TZ))


# --- whose account -----------------------------------------------------------

def target(roster):
    """(chat, mailbox account) of the person holding the mybenefits grant:
    their own DM row, else the first row granted. None when nobody is."""
    rows = [c for c in roster.chats.values() if "mybenefits" in (c.grants or [])]
    if not rows:
        return None
    dms = set()
    for person in getattr(roster, "people", {}).values():
        if getattr(person, "dm", ""):
            dms.add(person.dm)
    rows.sort(key=lambda c: (c.jid not in dms, c.label))
    chat = rows[0]
    accts = [g.split(":", 1)[1] for g in chat.grants if g.startswith("mailbox:")]
    return chat, (accts[0] if accts else None)


def watch_of(chat):
    import chat_brief
    return chat_brief.key_for(chat.jid, chat.person)


def chat_lang(chat):
    lang = (getattr(chat, "lang", "") or "").lower()
    return lang if lang in QUESTIONS else "en"


# --- the mailbox ---------------------------------------------------------------

def mail_search(acct, query, limit=50):
    """[(uid, date header, from, subject)] for a server-side search."""
    out = subprocess.run([str(MAIL_ROOT / "bin" / "mail-search"), "--remote", acct,
                          "--format", "tsv", "--limit", str(limit), "--", query],
                         capture_output=True, text=True, timeout=120)
    rows = []
    for line in (out.stdout or "").splitlines():
        parts = line.split("\t")
        m = re.fullmatch(re.escape(acct) + r":(\d+)", parts[0]) if parts else None
        if m and len(parts) >= 4:
            rows.append((int(m.group(1)), parts[1], parts[2], parts[3]))
    return rows


def mail_fetch(acct, uid):
    sys.path.insert(0, str(MAIL_ROOT))
    from lib import remote
    msg, _path = remote.fetch_message(acct, uid)
    return msg


def new_notifications(state, acct, search=mail_search):
    """UIDs of notification mail newer than the last seen."""
    rows = search(acct, NOTIFY_QUERY)
    return sorted(uid for uid, *_ in rows if uid > int(state.get("mail_uid") or 0))


# --- MyBenefits ----------------------------------------------------------------

def mybenefits_script():
    return chat_outbox.mybenefits_script()


def snapshot():
    out = subprocess.run([sys.executable, mybenefits_script(), "snapshot"],
                         capture_output=True, text=True, timeout=300)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout or "no output").strip()[-300:])
    return json.loads(out.stdout)


def letter_text(letter_id):
    """A letter's text, from its PDF; empty when it cannot be had."""
    with tempfile.TemporaryDirectory() as tmp:
        pdf = os.path.join(tmp, "letter.pdf")
        r = subprocess.run([sys.executable, mybenefits_script(), "letter", letter_id,
                            "-o", pdf], capture_output=True, text=True, timeout=180)
        if r.returncode != 0:
            return ""
        t = subprocess.run(["pdftotext", "-layout", pdf, "-"], capture_output=True,
                           text=True, timeout=60)
        return (t.stdout or "")[:6000]


def is_client(msg):
    return msg.get("sender") == "client" or (
        msg.get("from") and str(msg.get("from")) == str(msg.get("attr3")))


def items(snap):
    """Everything in a snapshot that could be news, as {key: item}."""
    out = {}
    for msg in snap.get("messages") or []:
        if is_client(msg):
            continue
        out[f"message:{msg.get('id')}"] = {
            "kind": "message", "id": msg.get("id"),
            "text": f"A message from {msg.get('sender') or 'staff'} in the MyBenefits "
                    f"message centre, subject \"{msg.get('subject') or ''}\""
                    + (f", with {len(msg.get('attachments') or [])} attached file(s)"
                       if msg.get("attachments") else "")
                    + f":\n{msg.get('text') or ''}"}
    for x in snap.get("letters") or []:
        out[f"letter:{x.get('id')}"] = {
            "kind": "letter", "id": x.get("id"),
            "text": f"A new letter in MyBenefits, dated {x.get('date')} ({x.get('subject')})."}
    for mem in snap.get("documents") or []:
        for req in mem.get("eidRequests") or []:
            if req.get("status") in ("RQST0001", "RQST0002"):
                ref = req.get("sadaReferenceCode") or req.get("intakeSequenceId")
                out[f"document:{ref}:{req.get('status')}"] = {
                    "kind": "document", "id": ref,
                    "text": "MyBenefits asks for a document to be uploaded"
                            + (f", due {req.get('dueDate') or mem.get('dueDate')}"
                               if req.get("dueDate") or mem.get("dueDate") else "") + "."}
    for a in snap.get("applications") or []:
        d = a.get("decisionMade") or {}
        if d.get("date"):
            out[f"application:{a.get('applicationNumber')}:{d.get('decisionMadeStatus')}"] = {
                "kind": "application", "id": a.get("applicationNumber"),
                "text": f"A decision on the {a.get('applicationType')} application, "
                        f"dated {d.get('date')}: "
                        + {"PS19001": "pending", "PS19002": "withdrawn",
                           "PS19003": "approved", "PS19004": "not approved"}.get(
                               d.get("decisionMadeStatus"), str(d.get("decisionMadeStatus")))}
    return out


MONTH_RE = "|".join(calendar.month_name[1:])
STUB_DATE_RE = re.compile(rf"({MONTH_RE}) (\d{{1,2}}), (\d{{4}})")
ISO_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
JOB_RE = re.compile(r"Job (\d+)")
SUBJECT_MONTH_RE = re.compile(rf"Gig work income for ({MONTH_RE}) (\d{{4}})", re.I)


def stub_date(name):
    m = STUB_DATE_RE.search(name or "")
    if m:
        return date(int(m.group(3)), list(calendar.month_name).index(m.group(1)), int(m.group(2)))
    m = ISO_DATE_RE.search(name or "")
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


def month_key(d):
    return f"{d.year:04d}-{d.month:02d}"


def reported(snap):
    """(months, job numbers, dates) already reported as income through the
    message centre. A month counts when a message is titled for it, or when
    paystubs dated in it went in after it ended."""
    months, jobs, dates = set(), set(), set()
    for msg in snap.get("messages") or []:
        if not is_client(msg):
            continue
        m = SUBJECT_MONTH_RE.search(msg.get("subject") or "")
        if m:
            months.add(f"{m.group(2)}-{list(calendar.month_name).index(m.group(1).title()):02d}")
        sent = (_parse(msg.get("created")) or datetime.now(timezone.utc)).date()
        for a in msg.get("attachments") or []:
            if a.get("documentType") != "Income Information":
                continue
            name = (a.get("id") or {}).get("fileName") or ""
            j = JOB_RE.search(name)
            if j:
                jobs.add(j.group(1))
            d = stub_date(name)
            if d:
                dates.add(d.isoformat())
                if (sent.year, sent.month) > (d.year, d.month):
                    months.add(month_key(d))
    return months, jobs, dates


def previous_month(today):
    first = today.replace(day=1)
    return (first - timedelta(days=1)).replace(day=1)


# --- the paystubs --------------------------------------------------------------

def clock():
    return datetime.now(timezone.utc)


def find_paystubs(acct, now, search=None, fetch=None):
    """GigHound paystub PDFs mailed within the last PAYSTUB_DAYS days:
    [{uid, mailed, job, work_date, name, data}], oldest work first."""
    from email.utils import parsedate_to_datetime
    search, fetch = search or mail_search, fetch or mail_fetch
    floor = now - timedelta(days=PAYSTUB_DAYS)
    stubs = []
    for uid, when, _frm, _subject in search(acct, PAYSTUB_QUERY):
        try:
            mailed = parsedate_to_datetime(when)
        except (TypeError, ValueError):
            continue
        if mailed.tzinfo is None:
            mailed = mailed.replace(tzinfo=timezone.utc)
        if mailed < floor or mailed > now:
            continue
        msg = fetch(acct, uid)
        for part in msg.iter_attachments():
            name = part.get_filename() or ""
            if part.get_content_type() != "application/pdf" and not name.lower().endswith(".pdf"):
                continue
            data = part.get_payload(decode=True) or b""
            if not data.startswith(b"%PDF"):
                continue
            j = JOB_RE.search(name)
            stubs.append({"uid": uid, "mailed": mailed.isoformat(), "name": name,
                          "job": j.group(1) if j else "",
                          "work_date": (stub_date(name) or mailed.date()).isoformat(),
                          "data": data})
    stubs.sort(key=lambda s: (s["work_date"], s["job"]))
    return stubs


def merge_pdfs(paths, out):
    subprocess.run(["qpdf", "--empty", "--pages", *paths, "--", out], check=True,
                   capture_output=True, timeout=120)
    return out


def prepare_income(record, acct, state, now=None, search=None, fetch=None,
                   outbox_path=None):
    """On their yes: gather the paystubs and fix the message, or raise
    Refused. Returns the fields to store on the record."""
    import chat_outbox as ob
    now = now or clock()
    if not acct:
        raise Refused("the chat has no mailbox to take the paystubs from")
    this_month = month_key(local(now).date())
    stubs = [s for s in find_paystubs(acct, now, search, fetch)
             if s["work_date"][:7] != this_month]
    if not stubs:
        raise Refused("no GigHound paystubs mailed in the last 30 days (outside this month)",
                      "no_stubs")
    months = sorted({s["work_date"][:7] for s in stubs})
    done = set(state.get("reported_months") or [])
    jobs = set(state.get("reported_jobs") or [])
    dates = set(state.get("reported_dates") or [])
    clash = [s for s in stubs if s["work_date"][:7] in done
             or (s["job"] and s["job"] in jobs)
             or (not s["job"] and s["work_date"] in dates)]
    if clash:
        raise Refused("the 30-day window overlaps income already reported: "
                      + ", ".join(f"{s['work_date']} job {s['job'] or '?'}" for s in clash))
    if len(months) > 1:
        raise Refused(f"the paystubs span {' and '.join(months)}, and one message "
                      f"is titled for one month")
    year, mon = map(int, months[0].split("-"))
    dest = ob.files_dir(outbox_path) / record["id"]
    dest.mkdir(parents=True, exist_ok=True)
    paths = []
    for s in stubs:
        p = dest / (re.sub(r"[^\w .,()-]+", "_", s["name"]) or f"paystub-{s['job']}.pdf")
        p.write_bytes(s["data"])
        paths.append(str(p))
    merged = False
    # The upload form takes ten files a message; past that they go as one,
    # in the order of the work dates.
    if len(paths) > 10:
        out = dest / f"GigHound pay stubs {calendar.month_name[mon]} {year}.pdf"
        merge_pdfs(paths, str(out))
        paths, merged = [str(out)], True
    for p in paths:
        if os.path.getsize(p) > 10 * 1024 * 1024:
            raise Refused(f"{os.path.basename(p)} is over MyBenefits' 10MB limit")
    if sum(os.path.getsize(p) for p in paths) > 30 * 1024 * 1024:
        raise Refused("the paystubs come to more than MyBenefits' 30MB a message")
    return {"subject": INCOME_SUBJECT.format(month=calendar.month_name[mon], year=year),
            "body": INCOME_BODY, "attachments": paths, "month": months[0],
            "merged": merged, "stubs": [{k: s[k] for k in ("uid", "job", "work_date", "name")}
                                        for s in stubs]}


def take_answer(record, chat, path=None, **kw):
    """The watcher's step after a confirm of an asked record: for the
    paystubs, gather them and store them on the record. Returns the record,
    or raises Refused (the record then dropped)."""
    if record.get("kind") != chat_outbox.MYB_INCOME:
        return record
    acct = next((g.split(":", 1)[1] for g in chat.grants if g.startswith("mailbox:")), None)
    try:
        fields = prepare_income(record, acct, load_state(), outbox_path=path, **kw)
    except Refused as e:
        chat_outbox._update(path, lambda r: r.get("id") == record["id"],
                            status=chat_outbox.DROPPED, drop_reason=str(e))
        chat_outbox.log_event(record, "held", str(e), path)
        raise
    [record] = chat_outbox._update(path, lambda r: r.get("id") == record["id"],
                                   **fields) or [dict(record, **fields)]
    chat_outbox.log_event(record, "prepared", f"{len(fields['attachments'])} file(s) "
                          f"for {fields['month']}", path)
    return record


def answer_line(key, lang):
    """The one line the person is told when the paystubs are held."""
    Q = QUESTIONS.get((lang or "en")[:2], QUESTIONS["en"])
    return Q.get(key) or Q["held"]


# --- saying it in the chat -----------------------------------------------------

def summarise(person, item_text):
    """A plain English note about one item, or None if the call failed."""
    import friend_ai_watcher as fw
    prompt = SUMMARY_PROMPT.format(person=person or "them", item=item_text[:7000])
    try:
        r = subprocess.run(fw.sandbox_cmd(["claude", "-p", "--model", fw.CLAUDE_MODEL,
                                           "--allowedTools", "",
                                           "--disallowedTools", fw.DISALLOWED_TOOLS,
                                           "--output-format", "json"]),
                           input=prompt, capture_output=True, text=True, timeout=300)
        payload = json.loads(r.stdout)
    except (subprocess.TimeoutExpired, ValueError):
        return None
    if r.returncode != 0 or payload.get("is_error"):
        return None
    text = (payload.get("result") or "").strip()
    return text or None


# What `wadraft say` prints: "Queued d12 for X" with --draft, "Sent to X as
# ... -- d12." without (followed, maybe, by drafts still waiting there).
QUEUED_RE = re.compile(r"^Queued (d\d+) for ", re.M)
SENT_RE = re.compile(r"^Sent to .* -- (d\d+)\.$", re.M)


def say(chat, text, raw, run=subprocess.run):
    """Queue `text` in the chat the way its mode wants: `wadraft say` (which
    sends through the queue on autopilot) or `wadraft say --draft` in a draft
    chat. Returns (draft id, went out now)."""
    auto = bool(chat.may_autopilot)
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        f.write(text)
        note = f.name
    try:
        cmd = [sys.executable, str(WADRAFT), "say", chat.jid, "--file", note]
        if raw:
            cmd.append("--raw")
        if not auto:
            cmd.append("--draft")
        r = run(cmd, capture_output=True, text=True, timeout=900)
    finally:
        os.unlink(note)
    out = (r.stdout or "") + (r.stderr or "")
    m = (SENT_RE if auto else QUEUED_RE).search(r.stdout or "")
    if r.returncode != 0 or not m:
        raise RuntimeError(out.strip()[-300:] or "wadraft said nothing")
    return m.group(1), auto


# --- one run -------------------------------------------------------------------

def turn_reads(since):
    """[(ts, subcommand)] chat-benefits logged after `since`."""
    out = []
    try:
        lines = turn_reads_path().read_text().splitlines()
    except OSError:
        return out
    floor = _parse(since) if since else None
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        ts = _parse(row.get("ts"))
        if ts and (not floor or ts > floor):
            out.append((ts, row.get("cmd") or ""))
    return out


def daytime(now):
    h = local(now).hour
    return DAY_HOURS[0] <= h < DAY_HOURS[1]


def answered(outbox_path=None):
    """(months, declaration periods) their yes has already released, sent or
    on its way -- so a reminder does not wait for the next read to know."""
    months, periods = set(), set()
    for r in chat_outbox.load(outbox_path):
        if r.get("status") not in (chat_outbox.CONFIRMED, chat_outbox.SENT):
            continue
        if r.get("kind") == chat_outbox.MYB_INCOME:
            months.update(x for x in (r.get("month"), r.get("asked_month")) if x)
        elif r.get("kind") == chat_outbox.MYB_DECLARE and r.get("period_start"):
            periods.add(r["period_start"])
    return months, periods


def due_questions(state, snap_ctx, today, now, outbox_path=None):
    """What to ask now: {"absence": {startDate, endDate}, "income": "YYYY-MM"}."""
    due = {}
    ctx = snap_ctx or {}
    done_months, done_periods = answered(outbox_path)
    if (ctx.get("attestationInd") and ctx.get("startDate")
            and ctx["startDate"] not in done_periods):
        period = ctx["startDate"]
        asked = state.get("declare_asked") or {}
        if asked.get("period") != period:
            due["absence"] = {"startDate": ctx["startDate"], "endDate": ctx.get("endDate")}
        elif (today.day >= SECOND_DAY and not asked.get("again")
              and _parse(asked.get("at")) and now - _parse(asked["at"]) > timedelta(days=3)):
            due["absence"] = {"startDate": ctx["startDate"], "endDate": ctx.get("endDate")}
    month = month_key(previous_month(today))
    if (today.day >= REMIND_DAY and month not in done_months
            and month not in set(state.get("reported_months") or [])):
        asked = (state.get("asked") or {}).get(month) or {}
        if not asked.get("first"):
            due["income"] = month
        elif today.day >= SECOND_DAY and not asked.get("second"):
            due["income"] = month
    return due


def run_once(roster, now=None, search=mail_search, take_snapshot=snapshot,
             summarise_fn=summarise, say_fn=say, letter_fn=letter_text,
             outbox_path=None, state_file=None):
    """One poll. Returns a list of what it did, for the log and the tests."""
    now = now or datetime.now(timezone.utc)
    did = []
    found = target(roster)
    if not found:
        return ["nobody holds the mybenefits grant"]
    chat, acct = found
    lang = chat_lang(chat)
    with locked_state(state_file) as state:
        why = []
        if acct:
            try:
                uids = new_notifications(state, acct, search)
            except Exception as e:
                uids = []
                did.append(f"mail search failed: {e}")
            if uids and state.get("seeded"):
                why.append(f"mail {acct}:{uids[-1]}")
        reads = turn_reads(state.get("turn_read_at"))
        absorb = {ABSORBS[c] for _, c in reads if c in ABSORBS}
        if reads:
            why.append("turn read")
        last = _parse(state.get("last_read"))
        today = local(now).date()
        if not last or now - last > BLIND_EVERY:
            why.append("daily")
        elif (due_questions(state, state.get("context"), today, now, outbox_path)
              and now - last > REMINDER_FRESH):
            why.append("reminder check")
        if why:
            try:
                snap = take_snapshot()
            except Exception as e:
                did.append(f"read failed ({', '.join(why)}): {e}")
                log(did[-1])
                return did
            # Moved on only once the read worked, so a failed one is retried.
            state["last_read"] = _iso(now)
            if acct and uids:
                state["mail_uid"] = uids[-1]
            if reads:
                state["turn_read_at"] = _iso(max(ts for ts, _ in reads))
            state["context"] = {k: (snap.get("context") or {}).get(k)
                                for k in ("attestationInd", "startDate", "endDate", "programType")}
            months, jobs, dates = reported(snap)
            state["reported_months"] = sorted(set(state["reported_months"]) | months)
            state["reported_jobs"] = sorted(set(state["reported_jobs"]) | jobs)
            state["reported_dates"] = sorted(set(state["reported_dates"]) | dates)
            seen = state["seen"]
            for key, item in items(snap).items():
                if key in seen:
                    continue
                if not state.get("seeded") or item["kind"] in absorb:
                    seen[key] = _iso(now)
                    continue
                seen[key] = _iso(now)
                state["pending_posts"].append(dict(item, key=key, tries=0))
                did.append(f"new {key}")
            if not state.get("seeded"):
                # A month whose asking days passed before the hooks were
                # installed is not asked about after the fact.
                state["asked"].setdefault(month_key(previous_month(today)),
                                          {"first": "seeded", "second": "seeded"})
            state["seeded"] = True
            did.append(f"read ({', '.join(why)})")
        if not daytime(now):
            if state["pending_posts"]:
                did.append(f"{len(state['pending_posts'])} post(s) wait for the morning")
            for line in did:
                log(line)
            return did
        # Item summaries, one message each.
        left = []
        for item in state["pending_posts"]:
            text = item["text"]
            if item["kind"] == "letter":
                body = letter_fn(str(item["id"]))
                if body:
                    text += "\n\nThe letter says:\n" + body
            note = summarise_fn(chat.person or chat.label, text)
            if not note:
                item["tries"] = item.get("tries", 0) + 1
                if item["tries"] < SUMMARY_TRIES:
                    left.append(item)
                did.append(f"summary of {item['key']} failed (try {item['tries']})")
                continue
            try:
                draft_id, went = say_fn(chat, note, raw=False)
            except Exception as e:
                item["tries"] = item.get("tries", 0) + 1
                if item["tries"] < SUMMARY_TRIES:
                    left.append(item)
                did.append(f"posting {item['key']} failed: {e}")
                continue
            did.append(f"posted {item['key']} as {draft_id}"
                       + ("" if went else " (draft)"))
        state["pending_posts"] = left
        # The monthly questions.
        due = due_questions(state, state.get("context"), today, now, outbox_path)
        if due:
            try:
                ask_questions(chat, lang, due, say_fn, outbox_path)
            except Exception as e:
                did.append(f"asking {sorted(due)} failed: {e}")
            else:
                stamp = _iso(now)
                if "absence" in due:
                    prev = state.get("declare_asked") or {}
                    again = prev.get("period") == due["absence"]["startDate"]
                    state["declare_asked"] = {"period": due["absence"]["startDate"],
                                              "at": prev.get("at") if again else stamp,
                                              "again": stamp if again else None}
                if "income" in due:
                    a = state["asked"].setdefault(due["income"], {})
                    a["second" if a.get("first") else "first"] = stamp
                did.append(f"asked {sorted(due)}")
    for line in did:
        log(line)
    return did


def ask_questions(chat, lang, due, say_fn=say, outbox_path=None):
    """Put the due questions ({"absence": period, "income": month}) to them
    in one message, and record each as an asked chat_outbox record bound to
    it. Returns the records."""
    import drafts
    Q = QUESTIONS.get(lang, QUESTIONS["en"])
    lines = []
    if "absence" in due:
        start = date.fromisoformat(due["absence"]["startDate"])
        lines.append(Q["absence"].format(month=MONTHS_IN[lang][start.month - 1]))
    if "income" in due:
        lines.append(Q["income"])
    if len(lines) > 1:
        lines = [f"{n}. {line}" for n, line in enumerate(lines, 1)]
    draft_id, went = say_fn(chat, "\n".join(lines), raw=True)
    watch = watch_of(chat)
    records = []
    if "absence" in due:
        p = due["absence"]
        records.append(chat_outbox.ask(
            chat_outbox.MYB_DECLARE, chat.jid, chat.label, watch, draft_id, path=outbox_path,
            period=f"{p['startDate']} to {p['endDate']}", period_start=p["startDate"],
            period_name=calendar.month_name[date.fromisoformat(p["startDate"]).month]))
    if "income" in due:
        records.append(chat_outbox.ask(
            chat_outbox.MYB_INCOME, chat.jid, chat.label, watch, draft_id, path=outbox_path,
            month=due["income"], asked_month=due["income"], subject="", body=INCOME_BODY))
    drafts.update(draft_id, outbox=[r["id"] for r in records])
    if went:
        # On autopilot `wadraft say` has already sent it, and only `wadraft
        # send` marks what a draft carried as shown; this is that step.
        chat_outbox.reply_went_out(draft_id, path=outbox_path)
    log(f"asked {chat.label} {sorted(due)} in {draft_id} "
        f"({'sent' if went else 'queued for review'}): "
        + ", ".join(r["id"] for r in records))
    return records


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="one poll (what the timer runs)")
    sub.add_parser("state", help="print the state")
    p = sub.add_parser("paystubs", help="dry run: which paystubs a yes now would send")
    p.add_argument("--acct")
    a = ap.parse_args(argv)
    if a.cmd == "state":
        print(json.dumps(load_state(), indent=2, ensure_ascii=False))
        return 0
    import friends
    roster = friends.load_roster()
    if a.cmd == "run":
        for line in run_once(roster):
            print(line)
        return 0
    chat, acct = target(roster) or (None, None)
    try:
        fields = prepare_income({"id": "dryrun"}, a.acct or acct, load_state(),
                                outbox_path=Path(tempfile.mkdtemp()) / "outbox.json")
    except Refused as e:
        print(f"nothing would go: {e}")
        return 1
    print(f"subject: {fields['subject']}\nbody: {fields['body']}")
    for s in fields["stubs"]:
        print(f"  {s['work_date']}  job {s['job'] or '?'}  {s['name']}")
    print(f"{len(fields['attachments'])} file(s)" + (" (merged)" if fields["merged"] else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
