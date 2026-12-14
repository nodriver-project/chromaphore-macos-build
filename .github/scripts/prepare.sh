#!/usr/bin/env bash
# Prepare job: fetches Chromium 158.0.8127.36 release tarball, applies patches
# according to SERIES (none | public | all), sets up Chromium's clang/Rust
# toolchain + host tools + dsymutil, runs gn gen, and packs chromaphore-src and chromaphore-out.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
source "$REPO_ROOT/.github/scripts/common.sh"

SERIES="${SERIES:-none}"
ARTIFACT_SRC_DIR="${ARTIFACT_SRC_DIR:-$RUNNER_TEMP/artifact-src}"
ARTIFACT_OUT_DIR="${ARTIFACT_OUT_DIR:-$RUNNER_TEMP/artifact-out}"
INFRA_DIR="$RUNNER_TEMP/infra"
UC_DIR="$INFRA_DIR/ungoogled-chromium"
UC_MACOS_DIR="$INFRA_DIR/ungoogled-chromium-macos"
PRIV_TMP=""

init_private_logs "prepare-log"
trap 'rm -rf "${PRIV_TMP:-}"; finalize_private_logs' EXIT

require_key_if_all
cleanup_runner
ensure_brew_tools

# Curated 20 ungoogled-chromium patches (exact match with build_linux.sh and build.py).
UC_PATCHES=(
  core/inox-patchset/0001-fix-building-without-safebrowsing.patch
  core/inox-patchset/0015-disable-update-pings.patch
  core/iridium-browser/safe_browsing-disable-incident-reporting.patch
  core/iridium-browser/safe_browsing-disable-reporting-of-safebrowsing-over.patch
  core/ungoogled-chromium/disable-crash-reporter.patch
  core/ungoogled-chromium/disable-profile-avatar-downloading.patch
  core/ungoogled-chromium/disable-gcm.patch
  core/ungoogled-chromium/block-trk-and-subdomains.patch
  core/ungoogled-chromium/disable-gaia.patch
  core/ungoogled-chromium/fix-building-without-safebrowsing.patch
  core/ungoogled-chromium/remove-unused-preferences-fields.patch
  core/ungoogled-chromium/block-requests.patch
  core/ungoogled-chromium/extensions-manifestv2.patch
  core/ungoogled-chromium/move-js-optimizer-unfamiliar-sites.patch
  extra/ungoogled-chromium/add-ungoogled-flag-headers.patch
  extra/inox-patchset/0013-disable-missing-key-warning.patch
  extra/ungoogled-chromium/disable-intranet-redirect-detector.patch
  extra/ungoogled-chromium/disable-download-quarantine.patch
  extra/ungoogled-chromium/disable-dial-repeating-discovery.patch
  extra/ungoogled-chromium/remove-uneeded-ui.patch
)

# Minimal macOS build patches from ungoogled-chromium-macos (port-design.md section 2).
MACOS_PATCHES=(
  fix-disabling-safebrowsing.patch
  disable-symbol-order-verification.patch
  add-local-network-usage-description.patch
  use-system-python.patch
)

# Committed public build fixes applied for every series (including none).
BUILD_FIX_PATCHES=(
  fix-build-refs.patch
  fix-js-optimizer-pref-redef.patch
)

apply_public_patch() {
  local target_dir="$1" patch_file="$2"
  [ -f "$patch_file" ] || die "Missing patch file: $patch_file"
  log "Dry-run $(basename "$patch_file")"
  if ! patch -p1 -f --dry-run --no-backup-if-mismatch -d "$target_dir" -i "$patch_file" </dev/null; then
    die "Patch failed dry-run: $(basename "$patch_file")"
  fi
  patch -p1 -f -s --no-backup-if-mismatch -d "$target_dir" -i "$patch_file" </dev/null
  log "Applied $(basename "$patch_file")"
}

log "Cloning pinned ungoogled-chromium ($UC_TAG) and ungoogled-chromium-macos ($UC_MACOS_TAG)"
mkdir -p "$INFRA_DIR"
git clone --quiet --depth 1 --branch "$UC_TAG" \
  https://github.com/ungoogled-software/ungoogled-chromium.git "$UC_DIR"
git clone --quiet --depth 1 --branch "$UC_MACOS_TAG" \
  https://github.com/ungoogled-software/ungoogled-chromium-macos.git "$UC_MACOS_DIR"

