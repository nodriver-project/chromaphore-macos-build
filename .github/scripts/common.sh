#!/usr/bin/env bash
# Shared helpers for chromaphore-macos-build GitHub Actions jobs.
# Never enables `set -x` so secrets and decrypted content cannot leak into logs.

set -euo pipefail

export CHROMIUM_VERSION="${CHROMIUM_VERSION:-158.0.8127.36}"
export UC_TAG="${UC_TAG:-158.0.8127.36-1}"
export UC_MACOS_TAG="${UC_MACOS_TAG:-158.0.8127.88-1.1}"
export BUILD_ROOT="${BUILD_ROOT:-$HOME/chromaphore-build}"
export SRC_DIR="$BUILD_ROOT/src"
export OUT_DIR="$SRC_DIR/out/Default"
export NINJA_JOBS="${NINJA_JOBS:-3}"
export GOTOOLCHAIN=local

log() {
  printf '[%s] %s\n' "$(date -u '+%H:%M:%S')" "$*"
}

die() {
  printf '[%s] ERROR: %s\n' "$(date -u '+%H:%M:%S')" "$*" >&2
  exit 1
}

cleanup_runner() {
  log "Freeing runner disk space (probe.yml cleanup)"
  df -h /
  sudo rm -rf "${ANDROID_HOME:-/nonexistent}" || true
  local current
  current="$(xcode-select -p | sed 's#/Contents/Developer##')"
  for x in /Applications/Xcode*.app; do
    [ "$x" = "$current" ] || sudo rm -rf "$x"
  done
  xcrun simctl delete all >/dev/null 2>&1 || true
  sudo rm -rf /Library/Developer/CoreSimulator/Profiles/Runtimes/* || true
  sudo mdutil -a -i off >/dev/null 2>&1 || true
  df -h /
}

ensure_brew_tools() {
  local need=()
  command -v zstd >/dev/null 2>&1 || need+=(zstd)
  command -v gtimeout >/dev/null 2>&1 || need+=(coreutils)
  command -v go >/dev/null 2>&1 || need+=(go)
  command -v clang-format >/dev/null 2>&1 || need+=(clang-format)
  command -v ninja >/dev/null 2>&1 || need+=(ninja)
  command -v gperf >/dev/null 2>&1 || need+=(gperf)
  if [ "${#need[@]}" -gt 0 ]; then
    log "Installing Homebrew packages: ${need[*]}"
    HOMEBREW_NO_AUTO_UPDATE=1 brew install --quiet "${need[@]}"
  fi
}

# Selects an OpenSSL binary that supports -aes-256-cbc -pbkdf2 -iter 600000 -md sha256 -pass file:.
# Tests with a fixed dummy key file so the real build key is never touched during probing.
select_openssl() {
  local cand probe_key
  probe_key="$(mktemp "${RUNNER_TEMP:-/tmp}/openssl-probe.XXXXXX")"
  chmod 600 "$probe_key"
  printf 'probe-dummy-key\n' > "$probe_key"
  for cand in "$(command -v openssl 2>/dev/null || true)" \
              "/opt/homebrew/opt/openssl@3/bin/openssl" \
              "/usr/local/opt/openssl@3/bin/openssl"; do
    [ -n "$cand" ] && [ -x "$cand" ] || continue
    if printf 'probe' | "$cand" enc -aes-256-cbc -pbkdf2 -iter 1000 -md sha256 -salt -pass "file:$probe_key" 2>/dev/null \
       | "$cand" enc -d -aes-256-cbc -pbkdf2 -iter 1000 -md sha256 -pass "file:$probe_key" >/dev/null 2>&1; then
      rm -f "$probe_key"
      printf '%s\n' "$cand"
      return 0
    fi
  done
  rm -f "$probe_key"
  log "System openssl lacks -pbkdf2/-iter support; installing Homebrew openssl@3" >&2
  HOMEBREW_NO_AUTO_UPDATE=1 brew install --quiet openssl@3 >&2
  printf '%s/bin/openssl\n' "$(brew --prefix openssl@3)"
}

require_key_if_all() {
  unset MACOS_BUILD_KEY || true
  if [ "${SERIES:-none}" = "all" ]; then
    [ -n "${KEY_FILE:-}" ] || die "SERIES=all requires KEY_FILE"
    [ -f "$KEY_FILE" ] || die "SERIES=all key file not found"
    local key_len
    key_len="$(tr -d '\r\n' < "$KEY_FILE" | wc -c | tr -d ' ')"
    [ "$key_len" -ge 32 ] || die "Build key must be at least 32 bytes"
  fi
}

init_private_logs() {
  LOG_NAME="$1"
  ARTIFACT_LOG_DIR="${ARTIFACT_LOG_DIR:-${RUNNER_TEMP:-/tmp}/artifact-log}"
  PRIVATE_LOG_ROOT="${RUNNER_TEMP:-/tmp}/private-logs"
  PRIVATE_LOG_DIR="$PRIVATE_LOG_ROOT/logs"
  if [ "${SERIES:-none}" = "all" ]; then
    rm -rf "$PRIVATE_LOG_ROOT"
    mkdir -p "$PRIVATE_LOG_DIR"
    chmod 700 "$PRIVATE_LOG_ROOT" "$PRIVATE_LOG_DIR"
  fi
}

finalize_private_logs() {
  local rc=$?
  if [ "${SERIES:-none}" = "all" ] && [ -n "${PRIVATE_LOG_DIR:-}" ] && [ -d "$PRIVATE_LOG_DIR" ]; then
    if [ -n "$(ls -A "$PRIVATE_LOG_DIR" 2>/dev/null)" ]; then
      log "Encrypting private log artifact (${LOG_NAME:-private-log})"
      pack_dir "$PRIVATE_LOG_ROOT" "logs" "$ARTIFACT_LOG_DIR" "${LOG_NAME:-private-log}" || true
    fi
    rm -rf "$PRIVATE_LOG_ROOT"
  fi
  return "$rc"
}

# run_quiet_if_all <label> <log_file> <cmd...>
# When SERIES=all, captures stdout and stderr to <log_file> instead of the public job log.
run_quiet_if_all() {
  local label="$1" log_file="$2"
  shift 2
  if [ "${SERIES:-none}" = "all" ]; then
    local rc=0
    "$@" >> "$log_file" 2>&1 || rc=$?
    if [ "$rc" -ne 0 ]; then
      die "$label failed (exit $rc; details in encrypted log artifact)"
    fi
  else
    "$@"
  fi
}

# Where stderr of path-printing tools goes when SERIES=all: the encrypted private log if this job has one,
# otherwise nowhere. Pipe failures still fail the step through pipefail; only the messages are hidden.
private_err_sink() {
  if [ -n "${PRIVATE_LOG_DIR:-}" ] && [ -d "$PRIVATE_LOG_DIR" ]; then
    printf '%s\n' "$PRIVATE_LOG_DIR/archive-errors.log"
  else
    printf '/dev/null\n'
  fi
}

# pack_dir <parent_dir> <entry_name> <output_dir> <base_filename> [tar_extra_args...]
# Streams tar | zstd -3 (| openssl enc when SERIES=all) with no unencrypted intermediate file on disk.
pack_dir() {
  local parent="$1" entry="$2" out_dir="$3" base="$4"
  shift 4
  mkdir -p "$out_dir"
  if [ "${SERIES:-none}" = "all" ]; then
    require_key_if_all
    local openssl_bin
    openssl_bin="$(select_openssl)"
    local target="$out_dir/${base}.tar.zst.enc"
    log "Streaming encrypted archive -> $(basename "$target")"
    # tar names paths in its errors (disk full, unreadable file): keep them out of the public log.
    tar -C "$parent" "$@" -cf - "$entry" 2>>"$(private_err_sink)" \
      | zstd -T0 -3 \
      | "$openssl_bin" enc -aes-256-cbc -pbkdf2 -iter 600000 -md sha256 -salt \
          -pass "file:$KEY_FILE" -out "$target"
    (cd "$out_dir" && shasum -a 256 "$(basename "$target")" > SHA256SUMS.txt)
    ls -lh "$target"
  else
    local target="$out_dir/${base}.tar.zst"
    log "Streaming archive -> $(basename "$target")"
    tar -C "$parent" "$@" -cf - "$entry" \
      | zstd -T0 -3 -o "$target"
    (cd "$out_dir" && shasum -a 256 "$(basename "$target")" > SHA256SUMS.txt)
    ls -lh "$target"
  fi
}

# unpack_dir <artifact_dir> <base_filename> <dest_parent_dir>
# Verifies SHA-256, streams unpack, and deletes the archive immediately to free disk space.
unpack_dir() {
  local art_dir="$1" base="$2" dest_parent="$3"
  mkdir -p "$dest_parent"
  (cd "$art_dir" && shasum -a 256 -c SHA256SUMS.txt)
  if [ "${SERIES:-none}" = "all" ]; then
    require_key_if_all
    local openssl_bin
    openssl_bin="$(select_openssl)"
    local src="$art_dir/${base}.tar.zst.enc"
    [ -f "$src" ] || die "Expected encrypted artifact not found: $src"
    log "Streaming decrypt + extract <- $(basename "$src")"
    "$openssl_bin" enc -d -aes-256-cbc -pbkdf2 -iter 600000 -md sha256 \
      -pass "file:$KEY_FILE" -in "$src" \
      | zstd -d -T0 \
      | tar -C "$dest_parent" -xf - 2>>"$(private_err_sink)"
    rm -f "$src" "$art_dir/SHA256SUMS.txt"
  else
    local src="$art_dir/${base}.tar.zst"
    [ -f "$src" ] || die "Expected artifact not found: $src"
    log "Streaming extract <- $(basename "$src")"
    zstd -d -T0 -c "$src" | tar -C "$dest_parent" -xf -
    rm -f "$src" "$art_dir/SHA256SUMS.txt"
  fi
}

# apply_fixups: source fixes on top of the patch series, safe to repeat. prepare.sh calls it, and so does
# every build chunk, so a fix pushed after a run's source was packed reaches a resumed run without a new
# prepare and without recompiling what is already built.
#   1. Binary files of the public series. BSD patch skips "GIT binary patch" hunks without an error
#      (run 49147920172: the Markdown viewer's fonts were missing), so git apply adds each one.
#   2. patches/mac-port/*.patch: macOS port fixes that are not yet folded into the series.
#   3. private/mac-port/*.enc (SERIES=all only): encrypted macOS port fixes for private code.
# File times are kept stable across chunks (a stamp per patch version lives in out/Default/.fixups), so
# ninja rebuilds a fixed file once, not in every chunk.
apply_fixups() {
  [ "${SERIES:-none}" != "none" ] || return 0
  local stamp_dir="$OUT_DIR/.fixups" p f sha stamp added=0
  mkdir -p "$stamp_dir"
  shopt -s nullglob
  local series_patches=("$REPO_ROOT"/patches/public/0*.patch)
  local port_patches=("$REPO_ROOT"/patches/mac-port/*.patch)
  shopt -u nullglob

  for p in "${series_patches[@]}"; do
    grep -q '^GIT binary patch' "$p" || continue
    while IFS= read -r f; do
      [ -e "$SRC_DIR/$f" ] && continue
      (cd "$SRC_DIR" && git apply -p1 --include="$f" "$p") \
        || die "Could not add binary file $f from $(basename "$p")"
      # An old fixed time: the file is new to the build either way, and must never look newer than
      # outputs a previous chunk already made from it.
      touch -t 202601010000 "$SRC_DIR/$f"
      added=$((added + 1))
    done < <(awk '/^diff --git a\//{path=substr($3,3)} /^GIT binary patch/{print path}' "$p")
  done
  [ "$added" -eq 0 ] || log "Fixups: added $added binary files the patch tool had skipped"

  for p in "${port_patches[@]}"; do
    if patch -p1 -R -f -s --dry-run -d "$SRC_DIR" -i "$p" </dev/null >/dev/null 2>&1; then
      continue  # this source already has it
    fi
    # With series=all the source holds private changes, and patch reports where hunks landed in them:
    # its output goes to the encrypted log, never the public one.
    local sink=/dev/stdout
    [ "${SERIES:-none}" != "all" ] || sink="$(private_err_sink)"
    if ! patch -p1 -f --dry-run --no-backup-if-mismatch -d "$SRC_DIR" -i "$p" </dev/null >>"$sink" 2>&1; then
      die "Mac-port patch failed dry-run: $(basename "$p")"
    fi
    patch -p1 -f -s --no-backup-if-mismatch -d "$SRC_DIR" -i "$p" </dev/null >>"$sink" 2>&1
    sha="$(shasum -a 256 "$p" | cut -c1-16)"
    stamp="$stamp_dir/$(basename "$p").$sha"
    [ -e "$stamp" ] || : > "$stamp"
    while IFS= read -r f; do
      touch -r "$stamp" "$SRC_DIR/$f"
    done < <(sed -n 's#^+++ b/##p' "$p")
    log "Fixups: applied $(basename "$p")"
  done

  if [ "${SERIES:-none}" = "all" ]; then
    require_key_if_all
    shopt -s nullglob
    local priv_port_encs=("$REPO_ROOT"/private/mac-port/*.enc)
    shopt -u nullglob
    if [ "${#priv_port_encs[@]}" -gt 0 ]; then
      local openssl_bin priv_tmp sink total idx enc plain
      openssl_bin="$(select_openssl)"
      sink="$(private_err_sink)"
      priv_tmp="$(mktemp -d "${RUNNER_TEMP:-/tmp}/priv-fixup.XXXXXX")"
      chmod 700 "$priv_tmp"

      total="${#priv_port_encs[@]}"
      idx=0
      for enc in "${priv_port_encs[@]}"; do
        idx=$((idx + 1))
        plain="$priv_tmp/current.patch"
        if ! "$openssl_bin" enc -d -aes-256-cbc -pbkdf2 -iter 600000 -md sha256 \
             -pass "file:$KEY_FILE" -in "$enc" -out "$plain" </dev/null >>"$sink" 2>&1; then
          rm -rf "$priv_tmp"
          die "Private fixup ${idx}/${total} failed to decrypt"
        fi
        if patch -p1 -R -f -s --dry-run -d "$SRC_DIR" -i "$plain" </dev/null >/dev/null 2>&1; then
          rm -f "$plain"
          continue
        fi
        if ! patch -p1 -f --dry-run --no-backup-if-mismatch -d "$SRC_DIR" -i "$plain" </dev/null >>"$sink" 2>&1; then
          rm -rf "$priv_tmp"
          die "Private fixup ${idx}/${total} failed dry-run"
        fi
        if ! patch -p1 -f -s --no-backup-if-mismatch -d "$SRC_DIR" -i "$plain" </dev/null >>"$sink" 2>&1; then
          rm -rf "$priv_tmp"
          die "Private fixup ${idx}/${total} failed to apply"
        fi
        if command -v shasum >/dev/null 2>&1; then
          sha="$(shasum -a 256 "$enc" 2>>"$sink" | cut -c1-16)"
        else
          sha="$(sha256sum "$enc" 2>>"$sink" | cut -c1-16)"
        fi
        if [ -z "$sha" ]; then
          rm -rf "$priv_tmp"
          die "Private fixup ${idx}/${total} failed to hash"
        fi
        stamp="$stamp_dir/$(printf 'private-%04d.%s' "$idx" "$sha")"
        [ -e "$stamp" ] || : > "$stamp"
        while IFS= read -r f; do
          [ -n "$f" ] && [ -e "$SRC_DIR/$f" ] && touch -r "$stamp" "$SRC_DIR/$f" 2>>"$sink" || true
        done < <(sed -n 's#^+++ b/##p' "$plain" | cut -f1)
        rm -f "$plain"
        log "Applied private fixup ${idx}/${total}"
      done
      rm -rf "$priv_tmp"
    fi
  fi
}

# Links Homebrew host tools (and bootstrapped gn) where Chromium expects its binaries. Idempotent.
# Node is fetched directly from Chromium's GCS bucket via tools/fetch_gcs_deps.py (v24.12.0).
link_system_tools() {
  cd "$SRC_DIR"
  mkdir -p \
    third_party/gperf/cipd/bin \
    third_party/dawn/tools/golang/mac-arm64/bin \
    buildtools/mac_arm64-format \
    buildtools/mac
  ln -sf "$(command -v gperf)" third_party/gperf/cipd/bin/gperf
  ln -sf "$(command -v go)" third_party/dawn/tools/golang/mac-arm64/bin/go
  ln -sf "$(command -v clang-format)" buildtools/mac_arm64-format/clang-format
  if [ -x "$OUT_DIR/gn" ]; then
    ln -sf "$OUT_DIR/gn" buildtools/mac/gn
  fi
}

setup_toolchain_env() {
  SDKROOT="$(xcrun --show-sdk-path)"
  [ -d "$SDKROOT" ] || die "Failed to resolve SDKROOT via xcrun --show-sdk-path"
  export SDKROOT
  local bin="$SRC_DIR/third_party/llvm-build/Release+Asserts/bin"
  if [ -x "$bin/clang" ]; then
    export CC="$bin/clang"
    export CXX="$bin/clang++"
    export AR="$bin/llvm-ar"
    export NM="$bin/llvm-nm"
  fi
}
