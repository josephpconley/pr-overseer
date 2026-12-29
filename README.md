# PR overseer — everything lives here: `~/workspace/ai/pr-overseer`

| What | Where |
|---|---|
| Script | `~/workspace/ai/pr-overseer/review.py` (also on PATH as `pr-overseer-review` → `~/bin/pr-overseer-review` symlink) |
| Repos to watch | `~/workspace/ai/pr-overseer/repos.json` |
| Harness priority/cooldowns | `~/workspace/ai/pr-overseer/harnesses.json` |
| Model tiers + classifier gate | `~/workspace/ai/pr-overseer/tiers.json` (see "Model tiers" below) |
| Stub AGENTS/CLAUDE/GEMINI/REVIEW.md | `~/workspace/ai/pr-overseer/stubs/` (written into throwaway PR worktrees only) |
| Review mirrors | `~/workspace/ai/pr-overseer/reviews/<owner>__<repo>/PR-<N>.md` (Dependabot triage: `DEPENDABOT-PR-<N>.md`) |
| Logs | `~/workspace/ai/pr-overseer/logs/` — cron output in `logs/cron.log`; tick health in `logs/health.json`; per-run logs via `--log logs/<name>.log` |
| Usage log + weekly stats | `logs/reviews.jsonl` (one line per harness attempt, written by `review.py`) and `stats.py` (see "Usage log and weekly stats" below) |
| Cron | `crontab -e` (review loop every 10 min 5am–11pm in up to 2 parallel slots, see "Scheduling, locks and timeouts"; comment trigger every 2 min, see "Comment trigger") |
| Weekly test-suite refactor | `testrefactor.py` via `pr-overseer-review --test-refactor` (cron Sunday 9pm `test-refactor-run.sh`, log `logs/test-refactor.log`; see "Weekly test-suite review" below) |

Run: `pr-overseer-review` (or `cd ~/workspace/ai/pr-overseer && ./review.py`); `--dry-run` to list only. Dependabot: `pr-overseer-review --dependabot` (dry-run unless `--live`).
PR worktrees are temporary, under each clone's sibling `.reviews-wt/<clone>/`.

---

# Local PR overseer

