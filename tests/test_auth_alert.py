"""Tests for auth_alert.py.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

Nothing here touches the real credentials, the real .env, the real keyring,
the real log or state file, or
sends anything: every path that would leave the process is patched, and the
files under test are built in a temporary directory. The keyring is never
consulted at all -- a test that reads a live credential is a test that leaks
one into a log the moment it fails.
"""

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import auth_alert  # noqa: E402

# The exact text the CLI produced on 2026-09-06, which the direct watcher then
# relayed to WhatsApp as though it were an answer. This string is the reason
# the module exists, so it is the first thing that must keep matching.
REAL_FAILURE = "Failed to authenticate: OAuth session expired and could not be refreshed"

DAY = 24 * 3600

# The log and the state file default to the real ones in the repo root, and a
# test that reaches log() or the alert path writes there. It did: REAL_FAILURE
# and "auth alert itself failed: RuntimeError: boom" sat in the live log on
# 2026-10-08 and 2026-10-09, read during an outage as real failures. A test
# that wants its own path still patches over this one.
_scratch = None
_module_patches = []


def setUpModule():
    global _scratch
    _scratch = tempfile.TemporaryDirectory()
    for name in ("LOG_PATH", "STATE_PATH"):
        p = patch.object(auth_alert, name, Path(_scratch.name) / name.lower())
        p.start()
        _module_patches.append(p)


def tearDownModule():
    for p in reversed(_module_patches):
        p.stop()
    _module_patches.clear()
    _scratch.cleanup()


class LooksLikeAuthFailureTest(unittest.TestCase):
    def test_matches_the_failure_that_prompted_this(self):
        self.assertTrue(auth_alert.looks_like_auth_failure(REAL_FAILURE))

    def test_matches_regardless_of_case_and_surrounding_text(self):
        self.assertTrue(auth_alert.looks_like_auth_failure(
            f"[claude] {REAL_FAILURE.upper()} (turn aborted)"))

    def test_does_not_match_an_ordinary_error(self):
        self.assertFalse(auth_alert.looks_like_auth_failure(
            "Error: rate limit exceeded, try again in 60s"))

    def test_empty_and_none_are_not_failures(self):
        self.assertFalse(auth_alert.looks_like_auth_failure(""))
        self.assertFalse(auth_alert.looks_like_auth_failure(None))


class RedactTest(unittest.TestCase):
    def test_scrubs_a_long_lived_token(self):
        out = auth_alert.redact("token is sk-ant-oat01-" + "A" * 60 + " ok")
        self.assertNotIn("sk-ant-oat01", out)
        self.assertIn("<redacted>", out)

    def test_scrubs_labelled_secrets(self):
        self.assertIn("<redacted>", auth_alert.redact("refresh_token: abc123def456"))

    def test_leaves_an_authorization_url_alone(self):
        # The URL is the entire point of the alert; redacting it would make the
        # message useless. It is not a credential -- it is the page you log in
        # to, and it is worthless without an Anthropic login.
        url = "https://claude.ai/oauth/authorize?code_challenge=xyz&state=abc"
        self.assertEqual(auth_alert.redact(url), url)


