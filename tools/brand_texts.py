#!/usr/bin/env python3
"""Brand user-facing Chromium texts to Chromaphore and re-key GRIT .xtb translations.

Runs against a Chromium source tree after all patches (in prepare.sh and
resumed build chunks via common.sh). Designed to be idempotent, version-resilient
across Chromium upgrades (e.g. v158 -> v160), and safe for incremental builds:
only files whose contents actually change are written.
"""

import argparse
import glob
import os
import re
import sys

# Covered GRD/GRDP files relative to the Chromium source root.
GRD_FILES = {
    "chrome_grd": "chrome/app/chromium_strings.grd",
    "settings_grdp": "chrome/app/settings_chromium_strings.grdp",
    "components_grd": "components/components_chromium_strings.grd",
}

# Single table of user-facing messages to brand.
# Each entry is (file_key, message_name, mode):
#   "brand"   - replace "Chromium" -> "Chromaphore" and re-key .xtb translations
#   "authors" - replace "The Chromium Authors" -> "The Chromaphore authors" (no .xtb re-key)
#   "license" - replace "Chromium" -> "Chromaphore" only before BEGIN_LINK_CHROMIUM
#               (preserves the Chromium open-source project credit link)
BRAND_MESSAGES = [
    # --- Core product / macOS app & helper names (moved from 0009) ---
    ("chrome_grd", "IDS_PRODUCT_NAME", "brand"),
    ("chrome_grd", "IDS_SHORT_PRODUCT_NAME", "brand"),
    ("chrome_grd", "IDS_ABOUT_VERSION_COMPANY_NAME", "authors"),
    ("chrome_grd", "IDS_ABOUT_VERSION_COPYRIGHT", "authors"),
    ("chrome_grd", "IDS_APP_MENU_PRODUCT_NAME", "brand"),
    ("chrome_grd", "IDS_HELPER_NAME", "brand"),
    ("chrome_grd", "IDS_SHORT_HELPER_NAME", "brand"),
    ("chrome_grd", "IDS_FIRSTRUN_DLG_MAC_SET_DEFAULT_BROWSER_LABEL", "brand"),
    ("chrome_grd", "IDS_DESKTOP_MEDIA_PICKER_SCREEN_PERMISSION_TEXT_MAC", "brand"),
    ("chrome_grd", "IDS_DESKTOP_MEDIA_PICKER_SCREEN_PERMISSION_TEXT_PERIOD_MAC", "brand"),
    ("chrome_grd", "IDS_DESKTOP_MEDIA_PICKER_WINDOW_PERMISSION_TEXT_MAC", "brand"),
    ("chrome_grd", "IDS_DESKTOP_MEDIA_PICKER_WINDOW_PERMISSION_TEXT_PERIOD_MAC", "brand"),
    ("chrome_grd", "IDS_DESKTOP_MEDIA_PICKER_PERMISSION_RESTART_TEXT_MAC", "brand"),
    ("chrome_grd", "IDS_DESKTOP_MEDIA_PICKER_SYSTEM_AUDIO_PERMISSION_TEXT_MAC", "brand"),
    ("chrome_grd", "IDS_RUNTIME_PERMISSION_OS_REASON_TEXT", "brand"),
    ("chrome_grd", "IDS_CHROMIUM_SHORCUT_DESCRIPTION", "brand"),
    # --- Window & App Menu / About / Quit ---
    ("chrome_grd", "IDS_BROWSER_WINDOW_TITLE_FORMAT", "brand"),
    ("chrome_grd", "IDS_ACCESSIBLE_BROWSER_WINDOW_TITLE_FORMAT", "brand"),
    ("chrome_grd", "IDS_ABOUT", "brand"),
    ("chrome_grd", "IDS_APP_MENU_YOUR_CHROME_HEADER", "brand"),
    ("chrome_grd", "IDS_APPMENU_TOOLTIP", "brand"),
    ("chrome_grd", "IDS_APPMENU_TOOLTIP_UPDATE_AVAILABLE", "brand"),
    ("chrome_grd", "IDS_APPMENU_TOOLTIP_ALERT", "brand"),
    ("chrome_grd", "IDS_ABANDON_DOWNLOAD_DIALOG_BROWSER_MESSAGE", "brand"),
    ("chrome_grd", "IDS_QUIT_WITH_APPS_TITLE", "brand"),
    # --- First Run ---
    ("chrome_grd", "IDS_FIRST_RUN_DIALOG_WINDOW_TITLE", "brand"),
    ("chrome_grd", "IDS_FR_CUSTOMIZE_DEFAULT_BROWSER", "brand"),
    ("chrome_grd", "IDS_FRE_WELCOME_START_BUTTON_LABEL", "brand"),
    ("chrome_grd", "IDS_FRE_DEFAULT_BROWSER_TITLE", "brand"),
    ("chrome_grd", "IDS_FRE_DEFAULT_BROWSER_SUBTITLE_NEW", "brand"),
    # --- Default Browser & Dock Prompt ---
    ("chrome_grd", "IDS_DEFAULT_BROWSER_INFOBAR_TEXT", "brand"),
    ("chrome_grd", "IDS_DEFAULT_BROWSER_CHANGED_MESSAGE", "brand"),
    ("chrome_grd", "IDS_DEFAULT_BROWSER_BUBBLE_DIALOG_TITLE", "brand"),
    ("chrome_grd", "IDS_DEFAULT_BROWSER_BUBBLE_DIALOG_BODY", "brand"),
    ("chrome_grd", "IDS_APP_MENU_TOOLTIP_DEFAULT_PROMPT", "brand"),
    ("chrome_grd", "IDS_APP_MENU_BUTTON_DEFAULT_PROMPT", "brand"),
    ("chrome_grd", "IDS_PIN_INFOBAR_DOCK_TEXT", "brand"),
    # --- Permission Bubbles & Media Capture ---
    ("chrome_grd", "IDS_MEDIA_STREAM_STATUS_TRAY_TEXT_AUDIO_AND_VIDEO", "brand"),
    ("chrome_grd", "IDS_MEDIA_STREAM_STATUS_TRAY_TEXT_AUDIO_ONLY", "brand"),
    ("chrome_grd", "IDS_MEDIA_STREAM_STATUS_TRAY_TEXT_VIDEO_ONLY", "brand"),
    ("chrome_grd", "IDS_DESKTOP_MEDIA_PICKER_SOURCE_TYPE_TAB", "brand"),
    ("chrome_grd", "IDS_DESKTOP_MEDIA_PICKER_TITLE_WEB_CONTENTS_ONLY", "brand"),
    ("chrome_grd", "IDS_SERIAL_DEVICE_CHOOSER_AUTHORIZE_BLUETOOTH", "brand"),
    # --- Update & Restart Notices ---
    ("chrome_grd", "IDS_MACOS_OBSOLETE", "brand"),
    ("chrome_grd", "IDS_RELAUNCH_TO_UPDATE", "brand"),
    ("chrome_grd", "IDS_UPDATE_RECOMMENDED_DIALOG_TITLE", "brand"),
    ("chrome_grd", "IDS_UPDATE_RECOMMENDED", "brand"),
    ("chrome_grd", "IDS_UPGRADE_BUBBLE_MENU_ITEM", "brand"),
    ("chrome_grd", "IDS_UPGRADE_BUBBLE_TITLE", "brand"),
    ("chrome_grd", "IDS_UPGRADE_BUBBLE_TEXT", "brand"),
    ("chrome_grd", "IDS_RELAUNCH_RECOMMENDED_TITLE", "brand"),
    ("chrome_grd", "IDS_CHROMELABS_RELAUNCH_FOOTER_MESSAGE", "brand"),
    # --- Hung Browser ---
    ("chrome_grd", "IDS_BROWSER_HUNGBROWSER_MESSAGE", "brand"),
    # --- Profile Menu & Profile Picker ---
    ("chrome_grd", "IDS_PROFILE_MENU_PLACEHOLDER_PROFILE_NAME", "brand"),
    ("chrome_grd", "IDS_PROFILE_MENU_PROFILES_LIST_TITLE", "brand"),
    ("chrome_grd", "IDS_PROFILE_MENU_MANAGE_PROFILES", "brand"),
    ("chrome_grd", "IDS_PROFILE_MENU_ADD_PROFILE", "brand"),
    ("chrome_grd", "IDS_OTHER_CHROME_PROFILES_TITLE", "brand"),
    ("chrome_grd", "IDS_MANAGE_CHROME_PROFILES", "brand"),
    ("chrome_grd", "IDS_PROFILE_CUSTOMIZATION_TEXT", "brand"),
    ("chrome_grd", "IDS_PROFILE_CUSTOMIZATION_TITLE_V2", "brand"),
    ("chrome_grd", "IDS_PROFILE_PICKER_MAIN_VIEW_TITLE", "brand"),
    ("chrome_grd", "IDS_PROFILE_PICKER_MAIN_VIEW_TITLE_V2", "brand"),
    ("chrome_grd", "IDS_PROFILE_PICKER_MAIN_VIEW_SUBTITLE", "brand"),
    ("chrome_grd", "IDS_PROFILE_PICKER_PROFILE_CREATION_FLOW_PROFILE_TYPE_CHOICE_TITLE", "brand"),
    ("chrome_grd", "IDS_PROFILE_IN_USE_POSIX", "brand"),
    ("chrome_grd", "IDS_COULDNT_STARTUP_PROFILE_ERROR", "brand"),
    ("chrome_grd", "IDS_PROFILE_TOO_NEW_ERROR", "brand"),
    # --- Settings (settings_chromium_strings.grdp) ---
    ("settings_grdp", "IDS_SETTINGS_ABOUT_PROGRAM", "brand"),
    ("settings_grdp", "IDS_SETTINGS_GET_HELP_USING_CHROME", "brand"),
    ("settings_grdp", "IDS_RELAUNCH_CONFIRMATION_DIALOG_TITLE", "brand"),
    ("settings_grdp", "IDS_SETTINGS_UPGRADE_UPDATING", "brand"),
    ("settings_grdp", "IDS_SETTINGS_UPGRADE_UPDATING_PERCENT", "brand"),
    ("settings_grdp", "IDS_SETTINGS_UPGRADE_SUCCESSFUL_RELAUNCH", "brand"),
    ("settings_grdp", "IDS_SETTINGS_UPGRADE_UP_TO_DATE", "brand"),
    ("settings_grdp", "IDS_SETTINGS_RESTART_TO_APPLY_CHANGES", "brand"),
    ("settings_grdp", "IDS_SETTINGS_SAFETY_HUB_VERSION_CARD_HEADER_RESTART", "brand"),
    ("settings_grdp", "IDS_SETTINGS_SAFETY_HUB_VERSION_CARD_HEADER_UPDATED", "brand"),
    ("settings_grdp", "IDS_SETTINGS_SAFETY_HUB_VERSION_NAVIGATION_ARIA_LABEL", "brand"),
    ("settings_grdp", "IDS_SETTINGS_SAFETY_HUB_VERSION_RELAUNCH_ARIA_LABEL", "brand"),
    ("settings_grdp", "IDS_SETTINGS_DEFAULT_BROWSER_DEFAULT", "brand"),
    ("settings_grdp", "IDS_SETTINGS_DEFAULT_BROWSER_DEFAULT_THANK_YOU", "brand"),
    ("settings_grdp", "IDS_SETTINGS_DEFAULT_BROWSER_MAKE_DEFAULT", "brand"),
    ("settings_grdp", "IDS_SETTINGS_DEFAULT_BROWSER_MAKE_DEFAULT_USER_VALUE", "brand"),
    ("settings_grdp", "IDS_SETTINGS_DEFAULT_BROWSER_ERROR", "brand"),
    ("settings_grdp", "IDS_SETTINGS_DEFAULT_BROWSER_SECONDARY", "brand"),
    ("settings_grdp", "IDS_SETTINGS_SITE_SETTINGS_PDFS_BLOCKED", "brand"),
    ("settings_grdp", "IDS_SETTINGS_SITE_SITE_DETAILS_CAMERA_BLOCKED_BY_OS", "brand"),
    ("settings_grdp", "IDS_SETTINGS_SITE_SITE_DETAILS_MICROPHONE_BLOCKED_BY_OS", "brand"),
    ("settings_grdp", "IDS_SETTINGS_SITE_SITE_DETAILS_LOCATION_BLOCKED_BY_OS", "brand"),
    ("settings_grdp", "IDS_SETTINGS_SITE_SETTINGS_CAMERA_BLOCKED_BY_OS", "brand"),
    ("settings_grdp", "IDS_SETTINGS_SITE_SETTINGS_LOCATION_BLOCKED_BY_OS", "brand"),
    ("settings_grdp", "IDS_SETTINGS_SITE_SETTINGS_MIC_BLOCKED_BY_OS", "brand"),
    ("settings_grdp", "IDS_SETTINGS_CUSTOMIZE_YOUR_CHROME_PROFILE", "brand"),
    ("settings_grdp", "IDS_SETTING_NAME_YOUR_PROFILE", "brand"),
    ("settings_grdp", "IDS_SETTINGS_PEOPLE_ACCOUNT_AWARE_SIGNIN_ACCOUNT_ROW_TITLE", "brand"),
    ("settings_grdp", "IDS_SETTINGS_SYSTEM_BACKGROUND_APPS_LABEL", "brand"),
    # --- Components (components_chromium_strings.grd) ---
    ("components_grd", "IDS_VERSION_UI_LICENSE", "license"),
    ("components_grd", "IDS_SHORT_PRODUCT_LOGO_ALT_TEXT", "brand"),
    ("components_grd", "IDS_PAGE_INFO_INTERNAL_PAGE", "brand"),
    ("components_grd", "IDS_SESSION_CRASHED_VIEW_MESSAGE", "brand"),
    ("components_grd", "IDS_FLAGS_UI_RELAUNCH_NOTICE", "brand"),
    ("components_grd", "IDS_BLUETOOTH_DEVICE_CHOOSER_AUTHORIZE_BLUETOOTH", "brand"),
    ("components_grd", "IDS_CRASH_DISABLED_MESSAGE", "brand"),
]

