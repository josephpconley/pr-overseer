"""Review feedback must link to GitHub, never to local / worktree paths."""
import importlib.util
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("rv", HERE / "review.py")
rv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rv)

REPO = "acme/widgets"
SHA = "d83c3c1c1d0f4b4af377ec74348e8678639c92f0"
WT = "/home/jconley/workspace/acme/.reviews-wt/PR-7"
CLONE = "/home/jconley/workspace/acme/widgets"
BASE = f"https://github.com/{REPO}/blob/{SHA}"


def rw(text):
    return rv.rewrite_local_links(text, REPO, SHA, [Path(WT), Path(CLONE)])


class Rewrite(unittest.TestCase):
    def test_absolute_with_line(self):
        self.assertEqual(rw(f"[docs/auth.md]({WT}/docs/auth.md:114)"),
                         f"[docs/auth.md]({BASE}/docs/auth.md#L114)")

    def test_absolute_line_range(self):
        self.assertEqual(rw(f"[a]({WT}/src/a.py:1-4)"), f"[a]({BASE}/src/a.py#L1-L4)")

    def test_file_scheme_with_anchor(self):
        self.assertEqual(rw(f"[x](file://{WT}/AGENTS.md#L11-L82)"), f"[x]({BASE}/AGENTS.md#L11-L82)")
        self.assertEqual(rw(f"[x](file://{WT}/AGENTS.md#L35)"), f"[x]({BASE}/AGENTS.md#L35)")

    def test_no_anchor(self):
        self.assertEqual(rw(f"[p]({WT}/package.json)"), f"[p]({BASE}/package.json)")

    def test_angle_bracket_target(self):
        self.assertEqual(rw(f"[d](<{WT}/scripts/d.py:32>)"), f"[d]({BASE}/scripts/d.py#L32)")

    def test_autolink(self):
        self.assertEqual(rw(f"see <{WT}/scripts/d.py:32> now"), f"see <{BASE}/scripts/d.py#L32> now")

    def test_main_clone_path(self):
        self.assertEqual(rw(f"[a]({CLONE}/x/y.ts:5)"), f"[a]({BASE}/x/y.ts#L5)")

    def test_repo_relative(self):
        self.assertEqual(rw("[src/a.py:12](src/a.py:12)"), f"[src/a.py:12]({BASE}/src/a.py#L12)")
        self.assertEqual(rw("[w](/.github/workflows/x.yml:90)"), f"[w]({BASE}/.github/workflows/x.yml#L90)")
        self.assertEqual(rw("[w](./src/a.py)"), f"[w]({BASE}/src/a.py)")

    def test_outside_checkout_becomes_code(self):
        out = rw("[a](/home/jconley/workspace/other/.reviews-wt/PR-9/a.py:3) and [t](file:///tmp/x.log)")
        self.assertNotIn("](", out)
        self.assertNotIn("/home/jconley", out.replace("`a.py:3`", ""))
        self.assertIn("`a`", out)

    def test_http_and_fragment_left_alone(self):
        s = "[g](https://github.com/o/r/pull/1) [m](mailto:a@b.co) [h](#top) [p](//cdn.example/x)"
        self.assertEqual(rw(s), s)

    def test_code_fence_and_inline_code_untouched(self):
        s = f"```\n[a]({WT}/a.py:1)\n```\n`[b]({WT}/b.py)`\n"
        self.assertEqual(rw(s), s)

    def test_text_after_fence_still_rewritten(self):
        out = rw(f"```\nx\n```\n[a]({WT}/a.py:1)")
        self.assertIn(f"{BASE}/a.py#L1", out)

    def test_image_links(self):
        self.assertEqual(rw(f"![shot]({WT}/docs/s.png)"), f"![shot]({BASE}/docs/s.png?raw=true)")
        self.assertEqual(rw("![x](/home/other/y.png)"), "`x`")
        self.assertEqual(rw("![x](https://e.com/y.png)"), "![x](https://e.com/y.png)")

    def test_ref_definition(self):
        self.assertEqual(rw(f"[a]: {WT}/a.py:2"), f"[a]: {BASE}/a.py#L2")

    def test_url_encoding_and_dotdot(self):
        self.assertIn("a%20b.md", rw(f"[x]({WT}/a%20b.md)"))
        self.assertNotIn("github.com", rw("[x](../../etc/passwd)"))

    def test_idempotent_and_empty(self):
        once = rw(f"[a]({WT}/a.py:1)")
        self.assertEqual(rw(once), once)
        self.assertEqual(rw(""), "")
        self.assertEqual(rw(None), "")

    def test_no_local_paths_left(self):
        body = (f"- [a.py:3]({WT}/a.py:3)\n- [b]({CLONE}/b.py)\n- <file://{WT}/c.py#L2>\n"
                "- [z](/tmp/zzz.py)\n")
        out = rw(body)
        for bad in ("/home/jconley", "file://", ".reviews-wt", "/tmp/"):
            self.assertNotIn(bad, out)


