#!/usr/bin/env python3
"""Tests for harness login/auth error detection, deduped email alerts, failover, and auto-clear.

Everything external is mocked: no network, no SMTP, no gh, no real harnesses.
Run: python3 test_harness_auth_alert.py   or   pytest test_harness_auth_alert.py
"""
from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("rv", HERE / "review.py")
rv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rv)


def cp(rc: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["x"], rc, out, err)


AUTH_PR_REVIEW = (
    "## Review of auth token refresh & 401 Unauthorized handling\n"
    + "When OAuth token has expired or session expired, return HTTP 401 Unauthorized "
    "and prompt 'Not logged in — please run /login' to re-authenticate.\n" * 15
    + "\nVERDICT: APPROVE\n"
)


class DetectAuthError(unittest.TestCase):
    def test_true_positives_across_harnesses(self):
        cases = [
            # Claude Code
            cp(1, "Invalid API key · Please run /login", ""),
            cp(0, "Not logged in · Please run /login", ""),
            cp(1, "", "Error: OAuth token has expired. Please obtain a new token."),
            cp(1, "", '{"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"}}'),
            cp(1, "", "Please run `claude auth login` to continue"),
            # Cursor Agent CLI
            cp(1, "", "Authentication required. Please run 'agent login' first, or set CURSOR_API_KEY."),
            cp(1, "", "Error: Not authenticated. Run 'cursor-agent login'."),
            cp(1, "", "Session expired; please log in again."),
            # Muse
            cp(1, "", "Not logged in. Run `muse login` to authenticate."),
            cp(1, "", "Error: HTTP 401 Unauthorized"),
            cp(1, "", "Missing credentials — run `muse auth set` or `muse login`"),
            # Antigravity (agy)
            cp(1, "", 'AGY_ERROR: {"short_error":"not logged in","status":"UNAUTHENTICATED","retryable":false}'),
            cp(1, "", "rpc error: code = Unauthenticated desc = invalid_grant: Token has been expired or revoked"),
            cp(1, "", "failed to refresh access token; please sign in again"),
            cp(1, "", "Credentials expired. Please re-authenticate."),
            cp(1, "", "status_code=401: Unauthorized"),
        ]
        for c in cases:
            with self.subTest(rc=c.returncode, out=c.stdout[:60], err=c.stderr[:60]):
                self.assertTrue(rv.looks_like_auth_error(c))

    def test_clean_reviews_mentioning_auth_never_trip(self):
        self.assertFalse(rv.looks_like_auth_error(cp(0, AUTH_PR_REVIEW)))
        self.assertFalse(rv.looks_like_auth_error(
            cp(0, "Checked HTTP 401 Unauthorized and OAuth token has expired handling.\nVERDICT: APPROVE\n")
        ))
        self.assertFalse(rv.looks_like_auth_error(
            cp(0, "Fixed session expired redirect.\nFIX_STATUS: APPLIED\n")
        ))
        self.assertFalse(rv.looks_like_auth_error(
            cp(0, "Bump oauth lib.\nDEPENDABOT_VERDICT: SAFE_MERGE\nRATIONALE: minor\n")
        ))
        self.assertFalse(rv.looks_like_auth_error(
            cp(0, "TIER: deep\nREASON: touches login and 401 Unauthorized handler\n")
        ))
        # Long output on exit 0 without explicit verdict
        self.assertFalse(rv.looks_like_auth_error(cp(0, "Reviewed not logged in error flow.\n" * 30)))

    def test_nonzero_with_long_review_body_checks_only_stderr(self):
        self.assertFalse(rv.looks_like_auth_error(cp(1, AUTH_PR_REVIEW, "unrelated crash")))
        self.assertTrue(rv.looks_like_auth_error(cp(1, AUTH_PR_REVIEW, "HTTP 401 Unauthorized")))

    def test_non_auth_errors_never_trip(self):
        cases = [
            # Quota errors
            cp(1, "", "Error: You've hit your usage limit. Resets at 5:52pm"),
            cp(1, "", "RESOURCE_EXHAUSTED: exhausted your capacity"),
            cp(429, "", "429 Too Many Requests"),
            cp(1, "", "Session limit reached; try again in 10m"),
            # agy headless permission denial (NOT login!)
            cp(1, "", 'jetski: no output produced — a tool required the "command" permission that '
                      "headless mode cannot prompt for, so it was auto-denied."),
            # muse model access rejection (NOT login!)
            cp(1, "", "model muse-ember-1.0 does not exist or you lack access"),
            # Timeout / crash
            cp(3, "", 'AGY_ERROR: {"status":"DEADLINE_EXCEEDED","reason":"print_timeout"}'),
            cp(2, "", "segfault"),
        ]
        for c in cases:
            with self.subTest(err=c.stderr[:60]):
                self.assertFalse(rv.looks_like_auth_error(c))


class AlertLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hpath = Path(self.tmp.name) / "harnesses.json"
        self.write_harnesses()
        self.tiers_cfg = {
            "enabled": True,
            "tiers": {},
            "human_review": {
                "enabled": True,
                "email_to": "ops@example.com",
                "email_transport": "sendmail",
                "email_command": ["/usr/sbin/sendmail", "-t", "-oi"],
            },
        }

    def write_harnesses(self, extra: dict | None = None, harnesses: list[dict] | None = None):
        data = {
            "default_cooldown_minutes": 15,
            "harnesses": harnesses or [
                {"id": "muse", "label": "Muse", "bin": "muse", "cooldown_until": None},
                {"id": "antigravity", "label": "Antigravity (Gemini agent CLI)", "bin": "agy", "cooldown_until": None},
                {"id": "cursor", "label": "Cursor Agent CLI", "bin": "agent", "cooldown_until": None},
                {"id": "claude", "label": "Claude Code", "bin": "claude", "cooldown_until": None},
            ],
        }
        if extra:
            data.update(extra)
        self.hpath.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def read_harness(self, hid: str) -> dict:
        data = rv.load_json(self.hpath)
        return next(h for h in data["harnesses"] if h["id"] == hid)

    def test_first_auth_error_sends_email_and_records_state(self):
        sent = []

        def fake_email(hr, subj, body, *, header_kind="needs-human-review"):
            sent.append((hr["email_to"], subj, body, header_kind))
            return "sent via smtp smtp.gmail.com:587 as bot to ops@example.com"

        buf = io.StringIO()
        with mock.patch.object(rv, "send_overseer_email", side_effect=fake_email), \
             redirect_stdout(buf), redirect_stderr(buf):
            res = rv.handle_harness_auth_error(
                rv.load_json(self.hpath), "muse",
                cp(1, "", "Not logged in. Run `muse login`."),
                self.hpath, context="review org/repo#42", tiers_cfg=self.tiers_cfg,
            )

        self.assertTrue(res["emailed"])
        self.assertFalse(res["suppressed"])
        self.assertEqual(len(sent), 1)
        to, subj, body, kind = sent[0]
        self.assertEqual(to, "ops@example.com")
        self.assertEqual(kind, "harness-auth-required")
        self.assertIn("Muse (muse)", subj)
        self.assertNotIn("reminder", subj.lower())
        self.assertIn("muse login", body)
        self.assertIn("review org/repo#42", body)
        self.assertIn("--clear-harness-auth muse", body)
        self.assertIn("Not logged in.", body)
        self.assertIn("! muse needs login", buf.getvalue())

        h = self.read_harness("muse")
        self.assertIsNotNone(h["cooldown_until"])
        self.assertIsNotNone(h["auth_needed_since"])
        self.assertIsNotNone(h["auth_alerted_at"])
        self.assertIn("Not logged in", h["auth_error"])

    def test_dedup_suppresses_within_reminder_window_and_reminds_after(self):
        sent = []

        def fake_email(hr, subj, body, *, header_kind="needs-human-review"):
            sent.append((subj, body))
            return "sent via smtp test"

        t0 = datetime(2026, 12, 2, 14, 0, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(minutes=20)
        t2 = t0 + timedelta(hours=25)

        with mock.patch.object(rv, "send_overseer_email", side_effect=fake_email), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with mock.patch.object(rv, "now_utc", return_value=t0):
                r0 = rv.handle_harness_auth_error(
                    rv.load_json(self.hpath), "claude",
                    cp(1, "Invalid API key · Please run /login", ""),
                    self.hpath, tiers_cfg=self.tiers_cfg,
                )
            with mock.patch.object(rv, "now_utc", return_value=t1):
                r1 = rv.handle_harness_auth_error(
                    rv.load_json(self.hpath), "claude",
                    cp(1, "Invalid API key · Please run /login", ""),
                    self.hpath, tiers_cfg=self.tiers_cfg,
                )
            with mock.patch.object(rv, "now_utc", return_value=t2):
                r2 = rv.handle_harness_auth_error(
                    rv.load_json(self.hpath), "claude",
                    cp(1, "Invalid API key · Please run /login", ""),
                    self.hpath, tiers_cfg=self.tiers_cfg,
                )

        self.assertTrue(r0["emailed"])
        self.assertTrue(r1["suppressed"])
        self.assertFalse(r1["emailed"])
        self.assertTrue(r2["emailed"])
        self.assertEqual(len(sent), 2)
        self.assertNotIn("reminder", sent[0][0].lower())
        self.assertIn("(reminder)", sent[1][0])
        # First-seen timestamp preserved across reminder
        self.assertEqual(self.read_harness("claude")["auth_needed_since"], "2026-12-02T14:00:00Z")

    def test_failed_email_does_not_stamp_alerted_at(self):
        calls = []

        def flaky_email(hr, subj, body, *, header_kind="needs-human-review"):
            calls.append(subj)
            if len(calls) == 1:
                return "failed (smtp timeout)"
            return "sent via smtp ok"

        with mock.patch.object(rv, "send_overseer_email", side_effect=flaky_email), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            r1 = rv.handle_harness_auth_error(
                rv.load_json(self.hpath), "cursor",
                cp(1, "", "Authentication required. Please run 'agent login' first"),
                self.hpath, tiers_cfg=self.tiers_cfg,
            )
            self.assertFalse(r1["emailed"])
            self.assertNotIn("auth_alerted_at", self.read_harness("cursor"))

            r2 = rv.handle_harness_auth_error(
                rv.load_json(self.hpath), "cursor",
                cp(1, "", "Authentication required. Please run 'agent login' first"),
                self.hpath, tiers_cfg=self.tiers_cfg,
            )
            self.assertTrue(r2["emailed"])
            self.assertIn("auth_alerted_at", self.read_harness("cursor"))

        self.assertEqual(len(calls), 2)

    def test_disabled_flag_skips_email_but_sets_cooldown(self):
        self.write_harnesses(extra={"auth_alert_enabled": False})
        with mock.patch.object(rv, "send_overseer_email") as em, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            res = rv.handle_harness_auth_error(
                rv.load_json(self.hpath), "muse",
                cp(1, "", "Not logged in"), self.hpath, tiers_cfg=self.tiers_cfg,
            )
        em.assert_not_called()
        self.assertFalse(res["emailed"])
        self.assertIsNotNone(self.read_harness("muse")["cooldown_until"])

    def test_email_override_and_custom_login_hint(self):
        self.write_harnesses(
            extra={"auth_alert_email_to": "custom@example.com", "auth_cooldown_minutes": 45},
            harnesses=[{"id": "muse", "label": "Muse", "bin": "muse", "cooldown_until": None,
                        "login_hint": "custom-login-cmd"}],
        )
        sent = []
        with mock.patch.object(rv, "send_overseer_email",
                               side_effect=lambda hr, s, b, **kw: (sent.append((hr["email_to"], s, b)), "sent")[1]), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rv.handle_harness_auth_error(
                rv.load_json(self.hpath), "muse",
                cp(1, "", "Not logged in"), self.hpath, tiers_cfg=self.tiers_cfg,
            )
        self.assertEqual(sent[0][0], "custom@example.com")
        self.assertIn("custom-login-cmd", sent[0][2])

    def test_clear_and_eligible_harnesses_reason(self):
        with mock.patch.object(rv, "send_overseer_email", return_value="sent"), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rv.handle_harness_auth_error(
                rv.load_json(self.hpath), "muse",
                cp(1, "", "Not logged in"), self.hpath, tiers_cfg=self.tiers_cfg,
            )
        with mock.patch.object(rv.shutil, "which", return_value="/usr/bin/fake"):
            elig, why, _ = rv.eligible_harnesses(self.hpath)
        self.assertNotIn("muse", elig)
        self.assertIn("muse needs login", why)

        # Auto-clear removes auth state keys
        self.assertTrue(rv.clear_harness_auth_alert(self.hpath, "muse"))
        self.assertFalse(rv.clear_harness_auth_alert(self.hpath, "muse"))   # second call is no-op
        h = self.read_harness("muse")
        for k in rv._AUTH_STATE_KEYS:
            self.assertNotIn(k, h)

    def test_clear_harness_auth_cli(self):
        with mock.patch.object(rv, "send_overseer_email", return_value="sent"), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rv.handle_harness_auth_error(
                rv.load_json(self.hpath), "muse",
                cp(1, "", "Not logged in"), self.hpath, tiers_cfg=self.tiers_cfg,
            )
            rv.handle_harness_auth_error(
                rv.load_json(self.hpath), "claude",
                cp(1, "", "Please run /login"), self.hpath, tiers_cfg=self.tiers_cfg,
            )
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            self.assertEqual(rv.clear_harness_auth_cli("nope", self.hpath), 2)
            self.assertEqual(rv.clear_harness_auth_cli("muse", self.hpath), 0)
        self.assertIsNone(self.read_harness("muse")["cooldown_until"])
        self.assertNotIn("auth_needed_since", self.read_harness("muse"))
        self.assertIn("auth_needed_since", self.read_harness("claude"))

        with redirect_stdout(io.StringIO()):
            self.assertEqual(rv.clear_harness_auth_cli("all", self.hpath), 0)
        self.assertIsNone(self.read_harness("claude")["cooldown_until"])
        self.assertNotIn("auth_needed_since", self.read_harness("claude"))


class FailoverIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ovs-auth-test-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.wt = self.tmp / "wt"
        self.wt.mkdir()
        self.hpath = self.tmp / "harnesses.json"
        self.hpath.write_text(json.dumps({
            "default_cooldown_minutes": 15,
            "harnesses": [
                {"id": "muse", "label": "Muse", "bin": "muse", "cooldown_until": None},
                {"id": "antigravity", "label": "Antigravity", "bin": "agy", "cooldown_until": None},
                {"id": "cursor", "label": "Cursor", "bin": "agent", "cooldown_until": None},
            ],
        }, indent=2) + "\n")
        self.tiers_cfg = {
            "enabled": True,
            "tiers": {},
            "human_review": {"enabled": True, "email_to": "ops@example.com", "email_transport": "sendmail"},
        }

    def test_review_one_auth_error_on_stdout_alerts_and_fails_over(self):
        emails = []
        posted = []
        pr = {"number": 55, "title": "feat: x", "url": "https://example.invalid/pr/55",
              "headRefName": "feat/x", "isDraft": False, "author": {"login": "other"}}

        def muse_runner(wt, prompt):
            # Non-zero exit WITH stdout login banner: must NOT be posted as a review!
            return cp(1, "Not logged in. Please run `muse login`.", "")

        def agy_runner(wt, prompt):
            return cp(0, "Looks great.\n\nVERDICT: APPROVE\n", "")

        runners = {"muse": muse_runner, "antigravity": agy_runner, "cursor": agy_runner}
        before = rv.HARNESS_RESULTS
        buf = io.StringIO()
        with mock.patch.object(rv, "RUNNERS", runners), \
             mock.patch.object(rv.shutil, "which", return_value="/usr/bin/fake"), \
             mock.patch.object(rv, "create_pr_worktree", return_value=self.wt), \
             mock.patch.object(rv, "remove_worktree"), \
             mock.patch.object(rv, "ensure_stubs", return_value=[]), \
             mock.patch.object(rv, "run", return_value=cp(0, "a" * 40 + "\n", "")), \
             mock.patch.object(rv, "fetch_pr_diff", return_value="diff --git a/a.py b/a.py\n+x\n"), \
             mock.patch.object(rv, "read_context", return_value="ctx"), \
             mock.patch.object(rv, "apply_tier_for_pr", return_value=""), \
             mock.patch.object(rv, "write_review", return_value=self.tmp / "PR-55.md"), \
             mock.patch.object(rv, "submit_github_review",
                               side_effect=lambda r, n, v, b, **kw: (posted.append((v, b)), (True, v))[1]), \
             mock.patch.object(rv, "load_tiers", return_value=self.tiers_cfg), \
             mock.patch.object(rv, "send_overseer_email",
                               side_effect=lambda hr, s, b, **kw: (emails.append((s, b)), "sent")[1]), \
             redirect_stdout(buf), redirect_stderr(buf):
            res = rv.review_one("org/repo", self.tmp, pr, rv.load_json(self.hpath), self.hpath,
                                mode="review", login="me", pre=(None, {}, {}))

        self.assertIsNotNone(res)
        # Exactly one alert email for muse; review succeeded on antigravity
        self.assertEqual(len(emails), 1)
        self.assertIn("Muse (muse)", emails[0][0])
        self.assertIn("review org/repo#55", emails[0][1])
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0][0], "APPROVE")
        self.assertNotIn("muse login", posted[0][1])
        # Only the succeeding harness incremented HARNESS_RESULTS (auth error didn't)
        self.assertEqual(rv.HARNESS_RESULTS - before, 1)

    def test_run_harness_chain_failover_and_auto_clear_on_recovery(self):
        emails = []
        state = {"muse_ok": False}

        def muse_r(wt, prompt):
            if not state["muse_ok"]:
                return cp(1, "", "Authentication required. Run `muse login`.")
            return cp(0, "FIX_STATUS: APPLIED\n", "")

        def agy_r(wt, prompt):
            return cp(0, "FIX_STATUS: APPLIED\n", "")

        runners = {"muse": muse_r, "antigravity": agy_r, "cursor": agy_r}
        with mock.patch.object(rv.shutil, "which", return_value="/usr/bin/fake"), \
             mock.patch.object(rv, "load_tiers", return_value=self.tiers_cfg), \
             mock.patch.object(rv, "send_overseer_email",
                               side_effect=lambda hr, s, b, **kw: (emails.append((s, b)), "sent")[1]), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            out = rv.run_harness_chain(self.wt, "p", self.hpath, runners=runners,
                                       context="address-feedback org/repo#9")
            self.assertIsNotNone(out)
            self.assertEqual(out[0], "antigravity")
            self.assertEqual(len(emails), 1)
            self.assertIn("address-feedback org/repo#9", emails[0][1])

            # Simulate cooldown expiring and user logging back into muse
            d = rv.load_json(self.hpath)
            d["harnesses"][0]["cooldown_until"] = None
            rv.save_json(self.hpath, d)
            state["muse_ok"] = True

            out2 = rv.run_harness_chain(self.wt, "p", self.hpath, runners=runners,
                                        context="address-feedback org/repo#10")
            self.assertEqual(out2[0], "muse")

        # Auth state on muse was automatically cleared upon recovery
        muse_h = rv.load_json(self.hpath)["harnesses"][0]
        for k in rv._AUTH_STATE_KEYS:
            self.assertNotIn(k, muse_h)

    def test_classifier_llm_auth_error_alerts_and_recovers(self):
        emails = []
        ccfg = {"harness": "antigravity", "model": "gemini-4-hydrogen-medium", "timeout_seconds": 60}
        with mock.patch.object(rv.shutil, "which", return_value="/usr/bin/agy"), \
             mock.patch.object(rv, "load_tiers", return_value=self.tiers_cfg), \
             mock.patch.object(rv, "send_overseer_email",
                               side_effect=lambda hr, s, b, **kw: (emails.append((s, b)), "sent")[1]), \
             mock.patch.object(rv, "run", return_value=cp(
                 1, "", 'AGY_ERROR: {"short_error":"sign in required","status":"UNAUTHENTICATED"}'
             )), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            tier, why = rv.run_classifier_llm("prompt", ccfg, self.hpath)

        self.assertIsNone(tier)
        self.assertIn("auth required", why)
        self.assertEqual(len(emails), 1)
        self.assertIn("Antigravity (antigravity)", emails[0][0])
        self.assertIn("classifier", emails[0][1])

        # Clear cooldown and simulate successful classifier call → auto-clears auth state
        d = rv.load_json(self.hpath)
        d["harnesses"][1]["cooldown_until"] = None
        rv.save_json(self.hpath, d)
        with mock.patch.object(rv.shutil, "which", return_value="/usr/bin/agy"), \
             mock.patch.object(rv, "run", return_value=cp(0, "TIER: everyday\nREASON: docs only\n", "")), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            tier2, _ = rv.run_classifier_llm("prompt", ccfg, self.hpath)
        self.assertEqual(tier2, "everyday")
        agy_h = rv.load_json(self.hpath)["harnesses"][1]
        for k in rv._AUTH_STATE_KEYS:
            self.assertNotIn(k, agy_h)


