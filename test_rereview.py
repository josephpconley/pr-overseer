"""Re-review gate (2026-12-15): existing_review_by(rereview=True) + changes-requested candidate listing.

No network: rv.run is mocked. Run:  python3 test_rereview.py
"""
import importlib.util, io, json, subprocess, unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("rv", HERE / "review.py")
rv = importlib.util.module_from_spec(spec); spec.loader.exec_module(rv)

ME = "me"


def cp(rc=0, out="", err=""):
    return subprocess.CompletedProcess([], rc, out, err)


def review(state, at, oid="r1", who=ME):
    return {"author": {"login": who}, "state": state, "submittedAt": at, "commit": {"oid": oid}}


def commit(oid, at="2026-12-14T00:00:00Z"):
    return {"oid": oid, "committedDate": at}


def view(reviews, requests=(), commits=(), head="h1", comments=()):
    return {"reviews": list(reviews), "comments": list(comments), "headRefOid": head,
            "reviewRequests": [{"__typename": "User", "login": u} for u in requests],
            "commits": list(commits)}


def router(data, events=None, fail=()):
    """events: list of (created_at, login) review_requested events; None -> events call fails."""
    calls = []

    def fake(cmd, **kw):
        calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "view"]:
            return cp(1, "", "boom") if "view" in fail else cp(0, json.dumps(data))
        if cmd[:2] == ["gh", "api"]:
            if events is None or "api" in fail:
                return cp(1, "", "api down")
            return cp(0, "\n".join(json.dumps({"at": a, "who": w}) for a, w in events))
        raise AssertionError(cmd)
    return fake, calls


def gate(data, events=None, rereview=True, fail=()):
    fake, calls = router(data, events, fail)
    notes = []
    with mock.patch.object(rv, "run", side_effect=fake):
        why = rv.existing_review_by("o/r", 7, ME, rereview=rereview, notes=notes)
    return why, notes, calls


class Rerequested(unittest.TestCase):
    def test_rerequested_after_last_review_rereviews(self):
        d = view([review("CHANGES_REQUESTED", "2026-12-14T19:06:56Z")], requests=[ME], head="r1",
                 commits=[commit("r1")])
        why, notes, _ = gate(d, events=[("2026-12-14T18:58:36Z", ME), ("2026-12-15T15:24:58Z", ME)])
        self.assertIsNone(why)
        self.assertEqual(len(notes), 1); self.assertIn("re-requested after your last review", notes[0])
        self.assertTrue(notes[0].startswith("re-review:"))

    def test_request_older_than_review_skips(self):
        d = view([review("APPROVED", "2026-12-15T10:00:00Z")], requests=[ME], head="r1", commits=[commit("r1")])
        why, notes, _ = gate(d, events=[("2026-12-14T18:58:36Z", ME)])
        self.assertIn("already has your review (APPROVED", why); self.assertEqual(notes, [])

    def test_not_currently_requested_skips_without_events_call(self):
        d = view([review("APPROVED", "2026-12-14T10:00:00Z")], requests=["someone"], head="r1")
        why, notes, calls = gate(d, events=[("2026-12-15T15:00:00Z", ME)])
        self.assertIn("already has your review", why)
        self.assertFalse([c for c in calls if c[:2] == ["gh", "api"]])

    def test_team_or_other_request_ignored(self):
        d = view([review("COMMENTED", "2026-12-14T10:00:00Z")], head="r1")
        d["reviewRequests"] = [{"__typename": "Team", "slug": "core"}]
        why, _, _ = gate(d, events=[("2026-12-15T15:00:00Z", "other")])
        self.assertIn("already has your review", why)

    def test_events_failure_fails_closed(self):
        d = view([review("APPROVED", "2026-12-14T10:00:00Z")], requests=[ME], head="r1")
        why, notes, _ = gate(d, events=None)
        self.assertIn("skipping to avoid a duplicate", why); self.assertEqual(notes, [])

    def test_pr_view_failure_fails_closed(self):
        why, notes, _ = gate({}, fail=("view",))
        self.assertIn("could not check existing reviews", why)

    def test_loop_guard_after_overseer_posts_new_review(self):
        # The overseer's fresh review is newer than the old re-request; GitHub clears the request.
        d = view([review("CHANGES_REQUESTED", "2026-12-14T19:06:56Z"),
                  review("CHANGES_REQUESTED", "2026-12-15T16:00:00Z", oid="h2")],
                 requests=[], head="h2", commits=[commit("r1"), commit("h2")])
        why, notes, _ = gate(d, events=[("2026-12-15T15:24:58Z", ME)])
        self.assertIn("already has your review", why); self.assertEqual(notes, [])
        # even if the request were somehow still listed, the event is older than the new review
        d["reviewRequests"] = [{"login": ME}]
        why, notes, _ = gate(d, events=[("2026-12-15T15:24:58Z", ME)])
        self.assertIn("already has your review", why); self.assertEqual(notes, [])


