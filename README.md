# chromaphore-macos-build

Builds the macOS (Apple Silicon, `arm64`) version of Chromaphore (patched ungoogled-chromium **158.0.8127.36**) on free GitHub-hosted `macos-26` runners (3 cores, 7 GB RAM, ~136 GB free after cleanup, 6-hour job limit).

## How to run

1. **Generate a key (once) and stage patches locally (Windows)** before running `public` or `all` builds (`none` uses the two committed build-fix patches in `patches/build-fixes/` and needs no extra staging):
   ```powershell
   py -3 -I tools\stage_patches.py `
     --generate-key `
     --key-file C:\path\to\macos-build.key

   py -3 -I tools\stage_patches.py `
     --source C:\path\to\series-export `
     --key-file C:\path\to\macos-build.key
   ```
   `--generate-key` writes 32 random bytes (64 ASCII hex chars, no BOM). Staging copies public patches into `patches/public/` and encrypts each private patch listed in `PUBLIC-EXCLUDE.txt` into `private/NNNN.patch.enc` using OpenSSL `aes-256-cbc` + PBKDF2 (`600000` iterations, `sha256`).
2. **Set the repository secret** (required only for `series: all`):
   - `MACOS_BUILD_KEY`: exact ASCII contents of `--key-file` (at least 32 bytes).
3. **Trigger the workflow** (`Actions -> Build Chromaphore (macOS arm64) -> Run workflow`) and pick `series`:
   - `none`: base ungoogled-chromium (20 curated patches + 4 macOS build patches + 2 committed `patches/build-fixes/` patches).
   - `public`: adds `patches/public/` (main, `v8/`, `skia/`).
   - `all`: decrypts and applies `private/*.enc` quietly, suppresses private build/gn/codesign output into encrypted log artifacts, and encrypts all build-state and final package artifacts.
4. **Resuming a chain** (if a build exceeds 16 chunks or a chunk fails):
   - Re-trigger the workflow with `resume_run_id` set to the previous workflow run ID (and the same `series`). `prepare` is skipped; `build_01` downloads `chromaphore-src` and the latest non-expired `chromaphore-out-NN` from that run and continues.

## How the stages chain

1. **`prepare`** (Python 3.13): cleans up runner disk (~136 GB free), streams Chromium `158.0.8127.36.tar.xz` directly into `$HOME/chromaphore-build/src`, fetches the `mac-arm` PGO profile, skipped GCS deps (`third_party/node/mac_arm64` pinned to Node v24.12.0, `node_modules`, `llvm-libclang`), `tools/clang/dsymutil/bin/dsymutil` (via the `dsymutil_mac_arm64` DEPS SHA-1), and `esbuild` + `tsgo`, applies patches, installs Chromium's clang/Rust toolchains (`tools/clang/scripts/update.py`, `tools/rust/update_rust.py`), exports `SDKROOT`, bootstraps `gn` (linked at `buildtools/mac/gn`), and runs `gn gen`. Uploads:
   - `chromaphore-src` (immutable source + toolchain, excluding `out/Default`, `retention-days: 10`)
   - `chromaphore-out-00` (initial `out/Default`, `retention-days: 10`)
2. **`build_01` .. `build_16`** (Python 3.13): each job downloads `chromaphore-src` and its predecessor `chromaphore-out-(NN-1)` (or the latest `chromaphore-out-NN` from `resume_run_id` on `build_01`), exports `SDKROOT`, runs `ninja -C out/Default -j 3 chrome chromedriver` (link pool sized by Chromium from RAM for 7 GB RAM) under a `5h15m` elapsed-time cap (`gtimeout`), then drops `src` and streams `out/Default` (`zstd -3`) to a new `chromaphore-out-NN` artifact (`retention-days: 10`, no `overwrite: true` so earlier progress is never clobbered). When ninja returns `0`, the job outputs `status=finished` and the remaining build slots are skipped.
3. **`package`** (Python 3.13): runs as soon as any build chunk finishes. Downloads the finished `chromaphore-out-NN`, ad-hoc signs the built browser `.app` (`Chromaphore.app`, or `Chromium.app` for `series: none`, with `ungoogled-chromium-macos` entitlements) and `chromedriver` via `codesign --sign -`, verifies signatures, and uploads `chromaphore-158.0.8127.36-macos-arm64-<series>.tar.xz` (or `.tar.xz.enc` for `series: all`, `retention-days: 10`). On a Mac, clear quarantine before first launch: `xattr -rc Chromaphore.app` (or `Chromium.app`).

## GN args notes

- **`bundle_widevine_cdm`**: kept `true` in `args.macos.gn` to mirror the Windows/Linux configs; `prepare.sh` automatically flips it to `false` when `third_party/widevine/cdm/mac/arm64/libwidevinecdm.dylib` is absent on the runner. `enable_cdm_host_verification=false` because `third_party/widevine/scripts/signature_generator.py` is absent from release tarballs.
- **`dsymutil`**: `prepare.sh` fetches `tools/clang/dsymutil/bin/dsymutil` using `dsymutil.arm64.sha1` from `chromium-browser-clang` (matching the `dsymutil_mac_arm64` DEPS hook) so official-build `enable_dsyms` works without `depot_tools`/`gsutil` and without `save_unstripped_output=true` disk bloat.