log "Streaming Chromium $CHROMIUM_VERSION full release tarball into $SRC_DIR"
mkdir -p "$SRC_DIR"
TARBALL_URL="https://commondatastorage.googleapis.com/chromium-browser-official/chromium-${CHROMIUM_VERSION}.tar.xz"
curl -fSL --retry 5 --retry-delay 10 "$TARBALL_URL" | tar -xJ -C "$SRC_DIR" --strip-components=1
df -h /

log "Fetching mac-arm PGO profile"
# tools/update_pgo_profiles.py downloads through depot_tools' gsutil, which needs luci-auth (not on the runner).
# The bucket is public, so fetch the same file over HTTPS into the same place (chrome/build/pgo_profiles/).
PGO_NAME="$(head -n 1 "$SRC_DIR/chrome/build/mac-arm.pgo.txt" | tr -d '[:space:]')"
[ -n "$PGO_NAME" ] || die "chrome/build/mac-arm.pgo.txt names no profile"
mkdir -p "$SRC_DIR/chrome/build/pgo_profiles"
curl -fsSL --retry 5 --retry-delay 10 -o "$SRC_DIR/chrome/build/pgo_profiles/$PGO_NAME" \
  "https://storage.googleapis.com/chromium-optimization-profiles/pgo_profiles/$PGO_NAME"
ls -lh "$SRC_DIR/chrome/build/pgo_profiles/$PGO_NAME"

log "Fetching skipped macOS arm64 GCS deps (including pinned Node v24.12.0)"
# The release tarball is made on a Linux host, so its third_party/llvm-libclang holds the Linux libclang.
# fetch_gcs_deps.py leaves any non-empty folder alone, so clear it to get the Mac_arm64 object
# (V8's metagen step needs lib/libclang.dylib; run 49098124951 build chunk 01 failed without it).
rm -rf "$SRC_DIR/third_party/llvm-libclang"
python3 "$REPO_ROOT/tools/fetch_gcs_deps.py" "$SRC_DIR" \
  third_party/node/mac_arm64 \
  third_party/node/node_modules \
  third_party/chromium-bidi/node_modules \
  third_party/llvm-libclang
[ -x "$SRC_DIR/third_party/node/mac_arm64/node-darwin-arm64/bin/node" ] \
  || die "Expected GCS-fetched Node binary missing at third_party/node/mac_arm64/node-darwin-arm64/bin/node"
[ -f "$SRC_DIR/third_party/llvm-libclang/lib/libclang.dylib" ] \
  || { ls -R "$SRC_DIR/third_party/llvm-libclang" | head -20; die "Expected third_party/llvm-libclang/lib/libclang.dylib"; }

log "Fetching macOS arm64 dsymutil (DEPS hook dsymutil_mac_arm64)"
DSYM_SHA1_FILE="$SRC_DIR/tools/clang/dsymutil/bin/dsymutil.arm64.sha1"
DSYM_BIN="$SRC_DIR/tools/clang/dsymutil/bin/dsymutil"
[ -f "$DSYM_SHA1_FILE" ] || die "Missing $DSYM_SHA1_FILE"
DSYM_SHA1="$(tr -d ' \t\r\n' < "$DSYM_SHA1_FILE")"
curl -fSL --retry 5 --retry-delay 10 \
  "https://storage.googleapis.com/chromium-browser-clang/${DSYM_SHA1}" \
  -o "$DSYM_BIN"
printf '%s  %s\n' "$DSYM_SHA1" "$DSYM_BIN" | shasum -a 1 -c -
chmod +x "$DSYM_BIN"

log "Downloading and unpacking macOS arm64 esbuild and TypeScript native (tsgo)"
DL_CACHE="$RUNNER_TEMP/download_cache"
DEVTOOLS="$SRC_DIR/third_party/devtools-frontend/src"
TS_DIR="$SRC_DIR/third_party/typescript/mac-arm64/src"
mkdir -p "$DL_CACHE"
rm -rf "$DEVTOOLS/third_party/esbuild" "$TS_DIR"
mkdir -p "$DEVTOOLS/third_party/esbuild" "$TS_DIR"
python3 "$UC_DIR/utils/downloads.py" retrieve -i "$REPO_ROOT/tools/downloads.macos.ini" -c "$DL_CACHE"
python3 "$UC_DIR/utils/downloads.py" unpack -i "$REPO_ROOT/tools/downloads.macos.ini" -c "$DL_CACHE" "$SRC_DIR"
rm -rf "$DL_CACHE"
ln -sf bin/esbuild "$DEVTOOLS/third_party/esbuild/esbuild"
if [ -f "$SRC_DIR/third_party/typescript/mac-arm64/3pp/patches/typescript_native_preview.patch" ]; then
  apply_public_patch "$TS_DIR" \
    "$SRC_DIR/third_party/typescript/mac-arm64/3pp/patches/typescript_native_preview.patch"