Reviews open PRs across repos listed in `repos.json`: in `review` mode **only PRs where you are a requested reviewer** (`review-requested:@me`); in `self_review` mode **all open non-draft PRs authored by `github_login`** (no review request needed) **plus PRs that request your review**. Dependabot PRs are skipped here; they get a separate daily `--dependabot` triage (see below).
Uses Muse → Cursor Agent → Antigravity (`agy`, Google's Gemini agent CLI) → Claude Code (order comes from `harnesses.json`), with
cooldown + failover on quota-like errors.

**Models now come from `tiers.json` per PR tier (see "Model tiers" below).** Fallback pins when a tier has no entry / tiers.json is missing: Muse → `muse-wonder-1.0` (`MUSE_REVIEW_MODEL`), Antigravity → `gemini-4-hydrogen-medium` (`ANTIGRAVITY_MODEL`, Gemini 4 Hydrogen, pinned Nov 13, 2026). Cursor → `grok-4.7-high`, Claude → `claude-opus-5-5` (`_FALLBACK_MODELS`).

**Antigravity flags** (prompt must be the argument right after `-p`, stdin is ignored, so a prompt-file pointer is used like Muse):
- review: `agy -p <pointer> --model gemini-4-hydrogen-medium --mode plan --sandbox --settings <session-only JSON> --print-timeout <harness timeout − 30s> --output-format text`. The session-only settings allow only read-only git/text inspection commands (`_AGY_READONLY_CMDS`: `git diff/log/show/status/grep/blame/ls-files/rev-parse/cat-file/merge-base/rev-list/ls-tree/merge-tree/for-each-ref/…`, `cat`, `head`, `tail`, `ls`, `grep`, `rg`, `wc`, `find`, `sed -n`, `tree`, `file`, `stat`, `diff`, `cut`, `tr`, `jq`, `sort`, `uniq`, `nl`, etc.) and deny `write_file(*)` and `edit_file(*)`; no `--dangerously-skip-permissions`, so anything else is auto-denied in headless mode. Don't add `--disable-slash-commands` (agy then ignores `--mode`).
- fix: same but `--mode accept-edits` (file edits auto-approved; tests/builds/other commands denied).
- agy exits 0 with empty stdout when a denied tool kills the turn (`jetski: no output produced …`); `_agy_normalize()` turns that (and any permission-denial abort) into exit 1 + empty stdout so the chain cleanly fails over to the next harness (the fix runner also resets the throwaway worktree first). When `gh pr diff` fails on oversized PRs (>20k lines), `fetch_pr_diff()` falls back to a local `git diff --stat` + `git diff <base>...HEAD` inside the worktree so harnesses receive the diff directly.

- Writes `<clone>/.reviews/PR-<N>.md` and mirrors under `reviews/`.
- Then posts that review on GitHub from the harness `VERDICT` line:
  **APPROVE** (with feedback body) if no blockers, or **REQUEST_CHANGES** if any blockers.
- Merging is per repo via `review_mode` in `repos.json` (see below). Default is never merge.
- Writes missing `AGENTS.md` / `CLAUDE.md` / `GEMINI.md` / `REVIEW.md` stubs into the **throwaway PR worktree only**
  (review, fix and Dependabot paths); the live main clone is never touched (changed Nov 13, 2026). Rules:
  - no guide at all → stub `AGENTS.md`, `CLAUDE.md` (`@AGENTS.md`), `GEMINI.md` (`@AGENTS.md`);
  - real `CLAUDE.md` but no `AGENTS.md` → **no** stub `AGENTS.md` (Muse reads `AGENTS.md` first and only falls back
    to `CLAUDE.md` when it's absent, so a stub would hide the real guide); `GEMINI.md` becomes a `@CLAUDE.md` shim for agy;
  - `AGENTS.md` present → only missing `CLAUDE.md` / `GEMINI.md` pointers are added; `REVIEW.md` stub whenever missing.
  - The fix path stages with `git add -A` plus `:(exclude,top)<stub>` pathspecs for every stub it created, then unstages
    any that slipped through, so stubs never reach a fix commit. The agy fix-failover `git clean` keeps them too.
- Prompt context (`read_context`): root `AGENTS.md`, `REVIEW.md`, `CLAUDE.md`, `GEMINI.md` (deduped, so a
  `CLAUDE.md → AGENTS.md` symlink is read once), plus the nearest nested `AGENTS.md` / `CLAUDE.md` above each file in
  the PR diff (monorepo packages). Pure `@AGENTS.md` pointers, overseer stubs and symlinks escaping the worktree are
  skipped; nested guides are capped at 8 files / 24k chars total.
- Checks out each PR head into `../.reviews-wt/<clone>/PR-<N>` (explicit `git worktree add`),
  runs the harness read-only there (no Claude/Cursor/Muse/Antigravity `-w` flags), then removes the worktree.

## Usage

```bash
# List matching PRs only
pr-overseer-review --dry-run

# Review all matching review-requested PRs
pr-overseer-review

# One repo / one PR
pr-overseer-review --repo your-org/your-repo --pr 300

# One specific PR by URL, whatever its state (see "Review one specific PR by URL")
pr-overseer-review https://github.com/your-org/your-repo/pull/300
```

Edit `repos.json`, `harnesses.json`, and `tiers.json` anytime.

## Config files (gitignored)

`repos.json`, `harnesses.json`, `tiers.json`, and `review-prompt.md` are not committed, so the local repo list, GitHub login, custom review prompt, and harness cooldowns never enter git history. Copy the examples to the repo root (drop the `.example` suffix) and edit them:

```bash
cp examples/repos.example.json repos.json
cp examples/harnesses.example.json harnesses.json
cp examples/tiers.example.json tiers.json
cp examples/review-prompt.example.md review-prompt.md   # optional; defaults to the same built-in prompt
```

### Custom review prompt (`repos.json` → `review_prompt` / `review_prompt_file`)

By default, `build_prompt()` uses `DEFAULT_REVIEW_PROMPT` (identical to `examples/review-prompt.example.md`). You can customize it globally at the top level of `repos.json` or per repo inside `repos[]`:

- `"review_prompt_file"`: path to a Markdown/text template (e.g. `"review-prompt.md"`; `~` expanded, relative paths resolved next to `repos.json`).
- `"review_prompt"`: inline template string (if both are set at the same level, `review_prompt` wins).
- Precedence: per-repo → top-level `repos.json` → built-in `DEFAULT_REVIEW_PROMPT`. A per-repo `"review_prompt": false` opts that repo back into the built-in default. If a configured file is missing or empty, the overseer logs a warning and falls back to the built-in default.
- **3-way verdicts**: Overseer parses `Verdict: approve`, `Verdict: request changes` (or `REQUEST_CHANGES`), and `Verdict: comment` (case-insensitive). `COMMENT` posts a GitHub `COMMENT` review (never approves, sets `overseer: needs human` when labels are on).
- **Rich PR context & placeholders**: Supported placeholders are `{repo}`, `{number}`, `{title}`, `{url}`, `{branch}`, `{draft}`, `{head_sha}`, `{cite_files_rule}`, `{context}`, `{diff}`, `{body}`, `{changed_files}`, `{commits}`, `{previous_review}`, `{ci_status}`. Unknown `{...}` braces are left untouched, and values are substituted in a single pass. If a custom prompt omits placeholders (e.g. a pasted Markdown instruction file), Overseer automatically prepends a read-only/no-`gh` runtime note and appends PR metadata, CI checks, PR description, full `git diff --name-status` (including renames/deletes), commits, prior overseer review + subsequent comments (for re-reviews), `{context}`, and `{diff}`.
- **Companion booleans** (top-level or per-repo in `repos.json`, default `false`):
  - `"context_from_base": true` — loads root and app-level `AGENTS.md`/`CLAUDE.md` from `origin/<base>` instead of the PR head so PR edits cannot alter review rules (and notes any modified guide files).
  - `"keep_verdict_line": true` — keeps the `Verdict:` line in the posted GitHub body and uses a hidden HTML marker (`<!-- overseer-self-review: verdict=... -->`) on own-PR comments so line 1 is preserved verbatim.
  - `"rereview_on_comment": true` — automatically re-reviews when new commits land after a `COMMENT` review (not only after `REQUEST_CHANGES`).
- **Per-repo tier rules & custom classifier prompt** (keeps `everyday` vs `deep` active):
  - Per-repo `deep_globs`, `everyday_globs`, `deep_labels`, `everyday_labels` in `repos.json` extend `tiers.json`'s `rules` lists for that repo (leading `/` anchors a pattern to the repo root, e.g. `"/AGENTS.md"`, `"/history/**"`). `tier_rules` overrides keys in `rules` directly.
  - Custom classifier prompt: `tiers.json` → `classifier.prompt` / `classifier.prompt_file` or per-repo `repos.json` → `classifier_prompt` / `classifier_prompt_file` (automatically hashed into `TIER-PR-N.json` cache fingerprints).

## Model tiers + classifier gate (`tiers.json`, added 2026-11-13)
Every PR the overseer is about to review (after the Dependabot skip, the already-reviewed skip, the no-harness
pre-check and the CI-pending defer) gets a tier, and each harness then runs with that tier's `--model`:

| Harness | everyday | deep |
|---|---|---|
| muse | `muse-spark-1.3` | `muse-wonder-1.0` |
| antigravity | `gemini-4-hydrogen-medium` | `gemini-4-neon-medium` |
| cursor | `grok-4.7-high` | `grok-4.7-high` |
| claude | `claude-sonnet-5-5` | `claude-opus-5-5` |

(All ids smoke-tested 2026-11-13 in the same read-only mode the review runner uses. `muse-ember-1.0` still fails
`--disable-write` runs, so it is not in a tier.) Harness order/failover/cooldowns are unchanged; only the model differs.

**Reasoning level (2026-11-18): everything runs at `high`** (not xhigh/max) **except Antigravity, which runs at `medium` (2026-11-24)**, including the classifier, fix passes, test-refactor and
Dependabot triage (they reuse these runners):

| Harness | How the level is set |
|---|---|
| muse | `--reasoning-effort high` on every `muse exec` (`MUSE_EFFORT`; Muse's default is already high) |
| antigravity | `-medium` model ids (`gemini-4-hydrogen-medium`, `gemini-4-neon-medium`), classifier included |
| cursor | `-high` model id (`grok-4.7-high`) |
| claude | `--effort high` on every `claude -p` (`CLAUDE_EFFORT`); ids stay `claude-sonnet-5-5` / `claude-opus-5-5` |

How the tier is picked (first match wins):
1. **Per-repo override**: `"tier": "everyday"|"deep"` on a `repos.json` entry (none set today).
2. **Deterministic rules** (`tiers.json` → `rules`): deep labels (`security`, `breaking`, …); any file matching
   `deep_globs` (auth/permissions/secrets, `.github/workflows`, infra/terraform/k8s/helm,
   Dockerfiles, schema/prisma/models.py, payment/billing/stripe/invoice); a dependency-manifest **major** version bump
   (package.json, pyproject, requirements, Cargo, go.mod, Gemfile); ≥ 800 changed lines or ≥ 30 files → **deep**.
   Otherwise everyday labels, docs/config-only files (`everyday_globs`, ≤ 600 lines) or a small diff
   (≤ 40 lines and ≤ 3 files) → **everyday**.
   **Migrations are tier 1** (since 2026-11-13, "migrations are safer"): migration/alembic/migrate paths, `*.sql`
   and the `migration` label are *not* deep rules. A migration PR goes through the normal flow: everyday if
   small, otherwise the classifier, whose prompt says a routine migration alone is not a reason for deep (it can
   still pick deep for a clearly destructive one, e.g. dropping data live code still reads). Schema files
   (`**/schema*`, `*.prisma`, `models.py`) are still deep.
3. **Classifier model** for everything in between: `agy` read-only (`--mode plan --sandbox`, same read-only settings
   as reviews) with `gemini-4-hydrogen-medium`, in a throwaway empty dir, given title, body, labels, file list with +/-
   and the first 12k chars of the diff. It must answer `TIER: everyday|deep` + `REASON: …`.
   *Potential drop-in:* an open-source `qwen3-coder` model (e.g., via local Ollama or an OpenAI-compatible endpoint)
   fits well here — the classifier requires no tool calls, runs on bounded inline context (≤12k diff / ≤2k body),
   returns a strict two-line `TIER:` / `REASON:` response, and fails closed to `deep` on any error without spending
   `agy` quota.
4. **Any failure** (timeout, quota — which also cools agy down —, agy cooling down, unparseable answer, PR stats
   unreadable) → `default_tier_on_failure` = **deep**. A classifier problem never weakens a review.

Rules/LLM results are cached per head SHA in `reviews/<owner>__<repo>/TIER-PR-<N>.json`, so the auto-fix of a PR
and retries of the same head reuse the tier (no second classifier call); new commits re-classify. Fallbacks aren't
cached. Each entry stores a `rules_fp` fingerprint of the rules, classifier model and prompt version
(`CLASSIFIER_PROMPT_VERSION`). A mismatch, or a pre-fingerprint entry, re-classifies, so rule edits apply to PRs
already classified. Fixes use the same tier's models. Dependabot triage uses `dependabot_tier` (everyday) with no classifier call.
`--dry-run` shows the rules result only (`tier (dry-run): …`, or `llm-pending` when it would ask the classifier).

Log line per reviewed PR (no leading `!`, so idle cron ticks stay quiet):
`    tier=deep source=rules reason=.github/workflows/deploy.yml matches .github/workflows/**`, then
`    harness: muse model=muse-wonder-1.0 …`. The review artifact header records `model=` and `tier=`; the posted
GitHub review/comment body is unchanged (there was no attribution footer to extend).

Turn off: `"enabled": false` in tiers.json (pre-tiers pins), or `classifier.enabled: false` (rules, then
`default_tier`). Missing/invalid tiers.json → `warning:` line and pre-tiers behavior. Tests: `python3 test_tiers.py`.

## Needs-human-review ping (`tiers.json` → `human_review`, added 2026-11-13)

For deep PRs that are **really risky or really large**, the normal frontier (deep-tier) review still runs and
is saved locally. What gets posted to GitHub depends on authorship:

- **PRs not authored by `github_login`** (added 2026-11-25): **no review is posted to GitHub** (neither `APPROVE`,
  soft approval, nor `REQUEST_CHANGES`, and no opt-in `human_review` comment/label ping). Instead, the
  needs-human-review email includes the **full review** so you can review manually and handle messaging directly.
  The local `HUMAN-PR-<N>.json` record (`"review_withheld": true`) causes subsequent cron ticks to skip the PR
  quietly (`--force` or a PR URL still re-runs and emails the fresh full review without posting to GitHub).
- **PRs authored by `github_login`**: the review is posted as usual (with a soft-approval note on `APPROVE`,
  and `hold_merge` in `self_review` repos).

In addition, the overseer pings you through `human_review.channels` (default `["email"]`, email-only since
2026-11-13):

- `"email"` (default): emails `email_to` the rule that fired, author, size, verdict, PR link, and the **full review**.
  When the merge is held, the subject starts `[overseer] Merge held, needs human review:` and the body gives the
  release command. When a non-own review is withheld, the subject starts `[overseer] Review not posted, needs human review:`.
- `"label"` (opt-in, skipped for withheld non-own reviews): adds the `needs-human-review` label (created if missing; added via the REST labels API,
  because `gh pr edit` fails on the Projects-classic GraphQL deprecation).
- `"comment"` (opt-in, skipped for withheld non-own reviews): one PR comment starting `**Overseer: needs human review**` that @mentions `mention`.

Labels and comments already on GitHub from earlier runs are left alone.

**Trigger:** tier is `deep` **and** at least one of `human_review.rules` fires (evaluated independently of
the tier rules' first-hit order):

| rule | fires when |
|---|---|
| `labels` | a PR label in `human_review.labels` (default `security`, `breaking`, `breaking-change`; not `deep-review` or `migration`) |
| `globs` | any file matches `rules.deep_globs` (auth/secrets/crypto/permissions, `.github/workflows`, infra/terraform/k8s/helm/Dockerfile/docker-compose, schema/prisma/`models.py`, payment/billing/stripe/invoice); override with `human_review.globs` |
| `major_bump` | a dependency manifest major-version bump |
| `size` | `>= min_lines` (1500) changed lines **or** `>= min_files` (50) files |

Migrations alone never flag (no migration path, `*.sql` or `migration` label trigger since 2026-11-13). A
migration PR still flags if it also hits another trigger, e.g. it is very large.

Never flagged: deep from the LLM classifier or a classifier failure, the 800-line / 30-file deep rule alone,
`everyday` PRs (incl. a repos.json `tier: everyday` override), Dependabot, the address-feedback fix path, and
`--dry-run` (it prints `human-review (dry-run): WOULD FLAG → …` / `no (…)` and touches nothing).

**Dedup:** skipped if `reviews/<owner>__<repo>/HUMAN-PR-<N>.json` exists. An existing `needs-human-review`
label or a prior marker comment by `github_login` (from the label/comment era) also counts as already flagged:
a record is written, no new ping. The record stores what happened (`label`/`comment`: `off (channels)` by
default; `email`: `sent …` / `skipped …` / `failed …`; `merge_held`). The marker prefix is deliberately not
`**Overseer self-review`, so the already-reviewed gate and the self_review verdict parser ignore it.

**Failures never block the review:** ping errors are logged (`! human-review email: failed …`) and the
review/merge flow continues. If the GitHub already-flagged check fails, the email is still sent (the local
record prevents a repeat); with the opt-in comment channel the comment is skipped to avoid a duplicate.

**Email** is a pluggable step chosen by `human_review.email_transport`. Empty `email_to` → logs `skipped`
and no-ops. Every outcome (`sent …` / `skipped (…)` / `failed (…)`) is logged and recorded in the HUMAN record,
and it never blocks the review.

- `"smtp"` (jc-system76 default since 2026-11-13): built-in `smtplib` sender. Connects to `smtp_host:smtp_port`
  (default `smtp.gmail.com:587`) with STARTTLS and logs in as `smtp_user` (default `email_to`). The password is
  read **at send time** from `password_file` (default `~/.config/pr-overseer/gmail-app-password`). The file is
  refused (logged, email skipped) unless it is owned by you with mode `600` or tighter. All whitespace is
  stripped, so Google's `abcd efgh ijkl mnop` grouping is fine. The password is never logged or printed. For
  Gmail, use an app password (https://myaccount.google.com/apppasswords; needs 2-Step Verification), not your
  account password.
- `"sendmail"`: an RFC 822 message is piped to `email_command` (default `["/usr/sbin/sendmail", "-t", "-oi"]`).
  On jc-system76 postfix is installed but unconfigured (no `/etc/postfix/main.cf`; sendmail exits 75), which
  is why the smtp transport exists.

One-time setup on jc-system76 (`~/.config/pr-overseer` already exists, mode 700):

```bash
( umask 077; read -rsp 'App password: ' pw; echo; printf '%s\n' "$pw" > ~/.config/pr-overseer/gmail-app-password; unset pw )
chmod 600 ~/.config/pr-overseer/gmail-app-password
cd ~/workspace/ai/pr-overseer && python3 review.py --test-email
```

`--test-email` sends ONE test email to `email_to` through the configured transport and prints `OK: sent …` or
`FAILED: …` (exit 0/1). It takes no lock and runs no reviews. If the password file is missing or too open, it
prints these setup steps instead of sending.

**Merge hold (`human_review.hold_merge`, default `true`), based on the local HUMAN record:** in `self_review`
repos a flagged PR is **not** auto-merged, even on APPROVE with green CI. The log says
`merge held: needs-human-review (<why>); release: … then …`. The hold applies when:

- the PR was flagged (or found already flagged on GitHub) during this review;
- a `HUMAN-PR-<N>.json` record exists without `cleared_at`;
- legacy/manual: no record, but the `needs-human-review` label is on the PR;
- the record or GitHub labels can't be read when they're needed (fail closed).

**To release** (in `~/workspace/ai/pr-overseer`):

```bash
python3 review.py --release-human-review --repo <owner/repo> --pr <N>   # sets cleared_at; GitHub untouched
python3 review.py --repo <owner/repo> --pr <N> --force                  # re-review → merges through the CI gate
```

Or merge it yourself on GitHub. `--release-human-review` creates a record if none exists (e.g. a PR labeled by
hand). Once released, a label still on the PR no longer holds the merge.

In repos that don't auto-merge (`merge_on_approve: false`), the same hold means CODEOWNERS are not asked to review.
Nothing needs releasing there: look at the PR, then request a reviewer (or merge) on GitHub.

**Legacy path:** for a PR whose record says the label was `added`/`present`, removing the label on GitHub
also releases it (the next `--force` re-review stamps `cleared_at` and merges).
A held PR is not retried by cron: it already has its self-review comment, so it waits for you.
`--dry-run` shows `[merge held: needs-human-review (…)]` in the merge plan and `WOULD FLAG → ping + merge held
[channels: email]`, and never writes records.
`hold_merge: false` → flagged PRs merge as before (ping only).

Note (comment channel only): the comment is posted with the overseer's gh login. If that is the same account as `mention`, GitHub
doesn't notify you of your own @mention. The label and email are the real pings in that case.

Turn off: `"human_review": {"enabled": false}`. Missing block → the code defaults above (enabled, no email).

**Per-repo opt-out (added 2026-12-21):** set `"human_review": false` on a repo entry in `repos.json` to turn the needs-human-review gate off for that repo only. The repo is still reviewed normally (and Dependabot triage is unaffected): reviews of other people's PRs are posted to GitHub instead of withheld, own-PR APPROVEs are normal (not soft) and not held for human review, no ping/email or `HUMAN-PR-<N>.json` record is written, and an older withheld marker no longer blocks the PR. Omitted or `true` keeps the behavior above. Set on the four `ushahidi/*` repos on 2026-12-21.
Tests: `python3 test_human_review.py`.

### Withheld reviews & soft approval for flagged PRs (updated 2026-11-25)

When a PR is flagged for human review (the trigger above; evaluated before anything is posted, independent of the
once-per-PR marker, so `--force` re-reviews stay consistent):

- **Not authored by `github_login`**: **no review is posted to GitHub** at all — neither `APPROVE` nor
  `REQUEST_CHANGES`. The review is saved locally and included in full in the needs-human-review email so you can
  review manually and handle messaging. `HUMAN-PR-<N>.json` records `"review_withheld": true` so cron does not
  re-review the PR on later ticks.
- **Authored by `github_login`** + verdict **APPROVE**: the overseer does **not** submit a formal GitHub approval.
  In `self_review` repos, own PRs keep the `**Overseer self-review — VERDICT: APPROVE**` header (the duplicate-review
  skip and merge gate parse it) plus a one-line soft-approval note, and the merge stays held (`hold_merge`); in
  `review` mode it posts a **COMMENT-type review** starting
  `**Overseer soft approval — VERDICT: APPROVE (pending human review)**`.

Unflagged PRs and Dependabot PRs behave as before. `--dry-run` says `NO review would be posted to GitHub` for
flagged PRs by other authors and `an APPROVE verdict would be a SOFT approval` for your own flagged PRs.
Code: `human_review_reason()`, `soft_approval_reason()`, `withheld_human_review_by()`, `submit_github_review(soft_why=…)`,
`post_review_comment(soft_why=…)`.

### One-click email action buttons (`human_actions.py`)

When `human_review.action_base_url` is set in `tiers.json` (e.g. `"https://your-host.ts.net"`), needs-human-review emails are sent as HTML (`multipart/alternative`, with plain-text fallback) containing signed, single-use, expiring one-click buttons:

- **Withheld non-own PRs**: **Approve & Post Review** and **Request Changes & Post Review** — populates the saved review body onto GitHub (`gh pr review --approve` / `--request-changes`), stamps `cleared_at` in `HUMAN-PR-<N>.json`, and updates the `overseer: ` PR state label. Fails closed if the PR is closed/merged or new commits pushed since the review (`expected_head` check).
- **Own held PRs (`hold_merge`)**: **Release Hold & Merge** (releases the hold and runs `admin_merge()` through `ci_merge_gate()`) and **Release Hold Only**.

Setup:

```bash
# 1. Start the action HTTP server (binds 127.0.0.1:8787 by default; auto-creates mode-600 secret at ~/.config/pr-overseer/action-secret)
cd ~/workspace/ai/pr-overseer && python3 review.py --serve-actions

# 2. Expose port 8787 over HTTPS (e.g. Tailscale Funnel or reverse proxy) and set that URL in tiers.json:
#    "action_base_url": "https://your-machine.your-tailnet.ts.net"
```

Security: `GET /human-review/action?token=…` is read-only (protects against email link scanners/prefetchers); an interactive browser immediately auto-POSTs the HMAC-SHA256 token via `fetch()` and renders the result, recording the `jti` in `logs/human-actions.json` so refreshes are idempotent. Tests: `python3 test_human_actions.py`.

### No self-mentions in PR titles / descriptions (added 2026-11-18)

The overseer never mentions itself (or harness/model/bot attribution) in a PR title or description:

- **Prompts:** `NO_SELF_MENTION_RULE` is part of the address-feedback, Dependabot-fix and test-refactor harness prompts.
- **Deterministic guard:** every `gh pr create` / `gh pr edit` goes through `gh_pr_create()` / `gh_pr_edit()` in `review.py`,
  which run `sanitize_pr_text()` first (`scrub_pr_body` drops lines naming "overseer" or carrying "generated/automated by …"
  and tool co-author lines; `scrub_pr_title` cuts mentions out of a single line). A test fails if a raw `"pr", "create"` /
  `"pr", "edit"` call appears anywhere else.
- **Weekly test-refactor PRs** no longer carry the `**Overseer test-refactor**` marker, the harness/model line or the
  merge-hold instructions (those stay in the local log/digest email). Fix-commit messages lose the "Automated by the PR
  overseer" prose; the `Overseer-Fix-By:` / `Co-authored-by:` trailers stay because latest-commit harness detection reads them.
- **Not changed:** review *comment* headers (`**Overseer self-review …`, `**Overseer dependabot …`, `**Overseer: needs human review**`)
  are comments, not descriptions, and the duplicate-review skip depends on them. The branch name `overseer/test-refactor-*`
  and the `test-refactor` label description are also untouched (detection / existing label).

Tests: `python3 test_selfmention_softapproval.py`.

## Review one specific PR by URL (added 2026-11-18)

```
pr-overseer-review https://github.com/OWNER/REPO/pull/123            # positional
pr-overseer-review --url https://github.com/OWNER/REPO/pull/123/files # --url works too
pr-overseer-review OWNER/REPO#123                                     # shorthand
pr-overseer-review --dry-run <url>                                    # preview, changes nothing
pr-overseer-review --no-wait <url>                                    # exit if another run is on this PR
```

A trailing `/files`, `/commits/<sha>`, `#issuecomment-…` or `?query` is fine. Non-github hosts and malformed refs are rejected
with a clear error (exit 2). The repo name is matched case-insensitively against `repos.json`.

It runs a **fresh review of that PR now, whatever its state**, and posts it the way the repo's `review_mode` dictates (a
self_review repo's own PR: comment + the normal merge policy, including soft approval / human-review hold / `merge_on_approve`;
anything else: a normal review, never a merge). Labels are set as usual.

| | `--repo R --pr N --force` | `<url>` (or `--url`, `OWNER/REPO#N`) |
|---|---|---|
| already-reviewed / fix-cap / fix-state skips | bypassed | bypassed |
| review-requested / authorship filters, drafts | bypassed (drafts allowed) | bypassed (drafts allowed) |
| CI still running on a would-merge PR | **defers** to the next tick | reviews anyway; the merge still needs green CI (blocked otherwise) |
| cached tier for this head SHA | used | **ignored** (fresh classification) |
| Dependabot PR | skipped | reviewed, **never merged** by this path |
| closed / merged PR | reviewed | **refused** (exit 1) |
| repo not in `repos.json` | error | cloned with `gh repo clone` into `~/.cache/pr-overseer/clones/<owner>__<repo>` and reviewed in `review` mode (never merges); `--dry-run` only says it would clone |
| another run is working on this PR (its per-PR lock) | skips that PR | waits up to 20 min, printing a message (`--no-wait` exits with 1; `--lock-wait N` overrides) |
| exit code | 0 | 1 if no review was produced (closed PR, no harness available, lock timeout, review failed) |

Unchanged: harness order, cooldown failover and the "never review with the model that made the latest commit" rule still apply
(so a URL run can still end with `no harness available`). A URL can't be combined with `--dependabot`, `--test-refactor`,
`--sync-labels`, `--address-feedback` or `--release-human-review`.

## Comment trigger: `/overseer review` on a PR (added 2026-12-10)

Comment `/overseer review` on any open PR in a `repos.json` repo, at the start of a line. Within about 2 minutes the overseer
runs a fresh review of that PR, the same as `pr-overseer-review <PR URL>` (see "Review one specific PR by URL", including the
repo's `review_mode` merge policy). Progress shows as reactions on your comment: 👀 when picked up, then 🚀 on success
or 😕 on failure (or when the PR is closed/merged).

- **Cron:** `*/2 * * * * /home/jconley/pr-overseer/comment-trigger-run.sh`, every day. It has its own lock
  (`.comment-trigger.lock`), so a long review makes later ticks skip rather than pile up. The review itself runs
  alongside cron reviews; it only waits (up to 20 min) if a cron slot is reviewing that same PR. It has no overall
  time limit. Output goes to `logs/cron.log` only when a tick did something.
- **How it finds comments:** `GET /repos/R/issues/comments?since=<last tick − 2 min>` per repo (PR conversation
  comments only; inline review comments and review bodies don't trigger). Search isn't used: it tokenizes `/overseer`,
  lags new comments and is capped at 30 req/min. About 20 repos × 30 ticks/h ≈ 600 core API calls/h.
- **Who can trigger:** `github_login`, plus authors whose `author_association` is OWNER, MEMBER or COLLABORATOR.
  Bots never trigger. Untrusted triggers are ignored and noted in the log.
- **Dedupe:** handled comment ids are kept in `logs/comment-triggers.json` for 7 days. Comments older than 1 day never
  trigger, so editing an old comment doesn't re-run a review. Several triggers on one PR in a tick run one review.
  A comment is marked handled *before* the review runs: to retry, post a new comment.
- **Why not `@overseer`:** `overseer` is a real, unrelated GitHub user, so every trigger would notify them.
  A self-mention also doesn't notify you.

Optional config in `repos.json` (defaults shown); a per-repo `"comment_trigger": false` opts that repo out, and a
top-level `"comment_trigger": false` turns the feature off:

```json
"comment_trigger": {"phrase": "/overseer review",
                    "allowed_associations": ["OWNER", "MEMBER", "COLLABORATOR"], "allowed_logins": []}
```

Manual: `python3 comment_triggers.py --dry-run` lists pending triggers without reacting, reviewing or writing state.
Tests: `python3 test_comment_triggers.py`.

## PR state labels (added 2026-11-18)

Each PR carries at most one of these labels, so its basic state is visible on GitHub. They share the `overseer: ` prefix
(renamed from `review: ` on 2026-12-16; a label is not an @mention, so nobody is notified) and are created on demand
(`gh label create --force`, once per repo per run).

| Label | Set when |
|---|---|
| `overseer: in progress` | a review has started (after the CI-pending defer and the worktree setup). If the review is deferred or fails, it is removed and the previous state label is put back |
| `overseer: approved` | the review verdict is APPROVE and nothing is flagged or held |
| `overseer: changes requested` | the review verdict is REQUEST_CHANGES |
| `overseer: needs human` | the PR was flagged for human review (withheld for other authors, or soft approval / merge held on own PRs, or test-refactor hold) |
| `overseer: fixing` | the address-feedback fix was pushed; the next tick re-reviews it |
| `overseer: fix limit reached` | automatic fixing gave up (`max_fix_attempts` used, or the fix said NO_CHANGES / CANNOT_FIX) |

Setting a state removes the other `overseer: ` labels (add first, then remove) and never touches other labels.
**Old `review: …` labels** from before the rename still count as state labels: setting any state removes them (so each PR
moves to the new name on its next state change, even when the state is the same), and an aborted review puts the
previous state back under its new `overseer: ` name. `--sync-labels --live` migrates every open PR whose state it can derive from its history. The old
label definitions stay in each repo until deleted (`gh label delete "review: approved" --repo R`, etc.). Labels use the REST
API (`gh api repos/R/issues/N/labels`). Any label failure is a warning (`! labels: …`) and never blocks a review, fix or merge. Dependabot PRs are never labeled
(the Dependabot path doesn't use labels at all). `needs-human-review` is the older, separate flag and is unchanged.

**Config** (`repos.json`): top-level `"labels": true` is the default for every repo; a per-repo `"labels": false` opts a repo out
(the per-repo key wins either way). With no `labels` key anywhere, labels are off.

**Dry-run:** `--dry-run` prints `labels (dry-run): would set …` per PR and changes nothing.

**Backfill:** `pr-overseer-review --sync-labels [--repo R] [--pr N]` derives the state of each open PR from its review history
(latest verdict, fix attempts in `FIX-PR-N.json`, unreleased `HUMAN-PR-N.json`) and prints what it would change; add `--live`
to apply. PRs with no overseer verdict yet, or waiting on a re-review after new commits, are left alone.

## Weekly test-suite review / refactor (`--test-refactor`, added 2026-11-15)

Once a week (cron, Sunday 9pm) the overseer looks at each opted-in repo's test suite, finds the
**longest-running and least-impactful tests**, and opens **one PR** that rebuilds (makes faster) or deletes
them. Code lives in `testrefactor.py`; `review.py --test-refactor` runs it under the normal `.overseer.lock`.

Opt in per repo in `repos.json`:

```json
{ "repo": "your-org/your-repo", "path": "/path/to/clone", "review_mode": "self_review",
  "test_refactor": true }
```

or an object overriding the defaults in `testrefactor.DEFAULTS`: `top_n` (5), `max_changed_lines` (300),
`coverage_tolerance_pct` (0.5 pts), `runtime_regression_pct` (5), `ci_days` (21), `ci_max_runs` (60),
`ci_jobs_sample` (8), `ci_log_runs` (2), `local_timeout` (2400s per suite), `min_rebuild_s` (1.0),
`install` (true), `allow_ci_config` (false), `extra_test_globs`, `format_command` (argv lists, `{files}` =
changed test files, run before the guardrails), `suites` (override autodetect), `min_days_between_prs` (6).
A top-level `test_refactor_defaults` object applies to every opted-in repo (see
`examples/repos.example.json`).

### What it measures (deterministic, before any model runs)

1. **GitHub Actions runtimes** on the default branch for the last `ci_days` (Dependabot update runs excluded):
   per-workflow run time (median / p90 / trend = newer half vs older half), per-job and per-test-step
   durations from the jobs API (`started_at`/`completed_at`), and per-test-file / slow-test timings parsed
   from the logs of the latest green runs (vitest file + slow-test lines, jest `PASS (x s)`, pytest
   `--durations`). JUnit XML artifacts (names like junit / test-results / test-report) are used when a
   workflow uploads them.
2. **Local run** in a throwaway worktree at `origin/<default>` (`../.reviews-wt/<clone>/TESTREFACTOR`, removed after):
   deps installed from the lockfile (`pnpm install --frozen-lockfile --prefer-offline` etc.), then each
   suite with per-test durations — vitest/jest JSON reporter per package, pytest JUnit XML (+ pytest-cov
   contexts if installed), or `node test/x.js` scripts timed one by one. Failing files are re-run once:
   pass on re-run = **flaky**. Skipped / todo / xfail are listed.
3. **Coverage, per test file, from one run**: `NODE_V8_COVERAGE` plus a temporary vitest setup file that calls
   `v8.takeCoverage()` after each test file (written as dotfiles into the package for the run only, removed
   after). Unique coverage = covered non-test code that no other test file covers. The overall figure is
   byte coverage of non-test code (relative metric; used for the before/after guardrail).
4. **Static scan** of each test file: real sleeps, spawned processes/containers, mocks vs assertions,
   skip markers, duplicate names, "retired/obsolete" wording.
5. **Score** = 0.6 × cost (max of CI median and local time, normalized) + 0.4 × low impact (no unique
   coverage, all skipped, retired, no assertions, mock-heavy, duplicates) + 0.25 if flaky. Suggested
   action: DELETE (low impact ≥ 0.5), REBUILD (flaky, or ≥ `min_rebuild_s` and slow/sleeps/spawns), else
   REVIEW. CI-only files (e.g. contract tests that need secrets) are reported but not handed to the harness.

### Refactor + guardrails (`--no-push` / `--live`)

The top `top_n` REBUILD/DELETE files go to a **deep-tier** write harness (same Muse → Cursor → Antigravity →
Claude failover and fix runners as address-feedback, order from `harnesses.json`). It must print `DECISION: <path> | REBUILD|DELETE|KEEP |
<why>` per file and may edit only test files, test fixtures/helpers and test runner config. The overseer then
re-runs everything and **discards the branch** unless all hold: suite green before and after; only test paths
changed (`.github/workflows` only with `allow_ci_config`); ≤ `max_changed_lines`; coverage ≥ before −
`coverage_tolerance_pct`; a deleted file carried no meaningful unique coverage; any per-file test-count drop
is a DELETE; local test time not worse than +`runtime_regression_pct`. The commit uses the repo's hooks (no
`--no-verify`) with `Overseer-Fix-By: <harness>` so that harness never reviews it.

### Output

- `--live`: pushes `overseer/test-refactor-YYYYMMDD`, opens one PR (body = table of tests rebuilt/deleted
  with before/after local timings, CI median, unique coverage, justifications; guardrail results; CI job
  context), adds label `test-refactor` (created via the REST labels API if missing), and writes
  `reviews/<owner>__<repo>/TESTREFACTOR-PR-N.json`. Skipped while a previous test-refactor PR is open or one
  was opened < `min_days_between_prs` ago. Then **one digest email** (tiers.json `human_review` smtp
  settings) with each repo's slowest CI jobs/tests, flaky tests, coverage, candidates, PR links or why skipped.
- **Never auto-merged.** The self_review loop reviews the PR like any other but `test_refactor_merge_hold()`
  holds the merge (independent of `hold_merge`): local record without `cleared_at` → hold; no record but an
  `overseer/test-refactor-*` branch → hold. Release, then review + merge:

  ```bash
  python3 review.py --release-human-review --repo OWNER/NAME --pr N   # alias: --release-test-refactor
  python3 review.py --repo OWNER/NAME --pr N --force
  ```
- State / artifacts: `reviews/<owner>__<repo>/TESTREFACTOR-STATE.json` (last PR, run results) and
  `TESTREFACTOR-<timestamp>.md` (decisions + harness output) for no-push/live runs.

### Running it

```bash
python3 review.py --test-refactor                      # dry-run, all opted-in repos: signals + ranked candidates
python3 review.py --test-refactor --repo X --dry-run   # one repo
python3 review.py --test-refactor --repo X --no-push   # + harness, guardrails, local commit; nothing pushed
python3 review.py --test-refactor --live               # what cron runs
```

Cron: `0 21 * * 0 .../test-refactor-run.sh` (same node/pnpm PATH as cron-run.sh). It logs to
`logs/test-refactor.log` only when the run acted or warned (digest sent, PR opened, `!` line, exit ≠ 0);
`prune-logs.sh` keeps 35 days of that log.

Limitations: CI per-test timing comes from logs unless a workflow uploads JUnit XML (vitest only prints
tests over its slow threshold); unique coverage is V8 byte coverage of transformed code (relative, not
line %) and cannot see code that runs in spawned child processes; jest suites get timings but no
per-file coverage.

## Harness pick: prefer a non-author
Before running a harness, the overseer reads the PR's commits and title/body (`gh pr view --json title,body,commits`)
for authoring-tool fingerprints and avoids that tool as reviewer:
- **claude**: `Co-Authored-By: Claude … <noreply@anthropic.com>`, co-author login `claude`, "Generated with Claude Code"
- **cursor**: `Co-authored-by: Cursor <cursoragent@cursor.com>`, `Made-with: Cursor`, cursor.com/agents links / "Open in Cursor"
- **muse**: `muse-code` / login `muse` / muse@meta.ai identities, "made with Muse"
- **antigravity**: `antigravity-commits@google.com` (agy's commit identity) / login `antigravity` / `gemini[bot]` / "Gemini 4 Hydrogen" identities, "made with Antigravity/Gemini"

Greptile/CodeRabbit body blocks are ignored; a bare word like "Claude" or a human named Claude doesn't count.
It picks the first available harness (normal muse → cursor → antigravity → claude order from `harnesses.json`) that isn't an author. If every
non-author is cooling down or already failed for this PR, it falls back to normal order and still reviews.
Each pick is logged, e.g. `harness pick: cursor (skipped muse — PR commits look Muse-authored (3/3 commits))`.
`--dry-run` also prints the pick. Doesn't change review_mode or merge behavior.

### Hard rule: never review with the model that made the latest commit
Separately from the soft preference above, the overseer looks at **only the PR's latest commit** (`gh api repos/O/R/commits/<sha>` + `gh pr view` commits) and **excludes** that harness from the pick outright, failing over among the rest (muse → cursor → antigravity → claude order from `harnesses.json`, cooldowns respected). Signals, strongest first:
1. `Overseer-Fix-By: <muse|antigravity|cursor|claude>` trailer (written by the address-feedback fixer, below)
2. commit author / committer login, name or email (e.g. `cursoragent@cursor.com`, `noreply@anthropic.com`, login `claude`/`cursoragent`/`muse`)
3. `Co-authored-by:` / other trailers (`Co-authored-by: Cursor <cursoragent@cursor.com>`, `Co-Authored-By: Claude … <noreply@anthropic.com>`, `Made-with: Cursor`, Muse identities)
4. message text ("Generated with Claude Code", "made with Muse", …)

Unknown/human latest commit → nobody excluded. Every review logs `latest commit <sha> "<subject>": made by cursor → excluded from review pick (…)` (or `no model/provider signals → no exclusion`), and the pick line starts with `excluded cursor (latest commit);`. If the only harnesses left are the excluded one(s) (others cooling down/failed), the PR is **deferred** to the next tick (`defer:` line, no `!`) rather than self-reviewed.

## `review_mode` (per repo in `repos.json`)
| Value | Meaning |
|---|---|
| `"review"` (default; also used if missing/unknown) | Proper review. Posts APPROVE or REQUEST_CHANGES on GitHub. **Never merges.** |
| `"self_review"` | Repos where you also review your own PRs. Candidates are the union of **open non-draft PRs authored by `github_login`** (no review request needed) and **PRs that request your review**. For your own PRs: posts the review as a PR comment (GitHub won't let you approve your own PR), then on **APPROVE** — if `merge_on_approve` is true (default) — runs `gh pr merge --<merge_method> --admin --delete-branch`. REQUEST_CHANGES, drafts, and `merge_on_approve: false` never merge. Other people's PRs in the repo get a normal review, no merge (Dependabot PRs are skipped here; see **Dependabot** below). |

Optional `merge_method`: `squash` (default), `merge`, or `rebase` — use whatever the repo requires (some orgs only allow squash).

Optional `merge_on_approve` (self_review only, default `true`): set `false` to still self-review your own PRs (comment only) and still review PRs that request your review, but **never auto-merge**. Use this in shared orgs where someone else merges. `merge_method` of `none` / `off` / `false` / `no` is the same switch; Dependabot triage still uses `squash` (or an explicit squash/merge/rebase method) in that case. Per-repo `address_feedback: false` turns off auto-push fixes on those repos. On any published (non-draft) own PR that gets `APPROVE` and is not auto-merged (e.g. `merge_on_approve: false` or `review` mode) and is not held for human review (see "Merge hold"), the overseer checks `CODEOWNERS` (`.github/CODEOWNERS`, `CODEOWNERS`, `docs/CODEOWNERS` on `origin/<base>` or the local clone) for non-author owners/teams and requests their review via GitHub's `requested_reviewers` REST API (skipping if any human/team review is already requested).

### CI gate — no merge without ALL checks green (fail closed)
Every merge (self_review APPROVE and Dependabot SAFE_MERGE) goes through `admin_merge()`, which first runs `ci_merge_gate()`: it re-reads the PR from GitHub right before merging and only merges when the PR is open, non-draft, not conflicting, its head SHA equals the SHA that was reviewed, and **every** reported check in `statusCheckRollup` passed (SUCCESS / NEUTRAL / SKIPPED) — or the repo has no CI checks configured (empty `statusCheckRollup` list). Pending, failing, cancelled, unknown, missing `statusCheckRollup`, or a status-fetch error → no merge. The merge is pinned with `--match-head-commit <sha>`, so a push after the gate can't slip in. `dependabot_ignore_checks` does NOT apply to the merge gate.
- self_review (when `merge_on_approve` is true): if CI is still running, the PR is deferred (no harness, nothing posted) and retried next tick; if CI is failing the review is still posted but the PR is not merged (`! not merged: CI gate blocked merge: …` in cron.log). Because an APPROVED PR is auto-reviewed once, merge it by hand (or `--force` re-review) after fixing CI. When `merge_on_approve` is false the review is posted immediately (no CI defer, no merge).
- `--dry-run` prints the live gate result for each self_review merge candidate, or `comment only, no merge (merge_on_approve=false)` when merging is disabled. Added 2026-11-04 after a self_review PR was admin-merged with a failing CI check.
`--dry-run` prints each repo's mode and what would happen per PR.

## Scheduling, locks and timeouts (changed 2026-12-16)

Reviews are scheduled so that a review, once started, runs as long as it needs to and never blocks reviews of other PRs.

- **Parallel cron slots.** `cron-run.sh` (every 10 min) takes the first free slot lock, `.cron-slot-<i>.lock`, out of
  `OVERSEER_SLOTS` (default **2**), and runs the normal review loop (`--max-reviews 3`) in it. When every slot is busy
  the tick exits silently. A long deep review only holds its own slot; the next tick starts a loop in the other slot.
- **Per-PR locks** (`locks/PR-<owner>__<repo>-<N>.lock`, gitignored). Every review loop, URL run, comment-trigger
  run and Dependabot triage takes the PR's lock before its gate checks and holds it through the review / fix. A loop
  that finds the lock held skips the PR (`skip PR #N: … → another overseer run is working on it`, no `!`); a URL run
  waits for it (see above). A loop also skips a PR another run released less than 3 min ago (GitHub can take a moment
  to list the new review). `--force` and URL runs ignore that guard. These are `flock` locks, so the kernel releases
  them on any exit (crash, SIGKILL, reboot) and there are no stale locks to clean up.
- **No global lock for reviews.** `.overseer.lock` is now only taken by the batch runs (`--dependabot`,
  `--test-refactor`, `--sync-labels`), against each other. They run alongside the review loops.
- **Shared state is safe to write in parallel.** `git fetch` / `worktree add` / `remove` / `prune` on a clone run under
  a per-clone lock (`locks/git-<path>.lock`, held for seconds). harnesses.json cooldown / auth-alert writes re-read the
  file under a lock and merge in only that harness's keys, so two runs hitting quota at once don't lose an update
  (and hand edits made in between survive). Worktrees live in `../.reviews-wt/<clone>/PR-<N>`, since several clones
  share a parent dir and their PR numbers overlap.
- **Harness timeouts only catch hangs.** Each harness call gets a per-tier hard timeout instead of the old flat 900s
  (which killed legitimate deep reviews and restarted them from scratch on the next harness): **everyday 30 min, deep
  60 min**, 60 min with no tier. Override in `tiers.json` with `"harness_timeout_seconds": {"everyday": 1800, "deep": 3600}`.
  agy's own `--print-timeout` is set 30s under it. Fixes use the same value, with a minimum of 1500s. Classifier and
  auth probes keep their own short timeouts. A timeout logs `! <harness> timed out after N min (hang guard); trying next`.
- **Nothing has an overall time limit:** no tick deadline and no subprocess cap in the comment trigger.

## Cron logging
Cron runs `cron-run.sh`, which logs to `logs/cron.log` (timestamped, with start/end banners naming the slot) only when a run had action — exit≠0, reviews written, or a `!`/warning line; idle scans write nothing. Appends take `logs/cron.log.lock`, so blocks from two slots never interleave.
`prune-logs.sh` runs daily at 4:30am: drops cron.log lines older than 7 days (test-refactor.log: 35 days), trims `reviews.jsonl` lines older than 90 days (the file itself is never deleted), and deletes other log files 7+ days old. Preview with `DRY=1 ./prune-logs.sh`.
Pre-timestamp history is in `logs/cron.log.pre-timestamps` (auto-deleted after 7 days).

Every completed tick also writes `logs/health.json` (gitignored) with `last_tick_at`, `last_success_at`, `last_exit_code`, `consecutive_failures`, `last_error_excerpt` (short, token-redacted), and `alerted`. A lock-busy flock skip is not a tick and is not a failure. After 3 consecutive non-zero exits (including a crash while loading `repos.json` before `review.py` gets into its main loop), `health.py` sends one email to `human_review.email_to` via the existing SMTP/sendmail path, then stays quiet until the first successful tick, which sends one `PR overseer recovered` email. Test: `python3 test_health.py`. Dry-run a record without sending: `python3 health.py --record --exit-code 1 --log-file /tmp/tick.log --dry-run`.


### Each PR is auto-reviewed at most once — unless re-requested or fixed after CHANGES_REQUESTED

In **all modes**, before any harness runs the overseer checks GitHub (`gh pr view N --json reviews,comments,reviewRequests,commits,headRefOid`). It skips the PR (`skip PR #N ... → already has your review` or `... overseer self-review comment`) when either is true:

- `github_login` already has a **submitted** review on it (APPROVED / CHANGES_REQUESTED / COMMENTED / DISMISSED; PENDING drafts don't count), or
- `github_login` already has an issue comment starting with `**Overseer self-review` (the marker `self_review` posts on own PRs, which can't get a formal review).

**Re-review exceptions (review loop, other people's PRs; added 2026-12-15).** A PR you already reviewed is reviewed again (the skip line becomes `PR #N ... → re-review: <reason>`) when either:

- **(a) re-requested:** you are in `reviewRequests` now **and** a `review_requested` event for you (issue events API) is newer than your latest submitted review — `re-review: re-requested after your last review`; or
- **(b) fixed after CHANGES_REQUESTED:** your latest submitted review is CHANGES_REQUESTED and commits landed after it (compared by the review's commit oid vs the PR head; commit dates if the oid is missing; a force-push that drops the reviewed oid counts as new commits) — `re-review: N new commit(s) since your CHANGES_REQUESTED`.

For (b) to see PRs you are no longer requested on, the review loop also lists open non-draft PRs by others matching `reviewed-by:@me review:changes_requested` (best effort; a listing failure just leaves them skipped). **No loop:** the overseer's new review is newer than both the request event and the commits, and GitHub clears the request when a review is submitted, so the next tick skips again. A latest APPROVED / COMMENTED review is never re-reviewed on new commits alone. If any GitHub call (view or events) fails, the PR is skipped (fail closed) and retried next tick; skips don't count toward `--max-reviews`. Dependabot triage and the self_review own-PR path (next section) keep their own rules. Tests: `python3 test_rereview.py`.

**Held human-review markers and re-reviews (added 2026-12-16).** When a flagged review of someone else's PR is withheld for human review, the overseer writes `reviews/<owner>__<repo>/HUMAN-PR-N.json`, and later ticks skip the PR (`review withheld for human review …`). That marker used to block re-reviews too. Now, when the re-review rule (a) or (b) fires, the marker is ignored only if it is **older** than the trigger: the newer `review_requested` event for you, or the newest commit for (b). The tick then prints `PR #N … → re-review: <reason> (overrides held human-review marker from <date>)`. If the re-review is itself withheld, the marker is rewritten with a fresh `at`, which is newer than the trigger, so the next tick skips again (no loop). A marker newer than the trigger, a marker with an unreadable time, or a PR where the re-review rule did not fire keeps blocking. A withheld re-review is still withheld and emailed, not posted; the human-review policy is unchanged.

Otherwise new commits after a review do **not** trigger another review — **except** on your own `self_review` PRs whose latest overseer verdict is REQUEST_CHANGES (next section). A PR is also only handled once per run. To force a re-review: `pr-overseer-review --repo owner/name --pr N --force`. Skip lines have no leading `!`, so idle cron ticks stay out of `logs/cron.log`.

### self_review: address REQUEST_CHANGES feedback (added 2026-11-04)
For **your own PRs in `self_review` repos only** (never `review` repos, never Dependabot), the gate looks at your **latest** overseer verdict (your submitted reviews + `**Overseer self-review — VERDICT: …**` comments):

| Latest verdict | Commits since it? | Action |
|---|---|---|
| none | – | review (as before) |
| APPROVE | any | skip (no re-spam; `--force` to re-review) |
| REQUEST_CHANGES | yes | **re-review** (always; no push) → APPROVE merges via the CI gate as usual |
| REQUEST_CHANGES | no | **fix** if `address_feedback` is on, else skip |

"Commits since" = PR head ≠ the `<!-- overseer-reviewed-sha: … -->` marker in the comment (new comments carry it), else any commit dated after the verdict.

**Fix** (`fix_one`): fresh PR-head worktree → harness chain in **write mode** (claude `--permission-mode acceptEdits`, cursor `agent -f`, muse exec without `--disable-write`, agy `--mode accept-edits`; normal muse → cursor → antigravity → claude order from `harnesses.json` + cooldown failover), prompt = the RC review body + "only fix blockers, don't commit/push, say CANNOT_FIX if unfixable" → `git add -A` (excl. `.reviews`) → commit `overseer: address review feedback on PR #N` with `Overseer-Fix-By: <harness>` + `Co-authored-by:` trailers → re-check the remote branch hasn't moved → `git push origin HEAD:refs/heads/<branch>` (**never force**; fork PRs skipped). Nothing posted on GitHub by the fix itself. Next tick: CI pending → defer; then re-review (fixer is excluded as reviewer by the latest-commit rule) → APPROVE + green CI → merge; RC → another fix if under the cap.
- Cap: `max_fix_attempts` (default **2**) per PR, and only **one** attempt per RC verdict if it produced no changes / CANNOT_FIX. State: `reviews/<owner>__<repo>/FIX-PR-<N>.json`; fix log: `FIX-PR-<N>-<ts>.md`. A pushed fix shows in cron.log as a written artifact.
- Switch: top-level `"address_feedback"` in `repos.json` (per-repo `"address_feedback"` overrides). **Currently `false`** → cron only re-reviews RC PRs that got new commits; it never pushes. Set `true` to let cron push fixes.

```bash
pr-overseer-review --dry-run                                         # shows review / rereview / fix / skip per PR + exclusions
pr-overseer-review --address-feedback --repo your-org/your-repo --pr 72 --dry-run   # plan only
pr-overseer-review --address-feedback --repo your-org/your-repo --pr 72 --no-push  # run fixer, commit in temp worktree, don't push
pr-overseer-review --address-feedback --repo your-org/your-repo --pr 72             # LIVE: fix + push (ignores the switch; cap applies unless --force)
pr-overseer-review --no-address-feedback                             # this run: never fix
```
`--max-fix-attempts N` overrides the cap for a run. `--force` (without `--address-feedback`) still means "re-review now".

### Dependabot

The normal `review` / `self_review` loops (cron, every 15 min) still **skip** Dependabot PRs (`skip PR #N ... excluded from review loop (use --dependabot)`).

Dependabot PRs have their own **daily** path, run on a schedule (or manually):

```bash
pr-overseer-review --dependabot --list-only --max-dependabot 100   # candidates + CI/mergeable, no harness
pr-overseer-review --dependabot --max-dependabot 20                 # DRY-RUN (default): harness triage, prints would-merge/would-comment, posts nothing
pr-overseer-review --dependabot --max-dependabot 20 --live          # acts: merges SAFE ones, comments on the rest
pr-overseer-review --dependabot --repo your-org/your-repo --pr 96  # one PR
pr-overseer-review --dependabot --address-feedback --repo your-org/your-repo --pr 96  # MANUAL fix of a failing Dependabot PR (see below)
```

- **Manual Dependabot fix** (`--dependabot --address-feedback --repo X --pr N`, added 2026-11-16; never run by cron, never with `--live`): when CI on a Dependabot PR is failing, a write-enabled harness (tier from the classifier, e.g. deep for a major bump) gets the failing GitHub Actions job logs and must keep the bump and adapt code/config/lockfile. The overseer then runs its own clean install + `typecheck`/`lint`/`test`/`build` (whichever scripts exist) in each package dir the PR touched and only commits and pushes to the Dependabot branch if all pass (`--no-push` to try it locally; `--force` to run on a PR whose CI is not failing). Pushing to the branch makes Dependabot stop rebasing it. Never merges; the attempt is recorded in `reviews/<owner>__<repo>/FIX-PR-N*.`
- Scope: every repo in `repos.json`, **any `review_mode`**; open non-draft PRs by `app/dependabot`, oldest first. A repo with `"dependabot": false` in repos.json is skipped (per-repo opt-out, since Nov 18, 2026). `--max-dependabot` (default 20) caps PRs acted on per run (harness runs + conflict comments; CI-pending PRs are deferred and don't count).
- Same harness chain as reviews (muse → cursor → antigravity → claude, order from `harnesses.json`, cooldown/failover; only Muse/Antigravity pin `--model`), run read-only in a PR-head worktree. The prompt asks it to read the diff + release notes, grep current usage, and end with `RATIONALE: …` / `DEPENDABOT_VERDICT: SAFE_MERGE | NEEDS_CODE | HOLD`. No parseable verdict → HOLD.
- **SAFE_MERGE** + ALL CI checks green (no CI checks configured = green; see **CI gate**) + not conflicting → `gh pr merge --<merge_method> --admin --delete-branch`, then an audit comment. This applies in `review` repos too (Dependabot-only exception to "review never merges"). If CI is failing or the merge fails it is downgraded to HOLD.
- **NEEDS_CODE / HOLD** (and CONFLICTING PRs, which skip the harness) → PR comment `**Overseer dependabot — VERDICT: …**` @-mentioning CODEOWNERS for the changed files (read from `origin/<base>`, last matching rule wins; `.github/CODEOWNERS`, `CODEOWNERS`, `docs/CODEOWNERS`). No CODEOWNERS / no match → `@github_login`.
- CI still running → deferred to the next run (no harness, nothing posted).
- Skips PRs already reviewed by `github_login` or carrying an `**Overseer self-review` / `**Overseer dependabot` comment from you (`--force` overrides). Comments are never deleted.
- Optional per-repo `"dependabot_ignore_checks": ["QA Plan"]` in `repos.json` ignores check names (substring match) in the triage prompt/labels only (the merge gate still requires every check green) — e.g. a required "QA Plan" check that fails on every Dependabot PR. Not set by default.
- Artifacts: `reviews/<owner>__<repo>/DEPENDABOT-PR-<N>.md` (dry-run too). Waits up to 30 min for `.overseer.lock` (`--lock-wait`) so it doesn't lose to a cron tick; cron ticks skip while it runs.
- Not in crontab. Optional local cron line: `15 6 * * 1-5 ~/bin/pr-overseer-review --dependabot --max-dependabot 20 --live --log ~/workspace/ai/pr-overseer/logs/dependabot.log`

- Concurrency: cron-run.sh skips if a prior tick holds `.cron.lock` (flock); review.py also takes `.overseer.lock`, so manual runs never overlap cron. Cron passes `--max-reviews 3` (at most 3 PRs reviewed per tick); manual runs without the flag review all.

### No-harness pre-check (no wasted runs) — 2026-11-05
Before any worktree / prompt / harness work, each PR's **eligible harness set** is computed (`eligible_harnesses()`: muse → cursor → antigravity → claude order from `harnesses.json`, minus `cooldown_until`, minus the latest-commit exclusion, minus binaries not on PATH; the fix path uses the same check against the write-mode runners). Empty set → one quiet line `skip PR #N … → no eligible review harness now (…); not counted toward --max-reviews, retry after HH:MM` (no `!`, so idle ticks don't touch cron.log) and the PR is retried on a later tick. The cooldown expiry times are the backoff: a deferred PR costs only the authorship `gh` lookups per tick until a harness frees up.
`--max-reviews` now counts only PRs that reached a real harness result (non-quota output, a real failure, or a timeout) or wrote an artifact; CI-pending defers and quota-failover exhaustion (`(no harness result; not counted toward --max-reviews)`) don't eat the per-tick budget. Dependabot (`--dependabot`) logic is unchanged. Backup of the pre-change files: `.bak-20261105-preskip/`.

## Quota detection (fixed 2026-11-06)
`looks_like_quota()` no longer scans the review body. A clean exit with a `VERDICT:` line or ≥500 chars of output is never treated as a quota hit; otherwise only stderr (plus short stdout banners) is matched. Previously a PR whose topic mentioned "quota"/"rate limit" gave muse/cursor phantom 15-min cooldowns. Test: `python3 test_quota_detect.py`.

## Harness login / auth alerts (added 2026-12-02)
Whenever any harness (`muse`, `antigravity`/`agy`, `cursor`/`agent`, `claude`) fails with a login/authentication error (in reviews, the LLM classifier, `--address-feedback`, `--dependabot`, or `--test-refactor`), the overseer:

1. **Detects it safely (`looks_like_auth_error()`):** matches CLI login prompts, `UNAUTHENTICATED`, `HTTP 401`, expired OAuth/session/refresh tokens, and invalid/missing API keys on stderr (or short non-verdict stdout), while ignoring clean outputs (`VERDICT:`, `FIX_STATUS:`, `DEPENDABOT_VERDICT:`, `TIER:`, or ≥500 chars) and non-auth failures (quota errors, `agy` headless permission denials).
2. **Logs & fails over:** logs `! <harness> needs login (auth error, exit N): … → failover` (captured by `cron-run.sh`), sets a cooldown (`auth_cooldown_minutes`, default `default_cooldown_minutes` = 15m) in `harnesses.json`, does not count the failure toward `--max-reviews`, and immediately fails over to the next eligible harness.
3. **Emails you (deduped):** sends an alert email (`[overseer] Harness login required: <Label> (<id>)`, header `X-Overseer: harness-auth-required`) using the existing email transport in `tiers.json` → `human_review` (optional recipient override: `auth_alert_email_to` in `harnesses.json`). Includes the error output, context, host, and the CLI command to log back in (optional per-harness override: `login_hint`).
4. **Throttles reminders & auto-clears:** stamps `auth_needed_since`, `auth_alerted_at`, and `auth_error` on the harness entry in `harnesses.json`. Repeat emails for the same harness are suppressed for `auth_alert_reminder_hours` (default `24`; failed email attempts do not suppress retries). Once the harness succeeds again, the stored auth state is automatically cleared. Set `"auth_alert_enabled": false` in `harnesses.json` to disable auth alert emails.

After logging back in, you can either wait for the short cooldown to expire or clear it immediately:

```bash
python3 review.py --clear-harness-auth muse   # or 'all'
```

To proactively scan **every** harness configured in `harnesses.json` (ignoring `cooldown_until`) and persist a JSON status report for a monitoring process:

```bash
python3 review.py --check-harness-auth                    # human-readable report + writes logs/harness-auth.json
python3 review.py --check-harness-auth --json             # JSON to stdout + writes logs/harness-auth.json
python3 review.py --check-harness-auth --output /tmp/h.json --probe-timeout 30
```

- Probes run with a minimal read-only `"Reply with exactly OK"` prompt using the `everyday` tier models in a throwaway temp directory (no `.overseer.lock`, no `repos.json` or `gh` calls, and `harnesses.json` is not modified).
- Persists atomically to `logs/harness-auth.json` (override with `--output` or `OVERSEER_HARNESS_AUTH_PATH`), including `checked_at`, `needs_login`, `needs_login_ids`, `ok_ids`, `counts`, and per-harness `status` (`ok` | `needs_login` | `quota` | `missing` | `timeout` | `error` | `unknown`), `login_hint`, `model`, and redacted `detail`.
- Exit codes: `0` when no harness reported `needs_login`, `1` when one or more harnesses need login, `2` on invalid config/arguments.

Tests: `python3 test_harness_auth_alert.py`.

## Usage log and weekly stats (added 2026-12-07)
**`logs/reviews.jsonl`** gets one JSON line per harness CLI invocation (`run()` in review.py wraps muse / agy / agent / claude): reviews, failover attempts, address-feedback fixes, Dependabot triage, the tier classifier and the test-refactor harness. Fields: `kind: "attempt"`, `ts` (UTC, end of the attempt), `repo`, `pr`, `mode` (`review` | `self_review` | `fix` | `dependabot` | `classifier` | `test_refactor`), `harness`, `model` (the `--model` the overseer passed, `cli-default` if none), `model_reported`, `tier`, `verdict` (APPROVE / REQUEST_CHANGES, FIX_STATUS for fixes, Dependabot verdict), `exit_code`, `duration_s`, `outcome` (`ok` | `failed` | `quota` | `timeout` | `empty` | `failed_to_start`) and the token / cost fields `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`, `reasoning_tokens`, `total_tokens`, `cost_usd`. Every PR acted on also gets one `kind: "disposition"` line (from `record_summary()`): the end-of-run result string (`APPROVE by muse muse-wonder-1.0; merged`, `... not merged (merge_on_approve=false)`, `review withheld`, `deferred (...)`) and a `merged` flag.
* **Token / cost fields are filled only when the CLI reports them, otherwise `null`; nothing is estimated.** Claude Code (`--output-format json`: input / output / cache read / cache write tokens + `total_cost_usd`), Cursor `agent` (`--output-format json`: input / output / cache read / cache write / reasoning tokens, no cost) and Antigravity `agy` (`--output-format json`: input / output / cache read / thinking / total tokens, no cost) report usage. Muse (`muse exec`) prints plain text only in the mode the overseer uses, so its tokens are always `null`; `muse exec --json` has a `run.usage` event but it was not adopted because no successful run could be inspected to confirm its shape (revisit once Muse billing works; the 402 billing error on the XPS currently fails every Muse run as a quota hit).
* Those three harnesses now run with `--output-format json`; `run()` unwraps the JSON (`result` / `response`) back to the same plain review text, so verdict parsing, quota detection and everything downstream are unchanged. Unparseable output is passed through untouched.
* Writing the log can never fail a review (all paths are wrapped in try/except; one stderr warning per process if the file can't be written). pytest runs never write the real file.
* `prune-logs.sh` keeps the file and only trims lines older than 90 days.

**`stats.py`** (read-only): `python3 stats.py [--since 7d|12h|2w|2026-12-01] [--json]`. Combines `reviews.jsonl`, the `reviews/*/PR-N.md` / `DEPENDABOT-PR-N.md` / `HUMAN-PR-N.json` headers (for anything the jsonl predates, deduped by repo + PR + harness within 10 minutes) and `cron.log` (failed ticks, quota hits, harness failures, skips; 7-day retention, and "Run summary" merges for time before the first logged disposition). Output: total reviews, by repo, verdicts, tier mix, by harness / model (count, avg / max duration), Dependabot triages, fix attempts, failovers and failures, merges, PRs flagged for human review, token and cost totals per harness ("not reported" where null). Review headers keep only the latest review per PR, so counts for windows that predate `reviews.jsonl` undercount re-reviews and have no durations or tokens.
Weekly routine command: `cd ~/workspace/ai/pr-overseer && python3 stats.py --since 7d`. Tests: `python3 -m pytest -q test_stats.py`.
