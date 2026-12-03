#!/usr/bin/env python3
"""Cron tick health file and consecutive-failure email alarms.

cron-run.sh calls this after every completed overseer tick (not when flock skips
because a prior tick still holds .cron.lock — that is not a failure).

State is written to logs/health.json (gitignored). After 3 consecutive non-zero
exits, one alarm email is sent via review.send_human_review_email. Further
failures stay quiet until a successful tick, which sends one recovery email.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent
DEFAULT_HEALTH_PATH = ROOT / "logs" / "health.json"
ALERT_AFTER = 3
EXCERPT_LINES = 20
EXCERPT_MAX_CHARS = 2000

# Token-like values that must never appear in the health file or alarm emails.
# Pass 1 (specific forms) runs before pass 2 (key=value) so "Authorization: Bearer <tok>"
# does not get eaten as "Authorization: Bearer" and leave the token behind.
_TOKEN_RE = re.compile(
    r"(?:"
    r"ghp_[A-Za-z0-9_]{20,}"
    r"|gho_[A-Za-z0-9_]{20,}"
    r"|ghu_[A-Za-z0-9_]{20,}"
    r"|ghs_[A-Za-z0-9_]{20,}"
    r"|ghr_[A-Za-z0-9_]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|glpat-[A-Za-z0-9_\-]{20,}"
    r"|sk-[A-Za-z0-9_\-]{20,}"
    r"|xox[baprs]-[A-Za-z0-9\-]{20,}"
    r"|AKIA[A-Z0-9]{16}"
    r"|AIza[A-Za-z0-9_\-]{35}"
    r"|(?i:Bearer\s+[A-Za-z0-9._\-+/=]{12,})"
    r")"
)
_SECRET_ASSIGN_RE = re.compile(
    r"(?i:(?:password|secret|api[_-]?key|token|authorization)\s*[=:]\s*\S+)"
)

# Long opaque blobs (hex/base64-like). Skip pure letters or pure digits.
_BLOB_RE = re.compile(r"(?<![A-Za-z0-9+/=_\-])[A-Za-z0-9+/=_\-]{40,}(?![A-Za-z0-9+/=_\-])")


def redact(text: str) -> str:
    """Replace token-like substrings with [REDACTED]."""
    text = text or ""
    text = _TOKEN_RE.sub("[REDACTED]", text)
    text = _SECRET_ASSIGN_RE.sub("[REDACTED]", text)

    def _blob(m: re.Match[str]) -> str:
        s = m.group(0)
        if s.isalpha() or s.isdigit():
            return s
        return "[REDACTED]"

    return _BLOB_RE.sub(_blob, text)


def excerpt_from_text(text: str, lines: int = EXCERPT_LINES,
                      max_chars: int = EXCERPT_MAX_CHARS) -> str:
    tail = "\n".join((text or "").splitlines()[-lines:])
    tail = redact(tail).strip()
    if len(tail) > max_chars:
        tail = tail[:max_chars] + "…"
    return tail


def now_iso(now: datetime | None = None) -> str:
    return (now or datetime.now().astimezone()).isoformat(timespec="seconds")


def empty_health() -> dict[str, Any]:
    return {
        "last_tick_at": None,
        "last_success_at": None,
        "last_exit_code": None,
        "consecutive_failures": 0,
        "last_error_excerpt": "",
        "alerted": False,
    }


def load_health(path: Path) -> dict[str, Any]:
    out = empty_health()
    if not path.is_file():
        return out
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return out
    if not isinstance(data, dict):
        return out
    for k in out:
        if k in data:
            out[k] = data[k]
    try:
        out["consecutive_failures"] = int(out.get("consecutive_failures") or 0)
    except (TypeError, ValueError):
        out["consecutive_failures"] = 0
    out["alerted"] = bool(out.get("alerted"))
    if out.get("last_error_excerpt") is None:
        out["last_error_excerpt"] = ""
    else:
        out["last_error_excerpt"] = str(out["last_error_excerpt"])
    return out


def save_health(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = empty_health()
    payload.update({k: data[k] for k in payload if k in data})
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def email_status_ok(status: str | None) -> bool:
    return (status or "").startswith(("sent", "handed", "dry-run"))


def default_send_email(subject: str, body: str) -> str:
    """Reuse the overseer's human-review SMTP/sendmail path. Never logs passwords."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    import review  # local module; import only when actually sending
    hr = review.human_review_config(review.load_tiers())
    return review.send_human_review_email(hr, subject, body)


def _alert_body(n: int, exit_code: int, ts: str, excerpt: str, health_path: Path) -> str:
    ex = excerpt or "(no log excerpt)"
    return (
        f"The PR overseer failed {n} ticks in a row.\n"
        f"\n"
        f"Last exit code: {exit_code}\n"
        f"Last tick: {ts}\n"
        f"Health file: {health_path}\n"
        f"\n"
        f"Last log excerpt (redacted):\n"
        f"-----\n"
        f"{ex}\n"
        f"-----\n"
        f"\n"
        f"A lock-busy skip (flock not acquired) is not counted as a failure.\n"
        f"This alarm will not repeat until the overseer recovers.\n"
    )


