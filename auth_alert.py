#!/usr/bin/env python3
"""Notice when the watchers' Claude auth is dying, and say so out of band.

The watchers answer WhatsApp by shelling out to `claude -p`. That call has its
own credentials, entirely separate from WhatsApp's, and when they lapse every
turn fails while the bridge stays perfectly healthy -- so the failure is
invisible from the outside. It happened on 2026-09-06: WhatsApp delivered a
reply reading "[claude] Failed to authenticate: OAuth session expired and could
not be refreshed", which is the CLI's error text passed through as if it were
an answer.

Three things follow from that, and this module is all three:

  - SIGNAL, don't just log. A failure nobody is told about is a failure that
    gets found days later.
  - WARN AHEAD. The credentials carry their own expiry timestamps, so the last
    working moment is knowable in advance. Reaching a user before the break is
    worth far more than reaching them after it.
  - WARN ONLY ABOUT THE CREDENTIAL IN FORCE. Two credentials can sit on the
    machine and only one is used; the other's clock breaks nothing. Warning
    about it trains the reader to ignore the alert, and ends in a subject
    line saying the watchers are down while they answer. See token_in_force().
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
CREDENTIALS_PATH = HOME / ".claude" / ".credentials.json"
MAIL_SEND = HOME / "mail" / "bin" / "mail-send"

# The long-lived token minted by `claude setup-token`, kept in the login
# keyring rather than in a file, and read only at the moment it is needed.
# Which keyring entry holds it is a per-machine choice, so it comes from the
# environment; the fallback is a name, not anybody's name.
KEYRING_SERVICE = os.environ.get(
    "CLAUDE_TOKEN_KEYRING_SERVICE") or "claude-code-token/anthropic.com"

# Both watcher units load this via EnvironmentFile=, so a line here is what
# moves them onto the token -- but the line names the keyring entry rather than
# carrying the token, and systemd/with-claude-token does the lookup at start.
ENV_FILE = ROOT / ".env"
TOKEN_ENV_VAR = "CLAUDE_CODE_OAUTH_TOKEN"
# What .env actually carries: the name of the keyring entry, not its value.
KEYRING_ENV_VAR = "CLAUDE_TOKEN_KEYRING_SERVICE"


def watcher_units():
    """The watcher units shipped alongside this script, discovered rather than
    listed: which watchers exist is a per-deployment choice, and a stale list
    here would silently leave one running on the dead credential. Marker is
    PartOf=whatsapp-mcp.service, the thing that makes a unit a watcher. Falls
    back to the direct watcher if the directory is missing."""
    units = []
    for unit in sorted((ROOT / "systemd").glob("*.service")):
        try:
            if "PartOf=whatsapp-mcp.service" in unit.read_text().splitlines():
                units.append(unit.name)
        except OSError:
            continue
    return tuple(units) or ("direct-session.service",)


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


def _ms_to_epoch(value):
    """Credential timestamps are epoch ms; tolerate seconds just in case."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n / 1000.0 if n > 1e11 else float(n)


def _login_problem(severity, text, facts):
    """A /login-only problem, dropped when that credential is not in use."""
    if login_session_unused():
        facts["login_session_unused"] = True
        return [], facts
    return [(severity, text)], facts


def login_session_unused():
    """True when the watchers are running on the long-lived keyring token.

    The `/login` session and the `setup-token` token are alternative
    credentials, not layers: whichever is in CLAUDE_CODE_OAUTH_TOKEN is the
    one every `claude -p` uses, and the other one's clock then decides
    nothing. Warning about an unused credential is how this alert ends up
    mailing daily, and eventually saying the watchers are down while they are
    answering perfectly well -- so when the token is in force the /login
    session is reported as context and never as a problem. It is still read:
    a human at a terminal uses it, and the facts are worth printing.

    Liveness is not inferred from this. check_claude_live() makes a real call
    with whatever credential is in force, so a dead token still fails loudly."""
    return bool(token_in_force()[0])


