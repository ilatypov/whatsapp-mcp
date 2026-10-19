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
  * The half month. Income goes in twice a month, since some offices want
    the statement by the 16th: from the 1st (REMIND_DAY) for work to the end
    of the month before, and from the 16th (MID_DAY) for work from the 1st to
    the 15th. Each time they are asked, once, whether to send the GigHound
    paystubs not yet filed, from the shared Gmail, to MyBenefits; two days
    on (SECOND_DAY, MID_SECOND_DAY), once more, if that is still so. A half
    with no stub left to file is not asked about. The assumption behind the offer, stated here
    and never to them: GigHound is all of their income. Whenever MyBenefits
    has a declaration waiting (the "were you outside Ontario?" question) they
    are asked whether they were away and to write "No" if not (a first "I
    was away" is asked once more, warned that it may stop the supplements,
    before it closes); the two go as
    one message when they fall due together. These go --raw: they are fixed
    one-line questions the owner worded, and a rewrite could only add to them.

How the answers act: each question is a chat_outbox record (ask) bound to the
draft that carries it, so it is shown when that draft reaches them. A later
turn takes their yes, or their "No", with `chat-benefits confirm <id>`; for
the paystubs the watcher then gathers the stubs (prepare_income) and, if the
set is good, the message "Gig work income for <Month YYYY>" (or, for a half,
"for October 1-15, 2026") / "Attached." goes
with the stubs filed as Income Information right after the reply. Which stubs
is read off the message centre's own file names (reported): every GigHound
stub since the first one filed, less those filed under their job number or,
renamed by hand, under their work date, and less work in the current half;
spanning months, the title names the run ("for August and September 2026").
Other income, nothing left to file, or a work date whose filed names cannot
say which stub went: nothing goes, they are told in one line and the owner
is told why.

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
PAYSTUB_QUERY = 'from:pay@gighound.com subject:"Pay Stub" newer_than:{days}d'
# With nothing reported yet, how far back the first yes looks.
PAYSTUB_DAYS = 30
# How often a due income question re-checks the mail for stubs to send.
STUBS_FRESH = timedelta(hours=6)

