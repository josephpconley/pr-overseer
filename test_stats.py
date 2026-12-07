#!/usr/bin/env python3
"""stats.py (weekly summary) and the review.py usage log it reads: parsing, dedupe, totals, never-fabricate."""
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import review as rv
import stats

NOW = datetime(2026, 12, 7, 16, 0, 0, tzinfo=timezone.utc)


def z(dt):
    return dt.isoformat().replace("+00:00", "Z")


def attempt(hours_ago, **kw):
    r = {"kind": "attempt", "ts": z(NOW - timedelta(hours=hours_ago)), "repo": "o/r", "pr": 1, "mode": "review",
         "harness": "muse", "model": "muse-wonder-1.0", "tier": "deep", "verdict": "APPROVE", "exit_code": 0,
         "duration_s": 100.0, "outcome": "ok", "input_tokens": None, "output_tokens": None,
         "cache_read_tokens": None, "cache_write_tokens": None, "reasoning_tokens": None,
         "total_tokens": None, "cost_usd": None}
    r.update(kw)
    return r


class Root:
    """Temp overseer dir with logs/ and reviews/."""
    def __init__(self, tc):
        self.tmp = tempfile.TemporaryDirectory()
        tc.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "logs").mkdir()
        (self.root / "reviews").mkdir()

    def usage(self, rows):
        (self.root / "logs" / "reviews.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")

    def md(self, repo, pr, when, harness="muse", model="muse-wonder-1.0", verdict="APPROVE", tier="deep (rules: x)",
           name=None):
        d = self.root / "reviews" / repo.replace("/", "__")
        d.mkdir(exist_ok=True)
        (d / (name or "PR-%d.md" % pr)).write_text(
            "# Review: %s#%d\n\n- Title: t\n- Harness: %s\n- When: %s\n- exit=0; worktree=/x; verdict=%s; model=%s; tier=%s\n\n---\n\nbody\n"
            % (repo, pr, harness, when, verdict, model, tier))

    def cron(self, text):
        (self.root / "logs" / "cron.log").write_text(text)

    def stats(self, since_h=168):
        return stats.compute(NOW, NOW - timedelta(hours=since_h), self.root)


class ParseTest(unittest.TestCase):
    def test_since(self):
        self.assertEqual(stats.parse_since("7d", NOW), NOW - timedelta(days=7))
        self.assertEqual(stats.parse_since("12h", NOW), NOW - timedelta(hours=12))
        self.assertEqual(stats.parse_since("2w", NOW), NOW - timedelta(days=14))
        self.assertEqual(stats.parse_since("2026-12-01", NOW), datetime(2026, 12, 1, tzinfo=timezone.utc))
        with self.assertRaises(ValueError):
            stats.parse_since("soon", NOW)

    def test_parse_ts_variants(self):
        self.assertEqual(stats.parse_ts("2026-12-07T14:46:33.937655Z"), datetime(2026, 12, 7, 14, 46, 33, 937655, tzinfo=timezone.utc))
        self.assertEqual(stats.parse_ts("2026-12-07T09:46:56-05:00"), datetime(2026, 12, 7, 14, 46, 56, tzinfo=timezone.utc))
        self.assertIsNone(stats.parse_ts("nope"))