def token_in_force():
    """Is the long-lived token the credential the watchers use? (bool, why).

    Two ways it can be, and this process usually sees the second one. A
    watcher is launched through systemd/with-claude-token, which reads the
    keyring and puts the token in CLAUDE_CODE_OAUTH_TOKEN -- but this alert is
    started by its own timer with only EnvironmentFile=.env, so the token
    itself is not in its environment and looking for it alone would conclude
    the watchers are on /login when they are not. What .env does carry is
    CLAUDE_TOKEN_KEYRING_SERVICE, written by the switchover, naming where the
    token lives; a token actually stored there is what the next watcher start
    will use, so that is the honest test from out here."""
    if os.environ.get(TOKEN_ENV_VAR):
        return True, "CLAUDE_CODE_OAUTH_TOKEN is set in this environment"
    if not os.environ.get(KEYRING_ENV_VAR):
        return False, f"{KEYRING_ENV_VAR} is not set, so .env names no token"
    token, note = keyring_token()
    if not token:
        return False, f"{KEYRING_SERVICE} is named but holds no token ({note})"
    return True, f"the watchers start on the token at {KEYRING_SERVICE}"


def check_claude_credentials(now=None):
    """Expiry of the `/login` OAuth session, read straight from disk.

    Silent whenever login_session_unused(): facts only, no problems.

    Two clocks matter and they are not the same. accessToken.expiresAt lapses
    every few hours and is refreshed silently -- it says nothing about health.
    refreshTokenExpiresAt is the one that ends the session: once it passes,
    there is nothing left to refresh with and every `claude -p` fails. So the
    warning is driven by the refresh token, and the access token is reported
    only as context."""
    now = now or time.time()
    problems = []
    facts = {}
    try:
        with open(CREDENTIALS_PATH) as f:
            creds = json.load(f)
    except FileNotFoundError:
        return _login_problem("failed", "no Claude credentials file; the CLI is logged out", facts)
    except (OSError, json.JSONDecodeError) as exc:
        return _login_problem("failed", f"cannot read Claude credentials: {type(exc).__name__}", facts)

    oauth = creds.get("claudeAiOauth") or {}
    if not oauth:
        return _login_problem("failed", "credentials file has no claudeAiOauth section", facts)

    access_at = _ms_to_epoch(oauth.get("expiresAt"))
    session_at = _ms_to_epoch(oauth.get("refreshTokenExpiresAt"))
    facts["subscription"] = oauth.get("subscriptionType")
    if access_at:
        facts["access_token_expires_at"] = access_at
    if session_at:
        facts["session_expires_at"] = session_at
    if login_session_unused():
        facts["login_session_unused"] = True

    if session_at is None:
        # No stated session expiry: nothing to warn ahead about, and saying so
        # is better than silently reporting health we cannot see.
        problems.append(("unknown", "credentials carry no refresh-token expiry"))
    elif session_at <= now:
        problems.append(("failed", "the /login session has expired and cannot refresh"))
    elif session_at - now <= WARN_AHEAD_SECONDS:
        problems.append(("expiring", f"the /login session expires {fmt_when(session_at, now)}"))

    # The access token lapsing is normal, but if it is already stale AND we
    # cannot refresh, the next turn is the one that breaks.
    if access_at and access_at <= now and session_at and session_at <= now:
        problems.append(("failed", "access token stale with no usable refresh token"))
    if problems and login_session_unused():
        return [], facts
    return problems, facts


def check_cli_token(now=None):
    """Expiry of a long-lived `claude setup-token` token, if one is in use.

    Separate from the /login session and easy to forget precisely because it
    lasts so long. It is opaque, so the mint date recorded at the time we ran
    setup-token is the only handle on it; without that record we can say it is
    in use but not when it dies."""
    now = now or time.time()
    problems = []
    facts = {}
    # Not just this process's environment: the watchers get the token from the
    # keyring at start, so an entry named in .env is a token in use even
    # though the timer that runs this check never sees its value. Without
    # that, dropping the /login warning would leave no credential warnable at
    # all -- the used one invisible and the unused one silenced.
    in_force, why = token_in_force()
    if not in_force:
        return problems, facts
    facts["cli_token_in_use"] = True
    facts["cli_token_why"] = why

    state = load_state()
    minted = state.get("cli_token_minted_at")
    lifetime = state.get("cli_token_lifetime_seconds", 365 * 24 * 3600)
    if not minted:
        # An unrecorded mint date used to be reported as "unknown", which
        # mails about something nobody can answer: the token is opaque, so
        # the date is not recoverable, and a nag that cannot be acted on is
        # the same noise the /login warning was. First sight is a sound lower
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