## Source acquisition choice

`prepare` streams the official full release tarball (`chromium-158.0.8127.36.tar.xz`, 4.24 GB compressed, ~30 GB unpacked, 0 GB temporary tarball on disk) instead of:
- `clone.py` (git checkout + 200+ submodules): ~55 GB on disk, leaving tight headroom once `out/Default` grows and slowing archiving.
- `chromium-158.0.8127.36-lite.tar.xz` (0.95 GB): strips `test/` directories (`components/test/data/...`, `chrome/test/BUILD.gn`) that patches such as `ai-parity` and ungoogled-chromium touch.

## Disk budget & expected duration

- **Per-job free space after cleanup:** ~136 GB (`macos-26`).
- **Peak disk in `prepare`:** ~30 GB source + ~5 GB toolchains + ~8 GB `chromaphore-src` archive = ~43 GB.
- **Peak disk in `build_NN`:** ~35 GB unpacked `src` + ~25–35 GB `out/Default` (`symbol_level=0`) = ~60–70 GB during compile; `src` is deleted before packing `out/Default` (~6–12 GB compressed).
- **Expected duration:** ~7–11 chained build jobs (~35–55 hours total, ~1.5–2.5 days) on 3-core `macos-26`, plus ~45 min for `prepare` and ~15 min for `package`.

## Security

- Private patches, file names, and source lines never appear unencrypted in git, public logs, or artifacts.
- `MACOS_BUILD_KEY` is written to a `0600` file in `$RUNNER_TEMP` right before it is needed, unset from the environment, passed to OpenSSL only via `-pass file:`, and removed before upload steps (with an `if: always()` backstop).
- For `series: all`:
  - `chromaphore-src`, `chromaphore-out-NN`, and the final `.tar.xz.enc` package are stream-encrypted (`openssl enc -aes-256-cbc -pbkdf2 -iter 600000 -md sha256`).
  - Post-patch toolchain output, `gn bootstrap`, `gn gen`, `ninja`, `codesign`, and `tar` output are captured to private log files, encrypted, and uploaded as `chromaphore-log-{prepare,build-NN,package}` (even on failure). Public job logs show only numeric ninja progress (`[done/total pct%]`) and final pass/fail status.
- `set -x` is never used.

## macOS port fixes

`patches/mac-port/*.patch` holds macOS fixes for **public** code that are not yet folded into the series. They are applied after the series, in `prepare` and again at the start of every build chunk, so a resumed run picks up a new fix without recompiling what is already built. A fix that touches private code never goes here.

Private macOS fixes live encrypted as `private/mac-port/NNNN.patch.enc` and are decrypted and applied quietly after the public fixes when `series: all` (repeatable across chunks with stable file times; `prepare` records plain SHA-256s in `src/.chromaphore-fixups`). Keep the plain-text LF `*.patch` files outside any git repo and stage them with `py -3 -I tools\stage_patches.py --mac-port-source C:\path\to\private-mac-port --key-file C:\path\to\macos-build.key` (either standalone or alongside `--source`; omitting `--mac-port-source` leaves `private/mac-port/` untouched; pass `--allow-empty-mac-port` to clear `private/mac-port/`).

## Private testing (`series: all`)

1. **Stage private test data** (kept outside any git repository; every file must be named `NNNN-<name>` with no dotfiles or duplicate numbers) into `private/test/NNNN.enc` (pass `--allow-empty-test-data` to clear `private/test/`):
   ```powershell
   py -3 -I tools\stage_patches.py `
     --test-data-source C:\path\to\private-test `
     --key-file C:\path\to\macos-build.key
   ```
   `private/test/0001.enc` holds the hostile-switch list, whose first line must be `# chromaphore hostile switches v1` (one switch per line; `#` comments and blank lines ignored). If `private/test/0001.enc` is not staged, the feature test still runs without hostile switches.
2. **Trigger the workflow** (`Actions -> Private test Chromaphore (macOS arm64) -> Run workflow`) with `run_id` set to the build run that produced `chromaphore-macos-arm64-all`. The public log prints only fixed progress lines and numeric counts; all reports, screenshots, videos, crash reports, and captured stdout/stderr are encrypted into the `test-report-all` artifact (`retention-days: 10`), with nothing written to the step summary.
3. **Open the report locally (Windows)** into a folder outside any git repository (requires `openssl` and `zstd`):
   ```powershell
   py -3 -I tools\open_private_report.py `
     --key-file C:\path\to\macos-build.key `
     --input C:\path\to\downloaded\test-report-all `
     --output C:\path\outside\git\report-out
   ```