fi

log "Applying 20 curated ungoogled-chromium patches"
for p in "${UC_PATCHES[@]}"; do
  if [ -f "$REPO_ROOT/patches/public/ungoogled/$p" ]; then
    apply_public_patch "$SRC_DIR" "$REPO_ROOT/patches/public/ungoogled/$p"
  else
    apply_public_patch "$SRC_DIR" "$UC_DIR/patches/$p"
  fi
done

log "Applying minimal macOS build patches"
for p in "${MACOS_PATCHES[@]}"; do
  apply_public_patch "$SRC_DIR" "$UC_MACOS_DIR/patches/ungoogled-chromium/macos/$p"
done

log "Applying required build-fix patches"
for p in "${BUILD_FIX_PATCHES[@]}"; do
  apply_public_patch "$SRC_DIR" "$REPO_ROOT/patches/build-fixes/$p"
done

if [ "$SERIES" = "public" ] || [ "$SERIES" = "all" ]; then
  log "Applying public Chromaphore patch series"
  shopt -s nullglob
  public_main=("$REPO_ROOT"/patches/public/0*.patch)
  public_v8=("$REPO_ROOT"/patches/public/v8/0*.patch)
  public_skia=("$REPO_ROOT"/patches/public/skia/0*.patch)
  shopt -u nullglob
  [ "${#public_main[@]}" -gt 0 ] || die "No public patches found under patches/public/ (run tools/stage_patches.py first)"
  for p in "${public_main[@]}"; do
    apply_public_patch "$SRC_DIR" "$p"
  done
  for p in "${public_v8[@]}"; do
    apply_public_patch "$SRC_DIR/v8" "$p"
  done
  for p in "${public_skia[@]}"; do
    apply_public_patch "$SRC_DIR/third_party/skia" "$p"
  done
fi