class ShouldEmailTest(unittest.TestCase):
    def test_first_alert_always_sends(self):
        send, why = auth_alert.should_email({}, "failed", now=1000)
        self.assertTrue(send)
        self.assertEqual(why, "first alert")

    def test_healthy_sends_nothing(self):
        send, _ = auth_alert.should_email({}, "ok", now=1000)
        self.assertFalse(send)

    def test_second_alert_same_day_is_suppressed(self):
        now = 10 * DAY
        state = {"first_alert_at": now - 3600, "last_email_at": now - 3600}
        send, why = auth_alert.should_email(state, "failed", now=now)
        self.assertFalse(send)
        self.assertIn("daily", why)

    def test_a_day_later_sends_again(self):
        now = 10 * DAY
        state = {"first_alert_at": now - 2 * DAY, "last_email_at": now - DAY - 60}
        send, why = auth_alert.should_email(state, "failed", now=now)
        self.assertTrue(send)
        self.assertIn("daily", why)

    def test_after_a_week_it_drops_to_monthly(self):
        now = 100 * DAY
        # Problem is 8 days old, last mail was 2 days ago: under the daily rule
        # this would send, under the monthly rule it must not.
        state = {"first_alert_at": now - 8 * DAY, "last_email_at": now - 2 * DAY}
        send, why = auth_alert.should_email(state, "failed", now=now)
        self.assertFalse(send)
        self.assertIn("monthly", why)

    def test_monthly_interval_eventually_elapses(self):
        now = 100 * DAY
        state = {"first_alert_at": now - 60 * DAY, "last_email_at": now - 31 * DAY}
        send, why = auth_alert.should_email(state, "failed", now=now)
        self.assertTrue(send)
        self.assertIn("monthly", why)

    def test_a_nudge_ignores_the_rate_limit(self):
        now = 100 * DAY
        state = {"first_alert_at": now - 60 * DAY, "last_email_at": now - 60}
        send, why = auth_alert.should_email(state, "failed", now=now, force=True)
        self.assertTrue(send)
        self.assertEqual(why, "nudged")

    def test_the_phase_follows_the_problem_not_the_last_mail(self):
        # A months-old problem that was mailed about an hour ago stays monthly;
        # the last mail being recent must not reset it to daily.
        now = 100 * DAY
        state = {"first_alert_at": now - 90 * DAY, "last_email_at": now - 3600}
        _, why = auth_alert.should_email(state, "failed", now=now)
        self.assertIn("monthly", why)


