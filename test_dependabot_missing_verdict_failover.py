"""Dependabot missing-verdict failover (Dec 30, 2026, Joe).

On Dec 30 the daily Dependabot triage fell back from Muse (quota) to Cursor, which on 19 PRs
returned only a short preamble ("I'll triage this Dependabot bump by ...") with no
DEPENDABOT_VERDICT line. Triage defaulted each to HOLD and posted a HOLD comment mentioning
@josephpconley. Now such an output is an unfinished triage: fail over to the next harness
(muse -> cursor -> antigravity -> claude), and if no harness gives a usable verdict, post
nothing, merge nothing, write no artifact, and return "error" so a later run retries.
A real HOLD verdict still posts a HOLD comment. Everything external is mocked: no gh, no git,
no harness, no GitHub writes.
Run:  python3 -m unittest test_dependabot_missing_verdict_failover
"""
import importlib.util, io, json, subprocess, tempfile, unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("rv_dep_missing_verdict", HERE / "review.py")
rv = importlib.util.module_from_spec(spec); spec.loader.exec_module(rv)

LOGIN = "example-user"
SHA = "d" * 40
HARNESSES = ("muse", "cursor", "antigravity", "claude")

# What Cursor returned on GeniusSheets/gs_web#230 this morning: one preamble line, no verdict.
PREAMBLE = ("I'll inspect the PR diff, how `decode-uri-component` is used in this repo, and whether the "
            "0.2 \u2192 0.5 jump can break that usage.\n")
# gs_web#246: preamble plus a forward-looking follow-up, no verdict.
PREAMBLE_2 = ("I'll inspect the PR lockfile bump, lodash usage in this repo, and whether 4.18.x changes "
              "affect that usage.\n\nThe lockfile already shows lodash 4.18.1; next I\u2019ll confirm the full "
              "PR diff and where this app actually imports lodash.\n")
# Narration that nevertheless ends with a verdict line: still cut off.
CUTOFF_WITH_VERDICT = PREAMBLE + "\nRATIONALE: looks fine\nDEPENDABOT_VERDICT: SAFE_MERGE\n"
QUOTA = "Error: usage limit reached. Try again later.\n"
GOOD_SAFE = ("## Packages\n- decode-uri-component 0.2.2 -> 0.5.1 (minor)\n\n## Usage\n- only used by "
             "query-string; API unchanged.\n\nRATIONALE: Patch-level transitive bump, green CI.\n"
             "DEPENDABOT_VERDICT: SAFE_MERGE\n")
GOOD_HOLD = ("## Risks\n- major bump changes default export; app imports the default.\n\n"
             "RATIONALE: Major bump with a breaking default-export change used by src/api.ts.\n"
             "DEPENDABOT_VERDICT: HOLD\n")


