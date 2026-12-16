#!/usr/bin/env python3
"""Comment trigger: a PR comment like `/overseer review` runs a fresh overseer review of that PR.

Run every 2 minutes from cron via comment-trigger-run.sh. Each tick, for every repo in repos.json:

1. List PR conversation comments updated since the last tick (`GET /repos/R/issues/comments?since=`).
2. Keep comments that start a line with the trigger phrase, come from a trusted author, are on an
   open PR, were created recently, and haven't been handled before (ids kept in the state file).
3. React 👀 on the comment, run `review.py <PR URL>` (the "review one specific PR by URL" path, so
   the repo's review_mode / merge policy applies), then react 🚀 on success or 😕 on failure.

Prints nothing on an idle tick, so the cron wrapper only logs ticks that did something.

Config (optional) in repos.json → "comment_trigger":
  {"enabled": true, "phrase": "/overseer review",
   "allowed_associations": ["OWNER", "MEMBER", "COLLABORATOR"], "allowed_logins": []}
github_login is always allowed. A per-repo "comment_trigger": false opts a repo out.
State: logs/comment-triggers.json (gitignored).
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent
REPOS_PATH = ROOT / "repos.json"
STATE_PATH = ROOT / "logs" / "comment-triggers.json"
REVIEW_PY = ROOT / "review.py"

DEFAULT_PHRASE = "/overseer review"
DEFAULT_ASSOCIATIONS = ("OWNER", "MEMBER", "COLLABORATOR")
FIRST_RUN_LOOKBACK = timedelta(minutes=30)
OVERLAP = timedelta(minutes=2)          # re-scan a little before the last tick (clock skew, API lag)
MAX_COMMENT_AGE = timedelta(days=1)     # an edit to an old comment never re-triggers
HANDLED_RETENTION = timedelta(days=7)
REVIEW_TIMEOUT = None                   # no cap: review.py bounds each harness call itself (per-tier hang guard)

Runner = Callable[..., subprocess.CompletedProcess]


def _run(cmd: list[str], timeout: int | None = 120) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        return subprocess.CompletedProcess(cmd, 124, e.stdout or "", f"timeout after {timeout}s")


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def trigger_config(repos_cfg: dict[str, Any]) -> dict[str, Any]:
    raw = repos_cfg.get("comment_trigger")
    cfg = raw if isinstance(raw, dict) else {}
    return {
        "enabled": raw is not False and cfg.get("enabled", True) is not False,
        "phrase": str(cfg.get("phrase") or DEFAULT_PHRASE).strip(),
        "allowed_associations": {a.upper() for a in cfg.get("allowed_associations", DEFAULT_ASSOCIATIONS)},
        "allowed_logins": {str(x).lower() for x in cfg.get("allowed_logins", [])},
    }


def phrase_regex(phrase: str) -> re.Pattern[str]:
    """Phrase at the start of a line (after optional whitespace), whole words, any case."""
    words = [re.escape(w) for w in phrase.split()]
    return re.compile(r"(?im)^[ \t]*" + r"\s+".join(words) + r"(?![\w-])")


_PR_URL_RE = re.compile(r"^https://github\.com/([^/]+/[^/]+)/pull/(\d+)(?:[/#?].*)?$")


def pr_from_comment(c: dict[str, Any]) -> tuple[str, int] | None:
    """(owner/repo, number) when the comment is on a PR (not a plain issue)."""
    m = _PR_URL_RE.match(c.get("html_url") or "")
    return (m.group(1), int(m.group(2))) if m else None


def is_trusted(c: dict[str, Any], tcfg: dict[str, Any], login: str) -> bool:
    user = (c.get("user") or {})
    who = str(user.get("login") or "").lower()
    if not who or user.get("type") == "Bot" or who.endswith("[bot]"):
        return False
    if who == login.lower() or who in tcfg["allowed_logins"]:
        return True
    return str(c.get("author_association") or "").upper() in tcfg["allowed_associations"]


def select_triggers(comments: list[dict[str, Any]], tcfg: dict[str, Any], login: str,
                    handled: dict[str, str], now: datetime) -> tuple[list[dict[str, Any]], list[str]]:
    """Return (trigger comments to act on, quiet notes on ignored matches)."""
    rx = phrase_regex(tcfg["phrase"])
    picked: list[dict[str, Any]] = []
    notes: list[str] = []
    for c in comments:
        if not rx.search(c.get("body") or ""):
            continue
        cid = str(c.get("id"))
        if cid in handled:
            continue
        if pr_from_comment(c) is None:
            continue  # phrase on a plain issue: ignore silently
        created = _parse_iso(c.get("created_at"))
        if created is None or now - created > MAX_COMMENT_AGE:
            continue
        if not is_trusted(c, tcfg, login):
            notes.append(f"ignored trigger {c.get('html_url')} from {(c.get('user') or {}).get('login')} "
                         f"({c.get('author_association')}): not a trusted author")
            continue
        picked.append(c)
    return picked, notes


def fetch_comments(repo: str, since: datetime, run: Runner = _run) -> list[dict[str, Any]] | None:
    cp = run(["gh", "api", "--paginate", "-X", "GET", f"repos/{repo}/issues/comments",
              "-f", f"since={_iso(since)}", "-f", "per_page=100", "--jq", ".[]"])
    if cp.returncode != 0:
        return None
    out: list[dict[str, Any]] = []
    for line in (cp.stdout or "").splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def react(repo: str, comment_id: Any, content: str, run: Runner = _run) -> None:
    run(["gh", "api", "-X", "POST", f"repos/{repo}/issues/comments/{comment_id}/reactions",
         "-f", f"content={content}", "-H", "Accept: application/vnd.github+json"])


def pr_is_open(repo: str, number: int, run: Runner = _run) -> bool | None:
    cp = run(["gh", "pr", "view", str(number), "--repo", repo, "--json", "state", "--jq", ".state"])
    if cp.returncode != 0:
        return None
    return (cp.stdout or "").strip().upper() == "OPEN"


def run_review(repo: str, number: int, run: Runner = _run) -> subprocess.CompletedProcess:
    return run([sys.executable, str(REVIEW_PY), f"https://github.com/{repo}/pull/{number}"],
               timeout=REVIEW_TIMEOUT)


def load_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def prune_handled(handled: dict[str, str], now: datetime) -> dict[str, str]:
    return {k: v for k, v in handled.items()
            if (t := _parse_iso(v)) is not None and now - t <= HANDLED_RETENTION}


def tick(repos_cfg: dict[str, Any], state_path: Path, *, dry_run: bool = False, run: Runner = _run,
         review: Callable[[str, int], subprocess.CompletedProcess] | None = None,
         now: datetime | None = None, out: Callable[[str], None] = print) -> int:
    """One poll. Returns the number of failed reviews (0 = all good or idle)."""
    tcfg = trigger_config(repos_cfg)
    if not tcfg["enabled"]:
        return 0
    login = str(repos_cfg.get("github_login") or "")
    now = now or datetime.now(timezone.utc)
    state = load_state(state_path)
    last = _parse_iso(state.get("last_checked"))
    since = (last - OVERLAP) if last else (now - FIRST_RUN_LOOKBACK)
    handled = prune_handled(dict(state.get("handled") or {}), now)
    review = review or (lambda r, n: run_review(r, n, run))

    # Collect first, then act: a review can run for many minutes and must not delay the scan.
    jobs: dict[tuple[str, int], list[dict[str, Any]]] = {}
    scan_ok = True
    for entry in repos_cfg.get("repos") or []:
        repo = entry.get("repo")
        if not repo or entry.get("comment_trigger") is False:
            continue
        comments = fetch_comments(repo, since, run)
        if comments is None:
            out(f"! {repo}: could not list comments (gh api failed); will retry next tick")
            scan_ok = False
            continue
        picked, notes = select_triggers(comments, tcfg, login, handled, now)
        for n in notes:
            out(f"  {n}")
        for c in picked:
            ref = pr_from_comment(c)
            assert ref is not None
            jobs.setdefault((repo, ref[1]), []).append(c)

    failures = 0
    for (repo, number), cs in jobs.items():
        url = f"https://github.com/{repo}/pull/{number}"
        who = ", ".join(sorted({(c.get("user") or {}).get("login") or "?" for c in cs}))
        if dry_run:
            out(f"would review {url} (trigger by {who}; comment {', '.join(str(c['id']) for c in cs)})")
            continue
        # Mark handled before running, so a crash or overlapping tick never re-runs the same comment.
        for c in cs:
            handled[str(c["id"])] = _iso(now)
        save_state(state_path, {**state, "handled": handled})
        is_open = pr_is_open(repo, number, run)
        if is_open is False:
            out(f"skip {url}: PR is not open (trigger by {who})")
            for c in cs:
                react(repo, c["id"], "confused", run)
            continue
        for c in cs:
            react(repo, c["id"], "eyes", run)
        out(f"===== comment trigger: reviewing {url} (by {who}) =====")
        cp = review(repo, number)
        text = ((cp.stdout or "") + (("\n" + cp.stderr) if cp.stderr else "")).rstrip()
        if text:
            out(text)
        ok = cp.returncode == 0
        out(f"===== comment trigger: {url} {'done' if ok else f'FAILED (exit {cp.returncode})'} =====")
        if not ok:
            out(f"! comment-trigger review failed for {url}")
            failures += 1
        for c in cs:
            react(repo, c["id"], "rocket" if ok else "confused", run)

    if not dry_run:
        new_state = {"handled": handled}
        # Only advance the window when every repo was scanned; otherwise rescan from the old point.
        new_state["last_checked"] = _iso(now) if scan_ok or not last else _iso(last)
        save_state(state_path, new_state)
    return failures


def main() -> int:
    ap = argparse.ArgumentParser(description="Run overseer reviews requested by a PR comment (e.g. /overseer review)")
    ap.add_argument("--repos-config", type=Path, default=REPOS_PATH)
    ap.add_argument("--state", type=Path, default=STATE_PATH)
    ap.add_argument("--dry-run", action="store_true", help="List triggers only; no reactions, reviews or state writes")
    args = ap.parse_args()
    try:
        repos_cfg = json.loads(args.repos_config.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(f"! cannot read {args.repos_config}: {e}", file=sys.stderr)
        return 2
    return 1 if tick(repos_cfg, args.state, dry_run=args.dry_run) else 0


if __name__ == "__main__":
    raise SystemExit(main())