# Non-GRD literal replacements: (relpath, old_text, new_text, label)
LITERAL_EDITS = [
    (
        "chrome/app/app-Info.plist",
        "<string>Chromium uses your local network to access websites and devices on your network.</string>",
        "<string>Chromaphore uses your local network to access websites and devices on your network.</string>",
        "app-Info.plist NSLocalNetworkUsageDescription",
    ),
    (
        "chrome/app/helper-Info.plist",
        "<string>Chromium uses your local network to access websites and devices on your network.</string>",
        "<string>Chromaphore uses your local network to access websites and devices on your network.</string>",
        "helper-Info.plist NSLocalNetworkUsageDescription",
    ),
    (
        "chrome/tools/build/mac/infoplist_strings_util.cc",
        '{"\\"Chromium Shortcut\\"", chromium_shortcut_description},',
        '{"\\"Chromaphore Shortcut\\"", chromium_shortcut_description},',
        "infoplist_strings_util.cc shortcut key",
    ),
]

MSG_RE = re.compile(r'(<message\s+[^>]*?name="([^"]+)"[^>]*>)(.*?)(</message>)', re.DOTALL)
TRANS_RE = re.compile(r'(<translation\s+id="(\d+)">)(.*?)(</translation>)', re.DOTALL)


def make_grit_defines(use_titlecase):
    return {
        "is_macosx": True,
        "is_posix": True,
        "is_android": False,
        "is_chromeos": False,
        "is_win": False,
        "is_linux": False,
        "is_ios": False,
        "is_fuchsia": False,
        "is_bsd": False,
        "is_desktop_android": False,
        "_is_chrome_for_testing_branded": False,
        "_google_chrome": False,
        "_chromium": True,
        "use_titlecase": use_titlecase,
        "toolkit_views": True,
        "enable_extensions_core": True,
        "enable_extensions": True,
        "enable_plugins": True,
        "enable_print_preview": True,
        "enable_printing": True,
        "enable_supervised_users": True,
        "enable_vr": False,
        "enable_arcore": False,
        "enable_cardboard": False,
        "enable_openxr": False,
        "enable_pdf": True,
        "enable_glic": True,
        "enable_dice_support": True,
        "enable_background_mode": True,
        "enable_service_discovery": True,
        "enable_hangout_services_extension": False,
        "use_aura": False,
        "use_ozone": False,
        "use_nss_certs": False,
        "enable_compose": False,
        "enable_webui_tab_strip": False,
        "enable_system_notifications": True,
        "enable_updater": True,
        "enable_search_engine_choice": False,
        "safe_browsing_mode": 0,
        "chrome_root_store_cert_management_ui": True,
    }