def auth_status(env=None, timeout=30):
    """Run `claude auth status`, which answers as JSON. Returns (rc, payload, blob).

    payload["authMethod"] is the useful part: "claude.ai" means the /login
    session is what is in force, "oauth_token" means the long-lived token is.
    That is the only way to tell from outside which credential the watchers
    are actually running on, and so whether a transition has taken effect.

    It is NOT a health check. Measured 2026-09-09: with a garbage token in
    CLAUDE_CODE_OAUTH_TOKEN it still answers {"loggedIn": true} and exits 0,
    because it reports what is configured locally and never asks the server.
    A revoked-but-unexpired credential looks perfectly healthy here. Use
    probe_claude() for liveness."""
    try:
        proc = subprocess.run(["claude", "auth", "status"], env=env,
                              capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, {}, "timed out"
    except OSError as exc:
        return None, {}, f"cannot run the claude CLI: {type(exc).__name__}"
    blob = f"{proc.stdout}\n{proc.stderr}"
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        payload = {}
    return proc.returncode, payload, blob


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
    """Ask the server, which is the only check that cannot be stale.

    Two questions, deliberately separate: `claude auth status` says WHICH
    credential is configured (local, free, and blind to revocation), and
    probe_claude says whether it actually WORKS. Only the second can fail
    the run."""
    facts = {}
    if not shutil.which("claude"):
        return [("unknown", "the claude CLI is not on PATH")], facts

    broken = cli_breakage()
    if broken:
        facts["cli_broken"] = broken
        return [("broken", f"the claude CLI is installed but will not run ({broken}) "
                           "-- a broken install, not an auth problem")], facts

    rc, payload, _ = auth_status()
    if payload.get("authMethod"):
        facts["auth_method"] = payload["authMethod"]
    if payload.get("loggedIn") is False:
        return [("failed", "the claude CLI reports it is logged out")], facts

    ok, detail = probe_claude(timeout=timeout)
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
    for fn in (check_claude_credentials, check_cli_token, check_whatsapp):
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
    """Start a real login flow and return the URL it wants opened.

    The flow cannot be completed by us -- it ends in a browser, on whatever
    device is reading the alert -- but it can be *started* here, and the
    waiting process is what turns a visited URL back into working credentials.
    So it runs in a detached tmux window that stays alive after this function
    returns: leaving it running is the point, not an oversight.

    Returns (url, note). url is None when nothing could be scraped, and note
    always explains what happened, since an alert that silently lacks its link
    is worse than one that says why."""
    if not shutil.which("tmux"):
        return None, "tmux is not installed, so no login flow could be started"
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
        return None, f"could not start the login flow in tmux: {detail}"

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
                return u.rstrip(".,)"), f"login flow waiting in tmux window {session}:{window}"
        if urls:
            return urls[0].rstrip(".,)"), f"login flow waiting in tmux window {session}:{window}"

    return None, (f"the login flow started in tmux window {session}:{window} but "
                  f"printed no URL within {timeout}s -- attach and read it there")


def record_token_mint(now=None):
    """Remember when a long-lived token was minted, so it can be warned about."""
    state = load_state()
    state["cli_token_minted_at"] = now or time.time()
    save_state(state)


# --------------------------------------------------------------------------
# Transition: move the watchers onto the long-lived token before the
# /login session runs out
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


def verify_token(token, timeout=60):
    """Does this token actually work, right now?

    Checked before it is written anywhere. Installing an unverified token
    would replace a credential that is merely expiring with one that does not
    work at all -- turning a warning into an outage, which is the exact
    opposite of the point.

    This makes a real API call. An earlier version asked `claude auth status`,
    which answers "logged in" for any syntactically plausible string and so
    verified nothing at all."""
    env = dict(os.environ, **{TOKEN_ENV_VAR: token})
    ok, detail = probe_claude(env=env, timeout=timeout)
    if ok is False:
        return False, detail
    if ok is None:
        # Could not find out. Refuse rather than install on a maybe: the whole
        # point of verifying is not to replace an expiring credential with a
        # dead one.
        return False, f"could not verify ({detail})"
    return True, detail


def read_env_file():
    """Parse .env into an ordered list of (key, value) plus raw comment lines.

    Rewritten rather than appended to, so a second transition replaces the
    token instead of stacking a duplicate the shell would silently resolve by
    last-wins while systemd resolved it the same way for different reasons."""
    lines = []
    try:
        with open(ENV_FILE) as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        pass
    return lines


def enable_keyring_token_in_env(service=KEYRING_SERVICE):
    """Point .env at the keyring entry -- never write the token itself.

    A token in .env would be a plaintext credential sitting on disk forever,
    surviving in backups and in anything that ever copies the file. The
    keyring already stores it properly, so .env records only WHERE it lives;
    systemd/with-claude-token does the lookup at start, and the token exists
    only in the service's environment block.

    (The lookup cannot live in .env itself: systemd's EnvironmentFile= is a
    literal KEY=value parser with no command substitution, so a $(...) there
    would reach the watcher as that literal text. The relaunch scripts, which
    source .env through the shell, would expand it -- and the two paths
    disagreeing silently is worse than either.)"""
    lines = read_env_file()
    out, replaced = [], False
    for line in lines:
        # Drop any token that a previous version of this wrote, along with
        # duplicate references: the file should end up naming the keyring once
        # and holding no credential at all.
        if re.match(rf"\s*(export\s+)?{TOKEN_ENV_VAR}\s*=", line):
            continue
        if re.match(rf"\s*(export\s+)?{KEYRING_ENV_VAR}\s*=", line):
            if not replaced:
                out.append(f"{KEYRING_ENV_VAR}={service}")
                replaced = True
            continue
        out.append(line)
    if not replaced:
        if out and out[-1].strip():
            out.append("")
        out += [
            "# Where the long-lived `claude setup-token` token lives. Set by",
            "# auth_alert.py when the /login session neared expiry; the token",
            "# itself stays in the keyring and is fetched at service start by",
            "# systemd/with-claude-token.",
            f"{KEYRING_ENV_VAR}={service}",
        ]

    tmp = ENV_FILE.with_suffix(".env.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(out) + "\n")
    os.replace(tmp, ENV_FILE)
    os.chmod(ENV_FILE, 0o600)
    return replaced


def restart_watchers():
    """Pick up the new environment. EnvironmentFile is read at start, so a
    running watcher keeps the old credential until it is restarted.

    `try-restart` rather than `restart`: a watcher that is deliberately stopped
    must stay stopped. On 2026-10-05 a credential rotation used `restart` and
    so started the retired family watcher, which then worked through three days
    of backlog and posted six replies into that group."""
    results = []
    for unit in watcher_units():
        try:
            proc = subprocess.run(["systemctl", "--user", "try-restart", unit],
                                  capture_output=True, text=True, timeout=120)
            results.append((unit, proc.returncode == 0,
                            (proc.stderr or "").strip()[:120]))
        except (subprocess.TimeoutExpired, OSError) as exc:
            results.append((unit, False, type(exc).__name__))
    return results


def transition_to_cli_token(now=None, force=False):
    """Move the watchers from the /login session onto the long-lived token.

    The /login session is the credential that dies on a schedule; the token
    minted by `claude setup-token` lasts about a year. Swapping to it before
    the session lapses converts an outage into a no-op, and is something the
    machine can do unattended at 3am -- which is the point, since that is when
    expiries actually land.

    Refuses to act unless the token verifies first, and reports what it did
    either way. Returns (moved, note)."""
    now = now or time.time()
    rc, payload, _ = auth_status()
    if not force and payload.get("authMethod") == "oauth_token":
        return False, "already running on the long-lived token"

    token, note = keyring_token()
    if not token:
        return False, f"no long-lived token to switch to: {note}"

    ok, detail = verify_token(token)
    if not ok:
        return False, f"the stored long-lived token does not work ({detail}); not installing it"

    replaced = enable_keyring_token_in_env()
    state = load_state()
    # The token is opaque, so its true mint date is unknowable from here. First
    # sight is a lower bound, and recording it is what makes the year-out
    # expiry warnable at all -- flagged as approximate so it is not mistaken
    # for a real mint date.
    state.setdefault("cli_token_minted_at", now)
    state.setdefault("cli_token_mint_date_is_estimate", True)
    state["cli_token_installed_at"] = now
    save_state(state)

    restarts = restart_watchers()
    failed = [u for u, ok_, _ in restarts if not ok_]
    verb = "re-pointed" if replaced else "pointed"
    if failed:
        return True, (f"{verb} .env at the keyring token, but could not restart: "
                      f"{', '.join(failed)} -- they keep the old credential until restarted")
    return True, (f"{verb} .env at the keyring token and restarted "
                  f"{', '.join(u for u, _, _ in restarts)}")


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


def compose_message(severity, problems, facts, url, url_note, now=None,
                    transition_note=None):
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

    if transition_note:
        lines += ["", f"  Automatic switchover: {transition_note}."]

    if facts.get("session_expires_at"):
        unused = " (unused)" if facts.get("login_session_unused") else ""
        lines += ["", f"  /login session expires:  {fmt_when(facts['session_expires_at'], now)}{unused}"]
    if facts.get("access_token_expires_at"):
        lines.append(f"  access token expires:    {fmt_when(facts['access_token_expires_at'], now)}")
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
            "   That window is what turns your sign-in back into working",
            "   credentials, so leave it running until it says it is done.)",
        ]
    else:
        lines += ["", f"  No authorization URL could be minted: {url_note}."]

    lines += [
        "",
        f"  Or on {HOST_LABEL} directly:",
        "    claude auth login          # sign in again",
        "    claude setup-token         # mint a long-lived token instead",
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

    # Try to fix it before reporting it. The /login session is the credential
    # that dies on a schedule, and there is usually a long-lived token sitting
    # in the keyring that does not -- so the useful thing to do at 3am is to
    # switch over, then send mail saying so, rather than send mail asking a
    # sleeping person to do what this could have done itself.
    transition_note = None
    if severity in ("failed", "expiring") and facts.get("auth_method") != "oauth_token":
        moved, transition_note = transition_to_cli_token(now)
        log(f"transition: {transition_note}")
        if moved:
            severity, problems, facts = check_all(now)
            facts["transitioned"] = True

    if severity == "ok" and not force and not facts.get("transitioned"):
        # Clear the history so the next genuine failure is treated as fresh
        # and gets an immediate email rather than inheriting an old cooldown.
        if state.pop("first_alert_at", None) or state.pop("last_email_at", None):
            save_state(state)
            log("auth healthy again; alert history cleared")
        else:
            log("auth healthy")
        return 0

    # A switchover is a one-off change of which credential is in force, and the
    # next thing to expire is now a different clock. Worth saying once even
    # though the rate limit would otherwise swallow it.
    send, reason = should_email(state, severity, now,
                               force or bool(facts.get("transitioned")))
    url, url_note = (None, "not attempted")
    if mint and (send or force) and not facts.get("transitioned") and severity != "broken":
        url, url_note = mint_auth_url()

    body = compose_message(severity, problems, facts, url, url_note, now,
                           transition_note=transition_note)
    subject = {
        "broken": f"[{HOST_LABEL}] claude CLI is BROKEN -- WhatsApp watchers are down",
        "failed": f"[{HOST_LABEL}] Claude auth FAILED -- WhatsApp watchers are down",
        "switched": f"[{HOST_LABEL}] Claude auth switched to the long-lived token",
        "expiring": f"[{HOST_LABEL}] Claude auth expires soon",
        "unknown": f"[{HOST_LABEL}] Claude auth could not be checked",
        "ok": f"[{HOST_LABEL}] Claude auth is healthy",
    }["switched" if facts.get("transitioned") and severity == "ok" else severity]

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