class NewCommits(unittest.TestCase):
    def test_changes_requested_with_newer_commits(self):
        d = view([review("CHANGES_REQUESTED", "2026-12-14T19:06:56Z", oid="r1")], head="h3",
                 commits=[commit("r1"), commit("h2"), commit("h3")])
        why, notes, calls = gate(d)
        self.assertIsNone(why); self.assertIn("2 new commit(s) since your CHANGES_REQUESTED", notes[0])
        self.assertFalse([c for c in calls if c[:2] == ["gh", "api"]])   # not requested -> no events call

    def test_changes_requested_no_new_commits_skips(self):
        d = view([review("CHANGES_REQUESTED", "2026-12-14T19:06:56Z", oid="r1")], head="r1", commits=[commit("r1")])
        why, notes, _ = gate(d)
        self.assertIn("already has your review (CHANGES_REQUESTED", why); self.assertEqual(notes, [])

    def test_approved_with_new_commits_skips(self):
        d = view([review("APPROVED", "2026-12-14T19:06:56Z", oid="r1")], head="h2", commits=[commit("r1"), commit("h2")])
        why, notes, _ = gate(d)
        self.assertIn("already has your review (APPROVED", why); self.assertEqual(notes, [])

    def test_force_push_oid_not_in_commits_counts_as_new(self):
        d = view([review("CHANGES_REQUESTED", "2026-12-14T19:06:56Z", oid="gone")], head="h2", commits=[commit("h2")])
        why, notes, _ = gate(d)
        self.assertIsNone(why); self.assertIn("new commit(s)", notes[0])

    def test_missing_oid_falls_back_to_commit_dates(self):
        r = review("CHANGES_REQUESTED", "2026-12-14T19:06:56Z"); r["commit"] = None
        d = view([r], head="h2", commits=[commit("old", "2026-12-14T10:00:00Z"), commit("h2", "2026-12-15T09:00:00Z")])
        why, notes, _ = gate(d)
        self.assertIsNone(why); self.assertIn("1 new commit(s)", notes[0])

    def test_latest_review_decides_not_an_older_one(self):
        d = view([review("CHANGES_REQUESTED", "2026-12-13T10:00:00Z", oid="r0"),
                  review("APPROVED", "2026-12-14T10:00:00Z", oid="r1")], head="h2",
                 commits=[commit("r0"), commit("r1"), commit("h2")])
        why, _, _ = gate(d)
        self.assertIn("already has your review (APPROVED", why)

    def test_pending_review_ignored(self):
        d = view([review("PENDING", "2026-12-15T10:00:00Z")], head="h")
        why, notes, _ = gate(d)
        self.assertIsNone(why); self.assertEqual(notes, [])    # no submitted review -> normal first review