if [ "$SERIES" = "all" ]; then
  log "Decrypting and applying private patch series quietly"
  OPENSSL_BIN="$(select_openssl)"
  shopt -s nullglob
  private_encs=("$REPO_ROOT"/private/*.enc)
  shopt -u nullglob
  [ "${#private_encs[@]}" -gt 0 ] || die "SERIES=all selected but no encrypted patches found in private/"

  PRIV_TMP="$(mktemp -d "$RUNNER_TEMP/priv.XXXXXX")"
  chmod 700 "$PRIV_TMP"

  total="${#private_encs[@]}"
  idx=0
  for enc in "${private_encs[@]}"; do
    idx=$((idx + 1))
    plain="$PRIV_TMP/current.patch"
    "$OPENSSL_BIN" enc -d -aes-256-cbc -pbkdf2 -iter 600000 -md sha256 \
      -pass "file:$KEY_FILE" -in "$enc" -out "$plain"
    if ! patch -p1 -f -s --dry-run --no-backup-if-mismatch -d "$SRC_DIR" -i "$plain" </dev/null >/dev/null 2>&1; then
      rm -f "$plain"
      die "Private patch ${idx}/${total} failed dry-run (patch content suppressed)"
    fi
    if ! patch -p1 -f -s --no-backup-if-mismatch -d "$SRC_DIR" -i "$plain" </dev/null >/dev/null 2>&1; then
      rm -f "$plain"
      die "Private patch ${idx}/${total} failed to apply (patch content suppressed)"
    fi
    rm -f "$plain"
    log "Applied private patch ${idx}/${total}"
  done
  rm -rf "$PRIV_TMP"
  PRIV_TMP=""
fi

apply_fixups

PREPARE_LOG="${PRIVATE_LOG_DIR:-$RUNNER_TEMP}/prepare.log"

log "Fetching Chromium's prebuilt clang and Rust toolchains for macOS arm64"
cd "$SRC_DIR"
run_quiet_if_all "clang toolchain update" "$PREPARE_LOG" python3 tools/clang/scripts/update.py
# llvm-otool (the Mac linker driver reads each dylib's table of contents with it) ships in the separate
# objdump package, which the DEPS hooks fetch on a Mac host; runs 49103657361 and 49108032025 failed
# their first shared-library link without it.
run_quiet_if_all "clang objdump package" "$PREPARE_LOG" python3 tools/clang/scripts/update.py --package=objdump
run_quiet_if_all "Rust toolchain update" "$PREPARE_LOG" python3 tools/rust/update_rust.py

log "Writing out/Default/args.gn"
mkdir -p "$OUT_DIR"
tr -d '\r' < "$REPO_ROOT/args.macos.gn" > "$OUT_DIR/args.gn"
if [ ! -f "$SRC_DIR/third_party/widevine/cdm/mac/arm64/libwidevinecdm.dylib" ]; then
  log "Widevine CDM binary absent on runner; setting bundle_widevine_cdm=false"
  sed -i '' 's/^bundle_widevine_cdm=true$/bundle_widevine_cdm=false/' "$OUT_DIR/args.gn"
fi
if [ "$SERIES" = "all" ]; then
  printf '\nis_nodriver_production=false\n' >> "$OUT_DIR/args.gn"
fi

log "Bootstrapping gn and running gn gen"
link_system_tools
setup_toolchain_env
cd "$SRC_DIR"
run_quiet_if_all "gn bootstrap" "$PREPARE_LOG" \
  python3 tools/gn/bootstrap/bootstrap.py -o out/Default/gn --skip-generate-buildfiles
link_system_tools
cd "$SRC_DIR"
run_quiet_if_all "gn gen" "$PREPARE_LOG" \
  ./out/Default/gn gen out/Default --fail-on-unused-args

# A ninja dry run finds every input that is missing and has no rule (a prebuilt the tarball lacks) in about
# a minute, instead of one per failed build chunk. It runs no commands. Its output names every target,
# so it goes to a file; only ninja's own error lines are shown, and only when SERIES is not all.
log "Checking the build graph for missing inputs (ninja dry run)"
if [ "$SERIES" = "all" ]; then DRYRUN_LOG="$PRIVATE_LOG_DIR/ninja-dryrun.log"; else DRYRUN_LOG="$RUNNER_TEMP/ninja-dryrun.log"; fi
if ! ninja -C out/Default -n chrome chromedriver > "$DRYRUN_LOG" 2>&1; then
  if [ "$SERIES" != "all" ]; then
    grep -E '^ninja: (error|fatal)' "$DRYRUN_LOG" | head -20 || true
  fi
  die "ninja dry run failed: an input is missing (see above, or the encrypted log for series=all)"
fi
log "ninja dry run passed"

# The dry run does not notice a missing tool binary, only missing inputs. Every prebuilt tool the generated
# toolchain rules call must exist, or the build fails hours in at the first rule that uses it.
log "Checking that every toolchain binary the build rules call exists"
missing_tools=0
while IFS= read -r tool; do
  if [ ! -e "$OUT_DIR/$tool" ]; then
    printf 'missing toolchain binary: %s\n' "$tool"
    missing_tools=$((missing_tools + 1))
  fi
done < <(find "$OUT_DIR" -maxdepth 2 -name toolchain.ninja -print0 \
  | xargs -0 grep -hoE '\.\./\.\./(third_party/llvm-build/Release\+Asserts|third_party/rust-toolchain|tools/clang/dsymutil)/bin/[A-Za-z0-9_+.-]+' \
  | sort -u)
[ "$missing_tools" -eq 0 ] || die "$missing_tools toolchain binaries are missing (listed above)"
log "toolchain binaries present"

rm -rf "$INFRA_DIR"

log "Disk usage before packing artifacts"
du -sh "$SRC_DIR" "$OUT_DIR"
df -h /

# Pack immutable source+toolchain (excluding out/Default) and initial out/Default separately.
pack_dir "$BUILD_ROOT" "src" "$ARTIFACT_SRC_DIR" "chromaphore-src" --exclude="src/out/Default"
pack_dir "$SRC_DIR/out" "Default" "$ARTIFACT_OUT_DIR" "chromaphore-out"

log "Prepare job complete"
df -h /
