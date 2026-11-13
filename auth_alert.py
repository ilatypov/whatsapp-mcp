#!/usr/bin/env python3
"""Notice when the watchers' Claude auth is dying, and say so out of band.

The watchers answer WhatsApp by shelling out to `claude -p`. That call has its
own credentials, entirely separate from WhatsApp's, and when they lapse every
turn fails while the bridge stays perfectly healthy -- so the failure is
invisible from the outside. It happened on 2026-09-06: WhatsApp delivered a
reply reading "[claude] Failed to authenticate: OAuth session expired and could
not be refreshed", which is the CLI's error text passed through as if it were
an answer.

Four things follow from that, and this module is all three:

  - SIGNAL, don't just log. A failure nobody is told about is a failure that
    gets found days later.
  - WARN AHEAD. The credentials carry their own expiry timestamps, so the last
    working moment is knowable in advance. Reaching a user before the break is
    worth far more than reaching them after it.
  - CHECK THE CREDENTIAL IN FORCE. The watchers run on the long-lived token
    in the keyring, so that token is the only credential examined here. The
    /login session is a person's at a terminal: its clock breaks nothing, and
    probing with it on 2026-11-06 reported the watchers down, every six hours,
    while they answered. See token_env().
  - USE A CHANNEL THAT SURVIVES THE FAILURE. WhatsApp is the obvious place to
    shout, and usually works -- Claude auth and WhatsApp auth fail
    independently. But "usually" is the wrong bar for the one message whose
    whole job is to arrive when something is broken, and a WhatsApp deauth
    takes out that channel precisely when it is needed. So every signal also
    goes by email, which depends on neither.

Email is rate limited (see should_email): one a day while the problem is fresh,
one a month once it is clearly not being acted on, so a months-long outage
cannot turn the mailbox into a place alerts go to be ignored.

NEVER puts a credential in a signal. mint_auth_url returns an *authorization*
URL -- the page you log in to, useless without an Anthropic login -- and
redact() scrubs anything token-shaped out of every outgoing body as a
belt-and-braces second line of defence.
"""

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from wa_watcher_common import PROJECT_DIR, local_stamp

# Which machine the alert is about. It reaches a mailbox that may carry
# alerts from more than one, so the name has to be in the subject line -- and
# a machine's name identifies somebody's server, so it is read from the host
# rather than written down here. WHATSAPP_HOST_LABEL overrides it where the
# fully-qualified name is not the one a person would recognize.
HOST_LABEL = os.environ.get("WHATSAPP_HOST_LABEL", "").strip() or socket.getfqdn()
# Where this checkout is, for the commands the alert tells a reader to run.
NUDGE_CMD = os.path.join(PROJECT_DIR, "auth-nudge")
NUDGE_PY = os.path.join(PROJECT_DIR, "auth_alert.py")

HOME = Path(os.path.expanduser("~"))
ROOT = Path(__file__).resolve().parent
STATE_PATH = ROOT / "auth_alert_state.json"
LOG_PATH = ROOT / "auth_alert.log"
MAIL_SEND = HOME / "mail" / "bin" / "mail-send"

# The long-lived token minted by `claude setup-token`, kept in the login
# keyring rather than in a file, and read only at the moment it is needed.
# Which keyring entry holds it is a per-machine choice, so it comes from the
# environment; the fallback is a name, not anybody's name.
KEYRING_SERVICE = os.environ.get(
    "CLAUDE_TOKEN_KEYRING_SERVICE") or "claude-code-token/anthropic.com"

# systemd/with-claude-token puts the token here for a watcher; the timer that
# runs this check gets only .env, which names the keyring entry.
TOKEN_ENV_VAR = "CLAUDE_CODE_OAUTH_TOKEN"


# Warn while there is still time to act. Three days survives a weekend, which
# is when an expiry left to run out would otherwise land.
WARN_AHEAD_SECONDS = 3 * 24 * 3600

# One a day while the problem is fresh, one a month after that. The switch is
# deliberately early: if a week of daily mail has not produced a fix, more
# daily mail is not the missing ingredient.
DAILY_PHASE_SECONDS = 7 * 24 * 3600
ONE_DAY = 24 * 3600
ONE_MONTH = 30 * 24 * 3600

BRIDGE_SEND_URL = "http://localhost:8080/api/send"

