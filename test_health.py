#!/usr/bin/env python3
"""Health file + consecutive-failure alarm: state machine, redaction, dry-run CLI — no SMTP."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest import mock

import health

ET = timezone(timedelta(hours=-5), name="EST")


def _ts(h=10, m=0, day=2):
    return datetime(2026, 12, day, h, m, 0, tzinfo=ET)


class HealthRecorderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "health.json"
        self.sent: list[tuple[str, str]] = []

        def _send(subject: str, body: str) -> str:
            self.sent.append((subject, body))
            return "sent via smtp smtp.gmail.com:587 as test@example.com to test@example.com"

        self.send = _send

    def rec(self, exit_code, log="", now=None, **kw):
        return health.record_tick(
            exit_code, log, now=now or _ts(), health_path=self.path,
            send_email=self.send, **kw)

    def load(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_success_writes_health_and_sends_nothing(self):
        r = self.rec(0, now=_ts(10, 0))
        self.assertIsNone(r["action"])
        self.assertEqual(self.sent, [])
        h = self.load()
        self.assertEqual(h["last_tick_at"], "2026-12-02T10:00:00-05:00")
        self.assertEqual(h["last_success_at"], "2026-12-02T10:00:00-05:00")
        self.assertEqual(h["last_exit_code"], 0)
        self.assertEqual(h["consecutive_failures"], 0)
        self.assertEqual(h["last_error_excerpt"], "")
        self.assertFalse(h["alerted"])

    def test_first_two_failures_do_not_email(self):
        self.rec(1, "boom1", now=_ts(10, 0))
        r = self.rec(1, "boom2", now=_ts(10, 15))
        self.assertIsNone(r["action"])
        self.assertEqual(self.sent, [])
        h = self.load()
        self.assertEqual(h["consecutive_failures"], 2)
        self.assertEqual(h["last_exit_code"], 1)
        self.assertFalse(h["alerted"])
        self.assertEqual(h["last_success_at"], None)
        self.assertIn("boom2", h["last_error_excerpt"])

    def test_third_failure_sends_one_alert(self):
        self.rec(1, "e1", now=_ts(10, 0))
        self.rec(2, "e2", now=_ts(10, 15))
        r = self.rec(1, "json.decoder.JSONDecodeError: Expecting ',' delimiter: line 84",
                     now=_ts(10, 30))
        self.assertEqual(r["action"], "alert")
        self.assertEqual(len(self.sent), 1)
        subj, body = self.sent[0]
        self.assertEqual(subj, "PR overseer failing: 3 ticks in a row")
        self.assertIn("failed 3 ticks in a row", body)
        self.assertIn("Last exit code: 1", body)
        self.assertIn("JSONDecodeError", body)
        self.assertIn("line 84", body)
        h = self.load()
        self.assertEqual(h["consecutive_failures"], 3)
        self.assertTrue(h["alerted"])

    def test_fourth_failure_does_not_email_again(self):
        for i in range(3):
            self.rec(1, "e{}".format(i), now=_ts(10, i))
        self.assertEqual(len(self.sent), 1)
        r = self.rec(1, "still broken", now=_ts(10, 45))
        self.assertIsNone(r["action"])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.load()["consecutive_failures"], 4)
        self.assertTrue(self.load()["alerted"])

    def test_recovery_after_alert_sends_one_email(self):
        for i in range(3):
            self.rec(1, "repos.json line 84: missing comma", now=_ts(10, i))
        r = self.rec(0, now=_ts(11, 0))
        self.assertEqual(r["action"], "recovered")
        self.assertEqual(len(self.sent), 2)
        subj, body = self.sent[1]
        self.assertEqual(subj, "PR overseer recovered")
        self.assertIn("after 3 consecutive failed tick(s)", body)
        self.assertIn("repos.json line 84", body)
        h = self.load()
        self.assertEqual(h["consecutive_failures"], 0)
        self.assertFalse(h["alerted"])
        self.assertEqual(h["last_exit_code"], 0)
        self.assertEqual(h["last_success_at"], "2026-12-02T11:00:00-05:00")
        # keep last failure excerpt for the digest
        self.assertIn("repos.json line 84", h["last_error_excerpt"])

    def test_success_after_two_failures_does_not_send_recovery(self):
        self.rec(1, "a", now=_ts(10, 0))
        self.rec(1, "b", now=_ts(10, 15))
        r = self.rec(0, now=_ts(10, 30))
        self.assertIsNone(r["action"])
        self.assertEqual(self.sent, [])
        h = self.load()
        self.assertEqual(h["consecutive_failures"], 0)
        self.assertFalse(h["alerted"])

    def test_failed_alert_send_retries_next_failure(self):
        def _fail(subject, body):
            self.sent.append((subject, body))
            return "failed (smtp smtp.gmail.com:587: TimeoutError: timed out)"

        for i in range(2):
            health.record_tick(1, "e{}".format(i), now=_ts(10, i),
                               health_path=self.path, send_email=_fail)
        r = health.record_tick(1, "e2", now=_ts(10, 30),
                               health_path=self.path, send_email=_fail)
        self.assertEqual(r["action"], "alert")
        self.assertFalse(self.load()["alerted"])  # send failed, retry later
        r2 = health.record_tick(1, "e3", now=_ts(10, 45),
                                health_path=self.path, send_email=self.send)
        self.assertEqual(r2["action"], "alert")
        self.assertTrue(self.load()["alerted"])
        self.assertTrue(self.sent[-1][0].startswith("PR overseer failing: 4 ticks"))

    def test_failed_recovery_send_retries_next_success(self):
        for i in range(3):
            self.rec(1, "e", now=_ts(10, i))

        def _fail(subject, body):
            return "failed (smtp: SMTPException)"

        r = health.record_tick(0, now=_ts(11, 0), health_path=self.path, send_email=_fail)
        self.assertEqual(r["action"], "recovered")
        self.assertTrue(self.load()["alerted"])  # still alerted, retry
        r2 = self.rec(0, now=_ts(11, 15))
        self.assertEqual(r2["action"], "recovered")
        self.assertFalse(self.load()["alerted"])
        self.assertEqual(self.sent[-1][0], "PR overseer recovered")

    def test_redacts_tokens_in_excerpt_and_email(self):
        token = "ghp_" + "a" * 36
        log = (
            "Traceback (most recent call last):\n"
            "json.JSONDecodeError: Expecting ',' delimiter: line 84 column 3\n"
            "Authorization: Bearer abcdefghijklmnopqr\n"
            "GITHUB_TOKEN=" + token + "\n"
            "password=super-secret-value\n"
        )
        for i in range(3):
            self.rec(1, log, now=_ts(10, i))
        excerpt = self.load()["last_error_excerpt"]
        self.assertNotIn(token, excerpt)
        self.assertNotIn("super-secret-value", excerpt)
        self.assertNotIn("abcdefghijklmnopqr", excerpt)
        self.assertIn("[REDACTED]", excerpt)
        self.assertIn("JSONDecodeError", excerpt)
        body = self.sent[0][1]
        self.assertNotIn(token, body)
        self.assertNotIn("super-secret-value", body)
        self.assertIn("[REDACTED]", body)

    def test_excerpt_keeps_last_20_lines(self):
        lines = ["line-{:02d}".format(i) for i in range(30)]
        self.rec(1, "\n".join(lines), now=_ts())
        excerpt = self.load()["last_error_excerpt"]
        self.assertNotIn("line-09", excerpt)
        self.assertIn("line-10", excerpt)
        self.assertIn("line-29", excerpt)

    def test_corrupt_health_file_starts_fresh(self):
        self.path.write_text("{not json", encoding="utf-8")
        self.rec(0, now=_ts(10, 0))
        h = self.load()
        self.assertEqual(h["consecutive_failures"], 0)
        self.assertEqual(h["last_exit_code"], 0)

    def test_dry_run_does_not_call_default_sender(self):
        for i in range(2):
            health.record_tick(1, "e", now=_ts(10, i), health_path=self.path, dry_run=True)
        with mock.patch.object(health, "default_send_email") as send:
            r = health.record_tick(1, "e", now=_ts(10, 30), health_path=self.path, dry_run=True)
        send.assert_not_called()
        self.assertEqual(r["action"], "alert")
        self.assertTrue(r["email_status"].startswith("dry-run:"))
        self.assertTrue(self.load()["alerted"])  # dry-run counts as a sent alarm

    def test_no_email_flips_alerted_without_sending(self):
        for i in range(3):
            self.rec(1, "e", now=_ts(10, i), no_email=True)
        self.assertEqual(self.sent, [])
        self.assertTrue(self.load()["alerted"])

    def test_json_error_path_counts_as_failure(self):
        # Mirrors a repos.json syntax crash that exits before review.py's main loop.
        log = (
            "Traceback (most recent call last):\n"
            '  File "/home/jconley/workspace/ai/pr-overseer/review.py", line 1235, in load_repos\n'
            "    data = json.loads(p.read_text(encoding='utf-8'))\n"
            "json.decoder.JSONDecodeError: Expecting ',' delimiter: line 84 column 3 (char 4021)\n"
        )
        for i in range(3):
            r = self.rec(1, log, now=_ts(10, i))
        self.assertEqual(r["action"], "alert")
        self.assertEqual(self.load()["consecutive_failures"], 3)


class HealthCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "health.json"
        self.log = Path(self.tmp.name) / "tick.log"
        self.log.write_text("json.decoder.JSONDecodeError: Expecting ',' delimiter: line 84\n",
                            encoding="utf-8")
        self.env = dict(os.environ)
        self.env.pop("OVERSEER_HEALTH_DRY_RUN", None)
        self.env["OVERSEER_HEALTH_PATH"] = str(self.path)

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(Path(health.__file__).resolve()), *args],
            cwd=str(Path(health.__file__).resolve().parent),
            env=self.env, capture_output=True, text=True, check=False)

    def test_cli_dry_run_alert_and_show(self):
        for _ in range(3):
            cp = self.run_cli("--record", "--exit-code", "1",
                              "--log-file", str(self.log), "--dry-run",
                              "--health-path", str(self.path))
            self.assertEqual(cp.returncode, 0, cp.stderr)
        self.assertIn("action=alert", cp.stdout)
        self.assertIn("PR overseer failing: 3 ticks in a row", cp.stdout)
        self.assertIn("JSONDecodeError", cp.stdout)
        show = self.run_cli("--show", "--health-path", str(self.path))
        self.assertEqual(show.returncode, 0, show.stderr)
        data = json.loads(show.stdout)
        self.assertEqual(data["consecutive_failures"], 3)
        self.assertTrue(data["alerted"])
        rec = self.run_cli("--record", "--exit-code", "0", "--dry-run",
                           "--health-path", str(self.path))
        self.assertEqual(rec.returncode, 0, rec.stderr)
        self.assertIn("action=recovered", rec.stdout)
        self.assertIn("PR overseer recovered", rec.stdout)


class CronRunHookTest(unittest.TestCase):
    """cron-run.sh must call health.py after a completed tick, and not when every slot is busy."""

    def test_cron_run_invokes_health_py(self):
        src = (Path(__file__).resolve().parent / "cron-run.sh").read_text(encoding="utf-8")
        slots_busy = '[ -n "$got" ] || exit 0'
        self.assertIn("flock -n 9", src)
        self.assertIn(slots_busy, src)
        self.assertIn('health.py" --record --exit-code "$rc" --log-file "$TMP"', src)
        # hook is after rc=$? and must not abort the tick
        self.assertIn('python3 "$ROOT/health.py"', src)
        self.assertIn("|| true", src)
        # hook comes after the review command and rc capture, before or beside logging
        rec_at = src.find("health.py")
        rc_at = src.find("rc=$?")
        skip_at = src.find(slots_busy)
        self.assertGreater(rc_at, skip_at)
        self.assertGreater(rec_at, rc_at)


if __name__ == "__main__":
    unittest.main()