def write_if_changed(src_root, relpath, new_content, changed_files):
    full = os.path.join(src_root, relpath)
    with open(full, "r", encoding="utf-8", newline="") as f:
        old_content = f.read()
    if new_content == old_content:
        return False
    with open(full, "w", encoding="utf-8", newline="") as f:
        f.write(new_content)
    changed_files.append(relpath.replace("\\", "/"))
    return True


def transform_message_body(body, mode):
    if mode == "license":
        idx = body.find('<ph name="BEGIN_LINK_CHROMIUM">')
        if idx == -1:
            return body
        return body[:idx].replace("Chromium", "Chromaphore") + body[idx:]
    parts = re.split(r"(<[^>]+>)", body)
    for i in range(0, len(parts), 2):
        if mode == "authors":
            parts[i] = parts[i].replace("The Chromium Authors", "The Chromaphore authors")
        else:
            parts[i] = parts[i].replace("Chromium", "Chromaphore")
    return "".join(parts)


def brand_grd_file(src_root, relpath, targets_by_name, changed_files, warnings):
    """Apply branding edits to one .grd/.grdp file. Returns (missing, no_chromium, unbranded_other)."""
    full = os.path.join(src_root, relpath)
    with open(full, "r", encoding="utf-8", newline="") as f:
        orig = f.read()

    seen_names = set()
    matched_names = set()
    unbranded_other = set()

    def repl(m):
        open_tag, name, body, close_tag = m.groups()
        if name not in targets_by_name:
            # Track other messages in this file that mention Chromium (excluding placeholder/credit tags).
            text_only = re.sub(r"<[^>]+>", "", body)
            if "Chromium" in text_only and "Not used in Chromium" not in text_only:
                unbranded_other.add(name)
            return m.group(0)
        seen_names.add(name)
        mode = targets_by_name[name]
        new_body = transform_message_body(body, mode)
        if new_body == body:
            text_only = re.sub(r"<[^>]+>", "", body)
            if "Chromaphore" in text_only:
                matched_names.add(name)
            return m.group(0)
        matched_names.add(name)
        return open_tag + new_body + close_tag

    updated = MSG_RE.sub(repl, orig)
    write_if_changed(src_root, relpath, updated, changed_files)

    missing = sorted(set(targets_by_name.keys()) - seen_names)
    no_chromium = sorted(seen_names - matched_names)
    if missing:
        warnings.append(
            f"WARNING: {len(missing)} message name(s) missing from {relpath}: {', '.join(missing)}"
        )
    if no_chromium:
        warnings.append(
            f"WARNING: {len(no_chromium)} message(s) in {relpath} no longer say Chromium: {', '.join(no_chromium)}"
        )
    return missing, no_chromium, unbranded_other