# What the CLI says when its credentials are past saving. Matched loosely: the
# wording is not ours and will drift, so anything auth-shaped counts, and a
# false positive costs one unnecessary email while a false negative costs the
# entire point of this module.
AUTH_FAILURE_PATTERNS = (
    "oauth session expired",
    "could not be refreshed",
    "failed to authenticate",
    "authentication_error",
    "invalid api key",
    "please run /login",
    "credentials have expired",
    "unauthorized",
    # Revocation, which is not expiry: the stored expiry is still in the
    # future, so only a live call ever sees these.
    "has been revoked",
    "token is invalid",
    "oauth token expired",
)

# Anything shaped like a bearer token or long-lived key, redacted before send.
SECRET_RE = re.compile(
    r"\b(sk-[A-Za-z0-9_\-]{16,}"
    r"|[A-Za-z0-9_\-]{40,}\.[A-Za-z0-9_\-]{20,}"
    r"|(?:access|refresh|bearer|api)[-_ ]?(?:token|key)\s*[:=]\s*\S+)",
    re.I,
)


def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass
    return line


def redact(text):
    """Strip anything token-shaped from text bound for WhatsApp or email.

    mint_auth_url is already supposed to hand back a URL and nothing else, so
    reaching this is a bug rather than a routine event -- but the cost of the
    bug is a credential in a mailbox, which is worth a second check."""
    return SECRET_RE.sub("<redacted>", text or "")


def load_state():
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state):
    tmp = STATE_PATH.with_suffix(".json.tmp")
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
    tmp.replace(STATE_PATH)


# --------------------------------------------------------------------------
# Detection
# --------------------------------------------------------------------------

def looks_like_auth_failure(text):
    """Is this CLI output the auth failure, rather than any other error?

    Used by the watchers on the text of a failed `claude -p` turn, so a lapse
    is reported the moment it bites rather than waiting for the next scheduled
    check."""
    low = (text or "").lower()
    return any(p in low for p in AUTH_FAILURE_PATTERNS)


def check_cli_token(now=None):
    """Expiry of the long-lived `claude setup-token` token.

    Easy to forget precisely because it lasts so long. It is opaque, so the
    mint date recorded at the time we ran setup-token is the only handle on
    it; without that record we can say it is in use but not when it dies. A
    token that cannot be found is check_claude_live's to report."""
    now = now or time.time()
    problems = []
    facts = {}
    if not token_env()[0]:
        return problems, facts
    facts["cli_token_in_use"] = True

    state = load_state()
    minted = state.get("cli_token_minted_at")
    lifetime = state.get("cli_token_lifetime_seconds", 365 * 24 * 3600)
    if not minted:
        # An unrecorded mint date used to be reported as "unknown", which
        # mails about something nobody can answer: the token is opaque, so
        # the date is not recoverable, and a nag that cannot be acted on is
        # only noise. First sight is a sound lower
        # bound -- the token cannot have been minted after this machine saw
        # it -- so record that, flagged as an estimate, and warn off it.
        minted = now
        state["cli_token_minted_at"] = minted
        state["cli_token_mint_date_is_estimate"] = True
        save_state(state)

    expires_at = minted + lifetime
    facts["cli_token_expires_at"] = expires_at
    if state.get("cli_token_mint_date_is_estimate"):
        facts["cli_token_expiry_is_estimate"] = True
    if expires_at <= now:
        problems.append(("failed", "the long-lived CLI token has expired"))
    elif expires_at - now <= WARN_AHEAD_SECONDS:
        problems.append(("expiring", f"the long-lived CLI token expires {fmt_when(expires_at, now)}"))
    return problems, facts


