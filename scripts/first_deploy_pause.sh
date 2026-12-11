#!/usr/bin/env bash
# Restart only after the scheduler acknowledges PAUSE and runnable work is idle.
# Held and future-scheduled queued jobs do not block; running jobs always do.
set -euo pipefail
: "${BOT_OFFICE_DATA_DIR:?set BOT_OFFICE_DATA_DIR to the controller data directory}"
DB="$BOT_OFFICE_DATA_DIR/agentdesk.sqlite3"
[ -f "$DB" ] || { echo "abort: no database at the pinned data dir" >&2; exit 2; }
UNIT="${BOT_OFFICE_UNIT:-bot-office}"
WAIT="${BOT_OFFICE_QUIESCE_SECONDS:-900}"
HEALTH_URL="${BOT_OFFICE_HEALTH_URL:-http://127.0.0.1:8787/healthz}"

busy() { # Fail closed on database errors. auto_cap is held even if its deadline has passed.
  python3 -c 'import sqlite3,sys,pathlib; from datetime import datetime,timezone; c=sqlite3.connect(pathlib.Path(sys.argv[1]).resolve().as_uri()+"?mode=ro",uri=True); now=datetime.now(timezone.utc).isoformat(); print(c.execute("SELECT COUNT(*) FROM jobs WHERE status = ? OR (status = ? AND COALESCE(failure_kind, ?) != ? AND (not_before IS NULL OR not_before <= ?))", ("running", "queued", "", "auto_cap", now)).fetchone()[0])' "$DB"
}
acknowledged() {
  curl -fsS --max-time 3 "$HEALTH_URL" | python3 -c 'import json,sys; h=json.load(sys.stdin); sys.exit(0 if h.get("ok") is True and h.get("pause_requested") is True and h.get("paused") is True else 1)'
}

# Do not take ownership of an existing maintenance pause.
PAUSE="$BOT_OFFICE_DATA_DIR/PAUSE"
(set -C; : > "$PAUSE") 2>/dev/null || { echo "abort: PAUSE already exists or cannot be created" >&2; exit 1; }
pause_inode="$(stat -c %i "$PAUSE")"
stopping=0
cleanup() {
  if [ "$stopping" = 0 ] && [ -f "$PAUSE" ] && [ "$(stat -c %i "$PAUSE")" = "$pause_inode" ]; then
    rm -- "$PAUSE"
  fi
}
trap cleanup EXIT
waited=0
until acknowledged && [ "$(busy)" = 0 ]; do
  [ "$waited" -ge "$WAIT" ] && { echo "abort: scheduler not paused or jobs running or due; nothing stopped" >&2; exit 1; }
  sleep 1; waited=$((waited + 1))
done
sleep "${BOT_OFFICE_RECHECK_SECONDS:-5}"
acknowledged || { echo "abort: scheduler pause not acknowledged; nothing stopped" >&2; exit 1; }
n="$(busy)"
if [ "$n" != 0 ]; then
  echo "abort: $n job(s) running or due at the second check; nothing stopped or started" >&2
  exit 1
fi
stopping=1  # Once stopping begins, leave PAUSE in place on any failure.
systemctl --user stop "$UNIT"
systemctl --user start "$UNIT"
echo "started paused; check /healthz, then rm \"\$BOT_OFFICE_DATA_DIR/PAUSE\""
