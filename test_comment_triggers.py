"""Comment trigger: phrase matching, trust, dedupe, reactions, state window."""
import importlib.util
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("ct", HERE / "comment_triggers.py")
ct = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ct)
CP = subprocess.CompletedProcess
NOW = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)
CFG = {"github_login": "me", "repos": [{"repo": "acme/widgets"}, {"repo": "acme/off", "comment_trigger": False}]}


def comment(cid, body="/overseer review", login="alice", assoc="MEMBER", pr=7, age_min=1, kind="pull", utype="User"):
    return {"id": cid, "body": body, "user": {"login": login, "type": utype}, "author_association": assoc,
            "html_url": f"https://github.com/acme/widgets/{kind}/{pr}#issuecomment-{cid}",
            "created_at": ct._iso(NOW - timedelta(minutes=age_min))}


class FakeGh:
    def __init__(self, comments, state="OPEN", list_rc=0):
        self.comments, self.state, self.list_rc, self.calls = comments, state, list_rc, []

    def __call__(self, cmd, timeout=120):
        self.calls.append(cmd)
        if "issues/comments" in " ".join(cmd) and "reactions" not in " ".join(cmd):
            return CP(cmd, self.list_rc, "\n".join(json.dumps(c) for c in self.comments), "")
        if cmd[:3] == ["gh", "pr", "view"]:
            return CP(cmd, 0, self.state + "\n", "")
        return CP(cmd, 0, "", "")

    def reactions(self):
        return [(c[4].split("/")[-2], c[-3].split("=")[1]) for c in self.calls if "reactions" in " ".join(c)]

    def listed_repos(self):
        return [c[5] for c in self.calls if "issues/comments" in " ".join(c) and "reactions" not in " ".join(c)]


class Phrase(unittest.TestCase):
    def test_matches(self):
        rx = ct.phrase_regex("/overseer review")
        for body in ("/overseer review", "/Overseer  Review please", "lgtm\n  /overseer review\nthanks"):
            self.assertTrue(rx.search(body), body)
        for body in ("please /overseer review", "/overseer reviewed", "/overseer review-later", "`/overseer` review",
                     "/overseer"):
            self.assertFalse(rx.search(body), body)


class Select(unittest.TestCase):
    def sel(self, cs, handled=None, cfg=None):
        return ct.select_triggers(cs, ct.trigger_config(cfg or CFG), "me", handled or {}, NOW)

    def test_trust(self):
        cs = [comment(1, assoc="MEMBER"), comment(2, assoc="OWNER"), comment(3, assoc="COLLABORATOR"),
              comment(4, assoc="CONTRIBUTOR"), comment(5, assoc="NONE", login="me"),
              comment(6, assoc="NONE", login="stranger"), comment(7, login="greptile[bot]", assoc="MEMBER"),
              comment(8, utype="Bot", assoc="MEMBER")]
        picked, notes = self.sel(cs)
        self.assertEqual([c["id"] for c in picked], [1, 2, 3, 5])
        self.assertEqual(len(notes), 4)

    def test_allowed_logins_and_assoc_override(self):
        cfg = dict(CFG, comment_trigger={"allowed_associations": ["OWNER"], "allowed_logins": ["Bob"]})
        picked, _ = self.sel([comment(1, assoc="MEMBER"), comment(2, login="bob", assoc="NONE")], cfg=cfg)
        self.assertEqual([c["id"] for c in picked], [2])

    def test_skips_handled_issues_old_and_nonmatching(self):
        cs = [comment(1), comment(2, kind="issues"), comment(3, age_min=60 * 25), comment(4, body="nice"),
              comment(5)]
        picked, notes = self.sel(cs, handled={"1": ct._iso(NOW)})
        self.assertEqual([c["id"] for c in picked], [5])
        self.assertEqual(notes, [])

    def test_custom_phrase(self):
        cfg = dict(CFG, comment_trigger={"phrase": "@my-overseer-bot review"})
        picked, _ = self.sel([comment(1, body="@my-overseer-bot review"), comment(2)], cfg=cfg)
        self.assertEqual([c["id"] for c in picked], [1])


