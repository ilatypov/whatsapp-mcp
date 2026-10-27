"""What a friend chat's turn may send on the person's behalf beyond the reply
itself: an email from their own mailbox, or a message to their caseworker on
MyBenefits. Nothing here goes out on the turn's say-so.

The rule, from the owner: something leaves only when the person in the chat
asked for it, was shown the whole of it, and said yes in a later message; and
it never leaves ahead of the chat's own reply. So a send is three steps, each
in a different place:

  1. A turn proposes. Its wrapper (bin/chat-mail email|reply, bin/chat-benefits
     send) checks the fields and writes a proposal into the turn's own
     workspace, in OUTBOX_DIR. It cannot send: the turn runs sandboxed and the
     wrapper has no send path at all.
  2. The watcher takes the proposal in after the turn (take, then admit),
     outside the sandbox: it re-checks the grant, copies the attachments out
     of the turn's reach, renders the message through the very command that
     will send it (a dry run), keeps that here, and appends the rendering to
     the reply (preview) -- so what the person reads is what was stored, not
     whatever the turn chose to describe. The record is bound to that reply.
     It counts as shown only once that reply actually reached the chat: at
     the autopilot send, or when the owner sends the draft with wadraft send.
  3. A later turn, on the person's yes, runs the wrapper's confirm with the
     id. The watcher accepts it only for a shown record of the same person
     whose showing went out before the message being answered (confirm), and
     binds it to this turn's reply. It is sent right after that reply goes
     out (reply_went_out): at once on autopilot, at wadraft send in a draft
     chat. A dropped draft drops what it carried (draft_dropped).

Two kinds start the other way round, from a question rather than a turn's
proposal (mybenefits_hooks.py): the monthly offer to send the person's
GigHound paystubs to MyBenefits (MYB_INCOME) and the monthly "were you outside
Ontario?" declaration (MYB_DECLARE). The poller that asks queues the question
in their chat and records it here bound to that message (ask), so it counts as
shown when that message reaches them, exactly like a proposal. Their yes (or,
for the declaration, their "No") is taken by the same confirm, and what it
releases goes after the reply that took it. When the answer is no to the offer
-- other income, or they were away -- the turn declines it instead (decline),
which closes it and tells the owner.

One JSON file of records, under the same flock-and-replace discipline as the
draft queue (drafts.py), since the watcher and wadraft both write it. Each
send, and each failure, is also appended to LOG_PATH, one JSON line apiece,
for the owner to read.
"""

import email
import email.policy
import fcntl
import glob
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_PATH = PROJECT_DIR / "var" / "chat-outbox.json"
DEFAULT_LOG = PROJECT_DIR / "var" / "chat-outbox.log"

# The workspace subdirectory a wrapper writes into and the watcher empties.
OUTBOX_DIR = ".outbox"

EMAIL = "email"
MYBENEFITS = "mybenefits"
KINDS = (EMAIL, MYBENEFITS)
# Asked by the hooks poller, never proposed by a turn: admit refuses them.
MYB_INCOME = "myb_income"
MYB_DECLARE = "myb_declare"
ASKED = (MYB_INCOME, MYB_DECLARE)
ID_PREFIX = {EMAIL: "e", MYBENEFITS: "m", MYB_INCOME: "i", MYB_DECLARE: "a"}

PROPOSED = "proposed"    # in a reply that has not reached the chat yet
SHOWN = "shown"          # that reply went out; waiting for their yes
CONFIRMED = "confirmed"  # their yes was taken; waiting for its own reply
SENT = "sent"
FAILED = "failed"
DROPPED = "dropped"
OPEN = (PROPOSED, SHOWN, CONFIRMED)

# How long a shown message stays confirmable. A yes a week later is more
# likely about something else than about this.
CONFIRM_WINDOW = timedelta(days=3)
# A monthly question is answered within the month's reporting days, or not
# at all; a yes after that is a new month's business.
ASKED_WINDOW = timedelta(days=10)
KEEP_CLOSED = 100
MAX_ATTACH_BYTES = 20 * 1024 * 1024

# What the email sign-off convention for these boxes is: their own name,
# then this tag, as on every letter sent from them so far.
AI_TAG = "(AI-drafted)"

