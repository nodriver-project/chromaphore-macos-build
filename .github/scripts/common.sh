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

_FIXUP_TMP_DIRS=()
_PREV_EXIT_TRAP=""

cleanup_fixup_tmps() {
  local d
  for d in "${_FIXUP_TMP_DIRS[@]+"${_FIXUP_TMP_DIRS[@]}"}"; do
    [ -n "$d" ] && rm -rf "$d"
  done
  _FIXUP_TMP_DIRS=()
}

_run_fixup_exit_trap() {
  local rc=$?
  cleanup_fixup_tmps
  if [ -n "${_PREV_EXIT_TRAP:-}" ]; then
    set +e
    (exit "$rc")
    eval "$_PREV_EXIT_TRAP"
  fi
  return "$rc"
}

ensure_fixup_exit_trap() {
  local existing current=""
  existing="$(trap -p EXIT || true)"
  if [ -n "$existing" ]; then
    eval "set -- $existing"
    if [ "$#" -ge 3 ] && [ "$2" = "--" ]; then
      current="$3"
    fi
  fi
  if [ "$current" = "_run_fixup_exit_trap" ]; then
    return 0
  fi
  _PREV_EXIT_TRAP="$current"
  trap '_run_fixup_exit_trap' EXIT
  if [ -z "$(trap -p INT || true)" ]; then
    trap 'exit 130' INT
  fi
  if [ -z "$(trap -p TERM || true)" ]; then
    trap 'exit 143' TERM
  fi
}

hash_file_sha256() {
  local file="$1" err_sink="${2:-}" out=""
  if command -v shasum >/dev/null 2>&1; then
    if [ -n "$err_sink" ]; then
      out="$(shasum -a 256 "$file" 2>>"$err_sink")" || return 1
    else
      out="$(shasum -a 256 "$file")" || return 1
    fi
  elif command -v sha256sum >/dev/null 2>&1; then
    if [ -n "$err_sink" ]; then
      out="$(sha256sum "$file" 2>>"$err_sink")" || return 1
    else
      out="$(sha256sum "$file")" || return 1
    fi
  else
    return 1
  fi
  out="${out%% *}"
  out="${out#\\}"
  if [ "${#out}" -eq 64 ]; then
    printf '%s\n' "$out"
    return 0
  fi
  return 1
}

extract_patch_files() {
  local patch_file="$1" err_sink="${2:-}"
  local awk_prog='
    /^diff --git a\/.* b\// {
      p = $0
      sub(/^diff --git a\/.* b\//, "", p)
      if (p != "" && !seen[p]++) print p
      next
    }
    /^\+\+\+ b\// {
      p = substr($0, 7)
      sub(/\t.*/, "", p)
      if (p != "" && !seen[p]++) print p
    }
  '
  if [ -n "$err_sink" ]; then
    awk "$awk_prog" "$patch_file" 2>>"$err_sink"
  else
    awk "$awk_prog" "$patch_file"
  fi
}

patch_has_binary() {
  grep -q '^GIT binary patch' "$1"
}

fixup_is_applied() {
  local patch_file="$1"
  if patch_has_binary "$patch_file"; then
    (cd "$SRC_DIR" && git apply --reverse --check -p1 "$patch_file" </dev/null >/dev/null 2>&1)
  else
    patch -p1 -R -f -s --dry-run -d "$SRC_DIR" -i "$patch_file" </dev/null >/dev/null 2>&1
  fi
}

fixup_apply_checked() {
  local patch_file="$1" label="$2" sink="$3"
  if patch_has_binary "$patch_file"; then
    if [ -n "$sink" ]; then
      if ! (cd "$SRC_DIR" && git apply --check -p1 "$patch_file" </dev/null >>"$sink" 2>&1); then
        die "$label failed dry-run"
      fi
      if ! (cd "$SRC_DIR" && git apply -p1 "$patch_file" </dev/null >>"$sink" 2>&1); then
        die "$label failed to apply"
      fi
    else
      if ! (cd "$SRC_DIR" && git apply --check -p1 "$patch_file" </dev/null); then
        die "$label failed dry-run"
      fi
      if ! (cd "$SRC_DIR" && git apply -p1 "$patch_file" </dev/null); then
        die "$label failed to apply"
      fi
    fi
  else
    if [ -n "$sink" ]; then
      if ! patch -p1 -f --dry-run --no-backup-if-mismatch -d "$SRC_DIR" -i "$patch_file" </dev/null >>"$sink" 2>&1; then
        die "$label failed dry-run"
      fi
      if ! patch -p1 -f -s --no-backup-if-mismatch -d "$SRC_DIR" -i "$patch_file" </dev/null >>"$sink" 2>&1; then
        die "$label failed to apply"
      fi
    else
      if ! patch -p1 -f --dry-run --no-backup-if-mismatch -d "$SRC_DIR" -i "$patch_file" </dev/null; then
        die "$label failed dry-run"
      fi
      if ! patch -p1 -f -s --no-backup-if-mismatch -d "$SRC_DIR" -i "$patch_file" </dev/null; then
        die "$label failed to apply"
      fi
    fi
  fi
}

