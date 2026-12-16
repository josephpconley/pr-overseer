#!/bin/bash
# Comment trigger tick (cron every 2 min): a "/overseer review" PR comment runs a URL review of that PR.
# Appends timestamped output to logs/cron.log only when the tick did something (comment_triggers.py
# prints nothing when idle). Its own lock: a long review makes later ticks skip, not pile up. The review
# itself only waits on that one PR's lock (if a cron slot is on it), not on other reviews.
ROOT=$(cd "$(dirname "$0")" && pwd)
export PATH="$HOME/.nvm/versions/node/v24.22.3/bin:$HOME/.local/share/pnpm:$HOME/bin:$HOME/.local/bin:$PATH"
LOG=$ROOT/logs/cron.log
mkdir -p "$ROOT/logs"
exec 9>"$ROOT/.comment-trigger.lock"
flock -n 9 || exit 0
TMP=$(mktemp) || exit 1
trap 'rm -f "$TMP"' EXIT
python3 "$ROOT/comment_triggers.py" >"$TMP" 2>&1
rc=$?
if [ "$rc" -ne 0 ] || [ -s "$TMP" ]; then
  { echo "===== comment-trigger tick start ====="; cat "$TMP"; echo "===== comment-trigger tick end (exit $rc) ====="; } \
    | while IFS= read -r line; do printf '%s %s\n' "$(date -Iseconds)" "$line"; done \
    | flock "$LOG.lock" tee -a "$LOG" >/dev/null
fi
