"""Parallel runs (2026-12-16): per-PR locks, per-clone git lock, harnesses.json merge-save,
per-clone worktree dirs and per-tier harness timeouts.

No network. Run:  python3 test_concurrency.py
"""
import importlib.util, io, json, subprocess, sys, tempfile, unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("rv", HERE / "review.py")
rv = importlib.util.module_from_spec(spec); spec.loader.exec_module(rv)


def cp(rc=0, out="", err=""):
    return subprocess.CompletedProcess([], rc, out, err)


class TmpLocks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.t = Path(self.tmp.name)
        p = mock.patch.object(rv, "LOCKS_DIR", self.t / "locks"); p.start(); self.addCleanup(p.stop)


class PrLockTest(TmpLocks):
    def test_second_holder_is_refused_until_release(self):
        a = rv.acquire_pr_lock("Acme/Web", 7)
        self.assertIsNotNone(a)
        self.assertIsNone(rv.acquire_pr_lock("acme/web", 7))      # same PR, case-insensitive repo
        other = rv.acquire_pr_lock("Acme/Web", 8)                    # other PRs are independent
        self.assertIsNotNone(other); other.release()
        a.release()
        b = rv.acquire_pr_lock("Acme/Web", 7)
        self.assertIsNotNone(b); b.release()

    def test_held_by_another_process(self):
        path = rv.pr_lock_path("o/r", 3); path.parent.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen([sys.executable, "-c",
                                   "import fcntl,sys,time; f=open(sys.argv[1],'a+'); fcntl.flock(f, fcntl.LOCK_EX);"
                                   " print('locked', flush=True); time.sleep(30)", str(path)],
                                  stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "locked")
            self.assertIsNone(rv.acquire_pr_lock("o/r", 3))
        finally:
            holder.kill(); holder.wait(); holder.stdout.close()
        got = rv.acquire_pr_lock("o/r", 3)   # kernel released it when the holder died
        self.assertIsNotNone(got); got.release()

    def test_wait_announces_then_gives_up(self):
        a = rv.acquire_pr_lock("o/r", 1)
        msgs = []
        with mock.patch("time.sleep") as sl, mock.patch("time.monotonic", side_effect=[0, 0, 5000]):
            self.assertIsNone(rv.acquire_pr_lock("o/r", 1, wait_s=1200, announce=msgs.append))
        sl.assert_called_once()
        self.assertIn("waiting up to 20 min", msgs[0])
        a.release()

    def test_recently_done_guard(self):
        a = rv.acquire_pr_lock("o/r", 2)
        self.assertIsNone(rv.pr_lock_recently_done(a))   # fresh lock file: nothing recorded
        a.release()
        b = rv.acquire_pr_lock("o/r", 2)
        self.assertIsNone(rv.pr_lock_recently_done(b))   # released by this same process: not "another run"
        b.release()
        path = rv.pr_lock_path("o/r", 2)
        recent = (rv.now_utc() - timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
        path.write_text(json.dumps({"done_at": recent, "pid": 1}))
        c = rv.acquire_pr_lock("o/r", 2)
        age = rv.pr_lock_recently_done(c)
        self.assertIsNotNone(age); self.assertGreaterEqual(age, 29)
        c.release()
        old = (rv.now_utc() - timedelta(seconds=rv.PR_LOCK_RECENT_S + 60)).isoformat().replace("+00:00", "Z")
        path.write_text(json.dumps({"done_at": old, "pid": 1}))
        d = rv.acquire_pr_lock("o/r", 2)
        self.assertIsNone(rv.pr_lock_recently_done(d))
        d.release()


class GitLockTest(TmpLocks):
    def test_reentrant_within_process(self):
        clone = self.t / "clone"; clone.mkdir()
        with rv.repo_git_lock(clone):
            with rv.repo_git_lock(clone):   # remove_worktree inside create_pr_worktree
                pass
            self.assertEqual(len(rv._HELD_FLOCKS), 1)
        self.assertEqual(rv._HELD_FLOCKS, {})

    def test_create_pr_worktree_holds_lock_for_git_calls(self):
        clone = self.t / "ws" / "clone"; clone.mkdir(parents=True)
        held_during = []

        def fake_run(cmd, **kw):
            held_during.append(bool(rv._HELD_FLOCKS))
            return cp(0)
        with mock.patch.object(rv, "run", side_effect=fake_run):
            wt = rv.create_pr_worktree(clone, 5, "feat")
        self.assertTrue(held_during and all(held_during))
        self.assertEqual(wt, (self.t / "ws" / ".reviews-wt" / "clone" / "PR-5").resolve())
        self.assertEqual(rv._HELD_FLOCKS, {})


class WorktreeDirTest(unittest.TestCase):
    def test_clones_sharing_a_parent_get_separate_dirs(self):
        a = rv.worktree_dir(Path("/ws/org/api"), 12)
        b = rv.worktree_dir(Path("/ws/org/web"), 12)
        self.assertNotEqual(a, b)
        self.assertEqual(a, Path("/ws/org/.reviews-wt/api/PR-12"))

    def test_link_guard_recognises_new_layout(self):
        body = "[a](/home/u/ws/org/.reviews-wt/api/PR-12/src/a.py:3)"
        out = rv.github_links_only(body, "org/api", "abc", 12)
        self.assertIn("https://github.com/org/api/blob/abc/src/a.py#L3", out)
        self.assertNotIn(".reviews-wt", out)


class HarnessStateMergeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.hp = Path(self.tmp.name) / "harnesses.json"
        self.hp.write_text(json.dumps({"default_cooldown_minutes": 15, "harnesses": [
            {"id": "muse", "bin": "muse", "cooldown_until": None},
            {"id": "cursor", "bin": "agent", "cooldown_until": None}]}))

    def test_two_stale_copies_do_not_clobber_each_other(self):
        run_a = rv.load_json(self.hp)   # both runs loaded the file before either wrote
        run_b = rv.load_json(self.hp)
        until = rv.now_utc() + timedelta(minutes=30)
        rv.set_cooldown(run_a, "muse", until, self.hp)
        rv.set_cooldown(run_b, "cursor", until, self.hp)
        disk = {h["id"]: h for h in rv.load_json(self.hp)["harnesses"]}
        self.assertIsNotNone(disk["muse"]["cooldown_until"])
        self.assertIsNotNone(disk["cursor"]["cooldown_until"])

    def test_auth_error_keeps_other_harness_state_and_hand_edits(self):
        stale = rv.load_json(self.hp)
        fresh = rv.load_json(self.hp)
        fresh["notes"] = "hand edit"
        rv.set_cooldown(fresh, "cursor", rv.now_utc() + timedelta(minutes=5), self.hp)
        rv.save_json(self.hp, {**rv.load_json(self.hp), "notes": "hand edit"})
        with mock.patch.object(rv, "send_overseer_email", return_value="sent"), \
                mock.patch("sys.stderr", io.StringIO()), mock.patch("sys.stdout", io.StringIO()):
            rv.handle_harness_auth_error(stale, "muse", cp(1, "", "Please run muse login"), self.hp,
                                         tiers_cfg={})
        disk = rv.load_json(self.hp)
        by = {h["id"]: h for h in disk["harnesses"]}
        self.assertEqual(disk["notes"], "hand edit")
        self.assertIsNotNone(by["cursor"]["cooldown_until"])
        self.assertTrue(by["muse"]["auth_needed_since"])

    def test_clearing_auth_removes_keys(self):
        data = rv.load_json(self.hp)
        data["harnesses"][0].update(auth_needed_since="x", auth_error="y")
        rv.save_harness_state(self.hp, data, "muse")
        self.assertTrue(rv.clear_harness_auth_alert(self.hp, "muse"))
        muse = rv.load_json(self.hp)["harnesses"][0]
        self.assertNotIn("auth_needed_since", muse)
        self.assertNotIn("auth_error", muse)


class TimeoutTest(unittest.TestCase):
    def tearDown(self):
        rv.set_active_tier(None, None)

    def test_tier_defaults_and_override(self):
        cfg = {"tiers": {"everyday": {}, "deep": {}}}
        rv.set_active_tier(None, None)
        self.assertEqual(rv.harness_timeout(), rv.DEFAULT_HARNESS_TIMEOUT)
        rv.set_active_tier(cfg, "everyday"); self.assertEqual(rv.harness_timeout(), 1800)
        rv.set_active_tier(cfg, "deep"); self.assertEqual(rv.harness_timeout(), 3600)
        rv.set_active_tier({**cfg, "harness_timeout_seconds": {"deep": 5400, "everyday": "bad"}}, "deep")
        self.assertEqual(rv.harness_timeout(), 5400)
        rv.set_active_tier({**cfg, "harness_timeout_seconds": {"everyday": "bad"}}, "everyday")
        self.assertEqual(rv.harness_timeout(), 1800)

    def test_runners_use_active_timeout(self):
        rv.set_active_tier({"tiers": {"deep": {}}}, "deep")
        seen = {}
        with mock.patch.object(rv, "run", side_effect=lambda cmd, **kw: seen.update(cmd=cmd, **kw) or cp(0)):
            rv.run_claude(Path("/tmp"), "p")
            self.assertEqual(seen["timeout"], 3600)
            rv.run_cursor(Path("/tmp"), "p", timeout=60)
            self.assertEqual(seen["timeout"], 60)
            with mock.patch.object(rv, "_write_prompt_file", return_value=Path("/tmp/none-prompt.md")):
                rv.run_antigravity(Path("/tmp"), "p")
            self.assertEqual(seen["timeout"], 3600)
            self.assertEqual(seen["cmd"][seen["cmd"].index("--print-timeout") + 1], "3570s")
        self.assertEqual(rv.fix_timeout(), 3600)
        rv.set_active_tier(None, None)
        rv.set_active_tier({"tiers": {"everyday": {}}, "harness_timeout_seconds": {"everyday": 600}}, "everyday")
        self.assertEqual(rv.fix_timeout(), rv.FIX_TIMEOUT)   # fixes keep their 1500s floor


class MainLoopLockTest(TmpLocks):
    def _main(self, *argv, pr_number=9):
        clone = self.t / "clone"; clone.mkdir(exist_ok=True)
        repos = self.t / "repos.json"
        repos.write_text(json.dumps({"github_login": "me", "repos": [
            {"repo": "o/r", "path": str(clone), "review_mode": "review"}]}))
        hp = self.t / "h.json"
        hp.write_text(json.dumps({"harnesses": [{"id": "muse", "bin": "muse", "cooldown_until": None}]}))
        pr = {"number": pr_number, "title": "T", "url": f"https://github.com/o/r/pull/{pr_number}",
              "headRefName": "f", "isDraft": False, "author": {"login": "alice"}, "state": "OPEN"}

        def fake_run(cmd, **kw):
            if cmd[:3] == ["gh", "api", "user"]:
                return cp(0, "me\n")
            if cmd[:3] == ["gh", "pr", "view"]:
                return cp(0, json.dumps(pr))
            return cp(0, "")
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["review.py", "--repos-config", str(repos),
                                             "--harnesses-config", str(hp), *argv]), \
                mock.patch.object(rv, "run", side_effect=fake_run), \
                mock.patch.object(rv, "list_review_requested_prs", return_value=[pr]), \
                mock.patch.object(rv, "existing_review_by", return_value=None), \
                mock.patch.object(rv, "withheld_human_review_by", return_value=None), \
                mock.patch.object(rv, "fetch_pr_authoring", return_value=None), \
                mock.patch.object(rv, "detect_latest_commit_harness", return_value=({}, {})), \
                mock.patch.object(rv, "eligible_harnesses", return_value=(["muse"], "", None)), \
                mock.patch.object(rv, "review_one", return_value=None) as ro, \
                mock.patch.object(rv, "URL_RUN", False), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", io.StringIO()):
            rc = rv.main()
        return rc, out.getvalue(), ro

    def test_loop_skips_pr_another_run_holds_and_takes_no_global_lock(self):
        other = rv.acquire_pr_lock("o/r", 9)
        try:
            rc, out, ro = self._main()
        finally:
            other.release()
        self.assertEqual(rc, 0)
        ro.assert_not_called()
        self.assertIn("another overseer run is working on it", out)
        self.assertNotIn("lock held", out)

    def test_loop_reviews_when_free_and_releases(self):
        rc, out, ro = self._main()
        self.assertEqual(rc, 0)
        ro.assert_called_once()
        again = rv.acquire_pr_lock("o/r", 9)
        self.assertIsNotNone(again)   # released after the run
        again.release()

    def test_url_run_on_busy_pr_fails_after_wait(self):
        other = rv.acquire_pr_lock("o/r", 9)
        try:
            rc, out, ro = self._main("--no-wait", "o/r#9")
        finally:
            other.release()
        self.assertEqual(rc, 1)
        ro.assert_not_called()

    def test_url_run_ignores_recently_done_guard(self):
        path = rv.pr_lock_path("o/r", 9); path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"done_at": rv.now_utc().isoformat().replace("+00:00", "Z"), "pid": 1}))
        rc, out, ro = self._main()
        ro.assert_not_called()
        self.assertIn("finished it", out)
        _, _, ro2 = self._main("o/r#9")
        ro2.assert_called_once()


if __name__ == "__main__":
    unittest.main()