class PromptAndWiring(unittest.TestCase):
    def test_review_prompt_has_blob_url_rule(self):
        p = rv.build_prompt(REPO, {"number": 7, "title": "t", "url": "u"}, "ctx", "diff", head_sha=SHA)
        self.assertIn(f"https://github.com/{REPO}/blob/{SHA}/<path>#L<start>-L<end>", p)

    def test_dependabot_prompt_has_blob_url_rule(self):
        meta = {"number": 7, "title": "t", "url": "u", "headRefOid": SHA, "files": [], "body": ""}
        ci = {"state": "green", "failing": [], "pending": [], "ignored": [], "ok": []}
        p = rv.build_dependabot_prompt(REPO, meta, ci, "ctx", "diff")
        self.assertIn(f"blob/{SHA}/", p)

    def test_post_paths_get_clean_body(self):
        # the posted body (review / self-review comment / soft approval) is built from the rewritten body
        body = rw(f"[a]({WT}/a.py:1)\n\nVERDICT: APPROVE\n")
        for f in (lambda b: rv._clean_body(b), lambda b: rv.soft_approval_body(b, "why")):
            self.assertNotIn(".reviews-wt", f(body))
            self.assertIn(f"{BASE}/a.py#L1", f(body))


class EdgeCases(unittest.TestCase):
    def test_bare_file_colon_line_is_a_path_not_a_scheme(self):
        self.assertEqual(rw("[CLAUDE.md:3](CLAUDE.md:3)"), f"[CLAUDE.md:3]({BASE}/CLAUDE.md#L3)")
        self.assertEqual(rw("[m](mailto:a@b.c) [h](https://x.y)"), "[m](mailto:a@b.c) [h](https://x.y)")

    def test_nested_brackets_in_label(self):
        out = rw(f"[app/[[...slug]]/page.tsx:63](file://{WT}/app/%5B%5B...slug%5D%5D/page.tsx#L63)")
        self.assertTrue(out.startswith("[app/[[...slug]]/page.tsx:63](https://github.com/"), out)
        self.assertIn("#L63)", out)
        self.assertNotIn(".reviews-wt", out)

    def test_escaped_slashes(self):
        self.assertEqual(rw("[a](" + WT.replace("/", "\\/") + "\\/a.py:4)"), f"[a]({BASE}/a.py#L4)")


class FinalGuard(unittest.TestCase):
    """github_links_only(): run on every body posted to GitHub, even one that skipped rewrite_local_links."""

    def test_this_prs_worktree_maps_without_roots(self):
        out = rv.github_links_only(f"[a]({WT}/src/a.py:12) and <{WT}/b.py>", REPO, SHA, 7)
        self.assertEqual(out, f"[a]({BASE}/src/a.py#L12) and <{BASE}/b.py>")

    def test_other_local_paths_become_code(self):
        out = rv.github_links_only("[a](/home/jconley/workspace/x/.reviews-wt/PR-9/a.py:3) [t](file:///tmp/x.log)",
                                   REPO, SHA, 7)
        self.assertNotIn("](", out)
        self.assertNotIn("/home/", out)

    def test_html_href(self):
        out = rv.github_links_only(f'<a href="{WT}/a.py#L4">a</a> <a href="/tmp/x">x</a> <a href="https://e.com">e</a>',
                                   REPO, SHA, 7)
        self.assertIn(f'href="{BASE}/a.py#L4"', out)
        self.assertIn('href="#"', out)
        self.assertIn('href="https://e.com"', out)

    def test_github_links_untouched(self):
        body = f"[a]({BASE}/a.py#L1) see https://github.com/{REPO}/pull/7"
        self.assertEqual(rv.github_links_only(body, REPO, SHA, 7), body)

    def _posted_bodies(self, fn):
        sent = []
        def fake_run(cmd, **kw):
            sent.append(cmd[cmd.index("--body") + 1] if "--body" in cmd else kw.get("input_text"))
            return rv.subprocess.CompletedProcess(cmd, 0, "", "")
        with unittest.mock.patch.object(rv, "run", side_effect=fake_run):
            fn()
        return sent

    def test_every_post_path_is_guarded(self):
        raw = f"[a]({WT}/a.py:1) [z](/tmp/z.py)\n\nVERDICT: APPROVE\n"
        meta = {"number": 7, "headRefOid": SHA, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}
        ci = {"state": "green", "failing": [], "pending": [], "ignored": [], "ok": []}
        sent = self._posted_bodies(lambda: (
            rv.post_review_comment(REPO, 7, "APPROVE", raw, reviewed_sha=SHA),
            rv.submit_github_review(REPO, 7, "APPROVE", raw, reviewed_sha=SHA),
            rv.submit_github_review(REPO, 7, "APPROVE", raw, soft_why="big", reviewed_sha=SHA),
            rv.gh_pr_create(REPO, base="main", head="b", title="t", body=raw),
            rv.gh_pr_edit(REPO, 7, body=raw),
        ))
        sent.append(rv.dependabot_comment("HOLD", "h", None, "", "", ci, meta, None, raw, repo=REPO))
        self.assertEqual(len(sent), 6)
        for b in sent:
            for bad in ("](/home", "](/tmp", ".reviews-wt", "file://"):
                self.assertNotIn(bad, b)


if __name__ == "__main__":
    unittest.main()
