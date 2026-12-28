"""Missing-verdict failover (Dec 28, 2026, Joe).

A harness that returns no valid VERDICT line (e.g. Cursor on Arverum/mushin#63, which
returned only two progress lines) used to be defaulted to REQUEST_CHANGES and posted.
Now that attempt is an unfinished review: fail over to the next harness, save nothing,
post nothing. If no harness gives a usable verdict, the PR follows the existing
"all harnesses failed" path: nothing posted, 'in progress' label restored, retry next tick.
Everything external is mocked: no gh, no git, no harness, no GitHub writes.
Run:  python3 -m unittest test_missing_verdict_failover
"""
import importlib.util, io, json, subprocess, tempfile, unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("rv_missing_verdict", HERE / "review.py")
rv = importlib.util.module_from_spec(spec); spec.loader.exec_module(rv)

LOGIN = "example-user"
SHA = "c" * 40

# What Cursor returned on mushin#63: two progress lines, no verdict at all.
NO_VERDICT = (
    "I'll review PR #63 against the release-tag guard, synthesizer change, and runbook updates. "
    "First I'm reading the changed files and the surrounding deploy path.\n"
    "\n"
    "The guard and tests look thorough on paper. Next I\u2019ll check account IDs, other stacks\u2019 "
    "synthesizers, and whether any deploy path skips the entry point.\n"
)
UNPARSEABLE = "Findings look fine.\n\nVERDICT: MAYBE\n"
GOOD_RC = ("### Blocking\n- deploy/release_guard.py:42 lets an untagged commit deploy.\n\n"
           "VERDICT: REQUEST_CHANGES\n")
GOOD_APPROVE = "No blocking or important findings.\n\nVERDICT: APPROVE\n"


