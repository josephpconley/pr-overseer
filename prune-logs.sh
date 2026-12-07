#!/bin/bash
# Drop cron.log lines older than 7 days and test-refactor.log lines older than 35 days (weekly job: keep
# ~5 runs); delete other log files 7+ days old. reviews.jsonl (usage log read by stats.py) is never deleted;
# only lines older than 90 days are trimmed. DRY=1 to preview.
D=$(cd "$(dirname "$0")" && pwd)/logs; LOG=$D/cron.log; TLOG=$D/test-refactor.log
CUT=$(date -d '7 days ago' -Iseconds)
TCUT=$(date -d '35 days ago' -Iseconds)
ULOG=$D/reviews.jsonl; UCUT=$(date -u -d '90 days ago' +%Y-%m-%dT%H:%M:%SZ)
# keep lines whose "ts" is >= cutoff (ISO-Z strings sort lexically); lines without a ts are kept
UKEEP='{ if (match($0, /"ts":"[^"]+"/)) { t=substr($0, RSTART+6, RLENGTH-7); if (t < c) next } print }'
if [ "${DRY:-0}" = 1 ]; then
  echo "cron.log lines that would be dropped (< $CUT): $(awk -v c="$CUT" '$1<c' "$LOG" 2>/dev/null | wc -l)"
  echo "test-refactor.log lines that would be dropped (< $TCUT): $(awk -v c="$TCUT" '$1<c' "$TLOG" 2>/dev/null | wc -l)"
  UTOT=$(wc -l < "$ULOG" 2>/dev/null || echo 0); UK=$(awk -v c="$UCUT" "$UKEEP" "$ULOG" 2>/dev/null | wc -l)
  echo "reviews.jsonl lines that would be dropped (< $UCUT): $((UTOT - UK)) of $UTOT"
  find "$D" -maxdepth 1 -type f \( -name '*.log*' -o -name '*.txt' \) ! -name cron.log ! -name test-refactor.log ! -name reviews.jsonl -mtime +6 -print
  exit 0
fi
[ -f "$LOG" ] && awk -v c="$CUT" '$1>=c' "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
[ -f "$TLOG" ] && awk -v c="$TCUT" '$1>=c' "$TLOG" > "$TLOG.tmp" && mv "$TLOG.tmp" "$TLOG"
[ -f "$ULOG" ] && awk -v c="$UCUT" "$UKEEP" "$ULOG" > "$ULOG.tmp" && mv "$ULOG.tmp" "$ULOG"
find "$D" -maxdepth 1 -type f \( -name '*.log*' -o -name '*.txt' \) ! -name cron.log ! -name test-refactor.log ! -name reviews.jsonl -mtime +6 -delete