def parse_grd_messages(grd_path, grit_reader):
    """Parse a GRD file with GRIT (macOS titlecase & non-titlecase) -> dict[name] = set((id, meaning, pres))."""
    results = {}
    for tc in (True, False):
        defs = make_grit_defines(tc)
        # Try parsing; if a newer Chromium version adds a new grit variable in an <if>, define it False and retry.
        for _ in range(32):
            try:
                root = grit_reader.Parse(grd_path, defines=defs, target_platform="darwin")
                break
            except AssertionError as e:
                m = re.search(r"undefined Grit variable found:\s*(\S+)", str(e))
                if not m:
                    raise
                defs[m.group(1)] = False
        else:
            raise RuntimeError(f"Too many undefined GRIT variables while parsing {grd_path}")

        for node in root.ActiveDescendants():
            if node.name == "message":
                name = node.attrs["name"]
                if not node.IsTranslateable():
                    continue
                msg = node.clique.GetMessage()
                results.setdefault(name, set()).add(
                    (msg.GetId(), msg.GetMeaning(), msg.GetPresentableContent())
                )
    return results


def build_xtb_id_map(grd_messages, rekey_modes, tclib_mod):
    """Build {old_id: new_id} and license_old_ids from post-branding GRIT messages.

    Computing old_id by reversing Chromaphore -> Chromium in the post-branding
    presentable content works identically whether the source started from vanilla
    Chromium or already had old 0009 applied!
    """
    id_map = {}
    license_old_ids = set()
    for name, mode in rekey_modes.items():
        if mode == "authors":
            continue
        for new_id, meaning, new_pres in grd_messages.get(name, set()):
            if "Chromaphore" not in new_pres:
                continue
            if mode == "license":
                idx = new_pres.find("BEGIN_LINK_CHROMIUM")
                if idx == -1:
                    continue
                old_pres = new_pres[:idx].replace("Chromaphore", "Chromium") + new_pres[idx:]
            else:
                old_pres = new_pres.replace("Chromaphore", "Chromium")
            if old_pres == new_pres:
                continue
            old_id = tclib_mod.GenerateMessageId(old_pres, meaning)
            if old_id != new_id:
                id_map[old_id] = new_id
                if mode == "license":
                    license_old_ids.add(old_id)
    return id_map, license_old_ids