class MissingVerdictFailover(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ovs-noverdict-"))
        self.wt = self.tmp / "wt"; self.wt.mkdir()
        self.hpath = self.tmp / "harnesses.json"
        self.hpath.write_text(json.dumps({"default_cooldown_minutes": 15, "harnesses": [
            {"id": h, "bin": h, "cooldown_until": None} for h in ("muse", "cursor", "claude")]}))
        self.outputs = {}
        self.calls = []
        self.posted = []
        self.written = []
        self.merged = []
        self.labels = []
        self.restored = []
        rv.RUN_SUMMARY.clear()

        def fake_run(cmd, **kw):
            if cmd[:2] == ["git", "rev-parse"]:
                return subprocess.CompletedProcess(cmd, 0, SHA + "\n", "")
            if cmd[:3] == ["gh", "pr", "view"] and cmd[-1] == "labels":
                return subprocess.CompletedProcess(cmd, 0, '{"labels": []}', "")
            if cmd[:3] == ["gh", "pr", "merge"]:
                self.merged.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, "", "blocked in test")

        def make_runner(hid):
            def runner(wt, prompt):
                self.calls.append(hid)
                return subprocess.CompletedProcess([hid], 0, self.outputs.get(hid, ""), "")
            return runner

        def post_comment(repo, n, verdict, body, **kw):
            self.posted.append(("comment", verdict, body)); return True, f"COMMENT ({verdict})"

        def submit(repo, n, verdict, body, **kw):
            self.posted.append(("review", verdict, body)); return True, verdict

        def write_review(*a, **k):
            self.written.append(a[4] if len(a) > 4 else None)
            return self.tmp / "PR-63.md"

        def admin_merge(*a, **k):
            self.merged.append(a); return True, "merged"

        def set_state(repo, n, state):
            self.labels.append(state); return []

        def restore(repo, n, prev):
            self.restored.append(prev); return None

        patches = [
            mock.patch.object(rv, "run", side_effect=fake_run),
            mock.patch.object(rv, "RUNNERS", {h: make_runner(h) for h in ("muse", "cursor", "claude")}),
            mock.patch.object(rv.shutil, "which", return_value="/usr/bin/fake"),
            mock.patch.object(rv, "ensure_stubs", return_value=[]),
            mock.patch.object(rv, "create_pr_worktree", return_value=self.wt),
            mock.patch.object(rv, "remove_worktree"),
            mock.patch.object(rv, "read_context", return_value="ctx"),
            mock.patch.object(rv, "fetch_pr_diff", return_value="diff"),
            mock.patch.object(rv, "fetch_ci_status", return_value={"statusCheckRollup": []}),
            mock.patch.object(rv, "write_review", side_effect=write_review),
            mock.patch.object(rv, "post_review_comment", side_effect=post_comment),
            mock.patch.object(rv, "submit_github_review", side_effect=submit),
            mock.patch.object(rv, "admin_merge", side_effect=admin_merge),
            mock.patch.object(rv, "fetch_commit_identity", return_value=None),
            mock.patch.object(rv, "fetch_pr_authoring", return_value=None),
            mock.patch.object(rv, "detect_latest_commit_harness", return_value=([], {})),
            mock.patch.object(rv, "detect_authoring_harnesses", return_value={}),
            mock.patch.object(rv, "apply_tier_for_pr", return_value=None),
            mock.patch.object(rv, "human_review_reason", return_value=None),
            mock.patch.object(rv, "soft_approval_reason", return_value=None),
            mock.patch.object(rv, "pr_hold", return_value=(False, "not flagged")),
            mock.patch.object(rv, "maybe_request_codeowner_review", return_value=None),
            mock.patch.object(rv, "flag_for_human_review", return_value=None),
            mock.patch.object(rv, "set_pr_state", side_effect=set_state),
            mock.patch.object(rv, "restore_pr_state", side_effect=restore),
            mock.patch.object(rv, "usage_log_disposition"),
        ]
        for p in patches:
            p.start()
        self.addCleanup(mock.patch.stopall)

    def go(self, mode="review", author="someone-else"):
        pr = {"number": 63, "title": "release guard", "url": "https://example.invalid/pr/63",
              "headRefName": "feat/x", "isDraft": False, "author": {"login": author},
              "headRefOid": SHA}
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            res = rv.review_one("example-org/example-repo", self.tmp, pr, rv.load_json(self.hpath), self.hpath,
                                mode=mode, merge_method="squash", login=LOGIN, pre=(None, {}, {}))
        self.result = res
        return out.getvalue() + err.getvalue()

    def summary(self):
        return "; ".join(e["result"] for e in rv.RUN_SUMMARY)

    def assert_nothing_posted(self, log):
        self.assertEqual(self.posted, [], log)
        self.assertEqual(self.written, [], log)
        self.assertEqual(self.merged, [], log)
        self.assertIsNone(self.result, log)
        self.assertFalse(list(self.tmp.glob("**/.reviews/*")), log)
        # 'in progress' was set, then restored because no final state label was applied.
        self.assertIn("in_progress", self.labels, log)
        self.assertEqual(len(self.restored), 1, log)
        self.assertNotIn("approved", self.labels, log)

    def test_missing_verdict_first_harness_fails_over_to_second(self):
        self.outputs = {"muse": NO_VERDICT, "cursor": GOOD_RC, "claude": GOOD_RC}
        log = self.go()
        self.assertIn("muse returned no VERDICT line; treating review as unfinished; trying next harness", log)
        self.assertEqual(self.calls, ["muse", "cursor"], log)
        self.assertEqual(len(self.posted), 1, log)
        self.assertEqual(self.posted[0][1], "REQUEST_CHANGES")
        self.assertIn("release_guard.py:42", self.posted[0][2])
        self.assertNotIn("VERDICT: REQUEST_CHANGES\n\nVERDICT", self.posted[0][2])
        self.assertEqual(len(self.written), 1, log)

    def test_unparseable_verdict_is_unfinished_too(self):
        self.outputs = {"muse": UNPARSEABLE, "cursor": GOOD_APPROVE, "claude": GOOD_APPROVE}
        log = self.go()
        self.assertEqual(self.calls, ["muse", "cursor"], log)
        self.assertEqual([p[1] for p in self.posted], ["APPROVE"], log)

    def test_every_harness_missing_verdict_posts_nothing(self):
        self.outputs = {h: NO_VERDICT for h in ("muse", "cursor", "claude")}
        log = self.go()
        self.assertEqual(sorted(self.calls), ["claude", "cursor", "muse"], log)
        self.assert_nothing_posted(log)
        self.assertIn("all harnesses failed", log)
        self.assertIn("no usable verdict from any harness", log)
        self.assertIn("no usable verdict from any harness; nothing posted", self.summary())
        self.assertNotIn("defaulting to REQUEST_CHANGES", log)

    def test_every_harness_missing_verdict_self_review_posts_nothing_no_merge(self):
        self.outputs = {h: NO_VERDICT for h in ("muse", "cursor", "claude")}
        log = self.go(mode="self_review", author=LOGIN)
        self.assert_nothing_posted(log)
        self.assertIn("no usable verdict from any harness; nothing posted", self.summary())

    def test_missing_verdict_then_cutoff_posts_nothing(self):
        cutoff = NO_VERDICT + "\nVERDICT: REQUEST_CHANGES\n"
        self.outputs = {"muse": NO_VERDICT, "cursor": cutoff, "claude": cutoff}
        log = self.go()
        self.assert_nothing_posted(log)

    def test_valid_request_changes_with_findings_still_posts(self):
        self.outputs = {h: GOOD_RC for h in ("muse", "cursor", "claude")}
        log = self.go()
        self.assertEqual(len(self.calls), 1, log)
        self.assertEqual(len(self.posted), 1, log)
        self.assertEqual(self.posted[0][0], "review")
        self.assertEqual(self.posted[0][1], "REQUEST_CHANGES")
        self.assertEqual(self.merged, [], log)

    def test_valid_approve_still_works(self):
        self.outputs = {h: GOOD_APPROVE for h in ("muse", "cursor", "claude")}
        log = self.go()
        self.assertEqual(len(self.calls), 1, log)
        self.assertEqual([p[1] for p in self.posted], ["APPROVE"], log)
        self.assertEqual(self.merged, [], log)   # review mode never merges

    def test_valid_approve_self_review_still_merges(self):
        self.outputs = {h: GOOD_APPROVE for h in ("muse", "cursor", "claude")}
        log = self.go(mode="self_review", author=LOGIN)
        self.assertEqual([p[1] for p in self.posted], ["APPROVE"], log)
        self.assertEqual(len(self.merged), 1, log)


if __name__ == "__main__":
    unittest.main()