# A resumed out folder can hold bundles built under Chromium's own name, from before the branding patch.
# Ninja leaves them, and packaging would find two browsers: remove them once the source has another name.
remove_unbranded_bundles() {
  local out_dir="$1" src_dir="$2" name d
  name="$(sed -n 's/^PRODUCT_FULLNAME=//p' "$src_dir/chrome/app/theme/chromium/BRANDING" | tr -d '\r')"
  [ -n "$name" ] || die "No PRODUCT_FULLNAME in BRANDING"
  [ "$name" != "Chromium" ] || return 0
  for d in "$out_dir/Chromium.app" "$out_dir/Chromium Helper"*.app "$out_dir/Chromium Framework.framework"; do
    if [ -d "$d" ]; then
      rm -rf "$d"
      log "Removed a bundle with the old name: ${d##*/}"
    fi
  done
}

# Finds the single browser .app bundle directly inside <dir> (Chromaphore.app or Chromium.app).
# Chromium also builds every helper as a bundle of its own beside it ("<name> Helper.app",
# "<name> Helper (GPU).app" and so on): those are skipped.
# Refuses with a clear error if there is none or more than one.
find_mac_app() {
  local dir="$1"
  [ -d "$dir" ] || die "Directory not found while looking for browser .app: $dir"
  local apps=() d
  shopt -s nullglob
  for d in "$dir"/*.app; do
    case "$d" in *" Helper.app" | *" Helper ("*").app") continue ;; esac
    [ -d "$d" ] && apps+=("$d")
  done
  shopt -u nullglob
  if [ "${#apps[@]}" -eq 0 ]; then
    die "No browser .app bundle found in $dir"
  fi
  if [ "${#apps[@]}" -gt 1 ]; then
    die "Expected exactly one browser .app bundle in $dir, found ${#apps[@]}: ${apps[*]##*/}"
  fi
  printf '%s\n' "${apps[0]}"
}

# Finds the single browser .framework bundle inside <app>/Contents/Frameworks.
# Refuses with a clear error if there is none or more than one.
find_mac_framework() {
  local app="$1"
  local fw_dir="$app/Contents/Frameworks"
  [ -d "$fw_dir" ] || die "Frameworks directory not found in $app"
  local fws=() d
  shopt -s nullglob
  for d in "$fw_dir"/*.framework; do
    [ -d "$d" ] && fws+=("$d")
  done
  shopt -u nullglob
  if [ "${#fws[@]}" -eq 0 ]; then
    die "No .framework bundle found in $fw_dir"
  fi
  if [ "${#fws[@]}" -gt 1 ]; then
    die "Expected exactly one .framework bundle in $fw_dir, found ${#fws[@]}: ${fws[*]##*/}"
  fi
  printf '%s\n' "${fws[0]}"
}

