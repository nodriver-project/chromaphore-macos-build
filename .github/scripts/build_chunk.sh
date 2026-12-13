#!/usr/bin/env bash
# Runs one time-boxed ninja build chunk (~5h15m from job start), then archives
# out/Default for the next chained job (or package job when finished).

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
source "$REPO_ROOT/.github/scripts/common.sh"

SERIES="${SERIES:-none}"
JOB_START_EPOCH="${JOB_START_EPOCH:-$(date +%s)}"
# 6h hard runner limit (21600s); stop ninja at 5h15m (18900s) from job start,
# leaving 45m to pack and upload out/Default.
MAX_JOB_ELAPSED_SEC="${MAX_JOB_ELAPSED_SEC:-18900}"
ARTIFACT_SRC_DIR="${ARTIFACT_SRC_DIR:-$RUNNER_TEMP/artifact-src}"
ARTIFACT_OUT_IN_DIR="${ARTIFACT_OUT_IN_DIR:-$RUNNER_TEMP/artifact-out-in}"
ARTIFACT_OUT_OUT_DIR="${ARTIFACT_OUT_OUT_DIR:-$RUNNER_TEMP/artifact-out-out}"

require_key_if_all
ensure_brew_tools

log "Unpacking immutable source + toolchain"
unpack_dir "$ARTIFACT_SRC_DIR" "chromaphore-src" "$BUILD_ROOT"
df -h /

log "Unpacking previous out/Default state"
mkdir -p "$SRC_DIR/out"
unpack_dir "$ARTIFACT_OUT_IN_DIR" "chromaphore-out" "$SRC_DIR/out"
df -h /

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

set +e
gtimeout -k 5m -s SIGTERM "${REMAINING}s" \
  ninja -C out/Default -j "$NINJA_JOBS" chrome chromedriver
NINJA_RC=$?
set -e

if [ "$NINJA_RC" -eq 0 ]; then
  log "Ninja finished building chrome and chromedriver"
  STATUS="finished"
elif [ "$NINJA_RC" -eq 124 ] || [ "$NINJA_RC" -eq 143 ]; then
  log "Ninja reached time budget (exit $NINJA_RC); saving state for next chunk"
  STATUS="running"
else
  die "Ninja failed with exit code $NINJA_RC"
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

log "Build chunk complete (status=$STATUS)"
df -h /