def update_xtb_files(src_root, xtb_rel_glob, id_map, license_old_ids, changed_files):
    files_changed = 0
    entries_updated = 0
    for xtb_path in sorted(glob.glob(os.path.join(src_root, xtb_rel_glob))):
        rel = os.path.relpath(xtb_path, src_root)
        with open(xtb_path, "r", encoding="utf-8", newline="") as f:
            orig = f.read()

        def repl(m):
            nonlocal entries_updated
            _open_tag, old_id, body, _close_tag = m.groups()
            if old_id not in id_map:
                return m.group(0)
            new_id = id_map[old_id]
            if old_id in license_old_ids:
                m_link = re.search(
                    r'(<ph\s+name="BEGIN_LINK_CHROMIUM"\s*/>.*?<ph\s+name="END_LINK_CHROMIUM"\s*/>)',
                    body,
                    re.DOTALL,
                )
                if not m_link:
                    return m.group(0)
                before = body[: m_link.start()]
                link = body[m_link.start() : m_link.end()]
                after = body[m_link.end() :]
                new_before = before.replace("Chromium", "Chromaphore").replace("क्रोमियम", "Chromaphore")
                new_after = after.replace("Chromium", "Chromaphore").replace("क्रोमियम", "Chromaphore")
                if new_before == before and new_after == after:
                    return m.group(0)
                entries_updated += 1
                return f'<translation id="{new_id}">{new_before}{link}{new_after}</translation>'

            parts = re.split(r"(<[^>]+>)", body)
            changed = False
            for i in range(0, len(parts), 2):
                orig_p = parts[i]
                new_p = orig_p.replace("Chromium", "Chromaphore").replace("क्रोमियम", "Chromaphore")
                if new_p != orig_p:
                    parts[i] = new_p
                    changed = True
            if not changed:
                return m.group(0)
            entries_updated += 1
            return f'<translation id="{new_id}">{"".join(parts)}</translation>'

        updated = TRANS_RE.sub(repl, orig)
        if write_if_changed(src_root, rel, updated, changed_files):
            files_changed += 1
    return files_changed, entries_updated


