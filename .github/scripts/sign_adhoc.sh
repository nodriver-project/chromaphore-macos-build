#!/usr/bin/env bash
# Ad-hoc signs the browser .app bundle (inside out) and chromedriver.
#   sign_adhoc.sh <browser.app> <chromedriver> <entitlements dir>
#
# No hardened runtime and no library validation. Both make macOS refuse to load a library unless it and
# the process are signed by the same Apple developer team, and an ad-hoc signature has no team: the first
# launch test (run 49327720410) died in dyld on the app's own libaperitif.dylib with "mapping process and
# mapped file (non-platform) have different Team IDs". A Developer ID build should put those options back.
#
# Everything this script prints may name files inside the app; callers building series=all send its
# output to the encrypted log.
set -euo pipefail

APP="$1"
CHROMEDRIVER="$2"
ENTITLEMENTS="$3"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/common.sh"

FRAMEWORK="$(find_mac_framework "$APP")"
HELPERS="$FRAMEWORK/Helpers"
LIBRARIES="$FRAMEWORK/Libraries"
OPTIONS="restrict,kill"

plist_id() {
  /usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$1/Contents/Info.plist"
}

sign() {
  codesign --sign - --force "$@"
}

BUNDLE_ID="$(plist_id "$APP")"

for tool in chrome_crashpad_handler app_mode_loader web_app_shortcut_copier; do
  if [ -f "$HELPERS/$tool" ]; then
    sign --identifier "$tool" --options "$OPTIONS" "$HELPERS/$tool"
  fi
done

# Every helper app, each under its own bundle identifier. Renderer and GPU helpers (158 also ships
# "Aperitif" variants of both) get the entitlements of their kind.
shopt -s nullglob
for helper in "$HELPERS"/*.app; do
  helper_id="$(plist_id "$helper")"
  case "$(basename "$helper")" in
    *Renderer*)
      sign --identifier "$helper_id" --options "$OPTIONS" \
        --entitlements "$ENTITLEMENTS/helper-renderer-entitlements.plist" "$helper" ;;
    *GPU*)
      sign --identifier "$helper_id" --options "$OPTIONS" \
        --entitlements "$ENTITLEMENTS/helper-gpu-entitlements.plist" "$helper" ;;
    *)
      sign --identifier "$helper_id" --options "$OPTIONS" "$helper" ;;
  esac
done

for dylib in "$LIBRARIES"/*.dylib; do
  sign --identifier "$(basename "$dylib" .dylib)" "$dylib"
done
shopt -u nullglob

sign --identifier "$BUNDLE_ID.framework" "$FRAMEWORK"
sign --identifier "$BUNDLE_ID" --options "$OPTIONS" \
  --entitlements "$ENTITLEMENTS/app-entitlements.plist" "$APP"
sign --identifier chromedriver "$CHROMEDRIVER"

codesign --verify --deep --strict --verbose=2 "$APP"
codesign --verify --strict --verbose=2 "$CHROMEDRIVER"
