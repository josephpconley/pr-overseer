#!/usr/bin/env python3
"""Unit tests for human_actions.py and one-click email action buttons in review.py."""
from email import message_from_string
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("rv", HERE / "review.py")
rv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rv)

import human_actions as ha


def cp(rc=0, out="", err=""):
    return subprocess.CompletedProcess([], rc, out, err)


def meta(files, labels=()):
    return {
        "title": "t",
        "body": "b",
        "headRefOid": "abc123def456",
        "labels": [{"name": l} for l in labels],
        "files": [{"path": p, "additions": a, "deletions": d} for p, a, d in files],
        "additions": sum(a for _, a, _ in files),
        "deletions": sum(d for _, _, d in files),
        "changedFiles": len(files),
    }


class SecretAndTokenTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = Path(self.tmp.name)

    def test_read_or_create_secret_mode_600_and_permission_checks(self):
        sec_path = self.t / "cfg" / "action-secret"
        s1 = ha.read_or_create_secret(str(sec_path), create=True)
        self.assertTrue(sec_path.is_file())
        self.assertEqual(sec_path.stat().st_mode & 0o777, 0o600)
        s2 = ha.read_or_create_secret(str(sec_path), create=True)
        self.assertEqual(s1, s2)

        sec_path.chmod(0o644)
        with self.assertRaises(ha.SecretError):
            ha.read_or_create_secret(str(sec_path), create=False)

        sec_path.chmod(0o600)
        sec_path.write_text("   \n", encoding="utf-8")
        with self.assertRaises(ha.SecretError):
            ha.read_or_create_secret(str(sec_path), create=False)

    def test_token_sign_verify_and_tamper_rejection(self):
        secret = b"super-secret-key"
        now = 1_700_000_000.0
        tok = ha.make_action_token(
            secret, action="approve", repo="o/r", number=42,
            head="deadbeef", ttl_hours=24, now=now, jti="jti-1",
        )
        claims = ha.verify_action_token(tok, secret, now=now + 100)
        self.assertEqual(claims["action"], "approve")
        self.assertEqual(claims["repo"], "o/r")
        self.assertEqual(claims["number"], 42)
        self.assertEqual(claims["head"], "deadbeef")
        self.assertEqual(claims["jti"], "jti-1")

        # Tampered payload or signature fails
        body_b64, sig_b64 = tok.split(".")
        bad_sig = sig_b64[:-1] + ("A" if sig_b64[-1] != "A" else "B")
        with self.assertRaises(ha.ActionTokenError):
            ha.verify_action_token(f"{body_b64}.{bad_sig}", secret, now=now + 100)
        with self.assertRaises(ha.ActionTokenError):
            ha.verify_action_token(tok, b"wrong-secret", now=now + 100)
        with self.assertRaises(ha.ActionTokenError):
            ha.verify_action_token(tok, secret, now=now + 25 * 3600)


class EmailButtonGenerationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = Path(self.tmp.name)
        p = mock.patch.object(rv, "FALLBACK_REVIEWS", self.t / "reviews")
        p.start()
        self.addCleanup(p.stop)
        self.secret_file = self.t / "action-secret"
        self.cfg = json.loads((HERE / "examples" / "tiers.example.json").read_text())
        self.cfg["human_review"]["email_to"] = "you@example.com"
        self.cfg["human_review"]["email_transport"] = "sendmail"
        self.cfg["human_review"]["action_base_url"] = "https://overseer.example.ts.net/"
        self.cfg["human_review"]["action_secret_file"] = str(self.secret_file)
        self.info = {
            "cfg": self.cfg,
            "tier": "deep",
            "reason": "wf",
            "source": "rules",
            "meta": meta([(".github/workflows/ci.yml", 3, 0)]),
        }

    def test_withheld_pr_sends_html_multipart_email_with_approve_and_request_changes_buttons(self):
        other_pr = {
            "number": 18,
            "title": "Fix <script>alert(1)</script> workflow",
            "url": "https://github.com/o/r/pull/18",
            "author": {"login": "alice"},
        }
        review_body = "Looks solid overall.\n\n### Nits\n- Check line 10.\n\nVERDICT: APPROVE\n"
        with mock.patch.object(rv, "run", return_value=cp(0, "ok")) as r:
            rec = rv.flag_for_human_review(
                "o/r", 18, other_pr, "me", tier_info=self.info, diff="",
                verdict="APPROVE", reviewer="cursor grok-4.7-high", head="abc123",
                review_body=review_body, review_withheld=True,
                review_path="/tmp/PR-18.md",
            )
        self.assertIsNotNone(rec)
        self.assertEqual(rec["review_body"], review_body.strip())
        mail_raw = r.call_args_list[0].kwargs["input_text"]
        msg = message_from_string(mail_raw)
        self.assertTrue(msg.is_multipart())
        parts = {part.get_content_type(): part.get_payload(decode=True).decode("utf-8")
                 for part in msg.walk() if part.get_content_maintype() == "text"}
        self.assertIn("text/plain", parts)
        self.assertIn("text/html", parts)
        plain = parts["text/plain"]
        html_doc = parts["text/html"]
        self.assertIn("Approve & Post Review: https://overseer.example.ts.net/human-review/action?token=", plain)
        self.assertIn("Request Changes & Post Review: https://overseer.example.ts.net/human-review/action?token=", plain)
        self.assertIn("Approve &amp; Post Review (Recommended)", html_doc)
        self.assertIn("Request Changes &amp; Post Review", html_doc)
        self.assertNotIn("<script>alert(1)</script>", html_doc)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_doc)

    def test_own_held_pr_sends_release_merge_and_release_buttons(self):
        own_pr = {
            "number": 7,
            "title": "Auth tweak",
            "url": "https://github.com/o/r/pull/7",
            "author": {"login": "me"},
        }
        def fake_run(cmd, **kw):
            if cmd[:3] == ["gh", "pr", "view"]:
                return cp(0, '{"labels":[],"comments":[]}')
            return cp(0, "ok")
        with mock.patch.object(rv, "run", side_effect=fake_run) as r:
            rec = rv.flag_for_human_review(
                "o/r", 7, own_pr, "me", tier_info=self.info, diff="",
                verdict="APPROVE", reviewer="muse", head="abc123",
                merge_candidate=True, review_body="LGTM\n\nVERDICT: APPROVE\n",
            )
        self.assertTrue(rec["merge_held"])
        mail_raw = next(c.kwargs["input_text"] for c in r.call_args_list if c.args[0][0] == "/usr/sbin/sendmail")
        msg = message_from_string(mail_raw)
        html_doc = next(
            p.get_payload(decode=True).decode("utf-8")
            for p in msg.walk() if p.get_content_type() == "text/html"
        )
        self.assertIn("Release Hold &amp; Merge", html_doc)
        self.assertIn("Release Hold Only", html_doc)
        self.assertNotIn("Approve &amp; Post Review", html_doc)

    def test_smtp_attaches_html_alternative(self):
        pwf = self.t / "pw"
        pwf.write_text("secretpw\n", encoding="utf-8")
        pwf.chmod(0o600)
        hr = rv.human_review_config({
            "human_review": {
                "email_to": "you@example.com",
                "email_transport": "smtp",
                "smtp_user": "bot@example.com",
                "password_file": str(pwf),
            }
        })
        with mock.patch("smtplib.SMTP") as S:
            srv = S.return_value.__enter__.return_value
            out = rv.send_human_review_email(hr, "subj", "plain body", html_body="<p>html</p>")
        self.assertTrue(out.startswith("sent via smtp"))
        msg = srv.send_message.call_args[0][0]
        self.assertTrue(msg.is_multipart())
        types = [p.get_content_type() for p in msg.walk() if p.get_content_maintype() == "text"]
        self.assertEqual(types, ["text/plain", "text/html"])


class ExecuteHumanActionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = Path(self.tmp.name)
        self.reviews_dir = self.t / "reviews"
        self.locks_dir = self.t / "locks"
        self.actions_log = self.t / "logs" / "human-actions.json"
        self.repos_path = self.t / "repos.json"
        self.repos_path.write_text(json.dumps({
            "github_login": "me",
            "labels": True,
            "repos": [
                {"repo": "o/r", "path": str(self.t / "clone"), "review_mode": "self_review", "merge_method": "squash"},
            ],
        }), encoding="utf-8")
        for attr, val in (("FALLBACK_REVIEWS", self.reviews_dir), ("LOCKS_DIR", self.locks_dir)):
            p = mock.patch.object(rv, attr, val)
            p.start()
            self.addCleanup(p.stop)
        self.secret = b"test-signing-secret"

    def _claims(self, action, *, number=18, head="abc123", jti="jti-1"):
        tok = ha.make_action_token(self.secret, action=action, repo="o/r", number=number, head=head, jti=jti)
        return ha.verify_action_token(tok, self.secret)

    def test_approve_withheld_pr_posts_review_updates_marker_and_is_idempotent(self):
        mpath = rv.human_marker_path("o/r", 18)
        mpath.parent.mkdir(parents=True, exist_ok=True)
        mpath.write_text(json.dumps({
            "repo": "o/r",
            "number": 18,
            "url": "https://github.com/o/r/pull/18",
            "head": "abc123",
            "review_withheld": True,
            "review_body": "Detailed review findings.\n\nVERDICT: REQUEST_CHANGES\n",
        }), encoding="utf-8")

        pr_view = json.dumps({
            "state": "OPEN",
            "isDraft": False,
            "headRefOid": "abc123",
            "url": "https://github.com/o/r/pull/18",
            "title": "Test PR",
            "author": {"login": "alice"},
        })
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            if cmd[:3] == ["gh", "pr", "view"]:
                return cp(0, pr_view)
            return cp(0, "ok")

        with mock.patch.object(rv, "run", side_effect=fake_run), \
                mock.patch.object(rv, "submit_github_review", return_value=(True, "APPROVE")) as submit, \
                mock.patch.object(rv, "set_pr_state", return_value=[]) as set_state:
            res = ha.execute_human_action(
                self._claims("approve"), rv=rv, repos_path=self.repos_path, actions_log_path=self.actions_log,
            )
            # Second execution with same jti is idempotent without calling submit_github_review again
            res2 = ha.execute_human_action(
                self._claims("approve"), rv=rv, repos_path=self.repos_path, actions_log_path=self.actions_log,
            )

        self.assertTrue(res["ok"])
        self.assertFalse(res["already_executed"])
        submit.assert_called_once_with(
            "o/r", 18, "APPROVE", "Detailed review findings.\n\nVERDICT: REQUEST_CHANGES", reviewed_sha="abc123",
        )
        set_state.assert_called_once_with("o/r", 18, "approved")
        saved = json.loads(mpath.read_text(encoding="utf-8"))
        self.assertIn("cleared_at", saved)
        self.assertEqual(saved["cleared_by"], "email-action:approve")
        self.assertEqual(saved["action_jti"], "jti-1")

        self.assertTrue(res2["ok"])
        self.assertTrue(res2["already_executed"])
        self.assertEqual(len(calls), 1)

    def test_request_changes_falls_back_to_mirror_md_file(self):
        mirror = self.reviews_dir / "o__r" / "PR-19.md"
        mirror.parent.mkdir(parents=True, exist_ok=True)
        mirror.write_text(
            "# Review: o/r#19\n\n- Harness: muse\n\n---\n\n### Blocking\n- Bug here.\n\nVERDICT: REQUEST_CHANGES\n",
            encoding="utf-8",
        )
        pr_view = json.dumps({
            "state": "OPEN", "isDraft": False, "headRefOid": "head19",
            "url": "https://github.com/o/r/pull/19", "title": "PR 19", "author": {"login": "bob"},
        })
        with mock.patch.object(rv, "run", return_value=cp(0, pr_view)), \
                mock.patch.object(rv, "submit_github_review", return_value=(True, "REQUEST_CHANGES")) as submit, \
                mock.patch.object(rv, "set_pr_state", return_value=[]) as set_state:
            res = ha.execute_human_action(
                self._claims("request_changes", number=19, head="head19", jti="jti-rc"),
                rv=rv, repos_path=self.repos_path, actions_log_path=self.actions_log,
            )
        self.assertTrue(res["ok"])
        submit.assert_called_once_with(
            "o/r", 19, "REQUEST_CHANGES", "### Blocking\n- Bug here.\n\nVERDICT: REQUEST_CHANGES",
            reviewed_sha="head19",
        )
        set_state.assert_called_once_with("o/r", 19, "changes_requested")

    def test_fails_closed_when_head_moved_or_pr_closed(self):
        moved_view = json.dumps({
            "state": "OPEN", "isDraft": False, "headRefOid": "newhead999",
            "url": "u", "title": "t", "author": {"login": "alice"},
        })
        with mock.patch.object(rv, "run", return_value=cp(0, moved_view)), \
                mock.patch.object(rv, "submit_github_review") as submit:
            res = ha.execute_human_action(
                self._claims("approve", jti="jti-moved"),
                rv=rv, repos_path=self.repos_path, actions_log_path=self.actions_log,
            )
        self.assertFalse(res["ok"])
        self.assertEqual(res["http_status"], 409)
        self.assertIn("new commits", res["message"])
        submit.assert_not_called()
        self.assertIsNone(ha.lookup_executed_action("jti-moved", self.actions_log))

        closed_view = json.dumps({
            "state": "MERGED", "isDraft": False, "headRefOid": "abc123",
            "url": "u", "title": "t", "author": {"login": "alice"},
        })
        with mock.patch.object(rv, "run", return_value=cp(0, closed_view)), \
                mock.patch.object(rv, "submit_github_review") as submit:
            res2 = ha.execute_human_action(
                self._claims("approve", jti="jti-closed"),
                rv=rv, repos_path=self.repos_path, actions_log_path=self.actions_log,
            )
        self.assertFalse(res2["ok"])
        self.assertIn("MERGED", res2["message"])
        submit.assert_not_called()

    def test_release_merge_releases_hold_and_runs_admin_merge(self):
        mpath = rv.human_marker_path("o/r", 7)
        mpath.parent.mkdir(parents=True, exist_ok=True)
        mpath.write_text(json.dumps({"repo": "o/r", "number": 7, "head": "abc123", "merge_held": True}), encoding="utf-8")

        with mock.patch.object(rv, "admin_merge", return_value=(False, "CI gate blocked merge: CI is pending")) as merge:
            blocked = ha.execute_human_action(
                self._claims("release_merge", number=7, head="abc123", jti="jti-rm"),
                rv=rv, repos_path=self.repos_path, actions_log_path=self.actions_log,
            )
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["http_status"], 409)
        # Hold was cleared, but jti was NOT consumed so clicking again after CI passes succeeds
        self.assertIn("cleared_at", json.loads(mpath.read_text(encoding="utf-8")))
        self.assertIsNone(ha.lookup_executed_action("jti-rm", self.actions_log))

        with mock.patch.object(rv, "admin_merge", return_value=(True, "MERGED (squash, admin, CI green @ abc123)")) as merge:
            ok = ha.execute_human_action(
                self._claims("release_merge", number=7, head="abc123", jti="jti-rm"),
                rv=rv, repos_path=self.repos_path, actions_log_path=self.actions_log,
            )
        self.assertTrue(ok["ok"])
        merge.assert_called_once_with("o/r", 7, "squash", expected_head="abc123")
        self.assertIsNotNone(ha.lookup_executed_action("jti-rm", self.actions_log))

    def test_release_only_and_merge_on_approve_disabled(self):
        mpath = rv.human_marker_path("o/r", 8)
        mpath.parent.mkdir(parents=True, exist_ok=True)
        mpath.write_text(json.dumps({"repo": "o/r", "number": 8, "head": "h8", "merge_held": True}), encoding="utf-8")
        with mock.patch.object(rv, "admin_merge") as merge:
            rel = ha.execute_human_action(
                self._claims("release", number=8, head="h8", jti="jti-rel"),
                rv=rv, repos_path=self.repos_path, actions_log_path=self.actions_log,
            )
        self.assertTrue(rel["ok"])
        merge.assert_not_called()
        self.assertEqual(json.loads(mpath.read_text(encoding="utf-8"))["cleared_by"], "email-action:release")

        # Repo with merge_on_approve=false rejects release_merge after releasing hold
        self.repos_path.write_text(json.dumps({
            "github_login": "me",
            "repos": [{"repo": "o/r", "path": str(self.t / "clone"), "review_mode": "self_review", "merge_on_approve": False}],
        }), encoding="utf-8")
        with mock.patch.object(rv, "admin_merge") as merge2:
            blocked = ha.execute_human_action(
                self._claims("release_merge", number=8, head="h8", jti="jti-rm-off"),
                rv=rv, repos_path=self.repos_path, actions_log_path=self.actions_log,
            )
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["http_status"], 400)
        merge2.assert_not_called()


class HttpServerRoundtripTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = Path(self.tmp.name)
        self.reviews_dir = self.t / "reviews"
        self.locks_dir = self.t / "locks"
        self.actions_log = self.t / "logs" / "human-actions.json"
        self.secret_file = self.t / "action-secret"
        self.secret = ha.read_or_create_secret(str(self.secret_file), create=True)
        self.tiers_path = self.t / "tiers.json"
        self.tiers_path.write_text(json.dumps({
            "human_review": {
                "action_base_url": "http://127.0.0.1",
                "action_secret_file": str(self.secret_file),
            }
        }), encoding="utf-8")
        self.repos_path = self.t / "repos.json"
        self.repos_path.write_text(json.dumps({
            "github_login": "me",
            "labels": False,
            "repos": [{"repo": "o/r", "path": str(self.t / "clone"), "review_mode": "review"}],
        }), encoding="utf-8")
        for attr, val in (("FALLBACK_REVIEWS", self.reviews_dir), ("LOCKS_DIR", self.locks_dir)):
            p = mock.patch.object(rv, attr, val)
            p.start()
            self.addCleanup(p.stop)
        handler = ha.make_handler(
            rv=rv, tiers_path=self.tiers_path, repos_path=self.repos_path, actions_log_path=self.actions_log,
        )
        self.server = ha.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()

    def _url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def test_get_is_readonly_and_post_executes_once(self):
        mpath = rv.human_marker_path("o/r", 25)
        mpath.parent.mkdir(parents=True, exist_ok=True)
        mpath.write_text(json.dumps({
            "repo": "o/r", "number": 25, "head": "h25", "review_withheld": True,
            "review_body": "Looks good.\n\nVERDICT: APPROVE\n",
        }), encoding="utf-8")
        tok = ha.make_action_token(self.secret, action="approve", repo="o/r", number=25, head="h25", jti="http-jti")
        pr_view = json.dumps({
            "state": "OPEN", "isDraft": False, "headRefOid": "h25",
            "url": "https://github.com/o/r/pull/25", "title": "HTTP test", "author": {"login": "alice"},
        })

        with urlopen(self._url("/healthz")) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(json.loads(resp.read().decode("utf-8")), {"ok": True})

        with mock.patch.object(rv, "submit_github_review") as submit:
            # Prefetch GET is ignored
            req_pf = Request(self._url(f"{ha.ACTION_PATH}?token={tok}"), headers={"Sec-Purpose": "prefetch"})
            with urlopen(req_pf) as resp:
                self.assertIn("Prefetch ignored", resp.read().decode("utf-8"))
            # Normal GET returns auto-submit landing page without executing GitHub mutations
            with urlopen(self._url(f"{ha.ACTION_PATH}?token={tok}")) as resp:
                body = resp.read().decode("utf-8")
                self.assertIn("Approving and posting review", body)
                self.assertIn('method="POST"', body)
            submit.assert_not_called()

        # POST executes the action
        with mock.patch.object(rv, "run", return_value=cp(0, pr_view)), \
                mock.patch.object(rv, "submit_github_review", return_value=(True, "APPROVE")) as submit:
            post_req = Request(
                self._url(ha.ACTION_PATH),
                data=urlencode({"token": tok}).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
                method="POST",
            )
            with urlopen(post_req) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(payload["ok"])
        submit.assert_called_once()

        # Refreshing GET now shows the completed result directly without re-running
        with mock.patch.object(rv, "submit_github_review") as submit_again:
            with urlopen(self._url(f"{ha.ACTION_PATH}?token={tok}")) as resp:
                done_html = resp.read().decode("utf-8")
                self.assertIn("Completed (already executed)", done_html)
                self.assertIn("Approved o/r#25", done_html)
            submit_again.assert_not_called()

    def test_bad_token_returns_403(self):
        with self.assertRaises(HTTPError) as ctx:
            urlopen(self._url(f"{ha.ACTION_PATH}?token=bad.token"))
        self.assertEqual(ctx.exception.code, 403)


if __name__ == "__main__":
    unittest.main()