class Tick(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "s.json"
        self.reviews = []
        self.out = []

    def tearDown(self):
        self.tmp.cleanup()

    def tick(self, gh, rc=0, cfg=None, **kw):
        def review(repo, n):
            self.reviews.append((repo, n))
            return CP([], rc, "Reviews written:\n  x", "")
        return ct.tick(cfg or CFG, self.state, run=gh, review=review, now=NOW, out=self.out.append, **kw)

    def test_idle_is_silent_and_sets_window(self):
        gh = FakeGh([comment(1, body="hi")])
        self.assertEqual(self.tick(gh), 0)
        self.assertEqual(self.out, [])
        self.assertEqual(gh.listed_repos(), ["repos/acme/widgets/issues/comments"])  # opted-out repo not polled
        self.assertIn(f"since={ct._iso(NOW - ct.FIRST_RUN_LOOKBACK)}", " ".join(gh.calls[0]))
        self.assertEqual(json.loads(self.state.read_text())["last_checked"], ct._iso(NOW))

    def test_review_runs_once_per_pr_with_reactions(self):
        gh = FakeGh([comment(1), comment(2, login="bob")])
        self.assertEqual(self.tick(gh), 0)
        self.assertEqual(self.reviews, [("acme/widgets", 7)])
        self.assertEqual(sorted(gh.reactions()), [("1", "eyes"), ("1", "rocket"), ("2", "eyes"), ("2", "rocket")])
        self.assertEqual(set(json.loads(self.state.read_text())["handled"]), {"1", "2"})
        # Next tick: same comments come back (overlap window), nothing re-runs.
        self.assertEqual(self.tick(FakeGh([comment(1), comment(2)])), 0)
        self.assertEqual(len(self.reviews), 1)

    def test_failure_reacts_confused_and_counts(self):
        gh = FakeGh([comment(1)])
        self.assertEqual(self.tick(gh, rc=1), 1)
        self.assertEqual(gh.reactions(), [("1", "eyes"), ("1", "confused")])
        self.assertTrue(any(line.startswith("! ") for line in self.out))

    def test_closed_pr_skipped(self):
        gh = FakeGh([comment(1)], state="MERGED")
        self.assertEqual(self.tick(gh), 0)
        self.assertEqual(self.reviews, [])
        self.assertEqual(gh.reactions(), [("1", "confused")])

    def test_dry_run_changes_nothing(self):
        gh = FakeGh([comment(1)])
        self.tick(gh, dry_run=True)
        self.assertEqual(self.reviews, [])
        self.assertEqual(gh.reactions(), [])
        self.assertFalse(self.state.exists())
        self.assertTrue(self.out[0].startswith("would review https://github.com/acme/widgets/pull/7"))

    def test_window_holds_when_scan_fails(self):
        last = NOW - timedelta(minutes=10)
        ct.save_state(self.state, {"last_checked": ct._iso(last), "handled": {}})
        self.tick(FakeGh([], list_rc=1))
        self.assertEqual(json.loads(self.state.read_text())["last_checked"], ct._iso(last))
        gh = FakeGh([])
        self.tick(gh)
        self.assertIn(f"since={ct._iso(last - ct.OVERLAP)}", " ".join(gh.calls[0]))

    def test_disabled(self):
        gh = FakeGh([comment(1)])
        self.tick(gh, cfg=dict(CFG, comment_trigger=False))
        self.assertEqual(gh.calls, [])

    def test_handled_pruned_after_retention(self):
        old = ct._iso(NOW - ct.HANDLED_RETENTION - timedelta(hours=1))
        ct.save_state(self.state, {"last_checked": ct._iso(NOW), "handled": {"9": old, "8": ct._iso(NOW)}})
        self.tick(FakeGh([]))
        self.assertEqual(set(json.loads(self.state.read_text())["handled"]), {"8"})


if __name__ == "__main__":
    unittest.main()