def _recovered_body(ts: str, prev_failures: int, excerpt: str) -> str:
    ex = excerpt or "(no prior error excerpt)"
    return (
        f"The PR overseer recovered at {ts} after {prev_failures} consecutive "
        f"failed tick(s).\n"
        f"\n"
        f"It exited 0 on this tick. You will get another alarm if it fails "
        f"{ALERT_AFTER} ticks in a row again.\n"
        f"\n"
        f"Last error excerpt (redacted):\n"
        f"-----\n"
        f"{ex}\n"
        f"-----\n"
    )


def record_tick(
    exit_code: int,
    log_text: str = "",
    *,
    now: datetime | None = None,
    health_path: Path | None = None,
    send_email: Callable[[str, str], str] | None = None,
    dry_run: bool = False,
    no_email: bool = False,
    alert_after: int = ALERT_AFTER,
) -> dict[str, Any]:
    """Update the health file for one completed tick and maybe send an email.

    Returns a dict with keys health, action ('alert' | 'recovered' | None),
    email_status, subject, body.
    """
    path = Path(health_path or os.environ.get("OVERSEER_HEALTH_PATH") or DEFAULT_HEALTH_PATH)
    if os.environ.get("OVERSEER_HEALTH_DRY_RUN", "").strip() in {"1", "true", "yes"}:
        dry_run = True
    state = load_health(path)
    ts = now_iso(now)
    prev_failures = int(state.get("consecutive_failures") or 0)
    prev_alerted = bool(state.get("alerted"))
    prev_excerpt = state.get("last_error_excerpt") or ""
    exit_code = int(exit_code)

    state["last_tick_at"] = ts
    state["last_exit_code"] = exit_code
    action: str | None = None
    subject: str | None = None
    body: str | None = None
    email_status: str | None = None

    if exit_code == 0:
        state["last_success_at"] = ts
        state["consecutive_failures"] = 0
        if prev_alerted:
            action = "recovered"
            subject = "PR overseer recovered"
            body = _recovered_body(ts, prev_failures, prev_excerpt)
    else:
        excerpt = excerpt_from_text(log_text)
        state["last_error_excerpt"] = excerpt
        state["consecutive_failures"] = prev_failures + 1
        if state["consecutive_failures"] >= alert_after and not prev_alerted:
            action = "alert"
            subject = "PR overseer failing: {} ticks in a row".format(state["consecutive_failures"])
            body = _alert_body(state["consecutive_failures"], exit_code, ts, excerpt, path)

    if action and subject and body is not None and not no_email:
        if dry_run and send_email is None:
            email_status = "dry-run: would send {!r}: {}".format(action, subject)
        else:
            fn = send_email if send_email is not None else default_send_email
            try:
                email_status = fn(subject, body)
            except Exception as e:  # noqa: BLE001 — never raise into cron
                email_status = "failed ({}: {})".format(e.__class__.__name__, e)
        if action == "alert" and email_status_ok(email_status):
            state["alerted"] = True
        elif action == "recovered" and email_status_ok(email_status):
            state["alerted"] = False
        # If the send failed, leave alerted as it was so the next tick retries.
    elif action and no_email:
        email_status = "skipped (--no-email)"
        # Still flip alerted so tests can exercise the state machine without SMTP.
        state["alerted"] = action == "alert"

    save_health(path, state)
    return {
        "health": state,
        "action": action,
        "email_status": email_status,
        "subject": subject,
        "body": body,
    }


def _resolve_health_path(cli_path: str | None) -> Path:
    return Path(cli_path or os.environ.get("OVERSEER_HEALTH_PATH") or DEFAULT_HEALTH_PATH)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Record PR overseer cron-tick health and send failure/recovery alarms")
    parser.add_argument("--record", action="store_true",
                        help="Record one tick (requires --exit-code)")
    parser.add_argument("--exit-code", type=int, default=None,
                        help="Exit code of the overseer process for this tick")
    parser.add_argument("--log-file", default="",
                        help="Path to this tick's captured stdout/stderr")
    parser.add_argument("--health-path", default=None,
                        help="Override logs/health.json (or OVERSEER_HEALTH_PATH)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Update health but do not send email; print what would be sent")
    parser.add_argument("--no-email", action="store_true",
                        help="Update health and the alerted flag, but never send email")
    parser.add_argument("--show", action="store_true",
                        help="Print the current health file as JSON and exit")
    args = parser.parse_args(argv)

    path = _resolve_health_path(args.health_path)
    if args.show:
        print(json.dumps(load_health(path), indent=2, sort_keys=True))
        return 0
    if not args.record:
        parser.error("pass --record (with --exit-code) or --show")
    if args.exit_code is None:
        parser.error("--record requires --exit-code")

    log_text = ""
    if args.log_file:
        try:
            log_text = Path(args.log_file).read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            log_text = "(could not read log file {}: {})".format(args.log_file, e.__class__.__name__)

    result = record_tick(
        args.exit_code,
        log_text,
        health_path=path,
        dry_run=args.dry_run,
        no_email=args.no_email,
    )
    action = result["action"] or "none"
    status = result["email_status"] or "no email"
    print("health: action={} consecutive_failures={} alerted={} email={}".format(
        action,
        result["health"]["consecutive_failures"],
        result["health"]["alerted"],
        status,
    ))
    if args.dry_run and result["subject"]:
        print("subject: {}".format(result["subject"]))
        print("---- body ----")
        print(result["body"] or "")
    return 0


if __name__ == "__main__":
    sys.exit(main())
