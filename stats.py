#!/usr/bin/env python3
"""Weekly PR-overseer stats: reviews, verdicts, harnesses / models, durations, failovers, merges,
human-flagged PRs, and token / cost usage where the harness CLIs report it.

    python3 stats.py                 # last 7 days, plain text
    python3 stats.py --since 14d     # 12h, 7d, 2w, or an ISO date (2026-12-01)
    python3 stats.py --json          # same numbers as JSON

Sources (all read-only):
  logs/reviews.jsonl   one "attempt" line per harness invocation (harness, model, tier, verdict, exit,
                       duration, outcome, tokens / cost when reported) and one "disposition" line per PR acted
                       on (written by review.py since Dec 7, 2026; kept 90 days)
  reviews/<owner>__<repo>/PR-N.md, DEPENDABOT-PR-N.md, HUMAN-PR-N.json
                       headers of the latest review per PR; used for anything the jsonl does not cover
                       (older reviews), deduped against it by repo + PR + harness + timestamp
  logs/cron.log        per-tick lines: failed ticks, quota hits, harness failures, skips (7-day retention)
Token / cost fields are never estimated: a harness that does not report them shows "not reported".
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
DEDUPE_WINDOW_S = 600
REVIEW_MODES = ("review", "self_review")
FAIL_OUTCOMES = ("quota", "failed", "timeout", "empty", "failed_to_start")
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                "reasoning_tokens", "total_tokens")


# --- time helpers -------------------------------------------------------------------------------
def parse_ts(s: Any) -> datetime | None:
    """ISO-8601 (with Z or offset, any fractional digits) -> aware datetime; None if unparseable."""
    if not isinstance(s, str) or not s.strip():
        return None
    t = s.strip().replace("Z", "+00:00")
    t = re.sub(r"(\.\d{6})\d+", r"\1", t)
    try:
        d = datetime.fromisoformat(t)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def parse_since(text: str, now: datetime) -> datetime:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([hdw])\s*", text or "", re.I)
    if m:
        n = float(m.group(1))
        unit = m.group(2).lower()
        return now - timedelta(hours={"h": n, "d": n * 24, "w": n * 168}[unit])
    d = parse_ts(text)
    if d is None:
        raise ValueError("bad --since value %r (use 12h, 7d, 2w or an ISO date)" % text)
    return d


# --- loaders ------------------------------------------------------------------------------------
def load_usage(path: Path, since: datetime) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    attempts: list[dict[str, Any]] = []
    dispositions: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return attempts, dispositions
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not isinstance(r, dict):
            continue
        ts = parse_ts(r.get("ts"))
        if ts is None or ts < since:
            continue
        r["_ts"] = ts
        if r.get("kind") == "attempt":
            attempts.append(r)
        elif r.get("kind") == "disposition":
            dispositions.append(r)
    return attempts, dispositions


_HDR_RE = {
    "harness": re.compile(r"^- Harness:\s*(.+?)\s*$", re.M),
    "when": re.compile(r"^- When:\s*(\S+)\s*$", re.M),
    "verdict": re.compile(r"verdict=([A-Z_]+)"),
    "model": re.compile(r"[;\s]model=([^;\s]+)"),
    "tier": re.compile(r"[;\s]tier=(\w+)"),
    "dep_verdict": re.compile(r"^- Verdict:\s*(\w+)", re.M),
}


def _repo_from_dir(name: str) -> str:
    return name.replace("__", "/", 1)


def load_md_reviews(reviews_dir: Path, since: datetime) -> list[dict[str, Any]]:
    """Header data of PR-N.md / DEPENDABOT-PR-N.md files written inside the window."""
    out: list[dict[str, Any]] = []
    if not reviews_dir.is_dir():
        return out
    for d in sorted(reviews_dir.iterdir()):
        if not d.is_dir():
            continue
        repo = _repo_from_dir(d.name)
        for f in list(d.glob("PR-*.md")) + list(d.glob("DEPENDABOT-PR-*.md")):
            m = re.search(r"PR-(\d+)\.md$", f.name)
            if not m:
                continue
            try:
                head = f.read_text(encoding="utf-8", errors="replace")[:3000]
            except OSError:
                continue
            w = _HDR_RE["when"].search(head)
            when = parse_ts(w.group(1)) if w else None
            if when is None or when < since:
                continue
            h = _HDR_RE["harness"].search(head)
            harness = h.group(1) if h else None
            if harness and harness.startswith("("):
                harness = None
            rec: dict[str, Any] = {"repo": repo, "pr": int(m.group(1)), "_ts": when, "harness": harness,
                                   "mode": "dependabot" if f.name.startswith("DEPENDABOT") else "review",
                                   "source": "md"}
            if rec["mode"] == "dependabot":
                v = _HDR_RE["dep_verdict"].search(head)
                rec["verdict"] = v.group(1).upper() if v else None
                rec["model"] = None
                rec["tier"] = None
            else:
                v = _HDR_RE["verdict"].search(head)
                mo = _HDR_RE["model"].search(head)
                t = _HDR_RE["tier"].search(head)
                rec["verdict"] = v.group(1) if v else None
                rec["model"] = mo.group(1) if mo else None
                rec["tier"] = t.group(1) if t else None
            out.append(rec)
    return out


def load_human(reviews_dir: Path, since: datetime) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not reviews_dir.is_dir():
        return out
    for f in sorted(reviews_dir.glob("*/HUMAN-PR-*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        at = parse_ts(d.get("at")) if isinstance(d, dict) else None
        if at is None or at < since:
            continue
        reasons = d.get("reasons") or []
        out.append({"repo": d.get("repo"), "pr": d.get("number"), "url": d.get("url"),
                    "verdict": d.get("verdict"), "reviewer": d.get("reviewer"),
                    "reason": (reasons[0] if reasons else ""), "at": at.isoformat()})
    return out


_LOG_TS = re.compile(r"^(\d{4}-\d{2}-\d{2}T\S+)\s")
_SUMMARY_RE = re.compile(r"^\s+https://github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)\s+(\S+?):\s+(.*)$")


def load_cron(path: Path, since: datetime) -> dict[str, Any]:
    c: dict[str, Any] = {"available": False, "first_ts": None, "ticks": 0, "failed_ticks": 0,
                         "quota_hits": Counter(), "harness_failures": Counter(), "timeouts": Counter(),
                         "no_harness_result": 0, "skips": Counter(), "summaries": []}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return c
    c["available"] = True
    for line in lines:
        m = _LOG_TS.match(line)
        if not m:
            continue
        ts = parse_ts(m.group(1))
        if ts is None:
            continue
        if c["first_ts"] is None:
            c["first_ts"] = ts
        if ts < since:
            continue
        body = line[m.end():]
        if "===== run end" in body:
            c["ticks"] += 1
            if not re.search(r"\(exit 0\)", body):
                c["failed_ticks"] += 1
            continue
        q = re.search(r"quota-like failure on (\w+)", body)
        if q:
            c["quota_hits"][q.group(1)] += 1
            continue
        f = re.search(r"! (\w+) failed \(exit", body)
        if f:
            c["harness_failures"][f.group(1)] += 1
            continue
        t = re.search(r"! (\w+) timed out", body)
        if t:
            c["timeouts"][t.group(1)] += 1
            continue
        if "no harness result" in body:
            c["no_harness_result"] += 1
            continue
        if re.match(r"\s+skip PR", body):
            if "already has your" in body:
                c["skips"]["already reviewed"] += 1
            elif "withheld" in body:
                c["skips"]["withheld for human review"] += 1
            elif "latest is REQUEST_CHANGES" in body:
                c["skips"]["awaiting fix / re-review"] += 1
            else:
                c["skips"]["other"] += 1
            continue
        s = _SUMMARY_RE.match(body)
        if s:
            c["summaries"].append({"_ts": ts, "repo": s.group(1), "pr": int(s.group(2)),
                                   "mode": s.group(3), "result": s.group(4),
                                   "merged": bool(re.search(r"(?:^|;\s*)merged\s*(?:;|$)", s.group(4)))})
    return c


# --- aggregation --------------------------------------------------------------------------------
def _avg(xs: list[float]) -> float | None:
    return round(sum(xs) / len(xs), 1) if xs else None


def build_reviews(attempts: list[dict[str, Any]], md: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Completed reviews: successful review-mode attempts, plus PR-N.md headers with no matching attempt."""
    reviews = [dict(a, source="log") for a in attempts
               if a.get("mode") in REVIEW_MODES and a.get("outcome") == "ok"]
    for r in md:
        if r["mode"] != "review":
            continue
        dup = any(a["repo"] == r["repo"] and a.get("pr") == r["pr"] and a.get("harness") == r["harness"]
                  and abs((a["_ts"] - r["_ts"]).total_seconds()) <= DEDUPE_WINDOW_S for a in reviews)
        if not dup:
            reviews.append(r)
    return reviews