class DependabotMissingVerdictFailover(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ovs-dep-noverdict-"))
        self.wt = self.tmp / "wt"; self.wt.mkdir()
        self.hpath = self.tmp / "harnesses.json"
        self.hpath.write_text(json.dumps({"default_cooldown_minutes": 15, "harnesses": [
            {"id": h, "bin": h, "cooldown_until": None} for h in HARNESSES]}))
        self.outputs = {}
        self.calls = []
        self.comments = []
        self.merged = []
        self.artifacts = self.tmp / "reviews"
        rv.RUN_SUMMARY.clear()

        def fake_run(cmd, **kw):
            if cmd[:3] == ["gh", "pr", "comment"]:
                self.comments.append(cmd[cmd.index("--body") + 1]); return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:3] == ["gh", "pr", "merge"]:
                self.merged.append(cmd); return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 1, "", "blocked in test")

        def make_runner(hid):
            def runner(wt, prompt, **kw):
                self.calls.append(hid)
                out = self.outputs.get(hid, "")
                if isinstance(out, tuple):
                    return subprocess.CompletedProcess([hid], out[0], out[1], out[2])
                return subprocess.CompletedProcess([hid], 0, out, "")
            return runner

        def admin_merge(*a, **k):
            self.merged.append(a); return True, "merged"

        patches = [
            mock.patch.object(rv, "run", side_effect=fake_run),
            mock.patch.object(rv, "RUNNERS", {h: make_runner(h) for h in HARNESSES}),
            mock.patch.object(rv, "run_muse", side_effect=make_runner("muse")),
            mock.patch.object(rv, "run_antigravity", side_effect=make_runner("antigravity")),
            mock.patch.object(rv.shutil, "which", return_value="/usr/bin/fake"),
            mock.patch.object(rv, "ensure_stubs", return_value=[]),
            mock.patch.object(rv, "create_pr_worktree", return_value=self.wt),
            mock.patch.object(rv, "remove_worktree"),
            mock.patch.object(rv, "read_context", return_value="ctx"),
            mock.patch.object(rv, "fetch_pr_diff", return_value="diff"),
            mock.patch.object(rv, "fetch_dependabot_meta", side_effect=lambda repo, n: self.meta()),
            mock.patch.object(rv, "summarize_ci", return_value={"state": "green", "ignored": [], "checks": []}),
            mock.patch.object(rv, "ci_label", return_value="green (1 checks)"),
            mock.patch.object(rv, "ci_merge_gate", return_value=(True, "ok", None, None)),
            mock.patch.object(rv, "codeowners_for", return_value=(["@example-user"], "no CODEOWNERS file; default owner")),
            mock.patch.object(rv, "admin_merge", side_effect=admin_merge),
            mock.patch.object(rv, "load_tiers", return_value=None),
            mock.patch.object(rv, "FALLBACK_REVIEWS", self.artifacts),
            mock.patch.object(rv, "usage_log_disposition"),
            mock.patch.object(rv, "looks_like_auth_error", return_value=False),
        ]
        for p in patches:
            p.start()
        self.addCleanup(mock.patch.stopall)

    def meta(self):
        return {"number": 230, "title": "chore(deps): bump decode-uri-component", "state": "OPEN",
                "url": "https://github.com/example-org/example-repo/pull/230", "headRefName": "dependabot/x",
                "headRefOid": SHA, "baseRefName": "main", "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
                "files": [{"path": "package-lock.json"}], "statusCheckRollup": [],
                "author": {"login": "app/dependabot", "is_bot": True}}

    def go(self, live=True):
        entry = {"repo": "example-org/example-repo", "path": str(self.tmp), "merge_method": "squash"}
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            res = rv.triage_dependabot_one(entry, self.tmp, {"number": 230}, LOGIN, self.hpath, live, False)
        self.result = res
        return out.getvalue() + err.getvalue()

    def assert_nothing_posted(self, log):
        self.assertEqual(self.comments, [], log)
        self.assertEqual(self.merged, [], log)
        self.assertEqual(self.result, "error", log)
        self.assertFalse(list(self.artifacts.glob("**/DEPENDABOT-PR-*")), log)

    def test_preamble_only_first_harness_fails_over_to_next(self):
        self.outputs = {"muse": PREAMBLE, "cursor": GOOD_HOLD, "antigravity": GOOD_HOLD, "claude": GOOD_HOLD}
        log = self.go()
        self.assertIn("! muse returned no Dependabot verdict; trying next harness", log)
        self.assertEqual(self.calls, ["muse", "cursor"], log)
        self.assertEqual(self.result, "commented", log)
        self.assertEqual(len(self.comments), 1, log)
        self.assertIn("VERDICT: HOLD", self.comments[0])
        self.assertIn("breaking default-export change", self.comments[0])
        self.assertNotIn("no parseable verdict", self.comments[0])
        self.assertEqual(self.merged, [], log)

    def test_quota_then_preamble_fails_over_to_third(self):
        self.outputs = {"muse": (1, "", QUOTA), "cursor": PREAMBLE_2, "antigravity": GOOD_SAFE, "claude": GOOD_SAFE}
        log = self.go()
        self.assertIn("quota-like failure on muse", log)
        self.assertIn("! cursor returned no Dependabot verdict; trying next harness", log)
        self.assertEqual(self.calls, ["muse", "cursor", "antigravity"], log)
        self.assertEqual(self.result, "merged", log)
        self.assertEqual(len(self.merged), 1, log)

    def test_cutoff_narration_with_verdict_fails_over(self):
        self.outputs = {"muse": CUTOFF_WITH_VERDICT, "cursor": GOOD_HOLD, "antigravity": GOOD_HOLD, "claude": GOOD_HOLD}
        log = self.go()
        self.assertIn("muse returned cut-off Dependabot triage", log)
        self.assertEqual(self.calls, ["muse", "cursor"], log)
        self.assertEqual(self.merged, [], log)
        self.assertIn("VERDICT: HOLD", self.comments[0])

    def test_every_harness_missing_verdict_posts_nothing(self):
        self.outputs = {h: PREAMBLE for h in HARNESSES}
        log = self.go()
        self.assertEqual(self.calls, list(HARNESSES), log)
        self.assert_nothing_posted(log)
        self.assertIn("no usable result from any harness", log)
        self.assertNotIn("failing closed to HOLD", log)

    def test_every_harness_missing_verdict_dry_run_posts_nothing(self):
        self.outputs = {h: PREAMBLE for h in HARNESSES}
        log = self.go(live=False)
        self.assert_nothing_posted(log)

    def test_real_hold_verdict_still_posts_hold(self):
        self.outputs = {h: GOOD_HOLD for h in HARNESSES}
        log = self.go()
        self.assertEqual(self.calls, ["muse"], log)
        self.assertEqual(self.result, "commented", log)
        self.assertEqual(len(self.comments), 1, log)
        self.assertIn("VERDICT: HOLD", self.comments[0])
        self.assertEqual(self.merged, [], log)

    def test_real_safe_merge_still_merges(self):
        self.outputs = {h: GOOD_SAFE for h in HARNESSES}
        log = self.go()
        self.assertEqual(self.calls, ["muse"], log)
        self.assertEqual(self.result, "merged", log)
        self.assertEqual(len(self.merged), 1, log)

    def test_output_problem_helper(self):
        self.assertEqual(rv.dependabot_output_problem(PREAMBLE), "no Dependabot verdict")
        self.assertEqual(rv.dependabot_output_problem(PREAMBLE_2), "no Dependabot verdict")
        self.assertTrue((rv.dependabot_output_problem(CUTOFF_WITH_VERDICT) or "").startswith("cut-off"))
        self.assertIsNone(rv.dependabot_output_problem(GOOD_SAFE))
        self.assertIsNone(rv.dependabot_output_problem(GOOD_HOLD))
        # A finished triage that opens with narration is kept.
        self.assertIsNone(rv.dependabot_output_problem("I'll inspect the bump.\n\n" + GOOD_SAFE))


if __name__ == "__main__":
    unittest.main()