class Defaults(unittest.TestCase):
    def test_default_behaviour_unchanged(self):
        # without rereview=True, a re-requested CHANGES_REQUESTED PR with new commits is still skipped
        d = view([review("CHANGES_REQUESTED", "2026-12-14T19:06:56Z", oid="r1")], requests=[ME], head="h2",
                 commits=[commit("r1"), commit("h2")])
        why, notes, calls = gate(d, events=[("2026-12-15T15:00:00Z", ME)], rereview=False)
        self.assertIn("already has your review (CHANGES_REQUESTED", why); self.assertEqual(notes, [])
        view_call = [c for c in calls if c[:3] == ["gh", "pr", "view"]][0]
        self.assertEqual(view_call[view_call.index("--json") + 1], "reviews,comments")
        self.assertFalse([c for c in calls if c[:2] == ["gh", "api"]])

    def test_self_review_comment_still_skips_even_with_rereview(self):
        d = view([], comments=[{"author": {"login": ME}, "body": "**Overseer self-review — VERDICT: APPROVE**",
                                "createdAt": "2026-12-14T10:00:00Z"}])
        why, _, _ = gate(d)
        self.assertIn("self-review comment", why)

    def test_no_review_no_comment_proceeds(self):
        why, notes, _ = gate(view([]))
        self.assertIsNone(why); self.assertEqual(notes, [])


class Listing(unittest.TestCase):
    def prs(self, *nums, draft=(), author="bob"):
        return [{"number": n, "title": "t%d" % n, "isDraft": n in draft, "author": {"login": author}} for n in nums]

    def test_changes_requested_candidates_are_unioned_and_deduped(self):
        with mock.patch.object(rv, "_list_review_requested_raw", return_value=self.prs(1, 2)), \
             mock.patch.object(rv, "list_changes_requested_prs", return_value=self.prs(2, 3)):
            out = rv.list_review_requested_prs("o/r", ME)
        self.assertEqual([p["number"] for p in out], [1, 2, 3])

    def test_changes_requested_list_filters_drafts_and_own(self):
        raw = self.prs(1, 2, 3, draft=(2,)) + self.prs(4, author=ME)
        with mock.patch.object(rv, "run", return_value=cp(0, json.dumps(raw))) as m:
            out = rv.list_changes_requested_prs("o/r", ME)
        self.assertEqual([p["number"] for p in out], [1, 3])
        self.assertIn("reviewed-by:@me review:changes_requested", m.call_args[0][0])

    def test_changes_requested_list_failure_is_quiet_and_empty(self):
        buf = io.StringIO()
        with mock.patch.object(rv, "run", return_value=cp(1, "", "nope")), redirect_stdout(buf):
            self.assertEqual(rv.list_changes_requested_prs("o/r", ME), [])
        self.assertNotRegex(buf.getvalue(), r"^\s*!", )


class Caller(unittest.TestCase):
    """The review-mode loop prints a re-review line, then proceeds; --force and plain skips unchanged."""
    def test_review_loop_source_wires_rereview(self):
        src = (HERE / "review.py").read_text()
        self.assertIn("existing_review_by(repo, num, login, rereview=True, notes=re_notes,", src)
        self.assertIn("held_marker_bypassed(repo, num", src)
        # dependabot + self_review own-PR paths keep the one-shot gate
        self.assertIn("markers=(SELF_REVIEW_MARKER, DEPENDABOT_MARKER))", src)


# --- Held human-review marker vs re-reviews (2026-12-16) -------------------------------------------
import tempfile


def held_gate(data, events=None, marker_at=None, fail=(), cleared=False):
    """Mirror of the review-loop gate: existing_review_by(rereview) then the held marker.
    -> ("skip", reason) or ("review", note or None)."""
    fake, _ = router(data, events, fail)
    notes, triggers = [], []
    with mock.patch.object(rv, "run", side_effect=fake):
        why = rv.existing_review_by("o/r", 7, ME, rereview=True, notes=notes, triggers=triggers)
        if not why:
            held = rv.withheld_human_review_by("o/r", 7)
            if held and notes:
                bypass = rv.held_marker_bypassed("o/r", 7, triggers[0] if triggers else None)
                if bypass:
                    notes[0] = notes[0] + " (" + bypass + ")"
                    held = None
            why = held
    if why:
        return "skip", why
    return "review", (notes[0] if notes else None)