ID_RE = re.compile(r"[a-z][0-9a-f]{6}")
ADDR_RE = re.compile(r"[^@\s<>,;\"']+@[^@\s<>,;\"']+\.[A-Za-z]{2,}")


class Refused(Exception):
    pass


# --- the store ------------------------------------------------------------

def store_path():
    return Path(os.environ.get("WHATSAPP_OUTBOX_FILE") or DEFAULT_PATH)


def log_path():
    return Path(os.environ.get("WHATSAPP_OUTBOX_LOG") or DEFAULT_LOG)


def files_dir(path=None):
    """Where admitted attachments are kept, next to the store."""
    p = Path(path) if path else store_path()
    return p.with_name(p.stem + "-files")


@contextmanager
def _locked(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _read(path):
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    data.setdefault("records", [])
    return data


def _write(path, data):
    closed = [r for r in data["records"] if r.get("status") not in OPEN]
    if len(closed) > KEEP_CLOSED:
        drop = {id(r) for r in closed[: len(closed) - KEEP_CLOSED]}
        data["records"] = [r for r in data["records"] if id(r) not in drop]
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat(sep=" ")


def _when(ts):
    try:
        t = datetime.fromisoformat(str(ts).replace("T", " "))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def load(path=None):
    return _read(Path(path) if path else store_path())["records"]


def get(rid, path=None):
    return next((r for r in load(path) if r.get("id") == rid), None)


def _update(path, match, **fields):
    """Set `fields` on every record `match` accepts; returns those records."""
    target = Path(path) if path else store_path()
    changed = []
    with _locked(target):
        data = _read(target)
        for r in data["records"]:
            if match(r):
                r.update(fields)
                r["updated"] = _now()
                changed.append(dict(r))
        if changed:
            _write(target, data)
    return changed


def log_event(record, outcome, detail="", path=None):
    """One line for the owner: who, from where, to whom, what, and how it went."""
    line = {"at": _now(), "outcome": outcome, "id": record.get("id"),
            "kind": record.get("kind"), "chat": record.get("chat_label"),
            "chat_jid": record.get("chat_jid"), "account": record.get("account"),
            "from": record.get("from_addr"), "to": record.get("to"),
            "subject": record.get("subject"),
            "message_id": record.get("sent_id"), "detail": detail}
    p = Path(path) if path else log_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")


# --- the turn's side: what the wrappers write -----------------------------

def new_id(kind):
    return ID_PREFIX.get(kind, "m") + secrets.token_hex(3)


def outbox(work_dir):
    return os.path.join(work_dir, OUTBOX_DIR)


def write_proposal(work_dir, proposal):
    """Called by a wrapper inside the turn: leave a proposal for the watcher.
    Returns its id."""
    os.makedirs(outbox(work_dir), exist_ok=True)
    proposal = dict(proposal)
    proposal.setdefault("id", new_id(proposal.get("kind")))
    path = os.path.join(outbox(work_dir), f"propose-{proposal['id']}.json")
    with open(path, "w") as f:
        json.dump(proposal, f, ensure_ascii=False)
    return proposal["id"]


def write_confirm(work_dir, rid):
    if not ID_RE.fullmatch(rid or ""):
        raise Refused(f"{rid!r} is not an id this tool handed out")
    os.makedirs(outbox(work_dir), exist_ok=True)
    with open(os.path.join(outbox(work_dir), f"confirm-{rid}"), "w") as f:
        f.write(rid + "\n")


def write_decline(work_dir, rid, reason):
    if not ID_RE.fullmatch(rid or ""):
        raise Refused(f"{rid!r} is not an id this tool handed out")
    reason = " ".join((reason or "").split())[:300]
    if not reason:
        raise Refused("say in a few words why it is declined")
    os.makedirs(outbox(work_dir), exist_ok=True)
    with open(os.path.join(outbox(work_dir), f"decline-{rid}"), "w") as f:
        f.write(reason + "\n")


def take_declines(work_dir):
    """[(id, reason)] a turn declined, those files removed; take() empties
    the rest."""
    box = outbox(work_dir)
    out = []
    try:
        names = sorted(os.listdir(box))
    except OSError:
        return out
    for name in names:
        if name.startswith("decline-"):
            path = os.path.join(box, name)
            try:
                with open(path) as f:
                    out.append((name[len("decline-"):], f.read().strip()))
                os.unlink(path)
            except OSError:
                pass
    return out


def clear(work_dir):
    """Empty a workspace's outbox before a turn, so nothing a turn left
    behind -- a reply it skipped, a run that failed -- reads as the next
    turn's."""
    shutil.rmtree(outbox(work_dir), ignore_errors=True)


def take(work_dir):
    """(proposals, confirm ids) a turn left, and the outbox emptied."""
    box = outbox(work_dir)
    proposals, confirms = [], []
    try:
        names = sorted(os.listdir(box))
    except OSError:
        return proposals, confirms
    for name in names:
        path = os.path.join(box, name)
        if name.startswith("propose-") and name.endswith(".json"):
            try:
                with open(path) as f:
                    proposals.append(json.load(f))
            except (OSError, ValueError):
                pass
        elif name.startswith("confirm-"):
            confirms.append(name[len("confirm-"):])
    clear(work_dir)
    return proposals, confirms


# --- the watcher's side: admitting a proposal -----------------------------

def check_email_fields(p):
    """The checks both sides make on an email proposal; raises Refused."""
    body = (p.get("body") or "").strip()
    if not body:
        raise Refused("the email has no text")
    last = body.splitlines()[-1].strip()
    if not last.endswith(AI_TAG):
        raise Refused(f"sign it the way mail from this box is signed: their "
                      f"name, then {AI_TAG}, as the last line")
    if p.get("ref"):
        if p.get("to") or p.get("cc"):
            raise Refused("a reply goes to whoever wrote the letter; it takes no --to")
    else:
        if not p.get("to"):
            raise Refused("an email needs at least one --to address")
        if not (p.get("subject") or "").strip():
            raise Refused("an email needs a --subject")
    for a in list(p.get("to") or []) + list(p.get("cc") or []):
        if not ADDR_RE.fullmatch(a):
            raise Refused(f"{a!r} is not an email address")


def check_myb_fields(p):
    body = (p.get("body") or "").strip()
    if not body:
        raise Refused("the message has no text")
    if len(body) > 2000:
        raise Refused(f"the message is {len(body)} characters; MyBenefits takes at most 2000")
    if bool(p.get("conversation")) == bool(p.get("subject")):
        raise Refused("a MyBenefits message is either a reply on a conversation "
                      "or a new one with a subject, one of the two")
    subject = p.get("subject") or ""
    if len(subject) > 40 or not re.fullmatch(
            r"[0-9a-zA-ZÀ-ÖØ-öø-ÿŒœ' ]*", subject):
        raise Refused("a MyBenefits subject is at most 40 characters of Latin "
                      "letters, digits, spaces and an apostrophe")
    if p.get("attachments"):
        raise Refused("a MyBenefits message cannot carry a file from here")


def _inside(path, roots):
    real = os.path.realpath(path)
    return any(real == os.path.realpath(r) or real.startswith(os.path.realpath(r) + os.sep)
               for r in roots)


def _case_file(path, case_root, case_globs):
    if not case_root or not case_globs:
        return False
    # Exactly what the globs name, expanded the way the project note tells
    # the turn to read them, rather than a pattern match on the path: a
    # pattern like **/name* would also match anything under a directory
    # that happens to start with the name.
    real = os.path.realpath(path)
    root = os.path.realpath(case_root)
    return any(real == os.path.realpath(x)
               for g in case_globs
               for x in glob.glob(os.path.join(root, g), recursive=True))


def keep_attachments(rid, paths, roots, case_root=None, case_globs=(), path=None):
    """Copy each attachment out of the turn's reach, after checking it is the
    person's: a file in their workspace or their chats' media (`roots`), or
    one of their case files (`case_globs` under `case_root`). Returns the
    kept paths, in order."""
    kept = []
    dest = files_dir(path) / rid
    for src in paths or ():
        if not os.path.isfile(src):
            raise Refused(f"{src} is not a file")
        if not (_inside(src, roots) or _case_file(src, case_root, case_globs)):
            raise Refused(f"{src} is not this person's file -- only something sent "
                          f"in this chat, made for it, or in their own case files")
        if os.path.getsize(src) > MAX_ATTACH_BYTES:
            raise Refused(f"{os.path.basename(src)} is too big to email")
        dest.mkdir(parents=True, exist_ok=True)
        target = dest / os.path.basename(src)
        shutil.copyfile(src, target)
        kept.append(str(target))
    return kept


def mail_bin():
    return os.path.expanduser(os.environ.get("WHATSAPP_MAIL_BIN") or "~/mail/bin")


def mybenefits_script():
    return os.path.expanduser(os.environ.get("WHATSAPP_MYBENEFITS")
                              or "~/spells/bin/mybenefits.py")


def email_command(record, body_file, execute):
    """The mail store command that renders (dry run) or sends this email,
    pinned to the record's own account."""
    acct = record["account"]
    if record.get("ref"):
        cmd = [os.path.join(mail_bin(), "mail-reply"), "--ref", record["ref"]]
        if record.get("reply_all"):
            cmd.append("--reply-all")
    else:
        cmd = [os.path.join(mail_bin(), "mail-send"), "--account", acct]
        for a in record.get("to") or ():
            cmd += ["--to", a]
        for a in record.get("cc") or ():
            cmd += ["--cc", a]
        cmd += ["--subject", record["subject"]]
    cmd += ["--body-file", body_file]
    for a in record.get("attachments") or ():
        cmd += ["--attach", a]
    cmd.append("--execute" if execute else "--dry-run")
    return cmd


def myb_command(record, body_file, execute):
    cmd = [sys.executable, mybenefits_script(), "send"]
    if record.get("conversation"):
        cmd += ["--reply", record["conversation"]]
    else:
        cmd += ["--subject", record["subject"]]
    # A turn's proposal never carries a file (check_myb_fields); one the
    # owner set up may, filed under its own category.
    for a in record.get("attachments") or ():
        cmd += ["--attach", a]
    if record.get("attachments"):
        cmd += ["--category", record.get("category") or "income"]
    cmd += ["--body-file", body_file, "--execute" if execute else "--dry-run"]
    return cmd


def income_command(record, body_file, execute):
    """The paystub message: new, with its files filed as income."""
    cmd = [sys.executable, mybenefits_script(), "send", "--subject", record["subject"],
           "--body-file", body_file, "--category", "income"]
    for a in record.get("attachments") or ():
        cmd += ["--attach", a]
    if not record.get("attachments"):
        raise Refused("no paystubs were attached at the yes, so nothing can go")
    return cmd + ["--execute" if execute else "--dry-run"]


def declare_command(record, body_file, execute):
    return [sys.executable, mybenefits_script(), "declare", "--not-absent",
            "--execute" if execute else "--dry-run"]


COMMANDS = {EMAIL: email_command, MYBENEFITS: myb_command,
            MYB_INCOME: income_command, MYB_DECLARE: declare_command}


def _run(cmd_for, record, execute, runner=None):
    runner = runner or subprocess.run
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        f.write(record.get("body") or "")
        body_file = f.name
    try:
        return runner(cmd_for(record, body_file, execute), capture_output=True,
                      text=True, timeout=180)
    finally:
        os.unlink(body_file)


def parse_rendered(out):
    """To, Cc and Subject of a mail-send/mail-reply dry run, as it will go."""
    m = re.search(r"---- composed message \(dry-run\) ----\n(.*?)\n---- ", out, re.S)
    if not m:
        return None
    msg = email.message_from_string(m.group(1), policy=email.policy.default)
    split = lambda v: [a.strip() for a in str(v or "").split(",") if a.strip()]
    return {"from_addr": str(msg.get("From") or ""), "to": split(msg.get("To")),
            "cc": split(msg.get("Cc")), "subject": str(msg.get("Subject") or "")}


def admit(proposal, chat_jid, chat_label, watch, grants, can_send,
          roots=(), case_root=None, case_globs=(), path=None,
          runner=None):
    """Take one proposal in as a PROPOSED record, or raise Refused.

    `grants` are the chat's own; `can_send(acct)` says whether the mail store
    will actually send from that account (mail-send refuses an account whose
    Sent behaviour is unmeasured, and a promise it then cannot keep is worse
    than none). The account is checked against the grant here, outside the
    sandbox, whatever the wrapper already checked.
    """
    kind = proposal.get("kind")
    if kind not in KINDS:
        raise Refused(f"unknown kind {kind!r}" + (" -- only the hooks poller asks that"
                                                 if kind in ASKED else ""))
    rid = proposal.get("id") or ""
    if not ID_RE.fullmatch(rid) or get(rid, path):
        rid = new_id(kind)
    record = {"id": rid, "kind": kind, "chat_jid": chat_jid,
              "chat_label": chat_label, "watch": watch, "created": _now(),
              "status": PROPOSED, "body": (proposal.get("body") or "").strip()}
    if kind == EMAIL:
        acct = proposal.get("account") or ""
        if f"mailbox:{acct}" not in grants:
            raise Refused(f"this chat has no mailbox {acct!r}")
        if not can_send(acct):
            raise Refused(f"the {acct} mailbox cannot send yet (its Sent folder "
                          f"behaviour has not been measured)")
        check_email_fields(proposal)
        ref = proposal.get("ref") or ""
        if ref and not re.fullmatch(re.escape(acct) + r":\d+", ref):
            raise Refused(f"{ref!r} is not a message of {acct}")
        record.update(account=acct, ref=ref or None,
                      reply_all=bool(proposal.get("reply_all")),
                      to=list(proposal.get("to") or []),
                      cc=list(proposal.get("cc") or []),
                      subject=(proposal.get("subject") or "").strip())
        record["attachments"] = keep_attachments(
            rid, proposal.get("attachments"), roots, case_root, case_globs, path)
        # Rendered by the command that will send it, so the preview carries
        # the addresses and subject that will really go -- for a reply, the
        # ones mail-reply works out from the letter.
        result = _run(email_command, record, False, runner)
        rendered = parse_rendered(result.stdout or "") if result.returncode == 0 else None
        if not rendered:
            shutil.rmtree(files_dir(path) / rid, ignore_errors=True)
            raise Refused("the mail store would not compose it: "
                          + ((result.stderr or result.stdout or "").strip()[-300:]
                             or "no output"))
        record.update(rendered)
    else:
        if MYBENEFITS not in grants:
            raise Refused("this chat has no MyBenefits account")
        check_myb_fields(proposal)
        record.update(account=MYBENEFITS,
                      conversation=proposal.get("conversation") or None,
                      subject=(proposal.get("subject") or "").strip()
                      or (proposal.get("thread_subject") or "").strip(),
                      to=["MyBenefits caseworker"])
    target = Path(path) if path else store_path()
    with _locked(target):
        data = _read(target)
        # One message waiting per person and kind: a new proposal replaces
        # the one before it, which is what "no, change it to..." means.
        for r in data["records"]:
            if (r.get("watch") == watch and r.get("kind") == kind
                    and r.get("status") in (PROPOSED, SHOWN)):
                r.update(status=DROPPED, drop_reason=f"replaced by {rid}", updated=_now())
        data["records"].append(record)
        _write(target, data)
    return record


def ask(kind, chat_jid, chat_label, watch, draft_id, path=None, **fields):
    """Record a question the hooks poller put in the chat as draft
    `draft_id`: PROPOSED until that draft reaches them (reply_went_out),
    then SHOWN and open to their answer. Replaces an open one of the same
    kind for the same person."""
    if kind not in ASKED:
        raise Refused(f"{kind!r} is not a question the poller asks")
    record = dict(fields, id=new_id(kind), kind=kind, chat_jid=chat_jid,
                  chat_label=chat_label, watch=watch, created=_now(),
                  status=PROPOSED, shown_by=draft_id, account=MYBENEFITS,
                  to=["MyBenefits"])
    record.setdefault("body", "")
    target = Path(path) if path else store_path()
    with _locked(target):
        data = _read(target)
        for r in data["records"]:
            if (r.get("watch") == watch and r.get("kind") == kind
                    and r.get("status") in (PROPOSED, SHOWN)):
                r.update(status=DROPPED, drop_reason=f"replaced by {record['id']}",
                         updated=_now())
        data["records"].append(record)
        _write(target, data)
    return record


def decline(rid, watch, trigger_ts, reason, path=None):
    """Close an asked record on the person's answer that it must not go
    (other income, they were away); returns it for the owner's notice."""
    r = confirm(rid, watch, trigger_ts, path)
    if r.get("kind") not in ASKED:
        raise Refused(f"{rid} is not a question; leave it unconfirmed instead")
    if r.get("kind") == MYB_DECLARE and not r.get("doubted"):
        # A first "I was away" is asked again, with what a yes costs, before
        # it closes: it may be a misread question, and it may stop the
        # supplements. The record stays open for the second answer.
        [r] = _update(path, lambda x: x.get("id") == rid, doubted=reason,
                      doubted_at=_now()) or [r]
        log_event(r, "doubted", reason, path)
        return dict(r, doubted_now=True)
    [r] = _update(path, lambda x: x.get("id") == rid, status=DROPPED,
                  drop_reason=f"declined: {reason}") or [r]
    log_event(r, "declined", reason, path)
    return r


def confirm(rid, watch, trigger_ts, path=None, now=None):
    """Accept the person's yes for record `rid`, or raise Refused. The yes
    must answer a message sent after the record was shown to them."""
    r = get(rid, path)
    if not r or r.get("watch") != watch:
        raise Refused(f"no message {rid} is waiting for this person")
    if r.get("status") == PROPOSED:
        raise Refused(f"{rid} has not reached them yet, so they cannot have said yes to it")
    if r.get("status") != SHOWN:
        raise Refused(f"{rid} is already {r.get('status')}")
    shown, said = _when(r.get("shown_at")), _when(trigger_ts)
    if not shown or not said or said <= shown:
        raise Refused(f"{rid} was shown after the message being answered")
    window = ASKED_WINDOW if r.get("kind") in ASKED else CONFIRM_WINDOW
    if (now or datetime.now(timezone.utc)) - shown > window:
        raise Refused(f"{rid} was shown too long ago; propose it again")
    return r


def bind(draft_id, shown=(), confirmed=(), path=None):
    """Tie proposals (to be shown) and confirmed records (to be sent) to the
    reply that carries them."""
    shown, confirmed = set(shown), set(confirmed)
    _update(path, lambda r: r.get("id") in shown, shown_by=draft_id)
    _update(path, lambda r: r.get("id") in confirmed,
            status=CONFIRMED, carried_by=draft_id, confirmed_at=_now())


def for_draft(draft_id, path=None):
    return [r for r in load(path)
            if draft_id and (r.get("shown_by") == draft_id or r.get("carried_by") == draft_id)]


def waiting(watch, path=None):
    return [r for r in load(path) if r.get("watch") == watch and r.get("status") in OPEN]


def sent_listing(out):
    """What mybenefits.py send said after the id: whether the message list
    showed the message, and when it did not, the list it read instead."""
    fields = {}
    m = re.search(r"^listed:\s*(yes|no)\s*$", out, re.M)
    if m:
        fields["listed"] = m.group(1) == "yes"
    m = re.search(r"^log:\s*(\S+)\s*$", out, re.M)
    if m:
        fields["send_log"] = m.group(1)
    m = re.search(r"^folder:\s*(\[.*\])\s*$", out, re.M)
    if m:
        try:
            fields["folder"] = json.loads(m.group(1))
        except ValueError:
            fields["folder"] = m.group(1)[:2000]
    return fields


def send(record, path=None, runner=None, report=None):
    """Send one confirmed record now. Returns (ok, line for the owner).
    `report(record, ok)`, when given, is told the outcome -- how the person
    whose yes released it hears whether it went."""
    cmd_for = COMMANDS[record["kind"]]
    try:
        result = _run(cmd_for, record, True, runner)
        out = (result.stdout or "") + (result.stderr or "")
        ok = result.returncode == 0
    except Exception as e:
        ok, out = False, str(e)
    if ok:
        m = re.search(r"sent\s+(?:Message-ID:|id:)\s*(\S+)", out)
        sent_id = m.group(1) if m and m.group(1) not in ("?", "none") else ""
        fields = dict(status=SENT, sent_at=_now(), sent_id=sent_id)
        fields.update(sent_listing(out))
        [record] = _update(path, lambda r: r.get("id") == record["id"],
                           **fields) or [dict(record, **fields)]
        log_event(record, "sent", "" if sent_id or record.get("listed") is not False
                  else "no id; the message list was recorded instead")
        if report:
            report(record, True)
        return True, f"{describe(record)} sent" + (
            f" ({sent_id})" if sent_id else
            " (no id given, and not yet in the message list; the list is recorded)"
            if record.get("listed") is False else "")
    detail = out.strip()[-400:]
    [record] = _update(path, lambda r: r.get("id") == record["id"],
                       status=FAILED, error=detail) or [record]
    log_event(record, "failed", detail)
    if report:
        report(record, False)
    return False, f"{describe(record)} FAILED: {detail or 'no output'}"


def reply_went_out(draft_id, path=None, runner=None, report=None):
    """The reply `draft_id` reached the chat: what it showed now counts as
    shown, and what it carried is sent. Returns lines for the owner;
    `report` as for send."""
    _update(path, lambda r: r.get("shown_by") == draft_id and r.get("status") == PROPOSED,
            status=SHOWN, shown_at=_now())
    lines = []
    for r in load(path):
        if r.get("carried_by") == draft_id and r.get("status") == CONFIRMED:
            lines.append(send(r, path, runner, report)[1])
    return lines


def draft_dropped(draft_id, path=None):
    """The owner dropped the reply: nothing it showed was seen, and nothing
    it carried may go."""
    return _update(path, lambda r: draft_id and r.get("status") in OPEN and (
        r.get("shown_by") == draft_id or r.get("carried_by") == draft_id),
        status=DROPPED, drop_reason=f"draft {draft_id} dropped")


# --- what people read -----------------------------------------------------

LABELS = {
    "en": {"email": "Email from {addr}, not sent yet:",
           "myb_new": "Message to your caseworker on MyBenefits, not sent yet:",
           "myb_reply": "Reply on MyBenefits, in the conversation \"{subject}\", not sent yet:",
           "to": "To", "cc": "Cc", "subject": "Subject", "files": "Files",
           "quoted": "(the letter it answers is quoted under it)",
           "ask": "It goes out only after you write back that it should.",
           "not_sent": "(Nothing has been sent.)"},
    "uk": {"email": "Лист з {addr}, ще не надісланий:",
           "myb_new": "Повідомлення вашому працівнику в MyBenefits, ще не надіслане:",
           "myb_reply": "Відповідь у MyBenefits, у розмові \"{subject}\", ще не надіслана:",
           "to": "Кому", "cc": "Копія", "subject": "Тема", "files": "Файли",
           "quoted": "(лист, на який це відповідь, цитується під ним)",
           "ask": "Надішлю лише після того, як ви напишете, що можна.",
           "not_sent": "(Нічого не надіслано.)"},
    "ru": {"email": "Письмо с {addr}, пока не отправлено:",
           "myb_new": "Сообщение вашему работнику в MyBenefits, пока не отправлено:",
           "myb_reply": "Ответ в MyBenefits, в переписке \"{subject}\", пока не отправлен:",
           "to": "Кому", "cc": "Копия", "subject": "Тема", "files": "Файлы",
           "quoted": "(письмо, на которое это ответ, цитируется под ним)",
           "ask": "Отправлю только после того, как вы напишете, что можно.",
           "not_sent": "(Ничего не отправлено.)"},
}


def preview(record, lang="en"):
    """The whole message, as it will go, for the end of the reply."""
    L = LABELS.get((lang or "en")[:2], LABELS["en"])
    if record["kind"] == EMAIL:
        lines = [L["email"].format(addr=record.get("from_addr") or record.get("account")),
                 f"{L['to']}: {', '.join(record.get('to') or [])}"]
        if record.get("cc"):
            lines.append(f"{L['cc']}: {', '.join(record['cc'])}")
        lines.append(f"{L['subject']}: {record.get('subject') or ''}")
        if record.get("attachments"):
            lines.append(f"{L['files']}: " + ", ".join(
                os.path.basename(a) for a in record["attachments"]))
    else:
        lines = [L["myb_reply"].format(subject=record.get("subject") or "")
                 if record.get("conversation") else L["myb_new"]]
        if not record.get("conversation"):
            lines.append(f"{L['subject']}: {record.get('subject') or ''}")
        if record.get("attachments"):
            lines.append(f"{L['files']}: " + ", ".join(
                os.path.basename(a) for a in record["attachments"]))
    lines += ["", record.get("body") or ""]
    if record.get("ref"):
        lines += ["", L["quoted"]]
    lines += ["", L["ask"]]
    return "\n".join(lines)


def not_sent(lang="en"):
    """The line a reply gets when its turn proposed or confirmed something
    the watcher would not take, so the reply cannot read as a promise."""
    return LABELS.get((lang or "en")[:2], LABELS["en"])["not_sent"]


def describe(record):
    """One line, for logs and the owner."""
    if record.get("kind") == MYB_INCOME:
        return (f"MyBenefits paystub message {record.get('id')}: {record.get('subject') or ''}"
                + (f" ({len(record['attachments'])} file(s))" if record.get("attachments") else ""))
    if record.get("kind") == MYB_DECLARE:
        return (f"MyBenefits declaration {record.get('id')} for "
                f"{record.get('period') or '?'}: nobody outside Ontario")
    if record.get("kind") == EMAIL:
        return (f"email {record.get('id')} from {record.get('from_addr') or record.get('account')} "
                f"to {', '.join(record.get('to') or [])}: {record.get('subject') or ''}")
    return (f"MyBenefits message {record.get('id')}"
            + (f" on conversation {record['conversation']}" if record.get("conversation") else "")
            + f": {record.get('subject') or ''}")


def pending_note(watch, tools, path=None):
    """The paragraph that tells a turn what is waiting for this person's yes,
    and how to give it. `tools` maps a kind to the confirm command prefix,
    with {account} standing for the record's own account."""
    rows = waiting(watch, path)
    if not rows:
        return ""
    lines = []
    for r in rows:
        if r["status"] == SHOWN and r["kind"] in ASKED and r["kind"] in tools:
            run = tools[r["kind"]]
            if r["kind"] == MYB_INCOME:
                lines.append(
                    f"- {r['id']}: they were asked (at {r.get('shown_at')}) whether to send "
                    f"their GigHound paystubs not yet filed, from their shared Gmail, to "
                    f"MyBenefits. Only a clear yes to that is a yes: then run `{run} confirm "
                    f"{r['id']}` and say in one line that it goes now. If they say they had "
                    f"other income, or no, run `{run} decline {r['id']} <their reason in a "
                    f"few words>` and tell them in one line that nothing was sent. A bare "
                    f"\"no\" in answer to both questions at once answers the Ontario one "
                    f"only. Otherwise leave it.")
            else:
                lines.append(
                    f"- {r['id']}: they were asked (at {r.get('shown_at')}) whether they were "
                    f"outside Ontario in {r.get('period_name') or r.get('period')}, and to "
                    f"write \"No\" if not. If they say no (not away), run `{run} confirm "
                    f"{r['id']}` and say in one line it is answered. "
                    + (f"They already said they were away (\"{r['doubted']}\") and were "
                       f"asked again, warned that it may stop their supplements. If they "
                       f"still say they were away, or it is unclear, run `{run} decline "
                       f"{r['id']} <what they said>` and tell them in one line that the "
                       f"owner will look at it. "
                       if r.get("doubted") else
                       f"If they say they were away, or it is unclear, do not take it yet: "
                       f"run `{run} decline {r['id']} <what they said>` (the first one only "
                       f"marks it) and ask them once more, in two short sentences, whether "
                       f"they really were outside Ontario then, saying that a yes may stop "
                       f"their supplements and that if they were not away they should just "
                       f"write \"No\". ")
                    + "Otherwise leave it.")
        elif r["status"] == SHOWN and r["kind"] in tools:
            lines.append(f"- {describe(r)} -- shown to them at {r.get('shown_at')}, waiting "
                         f"for their yes. If their new message clearly says to send it as "
                         f"it is, run `{tools[r['kind']].format(account=r.get('account'))} "
                         f"confirm {r['id']}` and say it is "
                         f"on its way; if they want it changed, propose the changed one "
                         f"instead (it replaces this); otherwise leave it.")
        elif r["status"] == PROPOSED:
            lines.append(f"- {describe(r)} -- written, but the message showing it has not "
                         f"reached them yet, so it cannot be confirmed.")
        elif r["status"] == CONFIRMED:
            lines.append(f"- {describe(r)} -- confirmed; it goes with the reply that "
                         f"took their yes. Do not confirm it again.")
    if not lines:
        return ""
    return ("\nWaiting on this person's say-so (sent only on their yes, never on "
            "yours):\n" + "\n".join(lines) + "\n")
