#!/usr/bin/env bash
# Runs one time-boxed ninja build chunk (~5h15m from job start), then archives
# out/Default for the next chained job (or package job when finished).

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
source "$REPO_ROOT/.github/scripts/common.sh"

SERIES="${SERIES:-none}"
CHUNK_ID="${CHUNK_ID:-00}"
JOB_START_EPOCH="${JOB_START_EPOCH:-$(date +%s)}"
# 6h hard runner limit (21600s); stop ninja at 5h15m (18900s) from job start,
# leaving 45m to pack and upload out/Default.
MAX_JOB_ELAPSED_SEC="${MAX_JOB_ELAPSED_SEC:-18900}"
PROGRESS_INTERVAL_SEC="${PROGRESS_INTERVAL_SEC:-180}"
ARTIFACT_SRC_DIR="${ARTIFACT_SRC_DIR:-$RUNNER_TEMP/artifact-src}"
ARTIFACT_OUT_IN_DIR="${ARTIFACT_OUT_IN_DIR:-$RUNNER_TEMP/artifact-out-in}"
ARTIFACT_OUT_OUT_DIR="${ARTIFACT_OUT_OUT_DIR:-$RUNNER_TEMP/artifact-out-out}"

init_private_logs "build-${CHUNK_ID}-log"
trap finalize_private_logs EXIT

require_key_if_all
ensure_brew_tools

log "Unpacking immutable source + toolchain"
unpack_dir "$ARTIFACT_SRC_DIR" "chromaphore-src" "$BUILD_ROOT"
df -h /

log "Unpacking previous out/Default state"
mkdir -p "$SRC_DIR/out"
unpack_dir "$ARTIFACT_OUT_IN_DIR" "chromaphore-out" "$SRC_DIR/out"
df -h /

apply_fixups
remove_unbranded_bundles "$SRC_DIR/out/Default" "$SRC_DIR"
link_system_tools
setup_toolchain_env

NOW="$(date +%s)"
REMAINING="$(( MAX_JOB_ELAPSED_SEC - (NOW - JOB_START_EPOCH) ))"
log "Remaining ninja time budget: ${REMAINING}s (NINJA_JOBS=${NINJA_JOBS})"
if [ "$REMAINING" -lt 300 ]; then
  die "Less than 5 minutes remaining before pack deadline (${REMAINING}s)"
fi

export NINJA_STATUS="[%f/%t %p] "
cd "$SRC_DIR"

parse_ninja_progress() {
  local logfile="$1"
  [ -f "$logfile" ] || { printf 'waiting'; return 0; }
  local last
  last="$(tr '\r' '\n' < "$logfile" | grep -oE '^\[[0-9]+/[0-9]+ +[0-9]+%\]' | tail -n 1 || true)"
  if [ -n "$last" ]; then
    printf '%s' "$last"
  else
    printf 'starting'
  fi
}

if [ "$SERIES" = "all" ]; then
  NINJA_LOG="$PRIVATE_LOG_DIR/ninja.log"
  : > "$NINJA_LOG"
  log "Starting ninja (SERIES=all; full output redirected to encrypted log artifact)"
  set +e
  gtimeout -k 5m -s SIGTERM "${REMAINING}s" \
    ninja -C out/Default -j "$NINJA_JOBS" -k 0 chrome chromedriver > "$NINJA_LOG" 2>&1 &
  NINJA_PID=$!
  last_report="$(date +%s)"
  while kill -0 "$NINJA_PID" 2>/dev/null; do
    sleep 5
    now_s="$(date +%s)"
    if [ $((now_s - last_report)) -ge "$PROGRESS_INTERVAL_SEC" ]; then
      log "Ninja progress: $(parse_ninja_progress "$NINJA_LOG")"
      last_report="$now_s"
    fi
  done
  wait "$NINJA_PID"
  NINJA_RC=$?
  set -e
  log "Ninja final progress: $(parse_ninja_progress "$NINJA_LOG")"
else
  # -k 0: keep building everything that can still build after a failure, so one chunk shows every
  # compile error and the work done is kept (the state is packed below even when ninja fails).
  PUBLIC_NINJA_LOG="$RUNNER_TEMP/ninja.log"
  set +e
  gtimeout -k 5m -s SIGTERM "${REMAINING}s" \
    ninja -C out/Default -j "$NINJA_JOBS" -k 0 chrome chromedriver 2>&1 | tee "$PUBLIC_NINJA_LOG"
  NINJA_RC=${PIPESTATUS[0]}
  set -e
fi

if [ "$NINJA_RC" -eq 0 ]; then
  log "Ninja finished building chrome and chromedriver"
  STATUS="finished"
elif [ "$NINJA_RC" -eq 124 ] || [ "$NINJA_RC" -eq 143 ]; then
  log "Ninja reached time budget (exit $NINJA_RC); saving state for next chunk"
  STATUS="running"
else
  # Don't stop here: pack the state first so a fixed rerun can resume from it. The action fails the job
  # after the upload when status is "failed".
  STATUS="failed"
  if [ "$SERIES" = "all" ]; then
    log "Ninja failed with exit code $NINJA_RC (details in encrypted log artifact); saving state"
  else
    log "Ninja failed with exit code $NINJA_RC; saving state. Failed steps:"
    grep -c '^FAILED:' "$PUBLIC_NINJA_LOG" | sed 's/^/  count: /' || true
    grep '^FAILED:' "$PUBLIC_NINJA_LOG" | cut -c1-160 | head -60 || true
  fi
fi

if [ -n "${GITHUB_OUTPUT:-}" ]; then
  printf 'status=%s\n' "$STATUS" >> "$GITHUB_OUTPUT"
fi

log "Disk usage before packing out/Default"
du -sh "$OUT_DIR"
df -h /

# Move out/Default aside and drop the immutable src tree to maximize disk
# headroom before streaming out/Default into the artifact archive.
mv "$OUT_DIR" "$BUILD_ROOT/Default"
rm -rf "$SRC_DIR"
pack_dir "$BUILD_ROOT" "Default" "$ARTIFACT_OUT_OUT_DIR" "chromaphore-out"

log "Build chunk ${CHUNK_ID} complete (status=$STATUS)"
df -h /
