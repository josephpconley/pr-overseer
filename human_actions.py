#!/usr/bin/env python3
"""One-click email action links + local HTTP action server for needs-human-review PRs.

How it works:
  1. When `human_review.action_base_url` is set in tiers.json, `flag_for_human_review()` signs
     short HMAC-SHA256 action tokens (stored signing key in `action_secret_file`, mode 600) and
     embeds one-click buttons in the HTML (and links in the text) email:
       - Withheld non-own PRs: "Approve & Post Review" / "Request Changes & Post Review"
       - Own held PRs:       "Release Hold & Merge" / "Release Hold Only"
  2. Clicking a link opens `GET /human-review/action?token=...` on the local HTTP server
     (`python3 review.py --serve-actions`), exposed via Tailscale Funnel / reverse proxy / etc.
     GET is read-only (never mutates on email link-scanner / prefetch requests) and renders a
     landing page whose JS immediately POSTs the token once in a real browser, executing
     `gh pr review` or `release + admin_merge` under the PR's per-PR lock and recording the
     single-use `jti` in `logs/human-actions.json`.
"""
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

ROOT = Path(__file__).resolve().parent
DEFAULT_SECRET_FILE = "~/.config/pr-overseer/action-secret"
DEFAULT_LISTEN_HOST = "127.0.0.1"
DEFAULT_LISTEN_PORT = 8787
DEFAULT_TOKEN_TTL_HOURS = 168
ACTION_PATH = "/human-review/action"
ACTIONS_LOG_PATH = ROOT / "logs" / "human-actions.json"
VALID_ACTIONS = ("approve", "request_changes", "release_merge", "release")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_URL_RE = re.compile(r"(https://[^\s<>&\"']+)")
_ACTIONS_LOG_LOCK = threading.Lock()
_ACTION_LOG_RETENTION = timedelta(days=30)

ACTION_SERVER_HELP = """\
One-click email actions setup (tiers.json → human_review):
  1. Set "action_base_url" in tiers.json → human_review to the public HTTPS URL that forwards
     to this machine (e.g. from Tailscale Funnel or a reverse proxy), without a trailing slash.
  2. Start the local action server (listens on 127.0.0.1:8787 by default):
       python3 review.py --serve-actions
  3. Expose port 8787 via your tunnel/proxy (e.g. `tailscale funnel --bg 8787`).
  4. Signing secret is auto-created at ~/.config/pr-overseer/action-secret (mode 600).
"""


class SecretError(Exception):
    """Signing secret missing or has unsafe permissions/ownership."""


class ActionTokenError(Exception):
    """Malformed, tampered, or expired action token."""


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


def action_base_url(hr: dict[str, Any] | None) -> str | None:
    raw = (hr or {}).get("action_base_url")
    if not isinstance(raw, str):
        return None
    s = raw.strip().rstrip("/")
    return s or None


def action_secret_path(hr: dict[str, Any] | None) -> str:
    raw = (hr or {}).get("action_secret_file")
    return str(raw).strip() if isinstance(raw, str) and raw.strip() else DEFAULT_SECRET_FILE


