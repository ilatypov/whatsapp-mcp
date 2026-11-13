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

import os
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


class TokenEnvTest(unittest.TestCase):
    """The check's own timer gets only .env, so the token usually has to come
    from the keyring; a probe without it would test the /login session."""

    def setUp(self):
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        self.addCleanup(env.stop)

    def test_a_token_in_the_environment_is_used_as_it_is(self):
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "tok"
        with patch.object(auth_alert, "keyring_token") as keyring:
            env, _ = auth_alert.token_env()
        keyring.assert_not_called()
        self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "tok")

    def test_otherwise_it_comes_from_the_keyring(self):
        with patch.object(auth_alert, "keyring_token", return_value=("kr", "found")):
            env, _ = auth_alert.token_env()
        self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "kr")

    def test_no_token_anywhere_gives_no_environment(self):
        with patch.object(auth_alert, "keyring_token", return_value=(None, "empty")):
            env, note = auth_alert.token_env()
        self.assertIsNone(env)
        self.assertEqual(note, "empty")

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

    def test_no_token_means_no_expiry_to_report(self):
        with patch.object(auth_alert, "keyring_token", return_value=(None, "empty")):
            self.assertEqual(auth_alert.check_cli_token(time.time()), ([], {}))


class AlertTest(unittest.TestCase):
    """A failure is reported and nothing else happens to the machine."""

    def _alert(self, severity, problems):
        calls = []
        def fake_run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")
        with patch.object(auth_alert, "check_all", lambda now: (severity, problems, {})), \
             patch.object(auth_alert, "send_whatsapp", return_value=(True, "")) as wa, \
             patch.object(auth_alert, "send_email", return_value=(True, "sent")) as mail, \
             patch.object(auth_alert, "mint_auth_url", return_value=(None, "skipped")), \
             patch.object(auth_alert.subprocess, "run", fake_run):
            rc = auth_alert.alert(now=1000.0)
        return rc, wa, mail, calls

    def setUp(self):
        auth_alert.STATE_PATH.unlink(missing_ok=True)

    def test_a_failure_is_signalled_and_restarts_nothing(self):
        rc, wa, mail, calls = self._alert("failed", [("failed", "rejected")])
        self.assertEqual(rc, 1)
        wa.assert_called_once()
        mail.assert_called_once()
        self.assertEqual(calls, [])

    def test_healthy_sends_nothing(self):
        rc, wa, mail, _ = self._alert("ok", [])
        self.assertEqual(rc, 0)
        wa.assert_not_called()
        mail.assert_not_called()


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

    def _live(self, probe):
        with patch.object(auth_alert.shutil, "which", return_value="/usr/bin/claude"), \
             patch.object(auth_alert, "cli_breakage", return_value=None), \
             patch.object(auth_alert, "token_env", return_value=({"T": "tok"}, "found")), \
             patch.object(auth_alert, "probe_claude", probe):
            return auth_alert.check_claude_live()

    def test_check_claude_live_fails_on_a_rejected_call(self):
        problems, _ = self._live(lambda **k: (False, "401 revoked"))
        self.assertTrue(any(sev == "failed" for sev, _ in problems))

    def test_check_claude_live_does_not_fail_on_an_inconclusive_probe(self):
        problems, _ = self._live(lambda **k: (None, "timed out"))
        self.assertFalse(any(sev == "failed" for sev, _ in problems))

    def test_the_probe_runs_on_the_token_not_the_login_session(self):
        # 2026-11-06: a bare probe from the timer read the lapsed /login
        # session and reported the watchers down while they answered.
        seen = {}
        def probe(env=None, timeout=None):
            seen["env"] = env
            return True, "ok"
        self.assertEqual(self._live(probe)[0], [])
        self.assertEqual(seen["env"], {"T": "tok"})

    def test_no_token_is_a_failure_and_no_probe_is_made(self):
        with patch.object(auth_alert.shutil, "which", return_value="/usr/bin/claude"), \
             patch.object(auth_alert, "cli_breakage", return_value=None), \
             patch.object(auth_alert, "token_env", return_value=(None, "no token stored")), \
             patch.object(auth_alert, "probe_claude") as probe:
            problems, _ = auth_alert.check_claude_live()
        probe.assert_not_called()
        self.assertEqual([sev for sev, _ in problems], ["failed"])
        self.assertIn("no token stored", problems[0][1])


class ComposeMessageTest(unittest.TestCase):
    def _msg(self, **kw):
        kw.setdefault("severity", "failed")
        kw.setdefault("problems", [("failed", "a live API call was rejected")])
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

    def test_states_the_token_expiry_and_never_mentions_login(self):
        now = time.time()
        body = self._msg(facts={"cli_token_expires_at": now + 300 * DAY}, now=now)
        self.assertIn("CLI token expires", body)
        self.assertNotIn("/login", body)
        self.assertNotIn("claude auth login", body)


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
