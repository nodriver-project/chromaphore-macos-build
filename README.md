# chromaphore-macos-build

Builds the macOS (Apple Silicon, `arm64`) version of Chromaphore (patched ungoogled-chromium **158.0.8127.36**) on free GitHub-hosted `macos-26` runners (3 cores, 7 GB RAM, ~136 GB free after cleanup, 6-hour job limit).

## How to run

1. **Stage patches locally (Windows)** before running `public` or `all` builds (`none` works with no staged patches):
   ```powershell
   py -3 -I C:\Users\leofo\IdeaProjects\chromaphore-macos-build\tools\stage_patches.py `
     --source C:\Users\leofo\IdeaProjects\NoDriver4j\chromium-patches\v158 `
     --key-file C:\path\to\macos-build.key
   ```
   This copies public patches into `patches/public/` and encrypts each private patch listed in `PUBLIC-EXCLUDE.txt` into `private/NNNN.patch.enc` using OpenSSL `aes-256-cbc` + PBKDF2 (`600000` iterations, `sha256`).
2. **Set the repository secret** (required only for `series: all`):
   - `MACOS_BUILD_KEY`: exact contents of the key file passed to `--key-file`.
3. **Trigger the workflow** (`Actions -> Build Chromaphore (macOS arm64) -> Run workflow`) and pick `series`:
   - `none`: base ungoogled-chromium (20 curated patches + 4 macOS build patches).
   - `public`: adds `patches/public/` (main, `v8/`, `skia/`, reactive `build-fixes/`).
   - `all`: decrypts and applies `private/*.enc` quietly and encrypts all intermediate build-state artifacts.

## How the stages chain

1. **`prepare`**: cleans up runner disk (136 GB free), streams Chromium `158.0.8127.36.tar.xz` directly into `$HOME/chromaphore-build/src`, fetches the `mac-arm` PGO profile, skipped GCS deps (`llvm-libclang`, `node_modules`), `esbuild` + `tsgo`, applies patches quietly, installs Chromium's own clang/Rust toolchains (`tools/clang/scripts/update.py`, `tools/rust/update_rust.py`), bootstraps `gn`, and runs `gn gen`. Uploads two artifacts:
   - `chromaphore-src` (immutable source + toolchain, excluding `out/Default`, `retention-days: 3`)
   - `chromaphore-out` (initial `out/Default`, `retention-days: 2`)
2. **`build_01` .. `build_16`**: each job downloads `chromaphore-src` and `chromaphore-out`, runs `ninja -C out/Default -j 3 chrome chromedriver` (`concurrent_links=1` for 7 GB RAM) under a `5h15m` elapsed-time cap (`gtimeout`), then drops `src` and streams only `out/Default` back to `chromaphore-out` (`overwrite: true`). When ninja returns `0`, the job outputs `status=finished` and the remaining build slots are skipped.
3. **`package`**: runs as soon as any build chunk finishes. Downloads `chromaphore-out`, ad-hoc signs `Chromium.app` (with `ungoogled-chromium-macos` entitlements) and `chromedriver` via `codesign --sign -`, verifies signatures, and uploads `chromaphore-158.0.8127.36-macos-arm64-<series>.tar.xz` (`retention-days: 3`, no releases). On a Mac, clear quarantine before first launch: `xattr -rc Chromium.app`.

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

- Private patches never appear unencrypted in git, logs, or artifacts.
- For `series: all`, both `chromaphore-src` and `chromaphore-out` are stream-encrypted (`tar | zstd | openssl enc -aes-256-cbc -pbkdf2 -iter 600000 -md sha256`) with `MACOS_BUILD_KEY` passed only via environment variable; for `none` and `public`, encryption is a no-op.
- Patching runs quietly (`patch -s`, output suppressed for private patches) and `set -x` is never used.
