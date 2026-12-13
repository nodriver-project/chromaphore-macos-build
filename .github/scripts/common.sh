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
  command -v node >/dev/null 2>&1 || need+=(node)
  if [ "${#need[@]}" -gt 0 ]; then
    log "Installing Homebrew packages: ${need[*]}"
    HOMEBREW_NO_AUTO_UPDATE=1 brew install --quiet "${need[@]}"
  fi
}

# Selects an OpenSSL binary that supports -aes-256-cbc -pbkdf2 -iter 600000 -md sha256.
# Tests with a fixed dummy key so MACOS_BUILD_KEY is never touched during probing.
select_openssl() {
  local cand
  for cand in "$(command -v openssl 2>/dev/null || true)" \
              "/opt/homebrew/opt/openssl@3/bin/openssl" \
              "/usr/local/opt/openssl@3/bin/openssl"; do
    [ -n "$cand" ] && [ -x "$cand" ] || continue
    if printf 'probe' | DUMMY_PROBE_KEY=probe "$cand" enc -aes-256-cbc -pbkdf2 -iter 1000 -md sha256 -salt -pass env:DUMMY_PROBE_KEY 2>/dev/null \
       | DUMMY_PROBE_KEY=probe "$cand" enc -d -aes-256-cbc -pbkdf2 -iter 1000 -md sha256 -pass env:DUMMY_PROBE_KEY >/dev/null 2>&1; then
      printf '%s\n' "$cand"
      return 0
    fi
  done
  log "System openssl lacks -pbkdf2/-iter support; installing Homebrew openssl@3"
  HOMEBREW_NO_AUTO_UPDATE=1 brew install --quiet openssl@3
  printf '%s/bin/openssl\n' "$(brew --prefix openssl@3)"
}

require_key_if_all() {
  if [ "${SERIES:-none}" = "all" ]; then
    [ -n "${MACOS_BUILD_KEY:-}" ] || die "SERIES=all requires the MACOS_BUILD_KEY secret"
  fi
}

# pack_dir <parent_dir> <entry_name> <output_dir> <base_filename> [tar_extra_args...]
# Streams tar | zstd (| openssl enc when SERIES=all) with no unencrypted intermediate file on disk.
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
    tar -C "$parent" "$@" -cf - "$entry" \
      | zstd -T0 -9 \
      | "$openssl_bin" enc -aes-256-cbc -pbkdf2 -iter 600000 -md sha256 -salt \
          -pass env:MACOS_BUILD_KEY -out "$target"
    (cd "$out_dir" && shasum -a 256 "$(basename "$target")" > SHA256SUMS.txt)
    ls -lh "$target"
  else
    local target="$out_dir/${base}.tar.zst"
    log "Streaming archive -> $(basename "$target")"
    tar -C "$parent" "$@" -cf - "$entry" \
      | zstd -T0 -9 -o "$target"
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
      -pass env:MACOS_BUILD_KEY -in "$src" \
      | zstd -d -T0 \
      | tar -C "$dest_parent" -xf -
    rm -f "$src" "$art_dir/SHA256SUMS.txt"
  else
    local src="$art_dir/${base}.tar.zst"
    [ -f "$src" ] || die "Expected artifact not found: $src"
    log "Streaming extract <- $(basename "$src")"
    zstd -d -T0 -c "$src" | tar -C "$dest_parent" -xf -
    rm -f "$src" "$art_dir/SHA256SUMS.txt"
  fi
}

# Links Homebrew host tools where Chromium expects its CIPD binaries. Idempotent.
link_system_tools() {
  cd "$SRC_DIR"
  mkdir -p \
    third_party/node/mac_arm64/node-darwin-arm64/bin \
    third_party/gperf/cipd/bin \
    third_party/dawn/tools/golang/mac-arm64/bin \
    buildtools/mac-arm64-format \
    buildtools/mac_arm64
  ln -sf "$(command -v node)" third_party/node/mac_arm64/node-darwin-arm64/bin/node
  ln -sf "$(command -v gperf)" third_party/gperf/cipd/bin/gperf
  ln -sf "$(command -v go)" third_party/dawn/tools/golang/mac-arm64/bin/go
  ln -sf "$(command -v clang-format)" buildtools/mac-arm64-format/clang-format
  if [ -x "$OUT_DIR/gn" ]; then
    ln -sf "$OUT_DIR/gn" buildtools/mac_arm64/gn
  fi
}

setup_toolchain_env() {
  local bin="$SRC_DIR/third_party/llvm-build/Release+Asserts/bin"
  if [ -x "$bin/clang" ]; then
    export CC="$bin/clang"
    export CXX="$bin/clang++"
    export AR="$bin/llvm-ar"
    export NM="$bin/llvm-nm"
  fi
}