class ScanHarnessesAuth(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ovs-scan-auth-test-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.hpath = self.tmp / "harnesses.json"
        self.out_path = self.tmp / "logs" / "harness-auth.json"
        self.hpath.write_text(json.dumps({
            "default_cooldown_minutes": 15,
            "harnesses": [
                {"id": "muse", "label": "Muse", "bin": "muse",
                 "cooldown_until": "2099-01-01T00:00:00Z", "auth_needed_since": "2026-12-01T00:00:00Z"},
                {"id": "cursor", "label": "Cursor Agent CLI", "bin": "agent", "cooldown_until": None},
                {"id": "antigravity", "label": "Antigravity", "bin": "agy", "cooldown_until": None,
                 "login_hint": "custom-agy-login"},
                {"id": "claude", "label": "Claude Code", "bin": "claude", "cooldown_until": None},
            ],
        }, indent=2) + "\n", encoding="utf-8")

    def test_all_logged_in_persists_report_and_returns_zero(self):
        tiers_cfg = {
            "enabled": True,
            "tiers": {
                "everyday": {"muse": "muse-spark-1.3", "cursor": "grok-4.7-medium",
                             "antigravity": "gemini-4-hydrogen-medium", "claude": "claude-sonnet-5-5"},
                "deep": {"muse": "muse-wonder-1.0"},
            },
        }
        rv.set_active_tier(tiers_cfg, "deep")
        before_json = self.hpath.read_text(encoding="utf-8")
        runners = {hid: (lambda wt, p: cp(0, "OK\n", "")) for hid in ("muse", "cursor", "antigravity", "claude")}
        with mock.patch.object(rv, "RUNNERS", runners), \
             mock.patch.object(rv.shutil, "which", return_value="/usr/bin/fake"):
            report = rv.scan_harnesses_auth(
                self.hpath, output_path=self.out_path, tiers_cfg=tiers_cfg, timeout_s=30,
                now=datetime(2026, 12, 7, 19, 10, 0, tzinfo=timezone.utc),
            )

        self.assertEqual(report["exit_code"], 0)
        self.assertFalse(report["needs_login"])
        self.assertEqual(report["needs_login_ids"], [])
        self.assertEqual(report["ok_ids"], ["muse", "cursor", "antigravity", "claude"])
        self.assertEqual(report["counts"]["ok"], 4)
        self.assertEqual(report["probe_tier"], "everyday")
        self.assertEqual(report["persisted_to"], str(self.out_path))
        self.assertTrue(self.out_path.is_file())
        persisted = json.loads(self.out_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["ok_ids"], ["muse", "cursor", "antigravity", "claude"])
        self.assertEqual(persisted["harnesses"][0]["model"], "muse-spark-1.3")
        # harnesses.json was not mutated, and active tier was restored
        self.assertEqual(self.hpath.read_text(encoding="utf-8"), before_json)
        self.assertEqual(rv._ACTIVE_TIER, "deep")
        self.assertEqual(rv._ACTIVE_MODELS.get("muse"), "muse-wonder-1.0")
        rv.set_active_tier(None, None)

    def test_mixed_statuses_detects_needs_login_quota_missing_timeout_and_redacts_tokens(self):
        self.hpath.write_text(json.dumps({
            "harnesses": [
                {"id": "muse", "label": "Muse", "bin": "muse", "cooldown_until": "2099-01-01T00:00:00Z"},
                {"id": "cursor", "label": "Cursor", "bin": "agent", "cooldown_until": None},
                {"id": "antigravity", "label": "Antigravity", "bin": "agy", "cooldown_until": None,
                 "login_hint": "agy-reauth"},
                {"id": "claude", "label": "Claude", "bin": "claude", "cooldown_until": None},
                {"id": "bogus", "label": "Bogus", "bin": "bogus", "cooldown_until": None},
            ],
        }, indent=2) + "\n", encoding="utf-8")

        def muse_r(wt, p):
            return cp(1, "", "Error: HTTP 402 billing quota exhausted")

        def agy_r(wt, p):
            return cp(1, "", "Authorization: Bearer supersecret_token_1234567890 UNAUTHENTICATED")

        def claude_r(wt, p):
            raise subprocess.TimeoutExpired(["claude"], 30)

        runners = {"muse": muse_r, "cursor": (lambda wt, p: cp(0, "OK", "")),
                   "antigravity": agy_r, "claude": claude_r}
        which_map = {"muse": "/usr/bin/muse", "agent": None, "agy": "/usr/bin/agy", "claude": "/usr/bin/claude"}

        with mock.patch.object(rv, "RUNNERS", runners), \
             mock.patch.object(rv.shutil, "which", side_effect=lambda b: which_map.get(b)):
            report = rv.scan_harnesses_auth(self.hpath, output_path=self.out_path, tiers_cfg={})

        self.assertEqual(report["exit_code"], 1)
        self.assertTrue(report["needs_login"])
        self.assertEqual(report["needs_login_ids"], ["antigravity"])
        self.assertEqual(report["counts"], {
            "total": 5, "ok": 0, "needs_login": 1, "quota": 1, "missing": 1,
            "timeout": 1, "error": 0, "unknown": 1,
        })
        by_id = {h["id"]: h for h in report["harnesses"]}
        self.assertEqual(by_id["muse"]["status"], "quota")
        self.assertEqual(by_id["cursor"]["status"], "missing")
        self.assertEqual(by_id["antigravity"]["status"], "needs_login")
        self.assertEqual(by_id["antigravity"]["login_hint"], "agy-reauth")
        self.assertNotIn("supersecret_token_1234567890", by_id["antigravity"]["detail"])
        self.assertIn("[REDACTED]", by_id["antigravity"]["detail"])
        self.assertEqual(by_id["claude"]["status"], "timeout")
        self.assertEqual(by_id["bogus"]["status"], "unknown")

        rendered = rv.format_harness_auth_report(report)
        self.assertIn("NEEDS LOGIN", rendered)
        self.assertIn("agy-reauth", rendered)
        self.assertIn(str(self.out_path), rendered)

    def test_probe_forwards_timeout_and_pointer_tail_to_real_runners(self):
        seen: list[tuple[list[str], int]] = []

        def fake_run(cmd, *, cwd=None, input_text=None, timeout=900):
            seen.append((cmd, timeout))
            return cp(0, "OK\n", "")

        with mock.patch.object(rv, "run", side_effect=fake_run), \
             mock.patch.object(rv.shutil, "which", return_value="/usr/bin/fake"):
            report = rv.scan_harnesses_auth(self.hpath, output_path=self.out_path, timeout_s=25, tiers_cfg={})

        self.assertEqual(report["exit_code"], 0)
        self.assertEqual(len(seen), 4)
        for cmd, tout in seen:
            self.assertEqual(tout, 25)
            if cmd[0] == "agy":
                idx = cmd.index("--print-timeout")
                self.assertEqual(cmd[idx + 1], "20s")

    def test_cli_json_and_env_override_and_error_cases(self):
        env_out = self.tmp / "from-env" / "status.json"
        runners = {
            "muse": (lambda wt, p: cp(0, "Not logged in · Please run /login", "")),
            "cursor": (lambda wt, p: cp(0, "OK", "")),
            "antigravity": (lambda wt, p: cp(0, "OK", "")),
            "claude": (lambda wt, p: cp(0, "OK", "")),
        }
        buf = io.StringIO()
        with mock.patch.dict("os.environ", {"OVERSEER_HARNESS_AUTH_PATH": str(env_out)}), \
             mock.patch.object(rv, "RUNNERS", runners), \
             mock.patch.object(rv.shutil, "which", return_value="/usr/bin/fake"), \
             mock.patch.object(rv, "load_tiers", return_value=None), \
             mock.patch.object(rv.sys, "argv", ["review.py", "--check-harness-auth",
                                                 "--harnesses-config", str(self.hpath), "--json"]), \
             redirect_stdout(buf), redirect_stderr(buf):
            rc = rv.main()

        self.assertEqual(rc, 1)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["needs_login_ids"], ["muse"])
        self.assertEqual(parsed["persisted_to"], str(env_out))
        self.assertTrue(env_out.is_file())

        # Missing harnesses.json and invalid timeout return exit 2
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(rv.check_harness_auth_cli(self.tmp / "missing.json", output_path=self.out_path), 2)
            self.assertEqual(rv.check_harness_auth_cli(self.hpath, output_path=self.out_path, timeout_s=0), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
