#!/usr/bin/env python3
"""Tests for requesting CODEOWNERS reviews on approved, non-auto-merged own PRs.

All external git/gh/harness calls are mocked; no network access.
"""
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import test_review_one_pre as base

rv = base.rv

DIFF = (
    "diff --git a/src/api/handler.py b/src/api/handler.py\n"
    "--- a/src/api/handler.py\n"
    "+++ b/src/api/handler.py\n"
    "@@ -1 +1 @@\n"
    "-pass\n"
    "+return 1\n"
)


def cp(rc=0, out="", err=""):
    return subprocess.CompletedProcess([], rc, out, err)


class FindCodeownerReviewers(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ovs-co-"))

    def _write_co(self, rel, text):
        p = self.tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def test_no_codeowners(self):
        with mock.patch.object(rv, "run", return_value=cp(1, "", "")):
            users, teams, why = rv.find_codeowner_reviewers(self.tmp, ["src/a.py"], "me", "main")
        self.assertEqual((users, teams), ([], []))
        self.assertIn("no CODEOWNERS", why)

    def test_excludes_author_splits_teams_and_skips_emails(self):
        self._write_co(
            ".github/CODEOWNERS",
            "* @fallback\n"
            "/src/api/ @me @Alice @my-org/backend dev@example.com @alice\n",
        )
        with mock.patch.object(rv, "run", return_value=cp(1, "", "")):
            users, teams, why = rv.find_codeowner_reviewers(self.tmp, ["src/api/handler.py"], "ME", "main")
        self.assertEqual(users, ["Alice"])
        self.assertEqual(teams, ["backend"])
        self.assertIn("/src/api/", why)

    def test_only_author_matched_returns_empty(self):
        self._write_co("CODEOWNERS", "* @me\n")
        with mock.patch.object(rv, "run", return_value=cp(1, "", "")):
            users, teams, why = rv.find_codeowner_reviewers(self.tmp, ["README.md"], "me")
        self.assertEqual((users, teams), ([], []))
        self.assertIn("only author", why)

    def test_prefers_origin_base_over_local_file(self):
        self._write_co(".github/CODEOWNERS", "* @local-user\n")

        def fake_run(cmd, **kw):
            if cmd[:2] == ["git", "show"] and cmd[2] == "origin/main:.github/CODEOWNERS":
                return cp(0, "* @origin-user\n")
            return cp(0, "")

        with mock.patch.object(rv, "run", side_effect=fake_run):
            users, teams, why = rv.find_codeowner_reviewers(self.tmp, ["a.py"], "me", "main")
        self.assertEqual(users, ["origin-user"])
        self.assertEqual(teams, [])
        self.assertIn(".github/CODEOWNERS@main", why)


class RequestReviewersApi(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ovs-req-"))
        (self.tmp / ".github").mkdir()
        (self.tmp / ".github/CODEOWNERS").write_text("* @me @alice @acme/platform\n")

    def test_requests_users_and_teams_when_only_bot_requested(self):
        pr = {
            "number": 42,
            "reviewRequests": [
                {"__typename": "Bot", "login": "copilot-pull-request-reviewer"},
                {"login": "coderabbitai[bot]"},
            ],
        }
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            if cmd[:3] == ["gh", "pr", "view"]:
                return cp(0, json.dumps({"reviewRequests": pr["reviewRequests"]}))
            if cmd[:2] == ["gh", "api"]:
                return cp(0, "{}")
            return cp(1, "", "")

        with mock.patch.object(rv, "run", side_effect=fake_run):
            out = io.StringIO()
            with redirect_stdout(out):
                res = rv.maybe_request_codeowner_review("acme/app", self.tmp, pr, "me", ["a.py"])
        self.assertEqual(res, "requested review from @alice, @acme/platform")
        api_calls = [c for c in calls if c[:2] == ["gh", "api"]]
        self.assertEqual(len(api_calls), 1)
        self.assertEqual(
            api_calls[0],
            ["gh", "api", "-X", "POST", "repos/acme/app/pulls/42/requested_reviewers",
             "-f", "reviewers[]=alice", "-f", "team_reviewers[]=platform"],
        )

    def test_skips_when_any_human_review_already_requested(self):
        # Even if @bob is not the CODEOWNER (@alice), an existing human request skips CODEOWNERS.
        for reqs in ([{"login": "bob"}], [{"slug": "security"}]):
            pr = {"number": 42, "reviewRequests": reqs}
            with mock.patch.object(rv, "run", return_value=cp(1, "", "")) as m:
                out = io.StringIO()
                with redirect_stdout(out):
                    res = rv.maybe_request_codeowner_review("acme/app", self.tmp, pr, "me", ["a.py"])
            self.assertIsNone(res)
            self.assertIn("human review already requested", out.getvalue())
            self.assertEqual(m.call_count, 0)

    def test_skips_when_fresh_review_requests_has_human(self):
        pr = {"number": 42, "reviewRequests": []}

        def fake_run(cmd, **kw):
            if cmd[:3] == ["gh", "pr", "view"]:
                return cp(0, json.dumps({"reviewRequests": [{"login": "bob"}]}))
            if cmd[:2] == ["gh", "api"]:
                raise AssertionError("should not post requested_reviewers")
            return cp(1, "", "")

        with mock.patch.object(rv, "run", side_effect=fake_run):
            out = io.StringIO()
            with redirect_stdout(out):
                res = rv.maybe_request_codeowner_review("acme/app", self.tmp, pr, "me", ["a.py"])
        self.assertIsNone(res)
        self.assertIn("human review already requested (@bob)", out.getvalue())

    def test_api_error_warns_without_raising(self):
        pr = {"number": 42, "reviewRequests": []}

        def fake_run(cmd, **kw):
            if cmd[:2] == ["gh", "api"]:
                return cp(1, "", "422 Unprocessable Entity")
            return cp(1, "", "")

        with mock.patch.object(rv, "run", side_effect=fake_run):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                res = rv.maybe_request_codeowner_review("acme/app", self.tmp, pr, "me", ["a.py"])
        self.assertIsNone(res)
        self.assertIn("codeowner review request failed", err.getvalue())


class ReviewOneCodeownerIntegration(base.Base):
    def setUp(self):
        super().setUp()
        (self.tmp / ".github").mkdir()
        (self.tmp / ".github/CODEOWNERS").write_text(f"* @{base.LOGIN} @alice\n")
        p = mock.patch.object(rv, "fetch_pr_diff", return_value=DIFF)
        p.start()

    def _run(self, *, pr=None, mode="self_review", merge_on_approve=True, rollup=base.GREEN,
             hold=(False, ""), submit_ok=True):
        pr = dict(base.PR) if pr is None else pr
        exclude, info = rv.detect_latest_commit_harness(base.CLAUDE_META, None)
        api_calls = []

        def fake_run(cmd, **kw):
            self.cmds.append(list(cmd))
            if cmd[:2] == ["git", "rev-parse"]:
                return cp(0, base.SHA + "\n", "")
            if cmd[:3] == ["gh", "pr", "merge"]:
                return cp(0, "merged", "")
            if cmd[:2] == ["gh", "api"] and "requested_reviewers" in cmd[4]:
                api_calls.append(list(cmd))
                return cp(0, "{}")
            return cp(1, "", "blocked in test")

        out, err = io.StringIO(), io.StringIO()
        rv.RUN_SUMMARY.clear()
        with mock.patch.object(rv, "run", side_effect=fake_run), \
             mock.patch.object(rv, "fetch_ci_status", return_value=base.ci_status(rollup)), \
             mock.patch.object(rv, "fetch_pr_authoring", side_effect=AssertionError("refetch")), \
             mock.patch.object(rv, "detect_latest_commit_harness", side_effect=AssertionError("refetch")), \
             mock.patch.object(rv, "human_review_merge_hold", return_value=hold), \
             mock.patch.object(rv, "submit_github_review",
                               return_value=(submit_ok, "COMMENT (soft APPROVE)" if submit_ok else "err")), \
             redirect_stdout(out), redirect_stderr(err):
            res = rv.review_one("example-org/example-repo", self.tmp, pr, rv.load_json(self.hpath),
                                self.hpath, mode=mode, merge_method="squash", login=base.LOGIN,
                                pre=(base.CLAUDE_META, exclude, info), merge_on_approve=merge_on_approve)
        return res, out.getvalue() + err.getvalue(), api_calls

    def test_merge_on_approve_false_requests_codeowner(self):
        res, log, api_calls = self._run(merge_on_approve=False)
        self.assertIsNotNone(res, log)
        self.assertEqual(len(api_calls), 1, log)
        self.assertIn("reviewers[]=alice", api_calls[0])
        self.assertIn("requested review from @alice", log)

    def test_merged_pr_does_not_request_codeowner(self):
        res, log, api_calls = self._run(merge_on_approve=True, rollup=base.GREEN)
        self.assertIsNotNone(res, log)
        self.assertEqual(len(self.merges()), 1, log)
        self.assertEqual(api_calls, [], log)

    def test_held_pr_does_not_request_codeowner(self):
        for moa in (True, False):
            with self.subTest(merge_on_approve=moa):
                res, log, api_calls = self._run(merge_on_approve=moa, hold=(True, "flagged"))
                self.assertIsNotNone(res, log)
                self.assertEqual(self.merges(), [], log)
                self.assertEqual(api_calls, [], log)
                self.assertNotIn("requested review from", log)

    def test_ci_blocked_merge_does_not_request_codeowner(self):
        res, log, api_calls = self._run(merge_on_approve=True, rollup=base.RED)
        self.assertIsNotNone(res, log)
        self.assertEqual(self.merges(), [], log)
        self.assertEqual(api_calls, [], log)

    def test_request_changes_does_not_request_codeowner(self):
        self.verdict_out = "blocker\n\nVERDICT: REQUEST_CHANGES\n"
        res, log, api_calls = self._run(merge_on_approve=False)
        self.assertIsNotNone(res, log)
        self.assertEqual(api_calls, [], log)

    def test_draft_pr_does_not_request_codeowner(self):
        draft = dict(base.PR, isDraft=True)
        res, log, api_calls = self._run(pr=draft, merge_on_approve=False)
        self.assertIsNotNone(res, log)
        self.assertEqual(api_calls, [], log)

    def test_other_author_pr_does_not_request_codeowner(self):
        other = dict(base.PR, author={"login": "someone-else"})
        res, log, api_calls = self._run(pr=other, mode="review", merge_on_approve=False)
        self.assertIsNotNone(res, log)
        self.assertEqual(api_calls, [], log)

    def test_own_pr_in_review_mode_requests_codeowner_when_posted(self):
        res, log, api_calls = self._run(mode="review", merge_on_approve=False, submit_ok=True)
        self.assertIsNotNone(res, log)
        self.assertEqual(len(api_calls), 1, log)

    def test_dry_run_reports_codeowner_request(self):
        self.assertIn("codeowners (dry-run): would request review from @alice", self._dry_run((False, "")))

    def test_dry_run_reports_held_codeowner_request(self):
        log = self._dry_run((True, "flagged"))
        self.assertIn("codeowners (dry-run): not requested, PR is held for you (flagged)", log)
        self.assertNotIn("would request review", log)

    def _dry_run(self, hold):
        repos = self.tmp / "repos.json"
        repos.write_text(json.dumps({
            "github_login": base.LOGIN,
            "address_feedback": False,
            "repos": [{
                "repo": "example-org/example-repo",
                "path": str(self.tmp),
                "review_mode": "self_review",
                "merge_on_approve": False,
            }],
        }))
        out, err = io.StringIO(), io.StringIO()
        argv = ["review.py", "--dry-run", "--repos-config", str(repos), "--harnesses-config", str(self.hpath)]
        with mock.patch.object(sys_argv := __import__("sys"), "argv", argv), mock.patch("fcntl.flock"), \
             mock.patch.object(rv, "list_self_review_prs", return_value=[base.PR]), \
             mock.patch.object(rv, "list_review_requested_prs", return_value=[]), \
             mock.patch.object(rv, "fetch_feedback_state",
                               return_value={"latest": None, "count": 0, "new_commits": [], "head": base.SHA}), \
             mock.patch.object(rv, "load_fix_state", return_value={"attempts": []}), \
             mock.patch.object(rv, "fetch_pr_authoring", return_value=base.CLAUDE_META), \
             mock.patch.object(rv, "load_tiers", return_value=None), \
             mock.patch.object(rv, "human_review_merge_hold", return_value=hold), \
             redirect_stdout(out), redirect_stderr(err):
            rc = rv.main()
        log = out.getvalue() + err.getvalue()
        self.assertEqual(rc, 0, log)
        return log


if __name__ == "__main__":
    unittest.main()