def probe_claude(env=None, timeout=120):
    """Make a real (tiny) API call and see whether the credentials are accepted.

    The only check that talks to the server, and therefore the only one that
    catches a REVOKED credential -- which is the failure that actually
    happened on 2026-09-09, and which every local check calls healthy because
    the stored expiry is still in the future.

    Costs a fraction of a cent per run. That is the price of the check being
    real, and at four scheduled runs a day it is noise next to a watcher
    outage nobody notices for hours.

    Returns (ok, detail). ok is None when the answer is inconclusive -- a
    missing CLI, a timeout, a network outage -- which must never be reported
    as an auth failure, or every flaky moment mails the user.

    Note the CLI exits 0 even when authentication fails, printing the error
    where the answer goes (the same shape that made the original outage
    invisible), so the text is what decides, never the return code."""
    if not shutil.which("claude"):
        return None, "the claude CLI is not on PATH"
    try:
        proc = subprocess.run(
            ["claude", "-p", "say ok", "--max-turns", "1"],
            env=env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "the probe call timed out"
    except OSError as exc:
        return None, f"cannot run the claude CLI: {type(exc).__name__}"

    blob = f"{proc.stdout}\n{proc.stderr}".strip()
    if looks_like_auth_failure(blob):
        first = next((l.strip() for l in blob.splitlines() if l.strip()), "no output")
        return False, redact(first)[:200]
    if proc.returncode != 0 and not proc.stdout.strip():
        # Failed without saying anything auth-shaped: a network or service
        # problem, not evidence about the credentials.
        return None, f"the probe call failed (rc={proc.returncode})"
    return True, "credentials accepted"


def cli_breakage(timeout=30):
    """Why the claude CLI cannot be executed at all, or None when it can.

    Not an auth question, and it must not be reported as one. On 2026-10-09 an
    auto-update ran under npm 12, which blocks install scripts by default, so
    the package's postinstall (install.cjs, which puts the native binary at
    bin/claude.exe) never ran and every exec failed with ENOEXEC. Every turn
    and every check failed with it, and what the owner saw first was an
    expired-token line -- so they rotated a token that was fine."""
    try:
        subprocess.run(["claude", "--version"], capture_output=True,
                       text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    except OSError as exc:
        return exc.strerror or type(exc).__name__
    return None


def check_claude_live(timeout=120):
    """Ask the server, with the token the watchers run on, whether it works.

    The only check that cannot be stale. The token goes into the probe's own
    environment because a bare `claude -p` from this timer would fall through
    to the /login session and report on that instead."""
    facts = {}
    if not shutil.which("claude"):
        return [("unknown", "the claude CLI is not on PATH")], facts

    broken = cli_breakage()
    if broken:
        facts["cli_broken"] = broken
        return [("broken", f"the claude CLI is installed but will not run ({broken}) "
                           "-- a broken install, not an auth problem")], facts

    env, note = token_env()
    if not env:
        return [("failed", f"the long-lived token cannot be read: {note}")], facts

    ok, detail = probe_claude(env=env, timeout=timeout)
    if ok is False:
        return [("failed", f"a live API call was rejected: {detail}")], facts
    if ok is None:
        return [("unknown", detail)], facts
    return [], facts


def check_whatsapp(now=None):
    """Is the bridge still paired with WhatsApp?

    Not the failure that prompted this module, but the one that would silence
    its WhatsApp half -- which is the whole reason the email path exists. The
    device row disappearing is what an unlink from the phone looks like."""
    problems = []
    facts = {}
    db = ROOT / "whatsapp-bridge" / "store" / "whatsapp.db"
    if not db.exists():
        return [("failed", "the WhatsApp session store is missing; the bridge must re-pair by QR")], facts
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            devices = [r[0] for r in con.execute("select jid from whatsmeow_device")]
        finally:
            con.close()
    except Exception as exc:  # sqlite3 raises a family of errors; none are fatal here
        return [("unknown", f"cannot read the WhatsApp session store: {type(exc).__name__}")], facts

    facts["whatsapp_devices"] = len(devices)
    if not devices:
        problems.append(("failed", "the bridge is no longer paired with WhatsApp; it needs a QR re-pair"))
    return problems, facts


def check_all(now=None):
    """Every signal, worst-first. Returns (severity, problems, facts)."""
    now = now or time.time()
    problems, facts = [], {}
    for fn in (check_cli_token, check_whatsapp):
        p, f = fn(now)
        problems += p
        facts.update(f)
    p, f = check_claude_live()
    problems += p
    facts.update(f)

    if any(sev == "broken" for sev, _ in problems):
        severity = "broken"
    elif any(sev == "failed" for sev, _ in problems):
        severity = "failed"
    elif any(sev == "expiring" for sev, _ in problems):
        severity = "expiring"
    elif any(sev == "unknown" for sev, _ in problems):
        severity = "unknown"
    else:
        severity = "ok"
    return severity, problems, facts


def fmt_when(epoch, now=None):
    now = now or time.time()
    delta = epoch - now
    stamp = local_stamp(epoch)
    if delta < 0:
        return f"{stamp} (expired {fmt_duration(-delta)} ago)"
    return f"{stamp} (in {fmt_duration(delta)})"


def fmt_duration(seconds):
    seconds = int(max(0, seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


# --------------------------------------------------------------------------
# Minting the reauth URL
# --------------------------------------------------------------------------

def mint_auth_url(session="services", window="auth-reauth", timeout=45):
    """Start a real `claude setup-token` flow and return the URL it wants opened.

    The flow cannot be completed by us -- it ends in a browser, on whatever
    device is reading the alert -- but it can be *started* here, and the
    waiting process is what turns a visited URL back into working credentials.
    So it runs in a detached tmux window that stays alive after this function
    returns: leaving it running is the point, not an oversight.

    Returns (url, note). url is None when nothing could be scraped, and note
    always explains what happened, since an alert that silently lacks its link
    is worse than one that says why."""
    if not shutil.which("tmux"):
        return None, "tmux is not installed, so no setup-token flow could be started"
    if not shutil.which("claude"):
        return None, "the claude CLI is not on PATH"

    # A stale window from an earlier attempt holds a URL whose flow may already
    # be dead; start clean rather than scrape something expired.
    subprocess.run(["tmux", "kill-window", "-t", f"{session}:{window}"],
                   capture_output=True)
    started = subprocess.run(
        ["tmux", "new-window", "-d", "-t", session, "-n", window, "claude setup-token"],
        capture_output=True, text=True)
    if started.returncode != 0:
        detail = (started.stderr or "").strip()[:120]
        return None, f"could not start the setup-token flow in tmux: {detail}"

    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(2)
        cap = subprocess.run(
            ["tmux", "capture-pane", "-J", "-p", "-t", f"{session}:{window}"],
            capture_output=True, text=True)
        urls = re.findall(r"https://\S+", cap.stdout or "")
        # Prefer an authorize URL; fall back to any https URL the flow printed.
        for u in urls:
            if "authorize" in u or "oauth" in u:
                return u.rstrip(".,)"), f"setup-token flow waiting in tmux window {session}:{window}"
        if urls:
            return urls[0].rstrip(".,)"), f"setup-token flow waiting in tmux window {session}:{window}"

    return None, (f"the setup-token flow started in tmux window {session}:{window} but "
                  f"printed no URL within {timeout}s -- attach and read it there")


def record_token_mint(now=None):
    """Remember when a long-lived token was minted, so it can be warned about."""
    state = load_state()
    state["cli_token_minted_at"] = now or time.time()
    save_state(state)


# --------------------------------------------------------------------------
# The long-lived token
# --------------------------------------------------------------------------

def keyring_token():
    """The long-lived token, read from the login keyring at point of use.

    Never cached, never logged, never passed as an argument -- argv is visible
    to every process on the box via ps, so this only ever travels in an
    environment block or straight into a 0600 file."""
    try:
        import keyring
    except ImportError:
        return None, "the python keyring module is not installed"
    try:
        token = keyring.get_password(KEYRING_SERVICE, os.environ.get("USER", ""))
    except Exception as exc:  # a locked or absent keyring raises many types
        return None, f"cannot read the keyring: {type(exc).__name__}"
    if not token:
        return None, (f"no token stored at {KEYRING_SERVICE} for "
                      f"{os.environ.get('USER', '<unset>')}")
    return token, "found"


def token_env():
    """The environment a probe needs to use the watchers' token. (env, note).

    A watcher already has the token in its environment, put there by
    systemd/with-claude-token. This check's timer does not, so it reads the
    same keyring entry. env is None when there is no token to be had."""
    if os.environ.get(TOKEN_ENV_VAR):
        return dict(os.environ), "from this environment"
    token, note = keyring_token()
    if not token:
        return None, note
    return dict(os.environ, **{TOKEN_ENV_VAR: token}), note


# --------------------------------------------------------------------------
# Signalling
# --------------------------------------------------------------------------

def should_email(state, severity, now=None, force=False):
    """Rate limit: one a day while fresh, one a month once it is stale.

    Returns (send, reason). A nudge is the user asking directly, so it always
    sends -- the limit exists to stop unattended repetition, not to argue with
    someone who typed the command."""
    now = now or time.time()
    if force:
        return True, "nudged"
    if severity == "ok":
        return False, "nothing wrong"

    last = state.get("last_email_at")
    if not last:
        return True, "first alert"

    first = state.get("first_alert_at", last)
    # Age of the *problem*, not of the last mail: a week of daily alerts means
    # daily alerts are not working, whenever the most recent one went out.
    if now - first <= DAILY_PHASE_SECONDS:
        interval, phase = ONE_DAY, "daily"
    else:
        interval, phase = ONE_MONTH, "monthly"

    if now - last >= interval:
        return True, f"{phase} interval elapsed"
    wait = interval - (now - last)
    return False, f"{phase} rate limit, {fmt_duration(wait)} to go"


def compose_message(severity, problems, facts, url, url_note, now=None):
    """The alert body. Same text by email and WhatsApp, so there is one story."""
    now = now or time.time()
    head = {
        "broken": f"The claude CLI on {HOST_LABEL} is broken -- the WhatsApp watchers cannot answer.",
        "failed": f"Claude auth has FAILED on {HOST_LABEL} -- the WhatsApp watchers cannot answer.",
        "expiring": f"Claude auth on {HOST_LABEL} is about to expire.",
        "unknown": f"Claude auth on {HOST_LABEL} could not be fully checked.",
        "ok": f"Claude auth on {HOST_LABEL} is healthy.",
    }[severity]

    lines = [head, ""]
    for sev, text in problems:
        lines.append(f"  [{sev}] {text}")
    if not problems:
        lines.append("  (no problems found)")

    lines.append("")
    if facts.get("cli_token_expires_at"):
        approx = " (estimated)" if facts.get("cli_token_expiry_is_estimate") else ""
        lines.append(f"  CLI token expires:       {fmt_when(facts['cli_token_expires_at'], now)}{approx}")
    elif facts.get("cli_token_in_use"):
        lines.append("  CLI token:               in use, mint date unknown")
    if facts.get("whatsapp_devices") is not None:
        lines.append(f"  WhatsApp paired devices: {facts['whatsapp_devices']}")

    lines += ["", "To fix it:"]
    if severity == "broken":
        lines += [
            "",
            "  The credentials were not checked and are probably fine; do not rotate them.",
            f"  Reinstall the native binary on {HOST_LABEL}:",
            "    node \"$(npm root -g)/@anthropic-ai/claude-code/install.cjs\"",
            "  and if npm blocked the update's install script (npm >= 12):",
            "    npm config set allow-scripts=@anthropic-ai/claude-code --location=user",
            "",
            f"Checked at {local_stamp(now)}.",
        ]
        return redact("\n".join(lines))
    if url:
        lines += [
            "",
            "  Open this authorization URL and finish signing in:",
            f"    {url}",
            f"  ({url_note}.",
            "   That window prints the new token when you are done; it then",
            f"   goes into the keyring entry {KEYRING_SERVICE}.)",
        ]
    else:
        lines += ["", f"  No authorization URL could be minted: {url_note}."]

    lines += [
        "",
        f"  Or on {HOST_LABEL} directly:",
        "    claude setup-token         # mint a new long-lived token",
        f"    python3 {NUDGE_PY} --record-token-mint",
        "",
        f"To ask for a fresh alert with a new URL (a 'nudge'), run this on {HOST_LABEL}:",
        "",
        f"    {NUDGE_CMD}",
        "",
        f"  (that is  python3 {NUDGE_PY} --nudge  -- it re-checks,",
        "   mints a new URL, and emails it regardless of the rate limit)",
        "",
        f"Checked at {local_stamp(now)}.",
    ]
    return redact("\n".join(lines))


def send_whatsapp(text, chat_jid, prefix="[auth] "):
    """Best effort. Usually works -- Claude auth and WhatsApp auth are
    independent -- but it is the channel most likely to be gone in the case
    that matters most, which is why it never gates the email."""
    if not chat_jid:
        return False, "no chat JID configured"
    body = json.dumps({"recipient": chat_jid, "message": f"{prefix}{text}"}).encode()
    req = urllib.request.Request(BRIDGE_SEND_URL, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode())
        return bool(payload.get("success")), payload.get("message", "")
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        return False, f"{type(exc).__name__}"


def send_email(subject, body, to_addr, account):
    """The channel that does not depend on anything this alert is about."""
    if not to_addr:
        return False, "no recipient configured (set AUTH_ALERT_EMAIL_TO)"
    if not MAIL_SEND.exists():
        return False, f"{MAIL_SEND} not found"
    try:
        proc = subprocess.run(
            [str(MAIL_SEND), "--account", account, "--to", to_addr,
             "--subject", subject, "--body-file", "-", "--execute"],
            input=body, capture_output=True, text=True, timeout=180)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"{type(exc).__name__}"
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout).strip()[:200]
    return True, "sent"


def alert(force=False, mint=True, now=None):
    """Check, then signal if there is anything to say. The whole job."""
    now = now or time.time()
    severity, problems, facts = check_all(now)
    state = load_state()

    if severity == "ok" and not force:
        # Clear the history so the next genuine failure is treated as fresh
        # and gets an immediate email rather than inheriting an old cooldown.
        if state.pop("first_alert_at", None) or state.pop("last_email_at", None):
            save_state(state)
            log("auth healthy again; alert history cleared")
        else:
            log("auth healthy")
        return 0

    send, reason = should_email(state, severity, now, force)
    url, url_note = (None, "not attempted")
    if mint and (send or force) and severity != "broken":
        url, url_note = mint_auth_url()

    body = compose_message(severity, problems, facts, url, url_note, now)
    subject = {
        "broken": f"[{HOST_LABEL}] claude CLI is BROKEN -- WhatsApp watchers are down",
        "failed": f"[{HOST_LABEL}] Claude auth FAILED -- WhatsApp watchers are down",
        "expiring": f"[{HOST_LABEL}] Claude auth expires soon",
        "unknown": f"[{HOST_LABEL}] Claude auth could not be checked",
        "ok": f"[{HOST_LABEL}] Claude auth is healthy",
    }[severity]

    # WhatsApp first: when it works it is the fastest way to be seen, and its
    # result is worth recording either way.
    wa_ok, wa_detail = send_whatsapp(
        body, os.environ.get("WHATSAPP_DIRECT_CHAT_JID"))
    log(f"whatsapp signal: {'sent' if wa_ok else 'FAILED: ' + str(wa_detail)}")

    if not send:
        log(f"email suppressed ({reason}); severity={severity}")
        return 1 if severity in ("failed", "broken") else 0

    ok, detail = send_email(subject, body,
                            os.environ.get("AUTH_ALERT_EMAIL_TO"),
                            os.environ.get("AUTH_ALERT_EMAIL_ACCOUNT", "yahoo"))
    log(f"email signal ({reason}): {'sent' if ok else 'FAILED: ' + str(detail)}")
    if ok:
        state["last_email_at"] = now
        state.setdefault("first_alert_at", now)
        state["last_severity"] = severity
        save_state(state)
    return 1 if severity in ("failed", "broken") else 0


def report_failure_from_watcher(text, now=None):
    """Entry point for the watchers: this turn's output looks like auth death.

    Kept cheap and swallowing its own errors -- it runs inside a reply path,
    and an alerting bug must never be what stops a watcher from working."""
    try:
        if not looks_like_auth_failure(text):
            return False
        log(f"watcher reported an auth failure: {redact(text)[:200]}")
        alert(force=False, now=now)
        return True
    except Exception as exc:  # never let alerting break the caller
        try:
            log(f"auth alert itself failed: {type(exc).__name__}: {exc}")
        except Exception:
            pass
        return False


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true",
                    help="check and signal if needed (the scheduled default)")
    ap.add_argument("--nudge", action="store_true",
                    help="force a fresh signal with a new URL, ignoring the rate limit")
    ap.add_argument("--status", action="store_true",
                    help="print health and exit; sends nothing")
    ap.add_argument("--mint", action="store_true",
                    help="mint an authorization URL and print it; sends nothing")
    ap.add_argument("--record-token-mint", action="store_true",
                    help="record that a long-lived token was minted just now")
    args = ap.parse_args()

    if args.record_token_mint:
        record_token_mint()
        print("recorded; the CLI token's expiry can now be warned about")
        return 0

    if args.mint:
        url, note = mint_auth_url()
        print(url or f"(no URL: {note})")
        return 0 if url else 1

    if args.status:
        severity, problems, facts = check_all()
        print(compose_message(severity, problems, facts, None, "not attempted"))
        return 0 if severity in ("ok", "unknown") else 1

    return alert(force=args.nudge)


if __name__ == "__main__":
    sys.exit(main())
