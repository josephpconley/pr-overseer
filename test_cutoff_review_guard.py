"""Cut-off / narration-only review guard (Arverum/mushin#63, Dec 28, 2026).

Cursor (grok-4.7-high) exited 0 with only two progress-narration paragraphs plus
VERDICT: REQUEST_CHANGES, and that was posted as CHANGES_REQUESTED. cutoff_review_reason()
rejects such bodies and _review_one() fails over to the next harness instead of posting.
Everything external is mocked: no gh, no git, no harness, no GitHub writes.
Run:  python3 -m unittest test_cutoff_review_guard
"""
import importlib.util, io, json, subprocess, tempfile, unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("rv_cutoff", HERE / "review.py")
rv = importlib.util.module_from_spec(spec); spec.loader.exec_module(rv)

LOGIN = "example-user"
SHA = "c" * 40

MUSHIN_63 = (
    "I'll review PR #63 against the release-tag guard, synthesizer change, and runbook updates. "
    "First I'm reading the changed files and the surrounding deploy path.\n"
    "\n"
    "The guard and tests look thorough on paper. Next I\u2019ll check account IDs, other stacks\u2019 "
    "synthesizers, and whether any deploy path skips the entry point.\n"
    "\n"
    "VERDICT: REQUEST_CHANGES\n"
)

MUSHIN_19 = (
    "I'll review PR #19 against the contracts, fixtures, and tests. First I'm reading the changed files "
    "and checking they match the documented feed rules.The contract text is in place. Next I\u2019ll check "
    "the tests, HMAC vectors, and whether the sample, schema, and product data still agree.Contract 2 now "
    "limits latest and history to board-accepted versions, keeps those years visible when a bank\u2019s "
    "Risk Assessment line is off, and updates the sample, HMAC vectors, and contract tests to match. "
    "Tenant filters, fail-closed 500 on a missing version record, and HMAC on 200 only are spelled out. "
    "Proposed ARV-427 details stay marked Proposed.\n"
    "\n"
    "No blocking or important findings.\n"
    "\n"
    "VERDICT: APPROVE\n"
)


class CutoffReason(unittest.TestCase):
    def test_mushin_63_narration_only_request_changes_rejected(self):
        self.assertIsNotNone(rv.cutoff_review_reason(MUSHIN_63, "REQUEST_CHANGES"))

    def test_empty_request_changes_rejected(self):
        for body in ("", "   \n\n", "VERDICT: REQUEST_CHANGES\n", "\n\nVERDICT: REQUEST_CHANGES\n"):
            self.assertEqual(rv.cutoff_review_reason(body, "REQUEST_CHANGES"), "empty body", repr(body))
        self.assertEqual(rv.cutoff_review_reason("(empty review output)", "REQUEST_CHANGES"), "empty body")

    def test_narration_then_real_findings_accepted(self):
        body = (
            "I'll review the deploy guard. First I'm reading the changed files.\n\n"
            "### Blocking\n"
            "- deploy/release_guard.py:42 accepts a branch name when the tag lookup fails, so a plain "
            "deploy can run from untagged code.\n\n"
            "VERDICT: REQUEST_CHANGES\n"
        )
        self.assertIsNone(rv.cutoff_review_reason(body, "REQUEST_CHANGES"))
        self.assertIsNone(rv.cutoff_review_reason(MUSHIN_19, "APPROVE"))

    def test_concise_prose_request_changes_accepted(self):
        body = ("The release guard treats a failed tag lookup as success, so deploy proceeds on an "
                "untagged commit. It should fail closed.\n\nVERDICT: REQUEST_CHANGES\n")
        self.assertIsNone(rv.cutoff_review_reason(body, "REQUEST_CHANGES"))

    def test_short_approve_accepted(self):
        for body in ("No blocking findings.\n\nVERDICT: APPROVE\n", "LGTM\n\nVERDICT: APPROVE\n"):
            self.assertIsNone(rv.cutoff_review_reason(body, "APPROVE"), body)

    def test_narration_only_approve_rejected(self):
        body = ("I'll review the release guard and the runbook updates.\n\n"
                "Next I'll check the tests.\n\nVERDICT: APPROVE\n")
        self.assertIsNotNone(rv.cutoff_review_reason(body, "APPROVE"))

    def test_structured_findings_kept_even_if_trailing_narration(self):
        body = ("## Blocking\n- deploy.sh skips the tag check.\n\nNext I'll check the docs.\n\n"
                "VERDICT: REQUEST_CHANGES\n")
        self.assertIsNone(rv.cutoff_review_reason(body, "REQUEST_CHANGES"))