class HeldMarker(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(rv, "FALLBACK_REVIEWS", Path(self.tmp.name)); p.start(); self.addCleanup(p.stop)

    def marker(self, at, cleared=False):
        m = rv.human_marker_path("o/r", 7); m.parent.mkdir(parents=True, exist_ok=True)
        rec = {"review_withheld": True, "verdict": "REQUEST_CHANGES", "at": at}
        if cleared:
            rec["cleared_at"] = "2026-12-16T00:00:00Z"
        m.write_text(json.dumps(rec))

    def rerequested(self):
        # Joe requested changes 12-14 15:11Z; re-requested 12-14 15:41Z; still requested.
        d = view([review("CHANGES_REQUESTED", "2026-12-14T15:11:27Z", oid="r1")], requests=[ME], head="r1",
                 commits=[commit("r1")])
        return d, [("2026-12-11T14:42:45Z", ME), ("2026-12-14T15:41:56Z", ME)]

    def test_rerequest_with_older_marker_reviews(self):
        d, ev = self.rerequested()
        self.marker("2026-12-11T14:56:05Z")
        act, note = held_gate(d, ev)
        self.assertEqual(act, "review", note)
        self.assertIn("re-requested after your last review", note)
        self.assertIn("overrides held human-review marker from 2026-12-11T14:56:05Z", note)

    def test_changes_requested_new_commits_with_older_marker_reviews(self):
        d = view([review("CHANGES_REQUESTED", "2026-12-14T15:11:27Z", oid="r1")], head="h2",
                 commits=[commit("r1", "2026-12-14T10:00:00Z"), commit("h2", "2026-12-15T12:12:29Z")])
        self.marker("2026-12-11T14:56:05Z")
        act, note = held_gate(d)
        self.assertEqual(act, "review", note)
        self.assertIn("new commit(s) since your CHANGES_REQUESTED", note)
        self.assertIn("overrides held human-review marker", note)

    def test_marker_newer_than_rerequest_skips_no_loop(self):
        # The re-review ran and was withheld again: marker rewritten after the re-request.
        d, ev = self.rerequested()
        self.marker("2026-12-15T18:56:48Z")
        act, why = held_gate(d, ev)
        self.assertEqual(act, "skip", why)
        self.assertIn("review withheld for human review", why)

    def test_marker_older_than_joes_manual_review_plus_newer_rerequest_reviews(self):
        # Marker 12-11 (withheld), Joe reviewed by hand 12-14 15:11, re-requested 12-14 15:41.
        d, ev = self.rerequested()
        self.marker("2026-12-11T14:56:05Z")
        act, note = held_gate(d, ev)
        self.assertEqual(act, "review", note)

    def test_marker_without_rerequest_or_new_commits_skips(self):
        d = view([review("CHANGES_REQUESTED", "2026-12-14T15:11:27Z", oid="r1")], head="r1", commits=[commit("r1")])
        self.marker("2026-12-11T14:56:05Z")
        act, why = held_gate(d)
        self.assertEqual(act, "skip", why)
        self.assertIn("already has your review", why)
        # no review by Joe at all, but withheld earlier: marker still blocks
        self.marker("2026-12-15T18:56:48Z")
        act, why = held_gate(view([], requests=[ME]))
        self.assertEqual(act, "skip", why)
        self.assertIn("review withheld for human review", why)

    def test_gh_failure_skips(self):
        d, ev = self.rerequested()
        self.marker("2026-12-11T14:56:05Z")
        act, why = held_gate(d, ev, fail=("view",))
        self.assertEqual(act, "skip", why)
        self.assertIn("could not check existing reviews", why)
        act, why = held_gate(d, None)       # events lookup fails
        self.assertEqual(act, "skip", why)
        self.assertIn("skipping to avoid a duplicate", why)

    def test_cleared_marker_does_not_block(self):
        d, ev = self.rerequested()
        self.marker("2026-12-15T18:56:48Z", cleared=True)
        act, note = held_gate(d, ev)
        self.assertEqual(act, "review", note)
        self.assertNotIn("overrides", note)

    def test_marker_with_unparseable_time_still_blocks(self):
        d, ev = self.rerequested()
        self.marker("?")
        act, why = held_gate(d, ev)
        self.assertEqual(act, "skip", why)


if __name__ == "__main__":
    unittest.main()

