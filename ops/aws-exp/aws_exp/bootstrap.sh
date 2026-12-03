# --- static body (aws-exp prepends a block of quoted VAR=value lines above) ---
# Runs as EC2 user-data on a Spot instance. No credentials here: S3 access comes from the instance role.
# Contract (same as the Railway runner): the command runs in WORK with $OUT_DIR and $NPROCS set;
# OUT_DIR/_job_meta.json gets {"job_key","rc","seconds","cpus","state"}; DONE.json + status.json mark the end.
# The instance always ends with "shutdown -h now", and shutdown behavior is "terminate".
set -uo pipefail

ROOT=${EXP_ROOT:-/opt/exp}
SHUTDOWN=${EXP_SHUTDOWN:-shutdown}
IMDS=${EXP_IMDS:-http://169.254.169.254}
PREFIX="jobs/$JOB_ID"
S3="s3://$BUCKET/$PREFIX"
LOG="$ROOT/job.log"
OUT_DIR="$ROOT/out"
WORK="$ROOT/work"
mkdir -p "$ROOT" "$OUT_DIR" "$WORK"
exec >>"$LOG" 2>&1
echo "[aws-exp] job $JOB_ID starting $(date -u +%FT%TZ)"

# Layer 1 of the hard limit: power off at the deadline no matter what happens below.
now=$(date +%s)
halt_min=$(( (DEADLINE_EPOCH - now + 59) / 60 ))
[ "$halt_min" -lt 1 ] && halt_min=1
$SHUTDOWN -h "+$halt_min" "aws-exp max-hours reached" || echo "[aws-exp] WARN: could not schedule shutdown"

retry() { local i; for i in 1 2 3 4 5; do "$@" && return 0; sleep $((i * 3)); done; return 1; }
up() { retry aws s3 cp --only-show-errors "$1" "$S3/$2" || { echo "[aws-exp] WARN: upload $2 failed"; return 1; }; }

write_status() {  # state rc
  printf '{"job_id":"%s","state":"%s","rc":%s,"ts":"%s"}\n' "$JOB_ID" "$1" "$2" "$(date -u +%FT%TZ)" >"$ROOT/status.json"
  up "$ROOT/status.json" status.json
}

ship_out() {  # returns nonzero if results could not be delivered
  [ -d "$OUT_DIR" ] || return 0
  # cp --recursive, not sync: sync lists the bucket, and the instance role may only write objects
  retry aws s3 cp --recursive --only-show-errors "$OUT_DIR" "$S3/results/" || { echo "[aws-exp] WARN: results upload failed"; return 1; }
  tar -czf "$ROOT/out.tar.gz" -C "$ROOT" out && up "$ROOT/out.tar.gz" out.tar.gz
}

spot_notice() {  # prints the action if AWS has scheduled a Spot interruption
  local tok
  tok=$(curl -s -m 2 -X PUT "$IMDS/latest/api/token" -H "X-aws-ec2-metadata-token-ttl-seconds: 300") || return 1
  curl -sf -m 2 -H "X-aws-ec2-metadata-token: $tok" "$IMDS/latest/meta-data/spot/instance-action"
}

# Ship the log every 30 s. On a Spot interruption notice (2 min warning) stop the job; the main flow then
# uploads partial results and writes the one final status.
(
  while sleep "${EXP_SHIP_SECS:-30}"; do
    up "$LOG" job.log
    if spot_notice >/dev/null 2>&1; then
      echo "[aws-exp] Spot interruption notice: stopping the job to save partial results"
      touch "$ROOT/interrupted"
      [ -s "$ROOT/job.pid" ] && kill -TERM "$(cat "$ROOT/job.pid")" 2>/dev/null
      break
    fi
  done
) &
SHIPPER=$!

finish() {  # state rc
  local state=$1 rc=$2 secs=$(( $(date +%s) - START ))
  [ -e "$ROOT/interrupted" ] && state=interrupted
  printf '{"job_key":"%s","rc":%s,"seconds":%s,"cpus":%s,"state":"%s"}\n' \
    "$JOB_ID" "$rc" "$secs" "$(nproc)" "$state" >"$OUT_DIR/_job_meta.json"
  echo "[aws-exp] finished state=$state rc=$rc seconds=$secs"
  kill "$SHIPPER" 2>/dev/null
  [ -e "$ROOT/interrupted" ] && state=interrupted
  ship_out || state=upload_failed
  up "$LOG" job.log
  write_status "$state" "$rc"
  cp "$ROOT/status.json" "$ROOT/DONE.json" && up "$ROOT/DONE.json" DONE.json
  $SHUTDOWN -h now "aws-exp job finished"
  exit 0
}

START=$(date +%s)
write_status running null

# Source: a tarball uploaded by aws-exp, a git clone, or none (--cmd alone runs in an empty WORK).
# The tarball comes through a presigned GET URL made by the runner: the instance role can only write objects.
if [ "$SRC_KIND" = none ]; then
  :
elif [ "$SRC_KIND" = url ]; then
  if retry curl -fsS --max-time 600 -o "$ROOT/in.tar.gz" "$SRC_URL" && tar -xzf "$ROOT/in.tar.gz" -C "$WORK"; then
    echo "[aws-exp] payload downloaded via presigned URL ($(stat -c %s "$ROOT/in.tar.gz") bytes)"
  else
    echo "[aws-exp] payload download via presigned URL failed"
    finish setup_failed 97
  fi
else
  command -v git >/dev/null || dnf -y -q install git || finish setup_failed 97
  git clone -q "$REPO" "$WORK" || finish setup_failed 97
  if [ -n "$REF" ]; then git -C "$WORK" checkout -q "$REF" || finish setup_failed 97; fi
fi

if [ "$SETUP_PY" = 1 ]; then
  echo "[aws-exp] provisioning Python $PY_VERSION with uv"
  export UV_INSTALL_DIR=/usr/local/bin HOME=${HOME:-/root}
  { command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh; } \
    && uv venv -q --python "$PY_VERSION" "$ROOT/venv" || finish setup_failed 98
  req="$WORK/requirements.txt"
  [ -f "$req" ] || { printf '%s\n' "$DEFAULT_REQS" >"$ROOT/requirements-default.txt"; req="$ROOT/requirements-default.txt"; }
  VIRTUAL_ENV="$ROOT/venv" uv pip install -q -r "$req" || finish setup_failed 98
  export PATH="$ROOT/venv/bin:$PATH" VIRTUAL_ENV="$ROOT/venv"
fi

# Layer 2: the command itself is killed GRACE seconds before the deadline so results still upload.
budget=$(( DEADLINE_EPOCH - $(date +%s) - GRACE_SECS ))
[ "$budget" -lt 1 ] && budget=1
export OUT_DIR NPROCS="${NPROCS:-$(nproc)}" EXP_JOB_ID="$JOB_ID"
printf '%s' "$JOB_ENV_B64" | base64 -d >"$ROOT/job.env"
cd "$WORK"
[ -e "$ROOT/interrupted" ] && finish interrupted null
echo "[aws-exp] running command (time limit ${budget}s)"
# --env values are sourced only inside the job's own shell, so they cannot change the limits above.
timeout --signal=TERM --kill-after=60 "$budget" \
  bash -c '. "$1"; eval "$2"' job "$ROOT/job.env" "$(printf '%s' "$CMD_B64" | base64 -d)" &
echo $! >"$ROOT/job.pid"
wait "$!"
rc=$?
if [ "$rc" = 124 ] || [ "$rc" = 137 ]; then finish timeout "$rc"; fi
finish done "$rc"
