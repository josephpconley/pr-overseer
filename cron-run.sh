#!/bin/bash
# Node/pnpm for repo git hooks (e.g. a pre-commit hook that runs pnpm)
ROOT=$(cd "$(dirname "$0")" && pwd)
export PATH="$HOME/.nvm/versions/node/v24.22.3/bin:$HOME/.local/share/pnpm:$HOME/bin:$HOME/.local/bin:$PATH"
# Run pr-overseer-review; append timestamped output to logs/cron.log ONLY when there was action:
# non-zero exit, "Reviews written:" (review.py success summary), or any "!" warning/error line.
# Idle scans ("No reviews written." with no warnings) write nothing.
LOG=$ROOT/logs/cron.log
mkdir -p "$ROOT/logs"
# Up to OVERSEER_SLOTS review loops run at once (default 2). Each tick takes the first free slot; when
# every slot is busy the tick exits silently. Loops skip PRs another loop is already on (per-PR locks in
# review.py), so a long review only occupies its own slot and is never cut off by the schedule.
SLOTS=${OVERSEER_SLOTS:-2}
got=""
for ((i = 0; i < SLOTS; i++)); do
  exec 9>"$ROOT/.cron-slot-$i.lock"
  if flock -n 9; then got=$i; break; fi
  exec 9>&-
done
[ -n "$got" ] || exit 0   # all slots busy: skip silently
TMP=$(mktemp) || exit 1
trap 'rm -f "$TMP"' EXIT
if command -v pr-overseer-review >/dev/null 2>&1; then
  pr-overseer-review --max-reviews 3 >"$TMP" 2>&1
else
  python3 "$ROOT/review.py" --max-reviews 3 >"$TMP" 2>&1
fi
rc=$?
# Health file (logs/health.json) + consecutive-failure alarm. A flock skip already
# exited above and is not a failure. Health errors must not hide the tick.
python3 "$ROOT/health.py" --record --exit-code "$rc" --log-file "$TMP" || true
if [ "$rc" -ne 0 ] || grep -q '^Reviews written:' "$TMP" || grep -qE '^\s*!|^warning:' "$TMP"; then
  # flock on the log: two slots finishing together must not interleave their blocks.
  { echo "===== run start (slot $got) ====="; cat "$TMP"; echo "===== run end (slot $got, exit $rc) ====="; } \
    | while IFS= read -r line; do printf '%s %s\n' "$(date -Iseconds)" "$line"; done \
    | flock "$LOG.lock" tee -a "$LOG" >/dev/null
fi
