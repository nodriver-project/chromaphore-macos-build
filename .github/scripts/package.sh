#!/usr/bin/env bash
# Package job: unpacks finished out/Default, ad-hoc signs the browser .app bundle
# and chromedriver, verifies signatures, and packs a .tar.xz (or .tar.xz.enc for all).

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
source "$REPO_ROOT/.github/scripts/common.sh"

SERIES="${SERIES:-none}"
ARTIFACT_OUT_IN_DIR="${ARTIFACT_OUT_IN_DIR:-$RUNNER_TEMP/artifact-out-in}"
PACKAGE_OUT_DIR="${PACKAGE_OUT_DIR:-$RUNNER_TEMP/package-out}"
UC_MACOS_DIR="$RUNNER_TEMP/ungoogled-chromium-macos"

init_private_logs "package-log"
trap finalize_private_logs EXIT

require_key_if_all
cleanup_runner
ensure_brew_tools

PKG_LOG="${PRIVATE_LOG_DIR:-$RUNNER_TEMP}/package.log"

log "Unpacking finished out/Default"
mkdir -p "$SRC_DIR/out"
unpack_dir "$ARTIFACT_OUT_IN_DIR" "chromaphore-out" "$SRC_DIR/out"

APP="$(find_mac_app "$OUT_DIR")"
APP_NAME="$(basename "$APP")"
CHROMEDRIVER="$OUT_DIR/chromedriver"
[ -f "$CHROMEDRIVER" ] || die "Missing $CHROMEDRIVER"

log "Fetching entitlements plists from ungoogled-chromium-macos ($UC_MACOS_TAG)"
git clone --quiet --depth 1 --branch "$UC_MACOS_TAG" \
  https://github.com/ungoogled-software/ungoogled-chromium-macos.git "$UC_MACOS_DIR"
ENTITLEMENTS="$UC_MACOS_DIR/entitlements"

log "Ad-hoc signing $APP_NAME and chromedriver"
if [ "$SERIES" = "all" ]; then
  xattr -cr "$APP" "$CHROMEDRIVER" >> "$PKG_LOG" 2>&1 || true
else
  xattr -cr "$APP" "$CHROMEDRIVER" || true
fi

# One script signs and verifies everything (see sign_adhoc.sh for why the hardened options are gone).
# Its output names files inside the app, so for series=all it all goes to the encrypted log.
run_quiet_if_all "ad-hoc signing and verification" "$PKG_LOG" \
  bash "$REPO_ROOT/.github/scripts/sign_adhoc.sh" "$APP" "$CHROMEDRIVER" "$ENTITLEMENTS"

mkdir -p "$PACKAGE_OUT_DIR"
ARCHIVE_NAME="chromaphore-${CHROMIUM_VERSION}-macos-arm64-${SERIES}.tar.xz"
if [ "$SERIES" = "all" ]; then
  log "Creating encrypted .tar.xz.enc package"
  OPENSSL_BIN="$(select_openssl)"
  ENC_NAME="${ARCHIVE_NAME}.enc"
  tar -C "$OUT_DIR" -cJf - "$APP_NAME" chromedriver 2>>"$PKG_LOG" \
    | "$OPENSSL_BIN" enc -aes-256-cbc -pbkdf2 -iter 600000 -md sha256 -salt \
        -pass "file:$KEY_FILE" -out "$PACKAGE_OUT_DIR/$ENC_NAME"
  (cd "$PACKAGE_OUT_DIR" && shasum -a 256 "$ENC_NAME" > SHA256SUMS.txt)
else
  log "Creating .tar.xz package"
  tar -C "$OUT_DIR" -cJf "$PACKAGE_OUT_DIR/$ARCHIVE_NAME" "$APP_NAME" chromedriver
  (cd "$PACKAGE_OUT_DIR" && shasum -a 256 "$ARCHIVE_NAME" > SHA256SUMS.txt)
fi

ls -lh "$PACKAGE_OUT_DIR"
cat "$PACKAGE_OUT_DIR/SHA256SUMS.txt"