def apply_literal_edits(src_root, changed_files, warnings):
    for relpath, old_s, new_s, label in LITERAL_EDITS:
        full = os.path.join(src_root, relpath)
        if not os.path.isfile(full):
            warnings.append(f"WARNING: missing file for {label}: {relpath}")
            continue
        with open(full, "r", encoding="utf-8", newline="") as f:
            orig = f.read()
        if old_s in orig:
            updated = orig.replace(old_s, new_s, 1)
            write_if_changed(src_root, relpath, updated, changed_files)
        elif new_s not in orig:
            warnings.append(f"WARNING: expected text not found for {label} in {relpath}")


def main():
    parser = argparse.ArgumentParser(description="Brand Chromium macOS texts to Chromaphore.")
    parser.add_argument("src_dir", help="Path to Chromium src directory")
    parser.add_argument(
        "--grit-dir",
        help="Path to tools/grit directory (defaults to <src_dir>/tools/grit)",
    )
    parser.add_argument(
        "--changed-files",
        help="Optional path to write repo-relative paths of files modified by this run (one per line)",
    )
    parser.add_argument(
        "--skip-literals",
        action="store_true",
        help="Skip plist and infoplist_strings_util.cc edits (useful when testing GRD/XTB files alone)",
    )
    args = parser.parse_args()

    src_root = os.path.abspath(args.src_dir)
    grit_dir = os.path.abspath(args.grit_dir) if args.grit_dir else os.path.join(src_root, "tools", "grit")
    if not os.path.isdir(grit_dir):
        print(f"ERROR: tools/grit not found at {grit_dir}", file=sys.stderr)
        return 1
    sys.path.insert(0, grit_dir)
    from grit import grd_reader  # noqa: E402
    from grit.extern import tclib  # noqa: E402

    changed_files = []
    warnings = []

    # 1. Literal edits (plists + infoplist_strings_util.cc)
    if not args.skip_literals:
        apply_literal_edits(src_root, changed_files, warnings)

    # 2. Brand GRD/GRDP files from BRAND_MESSAGES table
    by_file = {k: {} for k in GRD_FILES}
    for file_key, name, mode in BRAND_MESSAGES:
        by_file[file_key][name] = mode

    unbranded_counts = {}
    for file_key, relpath in GRD_FILES.items():
        if not os.path.isfile(os.path.join(src_root, relpath)):
            warnings.append(f"WARNING: missing GRD/GRDP file: {relpath}")
            continue
        _missing, _no_chr, unbranded = brand_grd_file(
            src_root, relpath, by_file[file_key], changed_files, warnings
        )
        if unbranded:
            unbranded_counts[relpath] = len(unbranded)

    # 3. Re-key .xtb translations using Chromium's own GRIT
    total_xtb_files = 0
    total_xtb_entries = 0

    chrome_grd_full = os.path.join(src_root, GRD_FILES["chrome_grd"])
    if os.path.isfile(chrome_grd_full):
        chrome_msgs = parse_grd_messages(chrome_grd_full, grd_reader)
        chrome_modes = {}
        chrome_modes.update(by_file["chrome_grd"])
        chrome_modes.update(by_file["settings_grdp"])
        chrome_id_map, _ = build_xtb_id_map(chrome_msgs, chrome_modes, tclib)
        fc, eu = update_xtb_files(
            src_root,
            "chrome/app/resources/chromium_strings_*.xtb",
            chrome_id_map,
            set(),
            changed_files,
        )
        total_xtb_files += fc
        total_xtb_entries += eu

    comp_grd_full = os.path.join(src_root, GRD_FILES["components_grd"])
    if os.path.isfile(comp_grd_full):
        comp_msgs = parse_grd_messages(comp_grd_full, grd_reader)
        comp_id_map, lic_old_ids = build_xtb_id_map(comp_msgs, by_file["components_grd"], tclib)
        fc, eu = update_xtb_files(
            src_root,
            "components/strings/components_chromium_strings_*.xtb",
            comp_id_map,
            lic_old_ids,
            changed_files,
        )
        total_xtb_files += fc
        total_xtb_entries += eu

    if args.changed_files:
        with open(args.changed_files, "w", encoding="utf-8", newline="\n") as f:
            for rel in changed_files:
                f.write(rel + "\n")

    print(
        f"brand_texts: {len(changed_files)} file(s) changed "
        f"({total_xtb_files} xtb file(s), {total_xtb_entries} translation(s) re-keyed)"
    )
    if unbranded_counts:
        summary = ", ".join(f"{k}: {v}" for k, v in sorted(unbranded_counts.items()))
        print(f"WARNING: remaining unbranded Chromium message(s) in covered files (not in table): {summary}")
    for w in warnings:
        print(w)
    return 0


if __name__ == "__main__":
    sys.exit(main())