# apply_fixups [--record-source]: source fixes on top of the patch series, safe to repeat.
# prepare.sh calls it with --record-source (writing plain SHA-256s to src/.chromaphore-fixups),
# and every build chunk calls it without that flag so a fix pushed after a run's source was
# packed reaches a resumed run without a new prepare and without recompiling what is already built.
#   1. Binary files of the public series. BSD patch skips "GIT binary patch" hunks without an error
#      (run 49147920172: the Markdown viewer's fonts were missing), so git apply adds each one.
#   2. patches/mac-port/*.patch: macOS port fixes that are not yet folded into the series.
#   3. private/mac-port/*.enc (SERIES=all only): encrypted macOS port fixes for private code.
#   4. tools/brand_texts.py: brands user-facing texts and re-keys GRIT .xtb translations.
# File times are kept stable across chunks (a stamp + file list per patch version live in
# out/Default/.fixups), never moving backwards when multiple fixups touch the same file.
apply_fixups() {
  local record_source=0
  if [ "${1:-}" = "--record-source" ]; then
    record_source=1
  fi
  [ "${SERIES:-none}" != "none" ] || return 0

  local stamp_dir="$OUT_DIR/.fixups"
  local marker="$SRC_DIR/.chromaphore-fixups"
  local p f sha full_sha stamp added=0
  local sink=""
  [ "${SERIES:-none}" != "all" ] || sink="$(private_err_sink)"

  mkdir -p "$stamp_dir"
  ensure_fixup_exit_trap

  local fixup_tmp
  fixup_tmp="$(mktemp -d "${RUNNER_TEMP:-/tmp}/fixup-work.XXXXXX")"
  chmod 700 "$fixup_tmp"
  _FIXUP_TMP_DIRS+=("$fixup_tmp")

  shopt -s nullglob
  local series_patches=("$REPO_ROOT"/patches/public/0*.patch)
  local port_patches=("$REPO_ROOT"/patches/mac-port/*.patch)
  local priv_port_encs=()
  if [ "${SERIES:-none}" = "all" ]; then
    require_key_if_all
    priv_port_encs=("$REPO_ROOT"/private/mac-port/*.enc)
  fi
  shopt -u nullglob

  for p in "${series_patches[@]+"${series_patches[@]}"}"; do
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

  local active_shas="$fixup_tmp/active_shas"
  local active_short_shas="$fixup_tmp/active_short_shas"
  local active_stamps="$fixup_tmp/active_stamps"
  local stamped_files="$fixup_tmp/stamped_files"
  local pending_touches="$fixup_tmp/pending_touches"
  local tombstone_touches="$fixup_tmp/tombstone_touches"
  local new_marker="$fixup_tmp/marker.new"
  : > "$active_shas"
  : > "$active_short_shas"
  : > "$active_stamps"
  : > "$stamped_files"
  : > "$pending_touches"
  : > "$tombstone_touches"
  : > "$new_marker"

  local pub_shas=()
  local pub_stamps=()
  for p in "${port_patches[@]+"${port_patches[@]}"}"; do
    if ! full_sha="$(hash_file_sha256 "$p" "$sink")"; then
      die "Mac-port patch failed to hash: $(basename "$p")"
    fi
    sha="${full_sha:0:16}"
    stamp="$(basename "$p").$sha"
    pub_shas+=("$full_sha")
    pub_stamps+=("$stamp")
    printf '%s\n' "$full_sha" >> "$active_shas"
    printf '%s\n' "$sha" >> "$active_short_shas"
    printf '%s\n' "$stamp" >> "$active_stamps"
  done

  local brand_script="$REPO_ROOT/tools/brand_texts.py"
  local brand_sha="" brand_stamp=""
  if [ -f "$brand_script" ]; then
    if ! full_sha="$(hash_file_sha256 "$brand_script" "$sink")"; then
      die "Branding script failed to hash: tools/brand_texts.py"
    fi
    brand_sha="${full_sha:0:16}"
    brand_stamp="brand_texts.py.$brand_sha"
    printf '%s\n' "$brand_sha" >> "$active_short_shas"
    printf '%s\n' "$brand_stamp" >> "$active_stamps"
  fi

  local priv_plains=()
  local priv_shas=()
  local priv_stamps=()
  local priv_total="${#priv_port_encs[@]}"
  if [ "$priv_total" -gt 0 ]; then
    local openssl_bin idx=0 enc plain
    openssl_bin="$(select_openssl)"
    for enc in "${priv_port_encs[@]}"; do
      idx=$((idx + 1))
      plain="$fixup_tmp/priv-$(printf '%04d' "$idx").patch"
      if ! "$openssl_bin" enc -d -aes-256-cbc -pbkdf2 -iter 600000 -md sha256 \
           -pass "file:$KEY_FILE" -in "$enc" -out "$plain" </dev/null >>"$sink" 2>&1; then
        die "Private fixup ${idx}/${priv_total} failed to decrypt"
      fi
      if ! full_sha="$(hash_file_sha256 "$plain" "$sink")"; then
        die "Private fixup ${idx}/${priv_total} failed to hash"
      fi
      sha="${full_sha:0:16}"
      stamp="private.$sha"
      priv_plains+=("$plain")
      priv_shas+=("$full_sha")
      priv_stamps+=("$stamp")
      printf '%s\n' "$full_sha" >> "$active_shas"
      printf '%s\n' "$sha" >> "$active_short_shas"
      printf '%s\n' "$stamp" >> "$active_stamps"
    done
  fi

  local use_marker=0
  if [ "$record_source" -eq 0 ] && [ -f "$marker" ]; then
    use_marker=1
    local msha
    while IFS= read -r msha; do
      [ -n "$msha" ] || continue
      if ! grep -Fxq "$msha" "$active_shas" 2>/dev/null; then
        die "a fixup in this source was changed or removed; start a fresh run"
      fi
    done < "$marker"
  fi

  local s base tomb tomb_sha stale_count=0
  shopt -s nullglob
  local existing_stamps=("$stamp_dir"/*)
  shopt -u nullglob
  for s in "${existing_stamps[@]+"${existing_stamps[@]}"}"; do
    case "$s" in
      *.files) continue ;;
    esac
    base="$(basename "$s")"
    case "$base" in
      removed.*)
        tomb_sha="${base##*.}"
        if grep -Fxq "$tomb_sha" "$active_short_shas" 2>/dev/null; then
          rm -f "$s" "$s.files"
        elif [ -f "$s.files" ] && [ -s "$s.files" ]; then
          while IFS= read -r f; do
            [ -n "$f" ] && printf '%s\t%s\n' "$s" "$f" >> "$tombstone_touches"
          done < "$s.files"
        else
          rm -f "$s" "$s.files"
        fi
        continue
        ;;
    esac
    if ! grep -Fxq "$base" "$active_stamps" 2>/dev/null; then
      if grep -Fxq "${base##*.}" "$active_short_shas" 2>/dev/null; then
        rm -f "$s" "$s.files"
      elif [ -f "$s.files" ] && [ -s "$s.files" ]; then
        tomb="$stamp_dir/removed.$base"
        mv -f "$s" "$tomb"
        mv -f "$s.files" "$tomb.files"
        if [ -n "$sink" ]; then
          touch "$tomb" 2>>"$sink" || true
        else
          touch "$tomb" || true
        fi
        while IFS= read -r f; do
          [ -n "$f" ] && printf '%s\t%s\n' "$tomb" "$f" >> "$tombstone_touches"
        done < "$tomb.files"
      else
        rm -f "$s" "$s.files"
      fi
      stale_count=$((stale_count + 1))
    fi
  done
  shopt -s nullglob
  local existing_lists=("$stamp_dir"/*.files)
  shopt -u nullglob
  for s in "${existing_lists[@]+"${existing_lists[@]}"}"; do
    [ -e "${s%.files}" ] || rm -f "$s"
  done
  [ "$stale_count" -eq 0 ] || log "Fixups: cleared $stale_count stale fixup stamp(s)"

  local i=0 files_tmp="$fixup_tmp/current.files"
  for p in "${port_patches[@]+"${port_patches[@]}"}"; do
    full_sha="${pub_shas[$i]}"
    stamp="$stamp_dir/${pub_stamps[$i]}"
    i=$((i + 1))

    extract_patch_files "$p" "$sink" > "$files_tmp"
    if [ ! -s "$files_tmp" ]; then
      die "Mac-port patch lists no target files: $(basename "$p")"
    fi

    if [ "$use_marker" -eq 1 ]; then
      if grep -Fxq "$full_sha" "$marker" 2>/dev/null; then
        continue
      fi
    else
      if fixup_is_applied "$p"; then
        [ "$record_source" -eq 0 ] || printf '%s\n' "$full_sha" >> "$new_marker"
        continue
      fi
    fi

    # With series=all the source holds private changes, and patch/git apply reports where hunks
    # landed in them: its output goes to the encrypted log, never the public one.
    fixup_apply_checked "$p" "Mac-port patch $(basename "$p")" "$sink"
    [ -e "$stamp" ] || : > "$stamp"
    cp "$files_tmp" "$stamp.files"
    while IFS= read -r f; do
      [ -n "$f" ] && printf '%s\t%s\n' "$stamp" "$f" >> "$pending_touches"
    done < "$files_tmp"
    [ "$record_source" -eq 0 ] || printf '%s\n' "$full_sha" >> "$new_marker"
    log "Fixups: applied $(basename "$p")"
  done

  if [ "$priv_total" -gt 0 ]; then
    local idx=0 pos
    for (( idx=0; idx<priv_total; idx++ )); do
      pos=$((idx + 1))
      plain="${priv_plains[$idx]}"
      full_sha="${priv_shas[$idx]}"
      stamp="$stamp_dir/${priv_stamps[$idx]}"

      extract_patch_files "$plain" "$sink" > "$files_tmp"
      if [ ! -s "$files_tmp" ]; then
        die "Private fixup ${pos}/${priv_total} lists no target files"
      fi

      if [ "$use_marker" -eq 1 ]; then
        if grep -Fxq "$full_sha" "$marker" 2>/dev/null; then
          rm -f "$plain"
          continue
        fi
      else
        if fixup_is_applied "$plain"; then
          [ "$record_source" -eq 0 ] || printf '%s\n' "$full_sha" >> "$new_marker"
          rm -f "$plain"
          continue
        fi
      fi

      fixup_apply_checked "$plain" "Private fixup ${pos}/${priv_total}" "$sink"
      [ -e "$stamp" ] || : > "$stamp"
      cp "$files_tmp" "$stamp.files"
      while IFS= read -r f; do
        [ -n "$f" ] && printf '%s\t%s\n' "$stamp" "$f" >> "$pending_touches"
      done < "$files_tmp"
      rm -f "$plain"
      [ "$record_source" -eq 0 ] || printf '%s\n' "$full_sha" >> "$new_marker"
      log "Applied private fixup ${pos}/${priv_total}"
    done
  fi

  if [ -f "$brand_script" ]; then
    local brand_changed="$fixup_tmp/brand_texts.files"
    : > "$brand_changed"
    stamp="$stamp_dir/$brand_stamp"
    if [ -n "$sink" ]; then
      python3 "$brand_script" "$SRC_DIR" --changed-files "$brand_changed" >>"$sink" 2>&1 \
        || die "Branding texts script failed (details in encrypted log artifact)"
    else
      python3 "$brand_script" "$SRC_DIR" --changed-files "$brand_changed" \
        || die "Branding texts script failed"
    fi
    if [ -s "$brand_changed" ]; then
      [ -e "$stamp" ] || : > "$stamp"
      cp "$brand_changed" "$stamp.files"
      while IFS= read -r f; do
        [ -n "$f" ] && printf '%s\t%s\n' "$stamp" "$f" >> "$pending_touches"
      done < "$brand_changed"
      log "Fixups: branded texts ($(wc -l < "$brand_changed" | tr -d ' ') file(s) changed)"
    fi
  fi

  local ts_stamp ts_file
  while IFS=$'\t' read -r ts_stamp ts_file; do
    [ -n "$ts_file" ] && [ -e "$SRC_DIR/$ts_file" ] || continue
    if grep -Fxq "$ts_file" "$stamped_files" 2>/dev/null; then
      if [ "$ts_stamp" -nt "$SRC_DIR/$ts_file" ]; then
        if [ -n "$sink" ]; then
          touch -r "$ts_stamp" "$SRC_DIR/$ts_file" 2>>"$sink" || true
        else
          touch -r "$ts_stamp" "$SRC_DIR/$ts_file" || true
        fi
      fi
    else
      if [ -n "$sink" ]; then
        touch -r "$ts_stamp" "$SRC_DIR/$ts_file" 2>>"$sink" || true
      else
        touch -r "$ts_stamp" "$SRC_DIR/$ts_file" || true
      fi
      printf '%s\n' "$ts_file" >> "$stamped_files"
    fi
  done < "$pending_touches"

  while IFS=$'\t' read -r ts_stamp ts_file; do
    [ -n "$ts_file" ] && [ -e "$SRC_DIR/$ts_file" ] || continue
    if [ "$ts_stamp" -nt "$SRC_DIR/$ts_file" ]; then
      if [ -n "$sink" ]; then
        touch -r "$ts_stamp" "$SRC_DIR/$ts_file" 2>>"$sink" || true
      else
        touch -r "$ts_stamp" "$SRC_DIR/$ts_file" || true
      fi
    fi
  done < "$tombstone_touches"

  if [ "$record_source" -eq 1 ]; then
    cp "$new_marker" "$marker"
  fi

  cleanup_fixup_tmps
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