def read_or_create_secret(path_s: str, *, create: bool = True) -> bytes:
    """Load the HMAC secret from `path_s` (must be mode 600 or tighter, owned by current user).
    If missing and `create` is True, atomically create a random 32-byte hex secret with mode 600."""
    path = Path(os.path.expanduser(path_s))
    if path.exists():
        if not path.is_file():
            raise SecretError(f"action secret path {path} is not a regular file")
        st = path.stat()
        if st.st_mode & 0o077:
            raise SecretError(
                f"action secret file {path} has mode {oct(st.st_mode & 0o777)}; "
                f"refusing to use it (chmod 600 {path})"
            )
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise SecretError(f"action secret file {path} is not owned by the current user")
        val = re.sub(r"\s+", "", path.read_text(encoding="utf-8"))
        if not val:
            raise SecretError(f"action secret file {path} is empty")
        return val.encode("utf-8")
    if not create:
        raise SecretError(f"action secret file {path} not found")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    secret_str = secrets.token_hex(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(secret_str + "\n")
    except Exception:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return secret_str.encode("utf-8")


def make_action_token(secret: bytes, *, action: str, repo: str, number: int,
                      head: str | None = None, ttl_hours: float = DEFAULT_TOKEN_TTL_HOURS,
                      now: float | None = None, jti: str | None = None) -> str:
    if action not in VALID_ACTIONS:
        raise ValueError(f"unsupported action {action!r}")
    if not _REPO_RE.match(repo):
        raise ValueError(f"invalid repo {repo!r}")
    if int(number) <= 0:
        raise ValueError(f"invalid PR number {number!r}")
    now_ts = time.time() if now is None else float(now)
    payload = {
        "v": 1,
        "a": action,
        "r": repo,
        "n": int(number),
        "h": (head or "").strip(),
        "exp": int(now_ts + max(60.0, float(ttl_hours) * 3600.0)),
        "jti": jti or secrets.token_hex(8),
    }
    body_b64 = _b64u_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    sig_b64 = _b64u_encode(hmac.new(secret, body_b64.encode("ascii"), hashlib.sha256).digest())
    return f"{body_b64}.{sig_b64}"


def verify_action_token(token: str, secret: bytes, *, now: float | None = None) -> dict[str, Any]:
    if not isinstance(token, str) or "." not in token:
        raise ActionTokenError("missing or malformed action token")
    parts = token.strip().split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ActionTokenError("malformed action token")
    body_b64, sig_b64 = parts
    expected_sig = _b64u_encode(hmac.new(secret, body_b64.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(sig_b64, expected_sig):
        raise ActionTokenError("invalid action token signature")
    try:
        payload = json.loads(_b64u_decode(body_b64).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ActionTokenError("unreadable action token payload") from e
    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise ActionTokenError("unsupported action token version")
    action = payload.get("a")
    repo = payload.get("r")
    number = payload.get("n")
    exp = payload.get("exp")
    jti = payload.get("jti")
    if action not in VALID_ACTIONS:
        raise ActionTokenError("invalid action in token")
    if not isinstance(repo, str) or not _REPO_RE.match(repo):
        raise ActionTokenError("invalid repo in token")
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        raise ActionTokenError("invalid PR number in token")
    if not isinstance(jti, str) or not jti:
        raise ActionTokenError("missing token id")
    if not isinstance(exp, int) or isinstance(exp, bool):
        raise ActionTokenError("invalid token expiry")
    now_ts = time.time() if now is None else float(now)
    if now_ts > exp:
        raise ActionTokenError("action link has expired")
    return {
        "action": action,
        "repo": repo,
        "number": number,
        "head": str(payload.get("h") or "").strip(),
        "exp": exp,
        "jti": jti,
    }


def build_email_action_links(hr: dict[str, Any] | None, *, repo: str, number: int,
                             head: str | None, review_withheld: bool, merge_held: bool,
                             own: bool) -> dict[str, str]:
    """Return {action: url} for the email when action_base_url is set; {} otherwise. Never raises."""
    base = action_base_url(hr)
    if not base:
        return {}
    if review_withheld or not own:
        actions = ("approve", "request_changes")
    elif merge_held:
        actions = ("release_merge", "release")
    else:
        return {}
    try:
        secret = read_or_create_secret(action_secret_path(hr), create=True)
        ttl_hours = float((hr or {}).get("action_token_ttl_hours") or DEFAULT_TOKEN_TTL_HOURS)
        out: dict[str, str] = {}
        for act in actions:
            tok = make_action_token(secret, action=act, repo=repo, number=number,
                                    head=head, ttl_hours=ttl_hours)
            out[act] = f"{base}{ACTION_PATH}?token={quote(tok, safe='')}"
        return out
    except Exception as e:  # noqa: BLE001 — never block email or review
        print(f"    ! human-review action links skipped: {e}", file=sys.stderr)
        return {}


def _linkify_escaped_text(text: str) -> str:
    """HTML-escape plain/markdown review text and make https:// URLs clickable."""
    escaped = html.escape(text, quote=True)

    def _repl(m: re.Match[str]) -> str:
        raw = m.group(1)
        # Strip trailing punctuation commonly attached in markdown/prose
        trimmed = raw.rstrip(".,;:!?)]")
        suffix = raw[len(trimmed):]
        return f'<a href="{trimmed}" style="color:#0969da;text-decoration:underline;">{trimmed}</a>{suffix}'

    return _URL_RE.sub(_repl, escaped)


_ACTION_META: dict[str, dict[str, str]] = {
    "approve": {
        "label": "Approve & Post Review",
        "pending": "Approving and posting review",
        "color": "#1a7f37",
    },
    "request_changes": {
        "label": "Request Changes & Post Review",
        "pending": "Requesting changes and posting review",
        "color": "#cf222e",
    },
    "release_merge": {
        "label": "Release Hold & Merge",
        "pending": "Releasing merge hold and merging",
        "color": "#8250df",
    },
    "release": {
        "label": "Release Hold Only",
        "pending": "Releasing merge hold",
        "color": "#57606a",
    },
}


def render_human_review_email_parts(*, repo: str, number: int, title: str, url: str,
                                    author: str, reasons: list[str], meta: dict[str, Any] | None,
                                    verdict: str | None, reviewer: str | None,
                                    review_path: Path | str | None, note: str,
                                    hold_note: str | None, review_body: str | None,
                                    review_withheld: bool, merge_held: bool,
                                    action_links: dict[str, str],
                                    ttl_hours: float = DEFAULT_TOKEN_TTL_HOURS) -> tuple[str, str | None]:
    """Build (plain_text_body, html_body_or_None).

    html_body is returned only when `action_links` is non-empty so callers without
    `action_base_url` configured keep the exact legacy plain-text email behavior.
    """
    m = meta or {}
    adds, dels = m.get("additions", "?"), m.get("deletions", "?")
    nfiles = m.get("changedFiles", "?")
    verdict_line = (verdict or "not available") + (f" ({reviewer})" if reviewer else "")

    parts = [
        f"The PR overseer flagged {repo}#{number} for a human second look.",
        "",
        title,
        url,
        "",
    ]
    if author:
        parts.append(f"Author: {author}")
    parts += [
        f"Why: {'; '.join(reasons)}",
        f"Size: +{adds} -{dels} across {nfiles} files",
        f"Overseer verdict: {verdict_line}",
    ]
    if review_path:
        parts.append(f"Local review file: {review_path}")
    parts += ["", note]
    if hold_note:
        parts += ["", hold_note]
    if action_links:
        parts += ["", "--- One-click actions ---", ""]
        for key in VALID_ACTIONS:
            if key in action_links:
                parts.append(f"{_ACTION_META[key]['label']}: {action_links[key]}")
    if review_body and review_body.strip():
        parts += ["", "--- Full review ---", "", review_body.strip()]
    plain = "\n".join(parts) + "\n"

    if not action_links:
        return plain, None

    e = html.escape
    buttons: list[str] = []
    if "approve" in action_links:
        rec_tag = " (Recommended)" if verdict == "APPROVE" else ""
        buttons.append(
            f'<a href="{e(action_links["approve"])}" '
            'style="display:inline-block;margin:0 10px 10px 0;padding:11px 18px;border-radius:6px;'
            'background:#1a7f37;color:#ffffff;font-weight:600;font-size:14px;text-decoration:none;">'
            f'Approve &amp; Post Review{e(rec_tag)}</a>'
        )
    if "request_changes" in action_links:
        rec_tag = " (Recommended)" if verdict == "REQUEST_CHANGES" else ""
        buttons.append(
            f'<a href="{e(action_links["request_changes"])}" '
            'style="display:inline-block;margin:0 10px 10px 0;padding:11px 18px;border-radius:6px;'
            'background:#cf222e;color:#ffffff;font-weight:600;font-size:14px;text-decoration:none;">'
            f'Request Changes &amp; Post Review{e(rec_tag)}</a>'
        )
    if "release_merge" in action_links:
        buttons.append(
            f'<a href="{e(action_links["release_merge"])}" '
            'style="display:inline-block;margin:0 10px 10px 0;padding:11px 18px;border-radius:6px;'
            'background:#8250df;color:#ffffff;font-weight:600;font-size:14px;text-decoration:none;">'
            'Release Hold &amp; Merge</a>'
        )
    if "release" in action_links:
        buttons.append(
            f'<a href="{e(action_links["release"])}" '
            'style="display:inline-block;margin:0 10px 10px 0;padding:10px 16px;border-radius:6px;'
            'background:#ffffff;color:#24292f;border:1px solid #d0d7de;font-weight:600;font-size:14px;'
            'text-decoration:none;">Release Hold Only</a>'
        )
    buttons.append(
        f'<a href="{e(url)}" '
        'style="display:inline-block;margin:0 10px 10px 0;padding:10px 16px;border-radius:6px;'
        'background:#ffffff;color:#0969da;border:1px solid #d0d7de;font-weight:600;font-size:14px;'
        'text-decoration:none;">Open PR on GitHub</a>'
    )

    if review_withheld:
        action_caption = (
            "Clicking Approve or Request Changes submits the review below directly to GitHub "
            "using your saved overseer review content."
        )
    elif merge_held:
        action_caption = (
            "Release Hold &amp; Merge clears the hold and merges via the CI gate "
            "(all checks green, head unchanged)."
        )
    else:
        action_caption = ""

    verdict_bg = "#dafbe1" if verdict == "APPROVE" else "#ffebe9" if verdict == "REQUEST_CHANGES" else "#eaeef2"
    verdict_fg = "#116329" if verdict == "APPROVE" else "#82071e" if verdict == "REQUEST_CHANGES" else "#24292f"

    rows = []
    if author:
        rows.append(("Author", e(author)))
    rows.append(("Why", e("; ".join(reasons))))
    rows.append(("Size", e(f"+{adds} -{dels} across {nfiles} files")))
    rows.append((
        "Overseer verdict",
        f'<span style="display:inline-block;padding:2px 8px;border-radius:12px;'
        f'background:{verdict_bg};color:{verdict_fg};font-weight:600;font-size:12px;">'
        f'{e(verdict_line)}</span>',
    ))
    if review_path:
        rows.append(("Local review file", f"<code>{e(str(review_path))}</code>"))
    rows_html = "".join(
        f'<tr><td style="padding:4px 12px 4px 0;color:#57606a;font-size:13px;vertical-align:top;'
        f'white-space:nowrap;">{e(k)}</td>'
        f'<td style="padding:4px 0;color:#24292f;font-size:13px;">{v}</td></tr>'
        for k, v in rows
    )

    hold_html = ""
    if hold_note:
        hold_html = (
            '<div style="margin:14px 0;padding:10px 14px;background:#fff8c5;border:1px solid #d4a72c;'
            'border-radius:6px;font-size:13px;color:#24292f;">'
            f'<pre style="margin:0;white-space:pre-wrap;font-family:inherit;">{e(hold_note)}</pre></div>'
        )

    review_html = ""
    if review_body and review_body.strip():
        review_html = (
            '<h3 style="margin:20px 0 8px;font-size:15px;color:#24292f;">Full review</h3>'
            '<div style="background:#f6f8fa;border:1px solid #d0d7de;border-radius:6px;padding:14px;">'
            '<pre style="margin:0;white-space:pre-wrap;word-wrap:break-word;'
            'font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:13px;'
            f'line-height:1.5;color:#24292f;">{_linkify_escaped_text(review_body.strip())}</pre></div>'
        )

    ttl_days = max(1, round(ttl_hours / 24)) if ttl_hours >= 24 else None
    expiry_note = f"{ttl_days} days" if ttl_days else f"{int(ttl_hours)} hours"

    html_body = (
        '<!DOCTYPE html><html><body style="margin:0;padding:16px;background:#ffffff;'
        'font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif;color:#24292f;">'
        '<div style="max-width:720px;margin:0 auto;">'
        '<div style="padding:16px 20px;border:1px solid #d0d7de;border-radius:8px;background:#ffffff;">'
        f'<div style="font-size:12px;color:#57606a;font-weight:600;text-transform:uppercase;'
        f'letter-spacing:0.04em;">PR Overseer &middot; Needs Human Review</div>'
        f'<h2 style="margin:6px 0 4px;font-size:18px;line-height:1.3;">'
        f'<a href="{e(url)}" style="color:#0969da;text-decoration:none;">{e(repo)}#{number}: {e(title)}</a></h2>'
        f'<p style="margin:6px 0 14px;font-size:14px;color:#57606a;">{e(note)}</p>'
        f'<table style="border-collapse:collapse;margin-bottom:14px;">{rows_html}</table>'
        f'{hold_html}'
        f'<div style="margin:18px 0 6px;">{"".join(buttons)}</div>'
        + (f'<p style="margin:4px 0 0;font-size:12px;color:#57606a;">{e(action_caption)}</p>'
           if action_caption else "")
        + review_html
        + f'<p style="margin:18px 0 0;font-size:11px;color:#6e7781;">'
          f'Action links are signed, single-use, and expire after {e(expiry_note)}.</p>'
        '</div></div></body></html>'
    )
    return plain, html_body


def _strip_review_header(text: str) -> str:
    """Extract the review body from a saved PR-<N>.md file (strips `# Review: ... ---` header)."""
    if text.lstrip().startswith("# Review:") and "\n---\n" in text:
        return text.split("\n---\n", 1)[1].strip()
    return text.strip()


def load_review_body_for_pr(repo: str, number: int, rec: dict[str, Any] | None, *,
                            fallback_reviews_dir: Path, expected_head: str = "") -> str | None:
    """Load the saved review body for `repo#number`.

    Prefers `rec["review_body"]` when `rec` matches `expected_head` (or no head check),
    otherwise reads `rec["review_path"]` or `<fallback_reviews_dir>/<owner>__<repo>/PR-<N>.md`.
    """
    if isinstance(rec, dict):
        rec_head = str(rec.get("head") or "").strip()
        head_ok = (not expected_head) or (not rec_head) or (rec_head.lower() == expected_head.lower())
        if head_ok and isinstance(rec.get("review_body"), str) and rec["review_body"].strip():
            return rec["review_body"].strip()
    candidates: list[Path] = []
    if isinstance(rec, dict) and rec.get("review_path"):
        candidates.append(Path(str(rec["review_path"])))
    candidates.append(fallback_reviews_dir / repo.replace("/", "__") / f"PR-{number}.md")
    for path in candidates:
        try:
            if path.is_file():
                body = _strip_review_header(path.read_text(encoding="utf-8"))
                if body:
                    return body
        except OSError:
            continue
    return None


def _load_actions_log(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("executed"), dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"executed": {}}


def _save_actions_log(path: Path, data: dict[str, Any], now: datetime) -> None:
    cutoff = now - _ACTION_LOG_RETENTION
    kept: dict[str, Any] = {}
    for k, v in (data.get("executed") or {}).items():
        if not isinstance(v, dict):
            continue
        at_s = str(v.get("at") or "")
        try:
            at = datetime.fromisoformat(at_s.replace("Z", "+00:00"))
            if at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
        except ValueError:
            at = now
        if at >= cutoff:
            kept[k] = v
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"executed": kept}, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def lookup_executed_action(jti: str, path: Path = ACTIONS_LOG_PATH) -> dict[str, Any] | None:
    with _ACTIONS_LOG_LOCK:
        data = _load_actions_log(path)
        entry = (data.get("executed") or {}).get(jti)
        return dict(entry) if isinstance(entry, dict) else None


def _record_executed_action(jti: str, entry: dict[str, Any], path: Path = ACTIONS_LOG_PATH) -> None:
    with _ACTIONS_LOG_LOCK:
        data = _load_actions_log(path)
        data.setdefault("executed", {})[jti] = entry
        _save_actions_log(path, data, datetime.now(timezone.utc))


def _update_human_marker(mpath: Path, repo: str, number: int, pr_url: str, **updates: Any) -> None:
    rec: dict[str, Any] = {}
    if mpath.is_file():
        try:
            loaded = json.loads(mpath.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                rec = loaded
        except (OSError, json.JSONDecodeError):
            rec = {}
    if not rec:
        rec = {"repo": repo, "number": number, "url": pr_url, "reasons": []}
    rec.update(updates)
    mpath.parent.mkdir(parents=True, exist_ok=True)
    mpath.write_text(json.dumps(rec, indent=2), encoding="utf-8")


def _repo_entry_for(repos_cfg: dict[str, Any], repo: str) -> dict[str, Any] | None:
    for entry in repos_cfg.get("repos") or []:
        if isinstance(entry, dict) and str(entry.get("repo") or "").lower() == repo.lower():
            return entry
    return None


def _import_review():
    import review as rv
    return rv


def execute_human_action(claims: dict[str, Any], *, rv: Any = None,
                         repos_path: Path | None = None,
                         actions_log_path: Path = ACTIONS_LOG_PATH) -> dict[str, Any]:
    """Execute a verified action token (`approve`, `request_changes`, `release_merge`, `release`).

    Returns a dict with keys: ok (bool), http_status (int), title (str), message (str),
    repo (str), number (int), action (str), pr_url (str), detail (str), already_executed (bool),
    review_preview (str | None).
    """
    rv = rv or _import_review()
    action = claims["action"]
    repo = claims["repo"]
    number = claims["number"]
    expected_head = claims.get("head") or ""
    jti = claims["jti"]
    pr_url = f"https://github.com/{repo}/pull/{number}"

    prior = lookup_executed_action(jti, actions_log_path)
    if prior is not None:
        return {**prior, "already_executed": True, "http_status": 200}

    lock = rv.acquire_pr_lock(repo, number, wait_s=15)
    if lock is None:
        return {
            "ok": False,
            "http_status": 409,
            "title": "PR busy",
            "message": f"Another overseer run is currently working on {repo}#{number}. Try again shortly.",
            "repo": repo,
            "number": number,
            "action": action,
            "pr_url": pr_url,
            "detail": "lock held",
            "already_executed": False,
            "review_preview": None,
        }
    try:
        prior = lookup_executed_action(jti, actions_log_path)
        if prior is not None:
            return {**prior, "already_executed": True, "http_status": 200}

        rpath = repos_path or rv.REPOS_PATH
        try:
            repos_cfg = rv.load_json(rpath) if rpath.is_file() else {}
        except Exception:  # noqa: BLE001
            repos_cfg = {}
        entries = repos_cfg.get("repos") or []
        rv.human_review_configure(entries)
        rv.labels_configure(entries, repos_cfg)
        login = str(repos_cfg.get("github_login") or "").strip()

        mpath = rv.human_marker_path(repo, number)
        rec: dict[str, Any] | None = None
        if mpath.is_file():
            try:
                loaded = json.loads(mpath.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    rec = loaded
                    if loaded.get("url"):
                        pr_url = str(loaded["url"])
            except (OSError, json.JSONDecodeError):
                rec = None

        if rec and rec.get("action_jti") == jti and rec.get("cleared_at"):
            res = {
                "ok": True,
                "http_status": 200,
                "title": "Already completed",
                "message": f"This action was already completed at {rec['cleared_at']}.",
                "repo": repo,
                "number": number,
                "action": action,
                "pr_url": pr_url,
                "detail": str(rec.get("action_result") or rec.get("cleared_by") or "completed"),
                "already_executed": True,
                "review_preview": None,
            }
            return res

        now_z = rv._now_z()

        if action in ("approve", "request_changes"):
            cp = rv.run(
                ["gh", "pr", "view", str(number), "--repo", repo, "--json",
                 "state,isDraft,headRefOid,url,title,author"],
                timeout=60,
            )
            if cp.returncode != 0:
                err = rv._one_line(cp.stderr or cp.stdout or "gh pr view failed", 240)
                return {
                    "ok": False, "http_status": 502, "title": "GitHub lookup failed",
                    "message": f"Could not inspect {repo}#{number} on GitHub: {err}",
                    "repo": repo, "number": number, "action": action, "pr_url": pr_url,
                    "detail": err, "already_executed": False, "review_preview": None,
                }
            try:
                pr_data = json.loads(cp.stdout or "{}")
            except json.JSONDecodeError:
                pr_data = {}
            if pr_data.get("url"):
                pr_url = str(pr_data["url"])
            state = str(pr_data.get("state") or "").upper()
            if state != "OPEN":
                return {
                    "ok": False, "http_status": 409, "title": f"PR is {state or 'not open'}",
                    "message": f"{repo}#{number} is {state or 'not OPEN'}; no review was posted.",
                    "repo": repo, "number": number, "action": action, "pr_url": pr_url,
                    "detail": f"state={state}", "already_executed": False, "review_preview": None,
                }
            live_head = str(pr_data.get("headRefOid") or "").strip()
            if expected_head and live_head and live_head.lower() != expected_head.lower():
                return {
                    "ok": False, "http_status": 409, "title": "PR head changed",
                    "message": (
                        f"{repo}#{number} has new commits (head is now {live_head[:10]}, "
                        f"reviewed {expected_head[:10]}). Re-review before posting."
                    ),
                    "repo": repo, "number": number, "action": action, "pr_url": pr_url,
                    "detail": "head moved", "already_executed": False, "review_preview": None,
                }
            pr_author = rv.pr_author(pr_data)
            if login and pr_author and pr_author.lower() == login.lower():
                return {
                    "ok": False, "http_status": 400, "title": "Own PR",
                    "message": f"GitHub does not allow APPROVE or REQUEST_CHANGES on your own PR ({repo}#{number}).",
                    "repo": repo, "number": number, "action": action, "pr_url": pr_url,
                    "detail": "own PR", "already_executed": False, "review_preview": None,
                }
            review_body = load_review_body_for_pr(
                repo, number, rec, fallback_reviews_dir=rv.FALLBACK_REVIEWS, expected_head=expected_head,
            )
            if not review_body:
                return {
                    "ok": False, "http_status": 404, "title": "Review content not found",
                    "message": f"Could not find the saved review content for {repo}#{number}.",
                    "repo": repo, "number": number, "action": action, "pr_url": pr_url,
                    "detail": "missing review body", "already_executed": False, "review_preview": None,
                }
            verdict = "APPROVE" if action == "approve" else "REQUEST_CHANGES"
            ok, detail = rv.submit_github_review(
                repo, number, verdict, review_body, reviewed_sha=live_head or expected_head or None,
            )
            if not ok:
                return {
                    "ok": False, "http_status": 502, "title": "GitHub review failed",
                    "message": f"Failed to post {verdict} review on {repo}#{number}: {detail}",
                    "repo": repo, "number": number, "action": action, "pr_url": pr_url,
                    "detail": detail, "already_executed": False, "review_preview": None,
                }
            _update_human_marker(
                mpath, repo, number, pr_url,
                cleared_at=now_z,
                cleared_by=f"email-action:{action}",
                action_result=detail,
                action_jti=jti,
            )
            rv.set_pr_state(repo, number, "approved" if verdict == "APPROVE" else "changes_requested")
            preview = rv.github_links_only(
                rv._clean_body(review_body), repo, live_head or expected_head or None, number,
            )
            verb = "Approved" if verdict == "APPROVE" else "Requested changes on"
            res = {
                "ok": True,
                "http_status": 200,
                "title": f"{verb} {repo}#{number}",
                "message": f"Posted {verdict} review with the saved review content to {repo}#{number}.",
                "repo": repo,
                "number": number,
                "action": action,
                "pr_url": pr_url,
                "detail": detail,
                "already_executed": False,
                "review_preview": preview,
                "at": now_z,
            }
            _record_executed_action(jti, res, actions_log_path)
            return res

        # --- release / release_merge (own held PRs) ---
        _update_human_marker(
            mpath, repo, number, pr_url,
            cleared_at=now_z,
            cleared_by=f"email-action:{action}",
        )
        tpath = rv.test_refactor_record_path(repo, number)
        if tpath.is_file():
            try:
                trec = json.loads(tpath.read_text(encoding="utf-8"))
                if isinstance(trec, dict) and not trec.get("cleared_at"):
                    trec.update({"cleared_at": now_z, "cleared_by": f"email-action:{action}"})
                    tpath.write_text(json.dumps(trec, indent=2), encoding="utf-8")
            except (OSError, json.JSONDecodeError):
                pass

        if action == "release":
            res = {
                "ok": True,
                "http_status": 200,
                "title": f"Hold released on {repo}#{number}",
                "message": f"Released the human-review merge hold for {repo}#{number}. Nothing on GitHub was changed.",
                "repo": repo,
                "number": number,
                "action": action,
                "pr_url": pr_url,
                "detail": "hold released",
                "already_executed": False,
                "review_preview": None,
                "at": now_z,
            }
            _record_executed_action(jti, res, actions_log_path)
            return res

        # action == "release_merge"
        entry = _repo_entry_for(repos_cfg, repo) or {}
        merge_on_approve = rv.repo_merge_on_approve(entry)
        merge_method = rv.repo_merge_method(entry)
        if not merge_on_approve:
            return {
                "ok": False,
                "http_status": 400,
                "title": "Hold released, auto-merge disabled",
                "message": (
                    f"Released the hold for {repo}#{number}, but merging is disabled for this repo "
                    "(merge_on_approve=false or merge_method=none). Merge it manually on GitHub."
                ),
                "repo": repo,
                "number": number,
                "action": action,
                "pr_url": pr_url,
                "detail": "merge_on_approve=false",
                "already_executed": False,
                "review_preview": None,
            }
        mok, mdetail = rv.admin_merge(repo, number, merge_method, expected_head=expected_head or None)
        if not mok:
            # Do not consume jti when CI / transient gate blocked merge so user can click again once green.
            return {
                "ok": False,
                "http_status": 409,
                "title": f"Hold released, merge blocked on {repo}#{number}",
                "message": f"Hold was released, but merge did not run: {mdetail}",
                "repo": repo,
                "number": number,
                "action": action,
                "pr_url": pr_url,
                "detail": mdetail,
                "already_executed": False,
                "review_preview": None,
            }
        _update_human_marker(mpath, repo, number, pr_url, action_result=mdetail, action_jti=jti)
        res = {
            "ok": True,
            "http_status": 200,
            "title": f"Released & merged {repo}#{number}",
            "message": f"Released the hold and merged {repo}#{number} ({mdetail}).",
            "repo": repo,
            "number": number,
            "action": action,
            "pr_url": pr_url,
            "detail": mdetail,
            "already_executed": False,
            "review_preview": None,
            "at": now_z,
        }
        _record_executed_action(jti, res, actions_log_path)
        return res
    finally:
        lock.release()


def render_result_page(res: dict[str, Any]) -> str:
    e = html.escape
    ok = bool(res.get("ok"))
    badge_bg = "#dafbe1" if ok else "#ffebe9"
    badge_fg = "#116329" if ok else "#82071e"
    badge_text = "Completed (already executed)" if res.get("already_executed") else ("Success" if ok else "Action stopped")
    pr_url = str(res.get("pr_url") or "")
    preview = res.get("review_preview")
    preview_html = ""
    if isinstance(preview, str) and preview.strip():
        preview_html = (
            '<h3 style="margin:18px 0 8px;font-size:14px;color:#24292f;">Review posted to GitHub</h3>'
            '<pre style="margin:0;padding:12px;background:#f6f8fa;border:1px solid #d0d7de;border-radius:6px;'
            'white-space:pre-wrap;word-wrap:break-word;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;'
            f'font-size:13px;line-height:1.5;">{_linkify_escaped_text(preview.strip())}</pre>'
        )
    link_html = (
        f'<p style="margin:16px 0 0;"><a href="{e(pr_url)}" style="display:inline-block;padding:10px 16px;'
        'border-radius:6px;background:#0969da;color:#ffffff;font-weight:600;text-decoration:none;">'
        'Open PR on GitHub</a></p>'
        if pr_url else ""
    )
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{e(str(res.get("title") or "PR Overseer"))}</title></head>'
        '<body style="margin:0;padding:24px;background:#f6f8fa;'
        'font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif;color:#24292f;">'
        '<div style="max-width:680px;margin:0 auto;background:#ffffff;border:1px solid #d0d7de;'
        'border-radius:8px;padding:20px 24px;">'
        f'<span style="display:inline-block;padding:3px 10px;border-radius:12px;background:{badge_bg};'
        f'color:{badge_fg};font-weight:600;font-size:12px;">{e(badge_text)}</span>'
        f'<h1 style="margin:10px 0 8px;font-size:20px;">{e(str(res.get("title") or ""))}</h1>'
        f'<p style="margin:0;font-size:15px;line-height:1.5;">{e(str(res.get("message") or ""))}</p>'
        f'{link_html}{preview_html}'
        '</div></body></html>'
    )


def render_error_page(status: int, title: str, message: str) -> str:
    return render_result_page({
        "ok": False,
        "http_status": status,
        "title": title,
        "message": message,
        "already_executed": False,
        "pr_url": "",
        "review_preview": None,
    })


def render_dispatch_page(token: str, claims: dict[str, Any]) -> str:
    """Read-only GET landing page: auto-submits POST once loaded in an interactive browser.

    Link scanners / prefetchers hitting GET never mutate state; a real browser clicks once and
    immediately posts via fetch(), displaying the final result page in place.
    """
    e = html.escape
    meta = _ACTION_META[claims["action"]]
    target = f"{claims['repo']}#{claims['number']}"
    token_js = json.dumps(token)
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{e(meta["pending"])}: {e(target)}</title></head>'
        '<body style="margin:0;padding:24px;background:#f6f8fa;'
        'font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif;color:#24292f;">'
        '<div id="app" style="max-width:680px;margin:0 auto;background:#ffffff;border:1px solid #d0d7de;'
        'border-radius:8px;padding:20px 24px;">'
        f'<h1 style="margin:0 0 8px;font-size:20px;">{e(meta["pending"])}&hellip;</h1>'
        f'<p style="margin:0 0 16px;font-size:15px;color:#57606a;">Target: <strong>{e(target)}</strong></p>'
        '<form id="act-form" method="POST" action="">'
        f'<input type="hidden" name="token" value="{e(token)}">'
        '<noscript><button type="submit" style="padding:10px 18px;border-radius:6px;border:none;'
        f'background:{meta["color"]};color:#ffffff;font-weight:600;font-size:14px;cursor:pointer;">'
        f'{e(meta["label"])}</button></noscript>'
        '</form>'
        '<div id="fallback" style="display:none;margin-top:12px;">'
        '<button type="button" onclick="document.getElementById(\'act-form\').submit()" '
        'style="padding:10px 18px;border-radius:6px;border:none;'
        f'background:{meta["color"]};color:#ffffff;font-weight:600;font-size:14px;cursor:pointer;">'
        f'Retry: {e(meta["label"])}</button></div>'
        '</div>'
        '<script>(function(){'
        f'var tok={token_js};'
        'function run(){'
        'fetch(window.location.pathname,{method:"POST",'
        'headers:{"Content-Type":"application/x-www-form-urlencoded","Accept":"application/json"},'
        'body:"token="+encodeURIComponent(tok)})'
        '.then(function(r){return r.json();})'
        '.then(function(d){if(d&&d.html){document.open();document.write(d.html);document.close();}'
        'else{document.getElementById("fallback").style.display="block";}})'
        '.catch(function(){document.getElementById("fallback").style.display="block";});'
        '}'
        'if(document.prerendering){document.addEventListener("prerenderingchange",run,{once:true});}'
        'else{run();}'
        '})();</script></body></html>'
    )


def make_handler(*, rv: Any = None, tiers_path: Path | None = None,
                 repos_path: Path | None = None,
                 actions_log_path: Path = ACTIONS_LOG_PATH):
    """Build a BaseHTTPRequestHandler class bound to the given overseer config paths."""
    rv_mod = rv or _import_review()

    def _hr_cfg() -> dict[str, Any]:
        if tiers_path is not None:
            try:
                tcfg = rv_mod.load_json(tiers_path) if tiers_path.is_file() else None
            except Exception:  # noqa: BLE001
                tcfg = None
        else:
            tcfg = rv_mod.load_tiers()
        return rv_mod.human_review_config(tcfg)

    class ActionRequestHandler(BaseHTTPRequestHandler):
        server_version = "pr-overseer-actions/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A002
            print(f"[action-server] {self.address_string()} - {fmt % args}", flush=True)

        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, private")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_html(self, status: int, doc: str) -> None:
            self._send(status, "text/html; charset=utf-8", doc.encode("utf-8"))

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            self._send(status, "application/json; charset=utf-8",
                       json.dumps(payload).encode("utf-8"))

        def _verify_token(self, token: str) -> tuple[dict[str, Any] | None, tuple[int, str, str] | None]:
            hr = _hr_cfg()
            try:
                secret = read_or_create_secret(action_secret_path(hr), create=False)
            except SecretError as e:
                return None, (500, "Server configuration error", str(e))
            try:
                claims = verify_action_token(token, secret)
                return claims, None
            except ActionTokenError as e:
                return None, (403, "Invalid or expired action link", str(e))

        def do_HEAD(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/healthz":
                self._send(200, "application/json; charset=utf-8", b'{"ok":true}\n')
                return
            self._send(200, "text/html; charset=utf-8", b"")

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/healthz":
                self._send_json(200, {"ok": True})
                return
            if parsed.path != ACTION_PATH:
                self._send_html(404, render_error_page(404, "Not found", "Unknown endpoint."))
                return
            purpose = f"{self.headers.get('Purpose', '')} {self.headers.get('Sec-Purpose', '')}".lower()
            if "prefetch" in purpose:
                self._send_html(200, render_error_page(
                    200, "Prefetch ignored", "Open this link in a browser to perform the action.",
                ))
                return
            qs = parse_qs(parsed.query)
            token = (qs.get("token") or [""])[0]
            claims, err = self._verify_token(token)
            if err:
                self._send_html(err[0], render_error_page(*err))
                return
            assert claims is not None
            prior = lookup_executed_action(claims["jti"], actions_log_path)
            if prior is not None:
                res = {**prior, "already_executed": True, "http_status": 200}
                self._send_html(200, render_result_page(res))
                return
            self._send_html(200, render_dispatch_page(token, claims))

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path != ACTION_PATH:
                self._send_html(404, render_error_page(404, "Not found", "Unknown endpoint."))
                return
            wants_json = "application/json" in (self.headers.get("Accept") or "").lower()
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = -1
            if length < 0 or length > 65536:
                doc = render_error_page(400, "Bad request", "Invalid or oversized request body.")
                if wants_json:
                    self._send_json(400, {"ok": False, "message": "Invalid request body", "html": doc})
                else:
                    self._send_html(400, doc)
                return
            raw = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
            ctype = (self.headers.get("Content-Type") or "").lower()
            token = ""
            if "application/json" in ctype:
                try:
                    body_json = json.loads(raw or "{}")
                    if isinstance(body_json, dict):
                        token = str(body_json.get("token") or "")
                except json.JSONDecodeError:
                    token = ""
            else:
                token = (parse_qs(raw).get("token") or [""])[0]
            if not token:
                qs = parse_qs(parsed.query)
                token = (qs.get("token") or [""])[0]

            claims, err = self._verify_token(token)
            if err:
                doc = render_error_page(*err)
                if wants_json:
                    self._send_json(err[0], {"ok": False, "title": err[1], "message": err[2], "html": doc})
                else:
                    self._send_html(err[0], doc)
                return
            assert claims is not None
            res = execute_human_action(
                claims, rv=rv_mod, repos_path=repos_path, actions_log_path=actions_log_path,
            )
            doc = render_result_page(res)
            status = int(res.get("http_status") or (200 if res.get("ok") else 400))
            if wants_json:
                self._send_json(status, {**res, "html": doc})
            else:
                self._send_html(status, doc)

    return ActionRequestHandler


def serve_actions_cli(*, host: str | None = None, port: int | None = None,
                      rv: Any = None, tiers_path: Path | None = None,
                      repos_path: Path | None = None) -> int:
    rv_mod = rv or _import_review()
    tcfg = rv_mod.load_json(tiers_path) if (tiers_path and tiers_path.is_file()) else rv_mod.load_tiers()
    hr = rv_mod.human_review_config(tcfg)
    bind_host = host or str(hr.get("action_listen_host") or DEFAULT_LISTEN_HOST)
    bind_port = int(port if port is not None else (hr.get("action_listen_port") or DEFAULT_LISTEN_PORT))
    base = action_base_url(hr)
    try:
        read_or_create_secret(action_secret_path(hr), create=True)
    except (SecretError, OSError) as e:
        print(f"FAILED: {e}", file=sys.stderr)
        return 1
    handler = make_handler(rv=rv_mod, tiers_path=tiers_path, repos_path=repos_path)
    server = ThreadingHTTPServer((bind_host, bind_port), handler)
    print(f"PR overseer action server listening on http://{bind_host}:{bind_port}{ACTION_PATH}", flush=True)
    if base:
        print(f"Public email action_base_url: {base}", flush=True)
    else:
        print("warning: human_review.action_base_url is not set in tiers.json; emails will not include buttons yet",
              file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down action server.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Run the PR overseer one-click email action HTTP server")
    ap.add_argument("--host", default=None, help=f"Listen host (default tiers.json or {DEFAULT_LISTEN_HOST})")
    ap.add_argument("--port", type=int, default=None, help=f"Listen port (default tiers.json or {DEFAULT_LISTEN_PORT})")
    ap.add_argument("--tiers-config", type=Path, default=None)
    ap.add_argument("--repos-config", type=Path, default=None)
    args = ap.parse_args()
    raise SystemExit(serve_actions_cli(
        host=args.host, port=args.port, tiers_path=args.tiers_config, repos_path=args.repos_config,
    ))