class CutoffFailover(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ovs-cutoff-"))
        self.wt = self.tmp / "wt"; self.wt.mkdir()
        self.hpath = self.tmp / "harnesses.json"
        self.hpath.write_text(json.dumps({"default_cooldown_minutes": 15, "harnesses": [
            {"id": h, "bin": h, "cooldown_until": None} for h in ("muse", "cursor", "claude")]}))
        self.outputs = {}
        self.calls = []
        self.posted = []
        self.written = []

        def fake_run(cmd, **kw):
            if cmd[:2] == ["git", "rev-parse"]:
                return subprocess.CompletedProcess(cmd, 0, SHA + "\n", "")
            if cmd[:3] == ["gh", "pr", "view"] and cmd[-1] == "labels":
                return subprocess.CompletedProcess(cmd, 0, '{"labels": []}', "")
            return subprocess.CompletedProcess(cmd, 1, "", "blocked in test")

        def make_runner(hid):
            def runner(wt, prompt):
                self.calls.append(hid)
                return subprocess.CompletedProcess([hid], 0, self.outputs.get(hid, ""), "")
            return runner

        def post_comment(repo, n, verdict, body, reviewed_sha=None, soft_why=None):
            self.posted.append(("comment", verdict, body)); return True, f"COMMENT ({verdict})"

        def submit(repo, n, verdict, body, soft_why=None, reviewed_sha=None):
            self.posted.append(("review", verdict, body)); return True, verdict

        def write_review(*a, **k):
            self.written.append(a[3] if len(a) > 3 else None)
            return self.tmp / "PR-63.md"

        patches = [
            mock.patch.object(rv, "run", side_effect=fake_run),
            mock.patch.object(rv, "RUNNERS", {h: make_runner(h) for h in ("muse", "cursor", "claude")}),
            mock.patch.object(rv.shutil, "which", return_value="/usr/bin/fake"),
            mock.patch.object(rv, "ensure_stubs", return_value=[]),
            mock.patch.object(rv, "create_pr_worktree", return_value=self.wt),
            mock.patch.object(rv, "remove_worktree"),
            mock.patch.object(rv, "read_context", return_value="ctx"),
            mock.patch.object(rv, "fetch_pr_diff", return_value="diff"),
            mock.patch.object(rv, "write_review", side_effect=write_review),
            mock.patch.object(rv, "post_review_comment", side_effect=post_comment),
            mock.patch.object(rv, "submit_github_review", side_effect=submit),
            mock.patch.object(rv, "fetch_commit_identity", return_value=None),
            mock.patch.object(rv, "fetch_pr_authoring", return_value=None),
            mock.patch.object(rv, "detect_latest_commit_harness", return_value=([], {})),
            mock.patch.object(rv, "detect_authoring_harnesses", return_value={}),
            mock.patch.object(rv, "apply_tier_for_pr", return_value=None),
            mock.patch.object(rv, "human_review_reason", return_value=None),
            mock.patch.object(rv, "maybe_request_codeowner_review", return_value=None),
            mock.patch.object(rv, "flag_for_human_review", return_value=None),
            mock.patch.object(rv, "set_pr_state", return_value=None),
            mock.patch.object(rv, "restore_pr_state", return_value=None),
        ]
        for p in patches:
            p.start()
        self.addCleanup(mock.patch.stopall)

    def go(self):
        pr = {"number": 63, "title": "release guard", "url": "https://example.invalid/pr/63",
              "headRefName": "feat/x", "isDraft": False, "author": {"login": "someone-else"},
              "headRefOid": SHA}
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rv.review_one("example-org/example-repo", self.tmp, pr, rv.load_json(self.hpath), self.hpath,
                          mode="review", merge_method="squash", login=LOGIN, pre=(None, {}, {}))
        return out.getvalue() + err.getvalue()

    def test_mushin_63_cutoff_fails_over_to_next_harness(self):
        good = ("### Blocking\n- deploy/release_guard.py:42 lets an untagged commit deploy.\n\n"
                "VERDICT: REQUEST_CHANGES\n")
        self.outputs = {"muse": MUSHIN_63, "cursor": MUSHIN_63, "claude": good}
        log = self.go()
        self.assertIn("returned cut-off review", log)
        self.assertIn("trying next harness", log)
        self.assertGreaterEqual(len(self.calls), 2, log)
        self.assertEqual(self.calls[-1], "claude", log)
        self.assertEqual(len(self.posted), 1, log)
        self.assertIn("release_guard.py:42", self.posted[0][2])
        self.assertNotIn("Next I\u2019ll check", self.posted[0][2])

    def test_all_harnesses_cutoff_posts_nothing(self):
        self.outputs = {h: MUSHIN_63 for h in ("muse", "cursor", "claude")}
        log = self.go()
        self.assertEqual(self.posted, [], log)
        self.assertEqual(self.written, [], log)
        self.assertIn("all harnesses failed", log)

    def test_good_review_posts_without_failover(self):
        good = "No blocking findings.\n\nVERDICT: APPROVE\n"
        self.outputs = {h: good for h in ("muse", "cursor", "claude")}
        log = self.go()
        self.assertEqual(len(self.calls), 1, log)
        self.assertEqual(len(self.posted), 1, log)
        self.assertEqual(self.posted[0][1], "APPROVE")


if __name__ == "__main__":
    unittest.main()