BLIND_EVERY = timedelta(hours=23)
# A reminder needs a fresh look at whether the month is reported.
REMINDER_FRESH = timedelta(hours=6)
REMIND_DAY = 1
SECOND_DAY = 3      # two days before the 5th, the earliest due day a caseworker sets
MID_DAY = 16        # the second report of the month, for work from the 1st to the 15th
MID_SECOND_DAY = 18
DAY_HOURS = (9, 20)
# A MyBenefits send the folder did not list is looked for again every
# CHASE_EVERY within the office's working hours (weekdays, local time), up
# to the end of the working day it went out on, or the next one when it
# went out after hours; then given up on, with the folder last seen kept.
CHASE_EVERY = timedelta(minutes=30)
WORK_HOURS = ((8, 30), (16, 30))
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
           "income": "Отправить в MyBenefits ещё не отправленные квитанции GigHound "
                     "из общей почты Gmail? Если да, напишите «Да».",
           "no_stubs": "Неотправленных квитанций GigHound не нашлось, поэтому ничего не отправлено.",
           "held": "Ничего не отправлено: квитанции нужно сначала проверить, я передал это Ильгизу."},
    "uk": {"absence": "Ви були за межами Онтаріо у {month}? Якщо ні, просто напишіть «Ні».",
           "income": "Надіслати в MyBenefits ще не надіслані квитанції GigHound "
                     "зі спільної пошти Gmail? Якщо так, напишіть «Так».",
           "no_stubs": "Ненадісланих квитанцій GigHound не знайшлося, тож нічого не надіслано.",
           "held": "Нічого не надіслано: квитанції треба спершу перевірити, я передав це Ільгізу."},
    "en": {"absence": "Were you outside Ontario in {month}? If not, just write \"No\".",
           "income": "Shall I send your GigHound paystubs that have not gone to MyBenefits "
                     "yet, from your shared Gmail? If so, write \"Yes\".",
           "no_stubs": "There are no GigHound paystubs that have not been sent yet, so nothing was sent.",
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
            "reported_months": [], "reported_jobs": [], "reported_loose": {},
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
# "Job 189578" in GigHound's names, "job189578" in the ones this hook uploads.
JOB_RE = re.compile(r"Job[ _-]?(\d+)", re.I)
ABBR_RE = "|".join(calendar.month_abbr[1:])
# Whole months as titled by income_subject, long or short ("Gig work income
# for October 2026", "Gig income Dec 2025 to Feb 2026").
SUBJECT_MONTH_RE = re.compile(rf"Gig (?:work )?income (?:for )?({MONTH_RE}|{ABBR_RE}) (\d{{4}})", re.I)
# What MyBenefits takes as a subject, as mybenefits.py checks it: at most 40
# characters of letters, digits, spaces and an apostrophe. No dash, no comma.
SUBJECT_MAX = 40


def month_number(name):
    name = name.title()
    return (list(calendar.month_name).index(name) if name in calendar.month_name
            else list(calendar.month_abbr).index(name))


def fit_subject(*spans):
    """The first title that fits MyBenefits' 40 characters: each span (full
    month names, then short ones) after "Gig work income for ", and last the
    short span after "Gig income "."""
    titles = ["Gig work income for " + sp for sp in spans] + ["Gig income " + spans[-1]]
    return next((t for t in titles if len(t) <= SUBJECT_MAX), titles[-1])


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


def is_stub_file(name):
    """A GigHound paystub as uploaded: GigHound's own name, or one renamed
    by hand after the work date ("heorhii-2026-09-16-gighound.pdf")."""
    low = (name or "").lower()
    return "gighound" in low or "pay stub" in low or bool(JOB_RE.search(name or ""))


def reported(snap):
    """What the message centre already holds as income: (months titled
    "Gig work income for <Month YYYY>", job numbers of the stubs filed under
    GigHound's own names, {work date: count} of stubs renamed without their
    job number). The file names are the record: each stub that went is a
    file there, whatever the message around it was called."""
    months, jobs, loose = set(), set(), {}
    for msg in snap.get("messages") or []:
        if not is_client(msg):
            continue
        m = SUBJECT_MONTH_RE.search(msg.get("subject") or "")
        if m:
            months.add(f"{m.group(2)}-{month_number(m.group(1)):02d}")
        for a in msg.get("attachments") or []:
            if a.get("documentType") != "Income Information":
                continue
            name = (a.get("id") or {}).get("fileName") or ""
            if not is_stub_file(name):
                continue
            j = JOB_RE.search(name)
            if j:
                jobs.add(j.group(1))
                continue
            d = stub_date(name)
            if d:
                loose[d.isoformat()] = loose.get(d.isoformat(), 0) + 1
    return months, jobs, loose


def job_dates(snap, kept=None):
    """{job number: work date} of the stubs filed under GigHound's names."""
    out = dict(kept or {})
    for msg in snap.get("messages") or []:
        if not is_client(msg):
            continue
        for a in msg.get("attachments") or []:
            name = (a.get("id") or {}).get("fileName") or ""
            j, d = JOB_RE.search(name), stub_date(name)
            if a.get("documentType") == "Income Information" and j and d:
                out[j.group(1)] = d.isoformat()
    return out


def stubs_since(state):
    """The earliest work date of any stub ever filed: reporting began
    there, so nothing before it is owed. None with nothing filed yet."""
    dates = list(state.get("reported_loose") or {}) + list(
        (state.get("reported_job_dates") or {}).values())
    return min(dates) if dates else None


def in_flight_jobs(outbox_path=None):
    """Job numbers a yes has already put on its way (confirmed or sent),
    before the next read can see them filed."""
    jobs = set()
    for r in chat_outbox.load(outbox_path):
        if (r.get("kind") == chat_outbox.MYB_INCOME
                and r.get("status") in (chat_outbox.CONFIRMED, chat_outbox.SENT)):
            jobs.update(s.get("job") for s in r.get("stubs") or [] if s.get("job"))
    return jobs


def unreported(stubs, state, outbox_path=None):
    """The stubs not yet filed. One with its job number filed is done; one
    on a work date that has a hand-renamed file (no job number) is done if
    the date has as many such files as unmatched stubs. Fewer files than
    stubs on a date cannot say which one went: that raises Refused, so the
    owner sorts it out rather than one being sent twice or never."""
    jobs = set(state.get("reported_jobs") or []) | in_flight_jobs(outbox_path)
    loose = state.get("reported_loose") or {}
    by_date = {}
    for s in stubs:
        if not (s["job"] and s["job"] in jobs):
            by_date.setdefault(s["work_date"], []).append(s)
    fresh, unsure = [], []
    for day, left in sorted(by_date.items()):
        n = loose.get(day, 0)
        if not n:
            fresh.extend(left)
        elif n < len(left):
            unsure.append(f"{day} ({len(left)} stubs, {n} filed without a job number)")
    if unsure:
        raise Refused("cannot tell which stubs already went on " + ", ".join(unsure))
    return fresh


def income_subject(months):
    """"Gig work income for September 2026", or for a run of months
    "... for August and September 2026", "... for Dec 2025 to Feb 2026"
    (short names where the long ones run past 40 characters)."""
    def span(names):
        ms = [(names[int(m[5:])], m[:4]) for m in months]
        if len(ms) == 1:
            return f"{ms[0][0]} {ms[0][1]}"
        (m1, y1), (m2, y2) = ms[0], ms[-1]
        join = " and " if len(ms) == 2 else " to "
        return f"{m1}{join}{m2} {y2}" if y1 == y2 else f"{m1} {y1}{join}{m2} {y2}"
    return fit_subject(span(calendar.month_name), span(calendar.month_abbr))


def half_start(d):
    """The first day of the half month `d` is in: the 1st or the 16th."""
    return d.replace(day=MID_DAY if d.day >= MID_DAY else 1)


def month_end(d):
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def period_key(end):
    """The key of the report that closes on `end`: "YYYY-MM" for a whole
    month, "YYYY-MM-H1" for its first half."""
    return month_key(end) + ("" if end == month_end(end) else "-H1")


def income_key(today):
    """The report due on `today`: the first half of this month from the
    16th, the month before until then."""
    if today.day >= MID_DAY:
        return period_key(today.replace(day=MID_DAY - 1))
    return month_key(previous_month(today))


def period_subject(start, end):
    """The title for work from `start` to `end`: whole months by name,
    otherwise the days ("October 1 to 15 2026", "Sep 16 to Oct 15 2026"):
    no dash or comma, which MyBenefits refuses in a subject."""
    if start.day == 1 and end == month_end(end):
        months, d = [], start
        while d <= end:
            months.append(month_key(d))
            d = month_end(d) + timedelta(days=1)
        return income_subject(months)
    def span(names):
        m1, m2 = names[start.month], names[end.month]
        if (start.year, start.month) == (end.year, end.month):
            return f"{m1} {start.day} to {end.day} {end.year}"
        if start.year == end.year:
            return f"{m1} {start.day} to {m2} {end.day} {end.year}"
        return f"{m1} {start.day} {start.year} to {m2} {end.day} {end.year}"
    return fit_subject(span(calendar.month_name), span(calendar.month_abbr))


def previous_month(today):
    first = today.replace(day=1)
    return (first - timedelta(days=1)).replace(day=1)


# --- the paystubs --------------------------------------------------------------

def clock():
    return datetime.now(timezone.utc)


def find_paystubs(acct, now, since=None, search=None, fetch=None):
    """GigHound paystub PDFs for work on or after `since` (an ISO date; by
    default PAYSTUB_DAYS back): [{uid, mailed, job, work_date, name,
    data}], oldest work first."""
    from email.utils import parsedate_to_datetime
    search, fetch = search or mail_search, fetch or mail_fetch
    floor = (datetime.fromisoformat(since).replace(tzinfo=timezone.utc) if since
             else now - timedelta(days=PAYSTUB_DAYS))
    days = (now - floor).days + 3
    stubs = []
    for uid, when, _frm, _subject in search(acct, PAYSTUB_QUERY.format(days=days)):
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
    stubs = [s for s in stubs if s["work_date"] >= floor.date().isoformat()]
    stubs.sort(key=lambda s: (s["work_date"], s["job"]))
    return stubs


def upload_name(stub, taken=()):
    """The name a stub is filed under: letters, digits, dot, dash and
    underscore only, as mybenefits.py insists, and no person's name.
    GigHound's own ("GigHound Pay Stub - Job 189578 - <name> - October 15,
    2026.pdf") has spaces and a comma; this keeps what reported() reads back
    out of it, the job number and the work date."""
    base = (f"gighound-job{stub['job']}-{stub['work_date']}" if stub.get("job")
            else f"gighound-{stub['work_date']}")
    names = {os.path.basename(t) for t in taken}
    name, n = f"{base}.pdf", 1
    while name in names:
        n += 1
        name = f"{base}-{n}.pdf"
    return name


def check_upload(subject, body, paths):
    """Put the message through mybenefits.py's own checks (subject, text,
    file names, types and sizes) without signing in; Refused with its
    reason if it would be refused at the send."""
    r = subprocess.run([sys.executable, mybenefits_script(), "check", "--subject", subject,
                        "--body-file", "-", *[x for p in paths for x in ("--attach", p)]],
                       input=body, capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise Refused((r.stderr or r.stdout or "mybenefits.py check failed").strip())


def merge_pdfs(paths, out):
    subprocess.run(["qpdf", "--empty", "--pages", *paths, "--", out], check=True,
                   capture_output=True, timeout=120)
    return out


def owed_stubs(acct, state, now, search=None, fetch=None, outbox_path=None):
    """The stubs a yes now would send: every one since reporting began that
    is not filed in the message centre nor on its way, leaving out work in
    the current half month (that half's yes takes it). Raises Refused when
    the filed names cannot say which ones went."""
    cutoff = half_start(local(now).date()).isoformat()
    stubs = [s for s in find_paystubs(acct, now, stubs_since(state), search, fetch)
             if s["work_date"] < cutoff]
    return unreported(stubs, state, outbox_path)


def prepare_income(record, acct, state, now=None, search=None, fetch=None,
                   outbox_path=None):
    """On their yes: gather the paystubs and fix the message, or raise
    Refused. Returns the fields to store on the record."""
    import chat_outbox as ob
    now = now or clock()
    if not acct:
        raise Refused("the chat has no mailbox to take the paystubs from")
    stubs = owed_stubs(acct, state, now, search, fetch, outbox_path)
    if not stubs:
        raise Refused("no GigHound paystubs left unfiled (outside this half month)", "no_stubs")
    months = sorted({s["work_date"][:7] for s in stubs})
    # The report runs from the half the oldest stub is in to the day before
    # the current half; only months it covers whole count as reported.
    start = half_start(date.fromisoformat(stubs[0]["work_date"]))
    end = half_start(local(now).date()) - timedelta(days=1)
    whole = [m for m in months if month_end(date.fromisoformat(m + "-01")) <= end
             and (m > months[0] or start.day == 1)]
    dest = ob.files_dir(outbox_path) / record["id"]
    dest.mkdir(parents=True, exist_ok=True)
    paths = []
    for s in stubs:
        p = dest / upload_name(s, paths)
        p.write_bytes(s["data"])
        paths.append(str(p))
    merged = False
    # The upload form takes ten files a message; past that they go as one,
    # in the order of the work dates.
    if len(paths) > 10:
        out = dest / f"gighound-paystubs-{months[0]}-to-{months[-1]}.pdf"
        merge_pdfs(paths, str(out))
        paths, merged = [str(out)], True
    subject = period_subject(start, end)
    check_upload(subject, INCOME_BODY, paths)
    return {"subject": subject,
            "body": INCOME_BODY, "attachments": paths, "month": period_key(end), "months": whole,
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


# What the person is told once the upload their yes released has run.
OUTCOME = {
    "en": {"income": "Your paystubs went to MyBenefits ({files}), under \"{subject}\".",
           "declare": "Your declaration that you were not outside Ontario in {period} was submitted on MyBenefits.",
           "message": "Your message went to your caseworker on MyBenefits.",
           "unlisted": "MyBenefits did not show it in your messages straight away, so it may take a little while to appear there.",
           "unlisted_declare": "MyBenefits did not list it among your declarations straight away, so it may take a little while to appear there.",
           "failed": "It did not go through: MyBenefits refused the upload. Nothing was sent, and I have passed that on."},
    "uk": {"income": "Ваші квитанції надіслано в MyBenefits ({files}), з темою «{subject}».",
           "declare": "Вашу декларацію подано в MyBenefits: у {period} ви не були за межами Онтаріо.",
           "message": "Ваше повідомлення надіслано працівнику в MyBenefits.",
           "unlisted": "MyBenefits не одразу показав його серед ваших повідомлень, тож воно може з'явитися там трохи пізніше.",
           "unlisted_declare": "MyBenefits не одразу показав її серед ваших декларацій, тож вона може з'явитися там трохи пізніше.",
           "failed": "Не вдалося: MyBenefits не прийняв надсилання. Нічого не надіслано, я передав це далі."},
    "ru": {"income": "Ваши квитанции отправлены в MyBenefits ({files}), с темой «{subject}».",
           "declare": "Ваша декларация подана в MyBenefits: в {period} вы не были за пределами Онтарио.",
           "message": "Ваше сообщение отправлено работнику в MyBenefits.",
           "unlisted": "MyBenefits не сразу показал его среди ваших сообщений, так что оно может появиться там чуть позже.",
           "unlisted_declare": "MyBenefits не сразу показал её среди ваших деклараций, так что она может появиться там чуть позже.",
           "failed": "Не получилось: MyBenefits не принял отправку. Ничего не отправлено, я передал это дальше."},
}
FILES = {"en": ("1 file", "{n} files"), "uk": ("1 файл", "файлів: {n}"),
         "ru": ("1 файл", "файлов: {n}")}


def outcome_text(record, ok, lang):
    T = OUTCOME.get(lang, OUTCOME["en"])
    if not ok:
        return T["failed"]
    kind = record.get("kind")
    if kind == chat_outbox.MYB_INCOME:
        n = len(record.get("attachments") or [])
        one, many = FILES.get(lang, FILES["en"])
        text = T["income"].format(files=one if n == 1 else many.format(n=n),
                                  subject=record.get("subject") or "")
    elif kind == chat_outbox.MYB_DECLARE:
        start = record.get("period_start")
        period = (MONTHS_IN[lang][date.fromisoformat(start).month - 1]
                  if start and lang in MONTHS_IN else record.get("period_name") or "")
        text = T["declare"].format(period=period)
    else:
        text = T["message"]
    if record.get("listed") is False:
        text += " " + T["unlisted_declare" if kind == chat_outbox.MYB_DECLARE
                        else "unlisted"]
    return text


def report_to_chat(record, ok, roster=None, say_fn=None):
    """Tell the person whose yes released a MyBenefits upload whether it
    went: chat_outbox.send's `report`. Email is left to the reply itself."""
    if record.get("kind") not in (chat_outbox.MYBENEFITS,) + chat_outbox.ASKED:
        return None
    try:
        if roster is None:
            import friends
            roster = friends.load_roster()
        chat = roster.chats.get(record.get("chat_jid"))
        if chat is None:
            log(f"no chat {record.get('chat_jid')} to report {record.get('id')} in")
            return None
        draft_id, went = (say_fn or say)(chat, outcome_text(record, ok, chat_lang(chat)),
                                         raw=True)
    except Exception as e:
        log(f"could not report {record.get('id')} ({'sent' if ok else 'failed'}) "
            f"in the chat: {e}")
        return None
    log(f"reported {record.get('id')} {'sent' if ok else 'failed'} to "
        f"{record.get('chat_label')} in {draft_id} "
        f"({'sent' if went else 'queued for review'})")
    return draft_id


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


def work_end(t):
    """The end of the working day t falls in, or of the next one after it."""
    lt = local(t)
    end = lt.replace(hour=WORK_HOURS[1][0], minute=WORK_HOURS[1][1], second=0, microsecond=0)
    if lt >= end:
        end += timedelta(days=1)
    while end.weekday() >= 5:
        end += timedelta(days=1)
    return end.astimezone(timezone.utc)


def working(now):
    lt = local(now)
    return lt.weekday() < 5 and WORK_HOURS[0] <= (lt.hour, lt.minute) < WORK_HOURS[1]


def find_command(record):
    cmd = [sys.executable, mybenefits_script(), "find"]
    if record.get("kind") == chat_outbox.MYB_DECLARE:
        cmd += ["--declaration", record.get("period_start") or ""]
    elif record.get("conversation"):
        cmd += ["--conversation", record["conversation"]]
    else:
        cmd += ["--subject", record.get("subject") or ""]
    cmd += ["--after", _iso(_parse(record.get("sent_at")))]
    if record.get("send_log"):
        cmd += ["--log", record["send_log"]]
    return cmd


def chase_unlisted(now, outbox_path=None, run=None):
    """Look again for MyBenefits sends the folder did not list straight after."""
    run = run or subprocess.run
    did = []
    kinds = (chat_outbox.MYBENEFITS, chat_outbox.MYB_INCOME, chat_outbox.MYB_DECLARE)
    for r in chat_outbox.load(outbox_path):
        if (r.get("kind") not in kinds or r.get("status") != chat_outbox.SENT
                or r.get("listed") is not False or r.get("sent_id")
                or r.get("chase_gave_up") or not _parse(r.get("sent_at"))):
            continue
        match = lambda x, rid=r["id"]: x.get("id") == rid
        if now > work_end(_parse(r["sent_at"])):
            [r] = chat_outbox._update(outbox_path, match, chase_gave_up=_iso(now)) or [r]
            chat_outbox.log_event(r, "unlisted", f"still not in the message list after "
                                  f"{r.get('chases', 0)} later look(s); stopped looking")
            did.append(f"gave up looking for {r['id']}")
            continue
        last = _parse(r.get("chased_at"))
        if not working(now) or (last and now - last < CHASE_EVERY):
            continue
        try:
            out = run(find_command(r), capture_output=True, text=True, timeout=120)
            text = (out.stdout or "") + (out.stderr or "")
        except Exception as e:
            out, text = None, str(e)
        fields = dict(chased_at=_iso(now), chases=r.get("chases", 0) + 1)
        m = re.search(r"sent\s+id:\s*(\S+)", text)
        if out is not None and out.returncode == 0 and m and m.group(1) not in ("?", "none"):
            fields.update(sent_id=m.group(1), listed=True, listed_at=_iso(now))
            [r] = chat_outbox._update(outbox_path, match, **fields) or [r]
            chat_outbox.log_event(r, "listed", f"found in the message list on look {fields['chases']}")
            did.append(f"found {r['id']} as {fields['sent_id']}")
        else:
            fields.update(chat_outbox.sent_listing(text))
            fields["listed"] = False
            chat_outbox._update(outbox_path, match, **fields)
            did.append(f"{r['id']} still not listed (look {fields['chases']})"
                       + ("" if out is not None and out.returncode == 0 else f": {text.strip()[-200:]}"))
    return did


def answered(outbox_path=None):
    """(months, declaration periods) their yes has already released, sent or
    on its way -- so a reminder does not wait for the next read to know."""
    months, periods = set(), set()
    for r in chat_outbox.load(outbox_path):
        if r.get("status") not in (chat_outbox.CONFIRMED, chat_outbox.SENT):
            continue
        if r.get("kind") == chat_outbox.MYB_INCOME:
            months.update(x for x in (r.get("month"), r.get("asked_month"),
                                      *(r.get("months") or [])) if x)
        elif r.get("kind") == chat_outbox.MYB_DECLARE and r.get("period_start"):
            periods.add(r["period_start"])
    return months, periods


def due_questions(state, snap_ctx, today, now, outbox_path=None):
    """What to ask now: {"absence": {startDate, endDate}, "income": "YYYY-MM" or "YYYY-MM-H1"}."""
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
    month = income_key(today)
    second = MID_SECOND_DAY if today.day >= MID_DAY else SECOND_DAY
    if (today.day >= REMIND_DAY and month not in done_months
            and month not in set(state.get("reported_months") or [])):
        asked = (state.get("asked") or {}).get(month) or {}
        if not asked.get("first"):
            due["income"] = month
        elif (today.day >= second and not asked.get("second")
              and _parse(asked["first"]) and now - _parse(asked["first"]) > timedelta(days=1)):
            # A first asking late in the half is not followed by a second
            # one the same day.
            due["income"] = month
    return due


def stubs_owed(state, acct, now, outbox_path=None):
    """Whether a yes now would have anything to send, checked against the
    mail at most every STUBS_FRESH. None when the mail cannot be read."""
    seen = state.get("stubs_checked") or {}
    at = _parse(seen.get("at"))
    if at and now - at < STUBS_FRESH:
        return seen.get("owed")
    if not acct:
        owed = False
    else:
        try:
            owed = bool(owed_stubs(acct, state, now, outbox_path=outbox_path))
        except Refused:
            owed = True     # the yes is held and the owner told why
        except Exception as e:
            log(f"paystub check failed: {e}")
            return None
    state["stubs_checked"] = {"at": _iso(now), "owed": owed}
    return owed


def run_once(roster, now=None, search=mail_search, take_snapshot=snapshot,
             summarise_fn=summarise, say_fn=say, letter_fn=letter_text,
             outbox_path=None, state_file=None, owed_fn=stubs_owed, run=None):
    """One poll. Returns a list of what it did, for the log and the tests."""
    now = now or datetime.now(timezone.utc)
    did = []
    found = target(roster)
    if not found:
        return ["nobody holds the mybenefits grant"]
    chat, acct = found
    lang = chat_lang(chat)
    try:
        did += chase_unlisted(now, outbox_path, run)
    except Exception as e:
        did.append(f"looking again for unlisted sends failed: {e}")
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
            months, jobs, loose = reported(snap)
            state["reported_months"] = sorted(set(state["reported_months"]) | months)
            state["reported_jobs"] = sorted(set(state["reported_jobs"]) | jobs)
            # Counts, not a union: each read sees every file there is.
            kept = state.get("reported_loose") or {}
            state["reported_loose"] = {d: max(n, kept.get(d, 0))
                                       for d, n in {**kept, **loose}.items()}
            state["reported_job_dates"] = job_dates(snap, state.get("reported_job_dates"))
            state.pop("reported_dates", None)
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
                state["asked"].setdefault(income_key(today),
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
        # Nothing unfiled, nothing to ask: a month whose stubs all went
        # mid-month under some other title is not put to them again.
        if "income" in due and not owed_fn(state, acct, now, outbox_path):
            del due["income"]
            did.append("no paystubs owed")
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
        chat_outbox.reply_went_out(draft_id, path=outbox_path, report=report_to_chat)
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
