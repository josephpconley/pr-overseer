"""Own PRs in `review`-mode repos (2026-12-28): post the review as a comment, never a formal review, never merge.

real_ai_dags #465 (review mode, authored by github_login) was reviewed via `/overseer review`, Muse approved,
but posting called `gh pr review --approve`, which GitHub rejects ("Can not approve your own pull request").
Now any own PR is posted with post_review_comment() ("**Overseer self-review — VERDICT: X**"), in both modes.
Merge eligibility is unchanged: plan_action() merges only self_review own PRs.
Everything external is mocked: no gh, no git, no harness, no GitHub writes.
Run:  python3 -m unittest test_own_pr_review_mode
"""
import importlib.util, io, json, subprocess, sys, tempfile, unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("rv_own", HERE / "review.py")
rv = importlib.util.module_from_spec(spec); spec.loader.exec_module(rv)

LOGIN = "example-user"
SHA = "b" * 40
GREEN = [{"name": "build", "status": "COMPLETED", "conclusion": "SUCCESS"}]


def pr(author):
    return {"number": 465, "title": "privacy guard", "url": "https://example.invalid/pr/465",
            "headRefName": "feat/x", "isDraft": False, "author": {"login": author}, "headRefOid": SHA}


class OwnPrReviewMode(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ovs-own-"))
        self.wt = self.tmp / "wt"; self.wt.mkdir()
        self.hpath = self.tmp / "harnesses.json"
        self.hpath.write_text(json.dumps({"default_cooldown_minutes": 15, "harnesses": [
            {"id": h, "bin": h, "cooldown_until": None} for h in ("muse", "cursor", "claude")]}))
        self.cmds, self.posted = [], []
        self.verdict_out = "Looks fine.\n\nVERDICT: APPROVE\n"

        def fake_run(cmd, **kw):
            self.cmds.append(list(cmd))
            if cmd[:2] == ["git", "rev-parse"]:
                return subprocess.CompletedProcess(cmd, 0, SHA + "\n", "")
            if cmd[:3] == ["gh", "pr", "view"] and cmd[-1] == "labels":
                return subprocess.CompletedProcess(cmd, 0, '{"labels": []}', "")
            return subprocess.CompletedProcess(cmd, 1, "", "blocked in test")

        def runner(wt, prompt):
            return subprocess.CompletedProcess(["h"], 0, self.verdict_out, "")

        def post_comment(repo, n, verdict, body, reviewed_sha=None, soft_why=None):
            self.posted.append(("comment", verdict)); return True, f"COMMENT ({verdict})"

        def submit(repo, n, verdict, body, soft_why=None, reviewed_sha=None):
            self.posted.append(("review", verdict)); return True, verdict

        patches = [
            mock.patch.object(rv, "run", side_effect=fake_run),
            mock.patch.object(rv, "RUNNERS", {h: runner for h in ("muse", "cursor", "claude")}),
            mock.patch.object(rv.shutil, "which", return_value="/usr/bin/fake"),
            mock.patch.object(rv, "ensure_stubs", return_value=[]),
            mock.patch.object(rv, "create_pr_worktree", return_value=self.wt),
            mock.patch.object(rv, "remove_worktree"),
            mock.patch.object(rv, "read_context", return_value="ctx"),
            mock.patch.object(rv, "fetch_pr_diff", return_value="diff"),
            mock.patch.object(rv, "write_review", side_effect=lambda *a, **k: self.tmp / "PR-465.md"),
            mock.patch.object(rv, "post_review_comment", side_effect=post_comment),
            mock.patch.object(rv, "submit_github_review", side_effect=submit),
            mock.patch.object(rv, "fetch_commit_identity", return_value=None),
            mock.patch.object(rv, "fetch_ci_status", return_value={
                "number": 465, "state": "OPEN", "isDraft": False, "headRefOid": SHA,
                "statusCheckRollup": GREEN, "mergeable": "MERGEABLE"}),
            mock.patch.object(rv, "maybe_request_codeowner_review", return_value=None),
        ]
        for p in patches:
            p.start()
        self.addCleanup(mock.patch.stopall)

    def go(self, author, mode, verdict):
        self.verdict_out = ("Looks fine.\n\nVERDICT: APPROVE\n" if verdict == "APPROVE"
                            else "Blocking bug.\n\nVERDICT: REQUEST_CHANGES\n")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rv.review_one("example-org/example-repo", self.tmp, pr(author), rv.load_json(self.hpath), self.hpath,
                          mode=mode, merge_method="squash", login=LOGIN, pre=(None, {}, {}))
        return out.getvalue() + err.getvalue()

    def merges(self):
        return [c for c in self.cmds if c[:3] == ["gh", "pr", "merge"]]

    def formal_reviews(self):
        return [c for c in self.cmds if c[:3] == ["gh", "pr", "review"]]

    def test_own_pr_review_mode_approve_posts_comment_no_merge(self):
        log = self.go(LOGIN, "review", "APPROVE")
        self.assertEqual(self.posted, [("comment", "APPROVE")], log)
        self.assertEqual(self.formal_reviews(), [], log)
        self.assertEqual(self.merges(), [], log)

    def test_own_pr_review_mode_request_changes_posts_comment_no_merge(self):
        log = self.go(LOGIN, "review", "REQUEST_CHANGES")
        self.assertEqual(self.posted, [("comment", "REQUEST_CHANGES")], log)
        self.assertEqual(self.formal_reviews(), [], log)
        self.assertEqual(self.merges(), [], log)

    def test_other_author_review_mode_still_formal_review(self):
        for verdict in ("APPROVE", "REQUEST_CHANGES"):
            self.posted.clear()
            log = self.go("someone-else", "review", verdict)
            self.assertEqual(self.posted, [("review", verdict)], log)
            self.assertEqual(self.merges(), [], log)

    def test_self_review_own_pr_unchanged(self):
        log = self.go(LOGIN, "self_review", "REQUEST_CHANGES")
        self.assertEqual(self.posted, [("comment", "REQUEST_CHANGES")], log)
        self.assertEqual(self.merges(), [], log)

    def test_plan_action_never_merges_review_mode_own_pr(self):
        self.assertEqual(rv.plan_action("review", "APPROVE", pr(LOGIN), LOGIN), "review")
        self.assertEqual(rv.plan_action("self_review", "APPROVE", pr(LOGIN), LOGIN), "merge")

    def test_comment_marker_is_recognized_by_already_reviewed_skip(self):
        body = f"{rv.SELF_REVIEW_MARKER} — VERDICT: APPROVE**\n\nfine"
        view = json.dumps({"reviews": [], "comments": [
            {"author": {"login": LOGIN}, "body": body, "createdAt": "2026-12-28T13:06:00Z"}]})
        with mock.patch.object(rv, "run", return_value=subprocess.CompletedProcess([], 0, view, "")):
            why = rv.existing_review_by("example-org/example-repo", 465, LOGIN)
        self.assertIsNotNone(why)
        self.assertIn("self-review comment", why)


if __name__ == "__main__":
    unittest.main()