def build_dependabot(attempts: list[dict[str, Any]], md: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Dependabot triages: one per (repo, PR) triage run; md headers cover runs that predate the log."""
    runs = [dict(a, source="log") for a in attempts if a.get("mode") == "dependabot" and a.get("outcome") == "ok"]
    for r in md:
        if r["mode"] != "dependabot":
            continue
        dup = any(a["repo"] == r["repo"] and a.get("pr") == r["pr"]
                  and abs((a["_ts"] - r["_ts"]).total_seconds()) <= DEDUPE_WINDOW_S for a in runs)
        if not dup:
            runs.append(r)
    return runs


def sum_tokens(rows: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {"attempts": len(rows), "attempts_reporting": 0, "cost_usd": None}
    for k in TOKEN_FIELDS:
        out[k] = None
    for r in rows:
        got = False
        for k in TOKEN_FIELDS:
            v = r.get(k)
            if isinstance(v, (int, float)):
                out[k] = (out[k] or 0) + v
                got = True
        c = r.get("cost_usd")
        if isinstance(c, (int, float)):
            out["cost_usd"] = (out["cost_usd"] or 0.0) + c
            got = True
        if got:
            out["attempts_reporting"] += 1
    if out["cost_usd"] is not None:
        out["cost_usd"] = round(out["cost_usd"], 4)
    return out


def compute(now: datetime, since: datetime, root: Path = ROOT) -> dict[str, Any]:
    usage_path = root / "logs" / "reviews.jsonl"
    attempts, dispositions = load_usage(usage_path, since)
    md = load_md_reviews(root / "reviews", since)
    cron = load_cron(root / "logs" / "cron.log", since)
    human = load_human(root / "reviews", since)

    reviews = build_reviews(attempts, md)
    dep = build_dependabot(attempts, md)

    # dispositions: log lines, plus cron.log "Run summary" lines older than the first log disposition
    first_disp = min((d["_ts"] for d in dispositions), default=None)
    disp = list(dispositions)
    for s in cron["summaries"]:
        if first_disp is None or s["_ts"] < first_disp:
            disp.append(dict(s, source="cron.log"))
    merged = sorted({(d["repo"], d["pr"]) for d in disp if d.get("merged")})

    by_repo = Counter(r["repo"] for r in reviews)
    verdicts = Counter((r.get("verdict") or "unknown") for r in reviews)
    tiers = Counter((r.get("tier") or "unknown") for r in reviews)
    modes = Counter(r.get("mode") for r in reviews)

    hm: dict[str, dict[str, Any]] = {}
    for r in reviews:
        key = "%s / %s" % (r.get("harness") or "?", r.get("model") or "?")
        e = hm.setdefault(key, {"reviews": 0, "durations": []})
        e["reviews"] += 1
        if isinstance(r.get("duration_s"), (int, float)):
            e["durations"].append(float(r["duration_s"]))
    by_harness_model = {k: {"reviews": v["reviews"], "avg_duration_s": _avg(v["durations"]),
                            "max_duration_s": (max(v["durations"]) if v["durations"] else None)}
                        for k, v in sorted(hm.items(), key=lambda kv: -kv[1]["reviews"])}
    by_harness = Counter((r.get("harness") or "?") for r in reviews)

    # failures / failovers (log is exact; cron.log fills in when the window predates the log)
    rev_attempts = [a for a in attempts if a.get("mode") in REVIEW_MODES + ("fix", "dependabot")]
    fails: dict[str, Counter] = defaultdict(Counter)
    for a in rev_attempts:
        if a.get("outcome") in FAIL_OUTCOMES:
            fails[a.get("harness") or "?"][a["outcome"]] += 1
    failover_prs = len({(a["repo"], a.get("pr")) for a in rev_attempts if a.get("outcome") in FAIL_OUTCOMES})

    # tokens
    by_h_attempts: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for a in attempts:
        by_h_attempts[a.get("harness") or "?"].append(a)
    tokens = {h: sum_tokens(rows) for h, rows in sorted(by_h_attempts.items())}
    by_mode_attempts = Counter(a.get("mode") for a in attempts)

    fix_runs = [a for a in attempts if a.get("mode") == "fix"]
    return {
        "window": {"since": since.isoformat(), "until": now.isoformat()},
        "sources": {"usage_log": str(usage_path), "usage_log_attempts": len(attempts),
                    "usage_log_dispositions": len(dispositions), "md_headers": len(md),
                    "cron_log_available": cron["available"],
                    "cron_log_first_ts": cron["first_ts"].isoformat() if cron["first_ts"] else None},
        "reviews": {"total": len(reviews), "by_mode": dict(modes), "by_repo": dict(by_repo.most_common()),
                    "verdicts": dict(verdicts), "tiers": dict(tiers),
                    "by_harness": dict(by_harness.most_common()), "by_harness_model": by_harness_model},
        "dependabot_triages": {"total": len(dep), "verdicts": dict(Counter((r.get("verdict") or "unknown") for r in dep))},
        "fix_attempts": {"total": len(fix_runs), "ok": sum(1 for a in fix_runs if a.get("outcome") == "ok"),
                         "statuses": dict(Counter(a.get("verdict") or "unknown" for a in fix_runs if a.get("outcome") == "ok"))},
        "failures": {"by_harness": {h: dict(c) for h, c in sorted(fails.items())},
                     "prs_with_failover": failover_prs},
        "merges": {"merged": [{"repo": r, "pr": p} for r, p in merged], "count": len(merged),
                   "dispositions": len(disp)},
        "human_flagged": human,
        "tokens": tokens,
        "attempts_by_mode": dict(by_mode_attempts),
        "cron": {"available": cron["available"], "ticks": cron["ticks"], "failed_ticks": cron["failed_ticks"],
                 "quota_hits": dict(cron["quota_hits"]), "harness_failures": dict(cron["harness_failures"]),
                 "timeouts": dict(cron["timeouts"]), "deferred_no_harness_result": cron["no_harness_result"],
                 "skips": dict(cron["skips"]), "skips_total": sum(cron["skips"].values())},
    }


# --- text report --------------------------------------------------------------------------------
def _fmt_n(n: Any) -> str:
    return "not reported" if n is None else "{:,}".format(int(n))


def _local(s: str) -> str:
    d = parse_ts(s)
    return d.astimezone().strftime("%Y-%m-%d %H:%M %Z") if d else s


def _kv(counter: dict[str, Any], sep: str = ", ") -> str:
    return sep.join("%s %s" % (k, v) for k, v in counter.items()) or "none"


def render(s: dict[str, Any]) -> str:
    L: list[str] = []
    w = s["window"]
    L.append("PR overseer stats: %s to %s" % (_local(w["since"]), _local(w["until"])))
    src = s["sources"]
    L.append("Data: %d harness attempts + %d dispositions in logs/reviews.jsonl; %d review headers; cron.log %s"
             % (src["usage_log_attempts"], src["usage_log_dispositions"], src["md_headers"],
                "present" if src["cron_log_available"] else "missing"))
    if src["usage_log_attempts"] == 0:
        L.append("Note: logs/reviews.jsonl has nothing in this window; review counts come from PR-N.md headers "
                 "(latest review per PR only) and durations / tokens are unavailable.")
    first = src.get("cron_log_first_ts")
    if first and parse_ts(first) and parse_ts(first) > parse_ts(w["since"]) + timedelta(hours=1):
        L.append("Note: cron.log only goes back to %s (7-day retention)." % _local(first))
    L.append("")
    r = s["reviews"]
    L.append("REVIEWS: %d total (%s)" % (r["total"], _kv(r["by_mode"])))
    if r["by_repo"]:
        L.append("  by repo:")
        for k, v in r["by_repo"].items():
            L.append("    %-45s %d" % (k, v))
    L.append("  verdicts: %s" % _kv(r["verdicts"]))
    L.append("  tier mix: %s" % _kv(r["tiers"]))
    if r["by_harness_model"]:
        L.append("  by harness / model:")
        for k, v in r["by_harness_model"].items():
            dur = "avg %ss, max %ss" % (v["avg_duration_s"], v["max_duration_s"]) if v["avg_duration_s"] is not None else "duration n/a"
            L.append("    %-42s %3d reviews  %s" % (k, v["reviews"], dur))
    d = s["dependabot_triages"]
    L.append("")
    L.append("DEPENDABOT triage: %d (%s)" % (d["total"], _kv(d["verdicts"])))
    f = s["fix_attempts"]
    L.append("FIX attempts (address feedback): %d, %d completed (%s)" % (f["total"], f["ok"], _kv(f["statuses"])))
    L.append("")
    fl = s["failures"]
    L.append("FAILOVERS / FAILURES (reviews.jsonl): %d PR(s) had at least one failed harness attempt" % fl["prs_with_failover"])
    for h, c in fl["by_harness"].items():
        L.append("    %-12s %s" % (h, _kv(c)))
    c = s["cron"]
    if c["available"]:
        L.append("cron.log: %d ticks, %d failed; quota hits: %s; harness failures: %s; timeouts: %s; "
                 "deferred with no harness result: %d" % (c["ticks"], c["failed_ticks"], _kv(c["quota_hits"]),
                                                          _kv(c["harness_failures"]), _kv(c["timeouts"]),
                                                          c["deferred_no_harness_result"]))
        L.append("cron.log skips: %d (%s)" % (c["skips_total"], _kv(c["skips"])))
    L.append("")
    m = s["merges"]
    L.append("MERGES: %d" % m["count"])
    for x in m["merged"]:
        L.append("    %s#%s" % (x["repo"], x["pr"]))
    L.append("NEEDS HUMAN (flagged for review): %d" % len(s["human_flagged"]))
    for h in s["human_flagged"][:25]:
        L.append("    %s#%s %s: %s" % (h["repo"], h["pr"], h.get("verdict") or "", (h.get("reason") or "")[:90]))
    if len(s["human_flagged"]) > 25:
        L.append("    ... and %d more (--json lists all)" % (len(s["human_flagged"]) - 25))
    L.append("")
    L.append("TOKENS / COST by harness (all attempts: reviews, fixes, dependabot, classifier):")
    for h, t in s["tokens"].items():
        if t["attempts_reporting"] == 0:
            L.append("    %-12s %3d attempts  tokens: not reported  cost: not reported" % (h, t["attempts"]))
            continue
        cost = "not reported" if t["cost_usd"] is None else "$%.2f" % t["cost_usd"]
        L.append("    %-12s %3d attempts (%d reporting)  in %s  out %s  cache-read %s  cache-write %s  reasoning %s  cost %s"
                 % (h, t["attempts"], t["attempts_reporting"], _fmt_n(t["input_tokens"]), _fmt_n(t["output_tokens"]),
                    _fmt_n(t["cache_read_tokens"]), _fmt_n(t["cache_write_tokens"]),
                    _fmt_n(t["reasoning_tokens"]), cost))
    if not s["tokens"]:
        L.append("    (no harness attempts logged yet)")
    return "\n".join(L)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Weekly PR-overseer review stats.")
    ap.add_argument("--since", default="7d", help="window: 12h, 7d, 2w or an ISO date (default 7d)")
    ap.add_argument("--json", action="store_true", help="emit JSON instead of text")
    ap.add_argument("--root", default=str(ROOT), help="overseer directory (default: this script's)")
    args = ap.parse_args(argv)
    now = datetime.now(timezone.utc)
    try:
        since = parse_since(args.since, now)
    except ValueError as e:
        print("stats.py: %s" % e, file=sys.stderr)
        return 2
    stats = compute(now, since, Path(args.root))
    if args.json:
        print(json.dumps(stats, indent=2, default=str))
    else:
        print(render(stats))
    return 0


if __name__ == "__main__":
    sys.exit(main())
