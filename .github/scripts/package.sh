#!/usr/bin/env bash
# Package job: unpacks finished out/Default, ad-hoc signs Chromium.app and
# chromedriver, verifies signatures, and packs a .tar.xz artifact.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
source "$REPO_ROOT/.github/scripts/common.sh"

SERIES="${SERIES:-none}"
ARTIFACT_OUT_IN_DIR="${ARTIFACT_OUT_IN_DIR:-$RUNNER_TEMP/artifact-out-in}"
PACKAGE_OUT_DIR="${PACKAGE_OUT_DIR:-$RUNNER_TEMP/package-out}"
UC_MACOS_DIR="$RUNNER_TEMP/ungoogled-chromium-macos"

require_key_if_all
cleanup_runner
ensure_brew_tools

log "Unpacking finished out/Default"
mkdir -p "$SRC_DIR/out"
unpack_dir "$ARTIFACT_OUT_IN_DIR" "chromaphore-out" "$SRC_DIR/out"

APP="$OUT_DIR/Chromium.app"
CHROMEDRIVER="$OUT_DIR/chromedriver"
[ -d "$APP" ] || die "Missing $APP"
[ -f "$CHROMEDRIVER" ] || die "Missing $CHROMEDRIVER"

log "Fetching entitlements plists from ungoogled-chromium-macos ($UC_MACOS_TAG)"
git clone --quiet --depth 1 --branch "$UC_MACOS_TAG" \
  https://github.com/ungoogled-software/ungoogled-chromium-macos.git "$UC_MACOS_DIR"
ENTITLEMENTS="$UC_MACOS_DIR/entitlements"

log "Ad-hoc signing Chromium.app and chromedriver"
xattr -cr "$APP" "$CHROMEDRIVER" || true

FRAMEWORK="$APP/Contents/Frameworks/Chromium Framework.framework"
HELPERS="$FRAMEWORK/Helpers"
LIBRARIES="$FRAMEWORK/Libraries"
BUNDLE_ID="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$APP/Contents/Info.plist")"

sign_adhoc() {
  codesign --sign - --force "$@"
}

if [ -f "$HELPERS/chrome_crashpad_handler" ]; then
  sign_adhoc --identifier chrome_crashpad_handler \
    --options=restrict,library,runtime,kill "$HELPERS/chrome_crashpad_handler"
fi
[ -d "$HELPERS/Chromium Helper.app" ] && \
  sign_adhoc --identifier "$BUNDLE_ID.helper" \
    --options restrict,library,runtime,kill "$HELPERS/Chromium Helper.app"
[ -d "$HELPERS/Chromium Helper (Renderer).app" ] && \
  sign_adhoc --identifier "$BUNDLE_ID.helper.renderer" \
    --options restrict,kill,runtime \
    --entitlements "$ENTITLEMENTS/helper-renderer-entitlements.plist" \
    "$HELPERS/Chromium Helper (Renderer).app"
[ -d "$HELPERS/Chromium Helper (GPU).app" ] && \
  sign_adhoc --identifier "$BUNDLE_ID.helper" \
    --options restrict,kill,runtime \
    --entitlements "$ENTITLEMENTS/helper-gpu-entitlements.plist" \
    "$HELPERS/Chromium Helper (GPU).app"
[ -d "$HELPERS/Chromium Helper (Alerts).app" ] && \
  sign_adhoc --identifier "$BUNDLE_ID.framework.AlertNotificationService" \
    --options restrict,library,runtime,kill "$HELPERS/Chromium Helper (Alerts).app"
[ -f "$HELPERS/app_mode_loader" ] && \
  sign_adhoc --identifier app_mode_loader \
    --options restrict,library,runtime,kill "$HELPERS/app_mode_loader"
[ -f "$HELPERS/web_app_shortcut_copier" ] && \
  sign_adhoc --identifier web_app_shortcut_copier \
    --options restrict,library,runtime,kill "$HELPERS/web_app_shortcut_copier"

shopt -s nullglob
for dylib in "$LIBRARIES"/*.dylib; do
  sign_adhoc --identifier "$(basename "$dylib" .dylib)" "$dylib"
done
shopt -u nullglob

sign_adhoc --identifier "$BUNDLE_ID.framework" "$FRAMEWORK"
sign_adhoc --identifier "$BUNDLE_ID" \
  --options restrict,library,runtime,kill \
  --entitlements "$ENTITLEMENTS/app-entitlements.plist" "$APP"
sign_adhoc --identifier chromedriver "$CHROMEDRIVER"

log "Verifying ad-hoc signatures"
codesign --verify --deep --strict --verbose=2 "$APP"
codesign --verify --strict --verbose=2 "$CHROMEDRIVER"

log "Creating .tar.xz package"
mkdir -p "$PACKAGE_OUT_DIR"
ARCHIVE_NAME="chromaphore-${CHROMIUM_VERSION}-macos-arm64-${SERIES}.tar.xz"
tar -C "$OUT_DIR" -cJf "$PACKAGE_OUT_DIR/$ARCHIVE_NAME" Chromium.app chromedriver
(cd "$PACKAGE_OUT_DIR" && shasum -a 256 "$ARCHIVE_NAME" > SHA256SUMS.txt)
ls -lh "$PACKAGE_OUT_DIR"
cat "$PACKAGE_OUT_DIR/SHA256SUMS.txt"