class AggregateTest(unittest.TestCase):
    def test_log_counts_durations_and_window(self):
        r = Root(self)
        r.usage([
            attempt(1, repo="o/a", pr=1, harness="muse", duration_s=100),
            attempt(2, repo="o/a", pr=2, harness="muse", duration_s=200, verdict="REQUEST_CHANGES"),
            attempt(3, repo="o/b", pr=3, harness="antigravity", model="gemini-4-neon-medium", tier="everyday", duration_s=60),
            attempt(500, repo="o/old", pr=9),                                  # outside window
            attempt(4, repo="o/a", pr=2, mode="fix", verdict="APPLIED", harness="claude", model="claude-opus-5-5"),
            attempt(5, repo="o/c", pr=5, mode="dependabot", verdict="SAFE_MERGE"),
            attempt(1, repo="o/a", pr=1, outcome="failed", exit_code=1, harness="muse"),   # not a completed review
        ])
        s = r.stats()
        self.assertEqual(s["reviews"]["total"], 3)
        self.assertEqual(s["reviews"]["by_repo"], {"o/a": 2, "o/b": 1})
        self.assertEqual(s["reviews"]["verdicts"], {"APPROVE": 2, "REQUEST_CHANGES": 1})
        self.assertEqual(s["reviews"]["tiers"], {"deep": 2, "everyday": 1})
        hm = s["reviews"]["by_harness_model"]["muse / muse-wonder-1.0"]
        self.assertEqual((hm["reviews"], hm["avg_duration_s"], hm["max_duration_s"]), (2, 150.0, 200.0))
        self.assertEqual(s["dependabot_triages"]["total"], 1)
        self.assertEqual(s["fix_attempts"]["ok"], 1)
        self.assertEqual(s["fix_attempts"]["statuses"], {"APPLIED": 1})

    def test_failures_and_failover(self):
        r = Root(self)
        r.usage([
            attempt(1, outcome="quota", exit_code=1, verdict=None),
            attempt(1, harness="antigravity", model="g", outcome="ok"),
            attempt(2, repo="o/z", pr=8, outcome="timeout", exit_code=None, verdict=None),
            attempt(2, mode="classifier", outcome="failed", exit_code=1, verdict=None, harness="antigravity"),
        ])
        s = r.stats()
        self.assertEqual(s["failures"]["by_harness"], {"muse": {"quota": 1, "timeout": 1}})
        self.assertEqual(s["failures"]["prs_with_failover"], 2)
        self.assertEqual(s["reviews"]["total"], 1)

    def test_md_fallback_and_dedupe(self):
        r = Root(self)
        t_new = z(NOW - timedelta(hours=1))
        # matched by a log attempt 20 s earlier (dedupe) -> counted once
        r.usage([attempt(1, repo="o/a", pr=1, harness="muse")])
        r.md("o/a", 1, z(NOW - timedelta(hours=1) + timedelta(seconds=20)), harness="muse")
        # no log attempt (older review) -> counted from the md header
        r.md("o/b", 2, z(NOW - timedelta(hours=30)), harness="cursor", model="grok-4.7-medium", verdict="REQUEST_CHANGES",
             tier="everyday (rules: docs)")
        r.md("o/c", 4, z(NOW - timedelta(days=30)), harness="muse")          # outside window
        s = r.stats()
        self.assertEqual(s["reviews"]["total"], 2)
        self.assertEqual(s["reviews"]["verdicts"], {"APPROVE": 1, "REQUEST_CHANGES": 1})
        self.assertEqual(s["reviews"]["tiers"], {"deep": 1, "everyday": 1})
        self.assertIn("cursor / grok-4.7-medium", s["reviews"]["by_harness_model"])
        self.assertIsNone(s["reviews"]["by_harness_model"]["cursor / grok-4.7-medium"]["avg_duration_s"])
        self.assertEqual(t_new, z(NOW - timedelta(hours=1)))

    def test_dependabot_md_headers(self):
        r = Root(self)
        d = r.root / "reviews" / "o__r"
        d.mkdir()
        (d / "DEPENDABOT-PR-7.md").write_text("# Dependabot triage: o/r#7\n\n- Harness: (none)\n- When: %s\n- Verdict: HOLD → action: comment (live)\n\n---\n" % z(NOW - timedelta(hours=2)))
        s = r.stats()
        self.assertEqual(s["dependabot_triages"], {"total": 1, "verdicts": {"HOLD": 1}})
        self.assertEqual(s["reviews"]["total"], 0)

    def test_tokens_never_fabricated(self):
        r = Root(self)
        r.usage([
            attempt(1, harness="claude", model="claude-opus-5-5", input_tokens=2, output_tokens=20, cache_read_tokens=100,
                    cache_write_tokens=50, cost_usd=0.12),
            attempt(2, harness="claude", model="claude-opus-5-5", input_tokens=3, output_tokens=5, cost_usd=0.5, pr=2),
            attempt(2, harness="muse", pr=3),
            attempt(2, harness="muse", pr=4, outcome="quota", exit_code=1),
        ])
        s = r.stats()
        c = s["tokens"]["claude"]
        self.assertEqual((c["input_tokens"], c["output_tokens"], c["cache_read_tokens"], c["attempts_reporting"]), (5, 25, 100, 2))
        self.assertAlmostEqual(c["cost_usd"], 0.62)
        m = s["tokens"]["muse"]
        self.assertEqual(m["attempts"], 2)
        self.assertEqual(m["attempts_reporting"], 0)
        self.assertIsNone(m["input_tokens"])
        self.assertIsNone(m["cost_usd"])
        text = stats.render(s)
        self.assertIn("muse", text)
        self.assertRegex(text, r"muse\s+2 attempts\s+tokens: not reported\s+cost: not reported")
        self.assertIn("$0.62", text)

    def test_merges_dispositions_and_cron_fallback(self):
        r = Root(self)
        r.usage([
            {"kind": "disposition", "ts": z(NOW - timedelta(hours=1)), "repo": "o/a", "pr": 1, "mode": "review",
             "result": "APPROVE by muse x; merged", "merged": True},
            {"kind": "disposition", "ts": z(NOW - timedelta(hours=1)), "repo": "o/a", "pr": 2, "mode": "review",
             "result": "APPROVE by muse x; not merged (merge_on_approve=false)", "merged": False},
        ])
        old = (NOW - timedelta(days=3)).astimezone(timezone(timedelta(hours=-5))).isoformat()
        new = (NOW - timedelta(hours=1)).astimezone(timezone(timedelta(hours=-5))).isoformat()
        r.cron("%s Run summary:\n%s   https://github.com/o/z/pull/9  review: APPROVE by muse x; merged\n"
               "%s   https://github.com/o/a/pull/1  review: APPROVE by muse x; merged\n" % (old, old, new))
        s = r.stats()
        # the cron.log line older than the first log disposition is used; the newer duplicate is not
        self.assertEqual(s["merges"]["merged"], [{"repo": "o/a", "pr": 1}, {"repo": "o/z", "pr": 9}])

    def test_cron_counts(self):
        r = Root(self)
        t = (NOW - timedelta(hours=1)).astimezone(timezone(timedelta(hours=-5))).isoformat()
        old = (NOW - timedelta(days=20)).astimezone(timezone(timedelta(hours=-5))).isoformat()
        lines = [
            "%s ===== run end (exit 0) =====" % t,
            "%s ===== run end (exit 1) =====" % t,
            "%s     quota-like failure on muse; cooldown until x → failover" % t,
            "%s     ! muse failed (exit 1); trying next: boom" % t,
            "%s     ! cursor timed out; trying next" % t,
            "%s     (no harness result; not counted toward --max-reviews)" % t,
            "%s   skip PR #3 by x: t → already has your overseer verdict APPROVE" % t,
            "%s   skip PR #4 by x: t → review withheld for human review (APPROVE)" % t,
            "%s ===== run end (exit 1) =====" % old,
        ]
        r.cron("\n".join(lines) + "\n")
        c = r.stats()["cron"]
        self.assertEqual((c["ticks"], c["failed_ticks"]), (2, 1))
        self.assertEqual(c["quota_hits"], {"muse": 1})
        self.assertEqual(c["harness_failures"], {"muse": 1})
        self.assertEqual(c["timeouts"], {"cursor": 1})
        self.assertEqual(c["deferred_no_harness_result"], 1)
        self.assertEqual(c["skips"], {"already reviewed": 1, "withheld for human review": 1})

    def test_human_flagged(self):
        r = Root(self)
        d = r.root / "reviews" / "o__r"
        d.mkdir()
        (d / "HUMAN-PR-5.json").write_text(json.dumps({"repo": "o/r", "number": 5, "url": "u", "verdict": "APPROVE",
                                                      "reasons": ["hard-risk path: a"], "at": z(NOW - timedelta(hours=3))}))
        (d / "HUMAN-PR-6.json").write_text(json.dumps({"repo": "o/r", "number": 6, "reasons": [], "at": z(NOW - timedelta(days=30))}))
        h = r.stats()["human_flagged"]
        self.assertEqual([x["pr"] for x in h], [5])

    def test_empty_everything_and_cli(self):
        r = Root(self)
        s = r.stats()
        self.assertEqual(s["reviews"]["total"], 0)
        text = stats.render(s)
        self.assertIn("REVIEWS: 0", text)
        self.assertIn("no harness attempts logged yet", text)
        out = subprocess.run(["python3", str(Path(stats.__file__)), "--root", str(r.root), "--json", "--since", "3d"],
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["reviews"]["total"], 0)
        bad = subprocess.run(["python3", str(Path(stats.__file__)), "--since", "soon"], capture_output=True, text=True)
        self.assertEqual(bad.returncode, 2)

    def test_corrupt_log_lines_ignored(self):
        r = Root(self)
        (r.root / "logs" / "reviews.jsonl").write_text("not json\n[]\n" + json.dumps(attempt(1)) + "\n{\"kind\":\"attempt\"}\n")
        self.assertEqual(r.stats()["reviews"]["total"], 1)