class CredentialExpiryTest(unittest.TestCase):
    """The /login session's own clock. Only warnable when it is in force, so
    these pin the long-lived token out of the environment; the cases where it
    is present are in LoginSessionUnusedTest."""

    def setUp(self):
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        os.environ.pop("CLAUDE_TOKEN_KEYRING_SERVICE", None)
        self.addCleanup(env.stop)

    def _creds(self, tmp, session_delta, access_delta=3600, now=None):
        now = now or time.time()
        path = Path(tmp) / "creds.json"
        path.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "x", "refreshToken": "y",
            "expiresAt": int((now + access_delta) * 1000),
            "refreshTokenExpiresAt": int((now + session_delta) * 1000),
            "subscriptionType": "pro",
        }}))
        return path

    def test_healthy_session_reports_nothing(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(auth_alert, "CREDENTIALS_PATH",
                              self._creds(tmp, 30 * DAY, now=now)):
                problems, facts = auth_alert.check_claude_credentials(now)
        self.assertEqual(problems, [])
        self.assertIn("session_expires_at", facts)

    def test_session_inside_the_warning_window_is_expiring(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(auth_alert, "CREDENTIALS_PATH",
                              self._creds(tmp, 2 * DAY, now=now)):
                problems, _ = auth_alert.check_claude_credentials(now)
        self.assertTrue(any(sev == "expiring" for sev, _ in problems))

    def test_lapsed_session_is_a_failure(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(auth_alert, "CREDENTIALS_PATH",
                              self._creds(tmp, -DAY, access_delta=-DAY, now=now)):
                problems, _ = auth_alert.check_claude_credentials(now)
        self.assertTrue(any(sev == "failed" for sev, _ in problems))

    def test_a_stale_access_token_alone_is_not_a_failure(self):
        # The access token lapsing every few hours is normal and is refreshed
        # silently; only the refresh token ending the session matters.
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(auth_alert, "CREDENTIALS_PATH",
                              self._creds(tmp, 30 * DAY, access_delta=-60, now=now)):
                problems, _ = auth_alert.check_claude_credentials(now)
        self.assertFalse(any(sev == "failed" for sev, _ in problems))

    def test_missing_credentials_file_is_a_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(auth_alert, "CREDENTIALS_PATH", Path(tmp) / "nope.json"):
                problems, _ = auth_alert.check_claude_credentials(time.time())
        self.assertTrue(any(sev == "failed" for sev, _ in problems))


class LoginSessionUnusedTest(unittest.TestCase):
    """With the watchers on the keyring token, the /login session decides
    nothing -- so its expiry is context, not an alert. Regression: on
    2026-10-05 the switchover moved them onto the token and the alert then
    mailed daily about the credential nobody was using, heading for a subject
    line saying the watchers were down while they were answering."""

    def setUp(self):
        env = patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "tok"})
        env.start()
        self.addCleanup(env.stop)

    def _creds(self, tmp, session_delta, now):
        path = Path(tmp) / "creds.json"
        path.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "x", "refreshToken": "y",
            "expiresAt": int((now + 3600) * 1000),
            "refreshTokenExpiresAt": int((now + session_delta) * 1000),
        }}))
        return path

    def test_expiring_session_is_facts_only(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(auth_alert, "CREDENTIALS_PATH",
                              self._creds(tmp, 2 * DAY, now)):
                problems, facts = auth_alert.check_claude_credentials(now)
        self.assertEqual(problems, [])
        self.assertTrue(facts["login_session_unused"])
        self.assertIn("session_expires_at", facts)

    def test_lapsed_session_is_not_a_failure(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(auth_alert, "CREDENTIALS_PATH",
                              self._creds(tmp, -DAY, now)):
                problems, _ = auth_alert.check_claude_credentials(now)
        self.assertEqual(problems, [])

    def test_missing_credentials_file_is_not_a_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(auth_alert, "CREDENTIALS_PATH", Path(tmp) / "nope.json"):
                problems, facts = auth_alert.check_claude_credentials(time.time())
        self.assertEqual(problems, [])
        self.assertTrue(facts["login_session_unused"])

    def test_the_body_marks_the_session_unused(self):
        now = time.time()
        body = auth_alert.compose_message(
            "ok", [], {"session_expires_at": now + 2 * DAY,
                       "login_session_unused": True,
                       "cli_token_in_use": True},
            None, "not attempted", now)
        self.assertIn("(unused)", body)


class TokenInForceTest(unittest.TestCase):
    """The alert's own timer gets EnvironmentFile=.env and nothing else, so
    the token's value is never in its environment -- only the keyring entry
    the switchover named. Deciding from the value alone would read every
    switched-over machine as still running on /login."""

    def setUp(self):
        self.env = patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        os.environ.pop("CLAUDE_TOKEN_KEYRING_SERVICE", None)
        self.addCleanup(self.env.stop)

    def test_token_in_the_environment_counts(self):
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "tok"
        self.assertTrue(auth_alert.token_in_force()[0])

    def test_no_keyring_entry_named_means_login_is_in_force(self):
        in_force, why = auth_alert.token_in_force()
        self.assertFalse(in_force)
        self.assertIn("CLAUDE_TOKEN_KEYRING_SERVICE", why)

    def test_a_named_entry_holding_a_token_counts(self):
        os.environ["CLAUDE_TOKEN_KEYRING_SERVICE"] = "svc"
        with patch.object(auth_alert, "keyring_token", return_value=("tok", "found")):
            self.assertTrue(auth_alert.token_in_force()[0])

    def test_a_named_entry_holding_nothing_does_not(self):
        os.environ["CLAUDE_TOKEN_KEYRING_SERVICE"] = "svc"
        with patch.object(auth_alert, "keyring_token", return_value=(None, "empty")):
            in_force, why = auth_alert.token_in_force()
        self.assertFalse(in_force)
        self.assertIn("empty", why)

    def test_an_unrecorded_mint_date_is_estimated_not_reported(self):
        # The token is opaque: the date cannot be recovered, so nagging about
        # it asks for something nobody can give. First sight is the bound.
        now = time.time()
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "tok"
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(auth_alert, "STATE_PATH", Path(tmp) / "state.json"):
                problems, facts = auth_alert.check_cli_token(now)
                again, _ = auth_alert.check_cli_token(now + DAY)
                state = auth_alert.load_state()
        self.assertEqual(problems, [])
        self.assertEqual(again, [])
        self.assertTrue(facts["cli_token_expiry_is_estimate"])
        self.assertAlmostEqual(facts["cli_token_expires_at"], now + 365 * DAY, delta=5)
        # Recorded once: a later run must not keep sliding the expiry out.
        self.assertAlmostEqual(state["cli_token_minted_at"], now, delta=5)


class EnvFileWriteTest(unittest.TestCase):
    """.env names the keyring entry; it must never hold the token itself."""

    def _env(self, tmp, body):
        path = Path(tmp) / ".env"
        path.write_text(body)
        os.chmod(path, 0o644)
        return path

    def test_writes_a_reference_and_never_the_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._env(tmp, "WHATSAPP_DIRECT_CHAT_JID=1@lid\n")
            with patch.object(auth_alert, "ENV_FILE", path):
                replaced = auth_alert.enable_keyring_token_in_env("some-entry/example.com")
            body = path.read_text()
            mode = stat.S_IMODE(path.stat().st_mode)
        self.assertFalse(replaced)
        self.assertIn("CLAUDE_TOKEN_KEYRING_SERVICE=some-entry/example.com", body)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", body)
        self.assertIn("WHATSAPP_DIRECT_CHAT_JID=1@lid", body)  # preserved
        self.assertEqual(mode, 0o600)

    def test_strips_a_token_an_older_version_left_behind(self):
        # Earlier this wrote the token straight into .env. Anyone upgrading has
        # a plaintext credential sitting there, and the switchover is the
        # moment to get rid of it.
        with tempfile.TemporaryDirectory() as tmp:
            path = self._env(tmp, "CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-LEAKED\nX=1\n")
            with patch.object(auth_alert, "ENV_FILE", path):
                auth_alert.enable_keyring_token_in_env()
            body = path.read_text()
        self.assertNotIn("LEAKED", body)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", body)
        self.assertIn("CLAUDE_TOKEN_KEYRING_SERVICE=", body)
        self.assertIn("X=1", body)

    def test_replaces_rather_than_duplicating(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._env(tmp, "CLAUDE_TOKEN_KEYRING_SERVICE=old\nOTHER=keep\n")
            with patch.object(auth_alert, "ENV_FILE", path):
                replaced = auth_alert.enable_keyring_token_in_env("new/service")
            body = path.read_text()
        self.assertTrue(replaced)
        self.assertEqual(body.count("CLAUDE_TOKEN_KEYRING_SERVICE="), 1)
        self.assertIn("CLAUDE_TOKEN_KEYRING_SERVICE=new/service", body)
        self.assertIn("OTHER=keep", body)


class TransitionTest(unittest.TestCase):
    def test_refuses_to_install_a_token_that_does_not_work(self):
        """A broken replacement turns a warning into an outage."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("X=1\n")
            with patch.object(auth_alert, "ENV_FILE", path), \
                 patch.object(auth_alert, "auth_status", lambda **k: (0, {}, "")), \
                 patch.object(auth_alert, "keyring_token", lambda: ("bad", "found")), \
                 patch.object(auth_alert, "verify_token", lambda t: (False, "rejected")), \
                 patch.object(auth_alert, "restart_watchers", lambda: []):
                moved, note = auth_alert.transition_to_cli_token(now=1000)
            self.assertEqual(path.read_text(), "X=1\n", "env must be untouched")
        self.assertFalse(moved)
        self.assertIn("does not work", note)

    def test_no_op_when_already_on_the_long_lived_token(self):
        with patch.object(auth_alert, "auth_status",
                          lambda **k: (0, {"authMethod": "oauth_token"}, "")):
            moved, note = auth_alert.transition_to_cli_token(now=1000)
        self.assertFalse(moved)
        self.assertIn("already", note)

    def test_reports_when_there_is_no_token_to_switch_to(self):
        with patch.object(auth_alert, "auth_status", lambda **k: (0, {}, "")), \
             patch.object(auth_alert, "keyring_token", lambda: (None, "nothing stored")):
            moved, note = auth_alert.transition_to_cli_token(now=1000)
        self.assertFalse(moved)
        self.assertIn("nothing stored", note)


class LivenessProbeTest(unittest.TestCase):
    """The only check that can catch a REVOKED credential.

    Measured 2026-09-09: `claude auth status` answers {"loggedIn": true} for a
    garbage token, and the CLI exits 0 even when authentication fails, printing
    the error where the answer goes. So neither the status command nor the exit
    code can be trusted -- only the text of a real call."""

    REVOKED = "Please run /login \u00b7 API Error: 401 OAuth access token has been revoked."
    INVALID = "Failed to authenticate. API Error: 401 OAuth access token is invalid."

    def _proc(self, stdout="", stderr="", rc=0):
        class P:
            returncode = rc
        P.stdout, P.stderr = stdout, stderr
        return P

    def test_revoked_token_is_detected(self):
        # The wording that actually took the session down; note rc=0.
        with patch.object(auth_alert.subprocess, "run",
                          return_value=self._proc(stdout=self.REVOKED)):
            ok, detail = auth_alert.probe_claude()
        self.assertIs(ok, False)
        self.assertIn("revoked", detail.lower())

    def test_invalid_token_is_detected(self):
        with patch.object(auth_alert.subprocess, "run",
                          return_value=self._proc(stdout=self.INVALID)):
            ok, _ = auth_alert.probe_claude()
        self.assertIs(ok, False)

    def test_a_working_call_passes(self):
        with patch.object(auth_alert.subprocess, "run",
                          return_value=self._proc(stdout="ok")):
            ok, _ = auth_alert.probe_claude()
        self.assertIs(ok, True)

    def test_a_timeout_is_inconclusive_not_a_failure(self):
        # Otherwise every flaky network moment mails the user.
        with patch.object(auth_alert.subprocess, "run",
                          side_effect=subprocess.TimeoutExpired("claude", 1)):
            ok, _ = auth_alert.probe_claude()
        self.assertIsNone(ok)

    def test_a_non_auth_failure_is_inconclusive(self):
        with patch.object(auth_alert.subprocess, "run",
                          return_value=self._proc(stderr="connection reset", rc=1)):
            ok, _ = auth_alert.probe_claude()
        self.assertIsNone(ok)

    def test_check_claude_live_fails_on_a_rejected_call(self):
        with patch.object(auth_alert, "auth_status",
                          lambda **k: (0, {"loggedIn": True, "authMethod": "oauth_token"}, "")), \
             patch.object(auth_alert, "probe_claude", lambda **k: (False, "401 revoked")):
            problems, facts = auth_alert.check_claude_live()
        self.assertTrue(any(sev == "failed" for sev, _ in problems))
        self.assertEqual(facts.get("auth_method"), "oauth_token")

    def test_check_claude_live_does_not_fail_on_an_inconclusive_probe(self):
        with patch.object(auth_alert, "auth_status", lambda **k: (0, {"loggedIn": True}, "")), \
             patch.object(auth_alert, "probe_claude", lambda **k: (None, "timed out")):
            problems, _ = auth_alert.check_claude_live()
        self.assertFalse(any(sev == "failed" for sev, _ in problems))


class VerifyTokenTest(unittest.TestCase):
    def test_refuses_a_token_it_could_not_verify(self):
        # An earlier version asked `claude auth status`, which says "logged in"
        # for any plausible string -- so it verified nothing. Installing on a
        # maybe is what turns an expiry warning into an outage.
        with patch.object(auth_alert, "probe_claude", lambda **k: (None, "timed out")):
            ok, detail = auth_alert.verify_token("sk-ant-oat01-whatever")
        self.assertFalse(ok)
        self.assertIn("could not verify", detail)

    def test_accepts_a_token_the_server_accepts(self):
        with patch.object(auth_alert, "probe_claude", lambda **k: (True, "credentials accepted")):
            ok, _ = auth_alert.verify_token("sk-ant-oat01-whatever")
        self.assertTrue(ok)


class ComposeMessageTest(unittest.TestCase):
    def _msg(self, **kw):
        kw.setdefault("severity", "failed")
        kw.setdefault("problems", [("failed", "the /login session has expired")])
        kw.setdefault("facts", {})
        kw.setdefault("url", None)
        kw.setdefault("url_note", "not attempted")
        return auth_alert.compose_message(**kw)

    def test_always_says_how_to_nudge(self):
        # The email is read on a phone, away from the machine; without this
        # line the reader has no way to ask for a fresh link.
        self.assertIn("auth-nudge", self._msg())

    def test_includes_the_url_when_one_was_minted(self):
        url = "https://claude.ai/oauth/authorize?state=abc"
        body = self._msg(url=url, url_note="waiting in tmux")
        self.assertIn(url, body)

    def test_explains_itself_when_no_url_could_be_minted(self):
        body = self._msg(url=None, url_note="tmux is not installed")
        self.assertIn("tmux is not installed", body)

    def test_reports_a_switchover(self):
        body = self._msg(severity="ok", problems=[],
                         transition_note="installed the long-lived token")
        self.assertIn("Automatic switchover", body)

    def test_states_both_expiries_when_known(self):
        now = time.time()
        body = self._msg(facts={"session_expires_at": now + 5 * DAY,
                                "cli_token_expires_at": now + 300 * DAY}, now=now)
        self.assertIn("/login session expires", body)
        self.assertIn("CLI token expires", body)


class ReportFromWatcherTest(unittest.TestCase):
    def test_an_alerting_bug_never_breaks_the_watcher(self):
        """This runs inside a reply path; it must swallow its own failures."""
        with patch.object(auth_alert, "alert", side_effect=RuntimeError("boom")):
            self.assertFalse(auth_alert.report_failure_from_watcher(REAL_FAILURE))

    def test_ignores_output_that_is_not_an_auth_failure(self):
        with patch.object(auth_alert, "alert") as alert:
            self.assertFalse(auth_alert.report_failure_from_watcher("all fine"))
            alert.assert_not_called()

    def test_alerts_on_the_real_failure_text(self):
        with patch.object(auth_alert, "alert") as alert:
            self.assertTrue(auth_alert.report_failure_from_watcher(REAL_FAILURE))
            alert.assert_called_once()


class RestartWatchersTest(unittest.TestCase):
    def test_uses_try_restart_so_a_stopped_watcher_stays_stopped(self):
        """A rotation must not revive a watcher somebody retired.

        On 2026-10-05 this used plain `restart`, which starts an inactive unit:
        the retired family watcher came up, replayed three days of backlog from
        its stale watermark and posted six replies into that group.
        """
        calls = []

        class Done:
            returncode = 0
            stderr = ""

        def fake_run(argv, **kwargs):
            calls.append(argv)
            return Done()

        with patch.object(auth_alert, "watcher_units", lambda: ("a.service", "b.service")), \
             patch.object(auth_alert.subprocess, "run", fake_run):
            results = auth_alert.restart_watchers()

        self.assertEqual([u for u, _, _ in results], ["a.service", "b.service"])
        for argv in calls:
            self.assertEqual(argv[:3], ["systemctl", "--user", "try-restart"])
            self.assertNotIn("restart", argv[3:])


class BrokenCliTest(unittest.TestCase):
    """2026-10-09: an npm-blocked postinstall left a claude binary that could
    not exec, and the report read like an auth failure."""

    def setUp(self):
        self.which = patch.object(auth_alert.shutil, "which", return_value="/usr/local/bin/claude")
        self.which.start()
        self.addCleanup(self.which.stop)

    def test_an_unexecutable_cli_is_broken_not_an_auth_failure(self):
        err = OSError(8, "Exec format error")
        with patch.object(auth_alert.subprocess, "run", side_effect=err):
            problems, facts = auth_alert.check_claude_live()
        self.assertEqual([sev for sev, _ in problems], ["broken"])
        self.assertIn("Exec format error", problems[0][1])

    def test_a_working_cli_is_not_broken(self):
        ok = subprocess.CompletedProcess([], 0, "2.1.295 (Claude Code)", "")
        with patch.object(auth_alert.subprocess, "run", return_value=ok):
            self.assertIsNone(auth_alert.cli_breakage())

    def test_message_says_reinstall_and_not_to_rotate(self):
        body = auth_alert.compose_message(
            "broken", [("broken", "the claude CLI is installed but will not run")],
            {}, None, "not attempted", now=time.time())
        self.assertIn("install.cjs", body)
        self.assertIn("do not rotate", body)
        self.assertNotIn("claude setup-token", body)


if __name__ == "__main__":
    unittest.main()