class UsageLogTest(unittest.TestCase):
    """review.py side: run() logging, JSON unwrapping, never fabricating tokens, never raising."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / "logs" / "reviews.jsonl"
        p = mock.patch.object(rv, "USAGE_LOG", self.log)
        p.start()
        self.addCleanup(p.stop)

    def rows(self):
        return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []

    def fake(self, stdout, rc=0, stderr=""):
        return mock.patch.object(rv, "_run_raw", return_value=subprocess.CompletedProcess(["x"], rc, stdout, stderr))

    def test_claude_json_unwrapped_and_logged(self):
        body = "Looks fine.\n\nVERDICT: APPROVE"
        out = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": body,
                          "total_cost_usd": 0.1197,
                          "usage": {"input_tokens": 2, "output_tokens": 4, "cache_read_input_tokens": 12328,
                                    "cache_creation_input_tokens": 14642},
                          "modelUsage": {"claude-opus-5-5": {}}})
        with self.fake(out), rv.usage_context("o/r", 7, "review"):
            rv.set_active_tier({"tiers": {"deep": {}}}, "deep")
            cp = rv.run(["claude", "-p", "--model", "claude-opus-5-5", "--output-format", "json"], input_text="p")
            rv.set_active_tier(None, None)
        self.assertEqual(cp.stdout, body)
        self.assertEqual(rv.parse_verdict(cp.stdout), "APPROVE")
        (row,) = self.rows()
        self.assertEqual((row["kind"], row["repo"], row["pr"], row["mode"], row["harness"], row["model"], row["tier"]),
                         ("attempt", "o/r", 7, "review", "claude", "claude-opus-5-5", "deep"))
        self.assertEqual((row["verdict"], row["exit_code"], row["outcome"]), ("APPROVE", 0, "ok"))
        self.assertEqual((row["input_tokens"], row["output_tokens"], row["cache_read_tokens"], row["cache_write_tokens"]),
                         (2, 4, 12328, 14642))
        self.assertAlmostEqual(row["cost_usd"], 0.1197)
        self.assertEqual(row["model_reported"], "claude-opus-5-5")
        self.assertIsInstance(row["duration_s"], float)

    def test_cursor_and_agy_json(self):
        cur = json.dumps({"type": "result", "is_error": False, "result": "ok\nVERDICT: REQUEST_CHANGES",
                          "usage": {"inputTokens": 9555, "outputTokens": 27, "cacheReadTokens": 6400,
                                    "cacheWriteTokens": 0, "reasoningTokens": 26}})
        agy = json.dumps({"conversation_id": "c", "status": "SUCCESS", "response": "fine\nVERDICT: APPROVE",
                          "duration_seconds": 3.0, "usage": {"input_tokens": 14373, "output_tokens": 1044,
                                                              "thinking_tokens": 781, "cache_read_tokens": 9323,
                                                              "total_tokens": 15417}})
        with rv.usage_context("o/r", 1, "self_review"):
            with self.fake(cur):
                c1 = rv.run(["agent", "-p", "--model", "grok-4.7-high", "--output-format", "json"])
            with self.fake(agy):
                c2 = rv.run(["agy", "-p", "x", "--model", "gemini-4-neon-medium", "--output-format", "json"])
        self.assertEqual(rv.parse_verdict(c1.stdout), "REQUEST_CHANGES")
        self.assertEqual(rv.parse_verdict(c2.stdout), "APPROVE")
        r1, r2 = self.rows()
        self.assertEqual((r1["harness"], r1["input_tokens"], r1["reasoning_tokens"], r1["cost_usd"]), ("cursor", 9555, 26, None))
        self.assertEqual((r2["harness"], r2["total_tokens"], r2["reasoning_tokens"], r2["model"]), ("antigravity", 15417, 781, "gemini-4-neon-medium"))

    def test_muse_text_has_null_tokens_and_quota_outcome(self):
        with rv.usage_context("o/r", 2, "review"):
            with self.fake("Review text\nVERDICT: APPROVE"):
                cp = rv.run(["muse", "exec", "--model", "muse-wonder-1.0", "go"])
            with self.fake("", rc=1, stderr="API error 402: Billing verification failed (billing_error)"):
                rv.run(["muse", "exec", "--model", "muse-wonder-1.0", "go"])
        self.assertEqual(cp.stdout, "Review text\nVERDICT: APPROVE")   # text mode untouched
        ok, bad = self.rows()
        self.assertEqual(ok["outcome"], "ok")
        for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens",
                  "total_tokens", "cost_usd"):
            self.assertIsNone(ok[k], k)
        self.assertEqual((bad["outcome"], bad["exit_code"]), ("quota", 1))

    def test_non_json_output_left_alone(self):
        with self.fake("plain text VERDICT: APPROVE\nVERDICT: APPROVE"), rv.usage_context("o/r", 3, "review"):
            cp = rv.run(["claude", "-p", "--output-format", "json"])
        self.assertIn("plain text", cp.stdout)
        (row,) = self.rows()
        self.assertIsNone(row["input_tokens"])
        self.assertEqual(row["outcome"], "ok")

    def test_error_result_keeps_text_for_quota_detection(self):
        out = json.dumps({"type": "result", "is_error": True, "result": "You've hit your session limit. Resets 5pm", "usage": {}})
        with self.fake(out, rc=1), rv.usage_context("o/r", 4, "review"):
            cp = rv.run(["claude", "-p", "--output-format", "json"])
        self.assertTrue(rv.looks_like_quota(cp))
        self.assertEqual(self.rows()[0]["outcome"], "quota")

    def test_timeout_and_missing_binary_logged_then_raised(self):
        with rv.usage_context("o/r", 5, "review"):
            with mock.patch.object(rv, "_run_raw", side_effect=subprocess.TimeoutExpired(["agy"], 1)):
                with self.assertRaises(subprocess.TimeoutExpired):
                    rv.run(["agy", "-p", "x"])
            with mock.patch.object(rv, "_run_raw", side_effect=FileNotFoundError("agent")):
                with self.assertRaises(OSError):
                    rv.run(["agent", "-p"])
        a, b = self.rows()
        self.assertEqual((a["outcome"], a["exit_code"], a["harness"]), ("timeout", None, "antigravity"))
        self.assertEqual((b["outcome"], b["harness"]), ("failed_to_start", "cursor"))

    def test_fix_and_dependabot_verdicts(self):
        with rv.usage_context("o/r", 6, "fix"), self.fake("done\nFIX_STATUS: APPLIED"):
            rv.run(["muse", "exec", "x"])
        with rv.usage_context("o/r", 6, "dependabot"), self.fake("ok\nVERDICT: SAFE_MERGE\n"):
            rv.run(["muse", "exec", "x"])
        rows = self.rows()
        self.assertEqual(rows[0]["verdict"], "APPLIED")
        self.assertEqual(rows[0]["mode"], "fix")
        self.assertEqual(rows[1]["mode"], "dependabot")

    def test_non_harness_commands_not_logged(self):
        with self.fake("x"):
            rv.run(["git", "status"])
        self.assertEqual(self.rows(), [])

    def test_logging_failure_never_breaks_run(self):
        with self.fake("Review\nVERDICT: APPROVE"), mock.patch.object(rv, "_usage_append", side_effect=RuntimeError("disk")):
            cp = rv.run(["muse", "exec", "x"])
        self.assertEqual(rv.parse_verdict(cp.stdout), "APPROVE")
        # unwritable path: swallowed with one warning, run still returns
        with self.fake("a\nVERDICT: APPROVE"), mock.patch.object(rv, "USAGE_LOG", Path("/proc/nope/reviews.jsonl")):
            cp = rv.run(["muse", "exec", "x"])
        self.assertEqual(cp.returncode, 0)

    def test_disposition_via_record_summary(self):
        rv.record_summary("o/r", 9, "review", "APPROVE by muse muse-wonder-1.0; merged")
        rv.record_summary("o/r", 10, "review", "APPROVE by muse x; not merged (merge_on_approve=false)")
        a, b = self.rows()
        self.assertEqual((a["kind"], a["merged"], a["pr"]), ("disposition", True, 9))
        self.assertFalse(b["merged"])

    def test_context_restored(self):
        with rv.usage_context("a/b", 1, "review"):
            with rv.usage_context("a/b", 1, "classifier"):
                self.assertEqual(rv._USAGE_CTX["mode"], "classifier")
            self.assertEqual(rv._USAGE_CTX["mode"], "review")
        self.assertEqual(rv._USAGE_CTX, {})

    def test_tests_do_not_touch_real_log(self):
        with mock.patch.object(rv, "USAGE_LOG", rv._DEFAULT_USAGE_LOG), mock.patch.object(Path, "open") as op:
            rv.record_summary("o/r", 1, "review", "x")
            op.assert_not_called()


if __name__ == "__main__":
    unittest.main()
