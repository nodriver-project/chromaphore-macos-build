#!/usr/bin/env python3
"""Stages public patches and encrypts private patches for chromaphore-macos-build.

Reads the v158 patch export directory (which contains PUBLIC-EXCLUDE.txt,
top-level *.patch files, and v8/, skia/, build-fixes/, ungoogled/
subdirectories):
  - Copies public patches into <repo-root>/patches/public/.
  - Encrypts each private patch listed in PUBLIC-EXCLUDE.txt into
    <repo-root>/private/NNNN.patch.enc (numbered in apply order, omitting
    private patch names from the public repo) using OpenSSL AES-256-CBC with
    PBKDF2 (600,000 iterations, SHA-256), matching the GitHub Actions workflow.

The encryption key is read from --key-file and passed to OpenSSL only through
the child process environment variable MACOS_BUILD_KEY (never on the command
line or stdin, and never printed).

Usage (Windows):
  py -3 -I C:\\Users\\leofo\\IdeaProjects\\chromaphore-macos-build\\tools\\stage_patches.py ^
      --source C:\\Users\\leofo\\IdeaProjects\\NoDriver4j\\chromium-patches\\v158 ^
      --key-file C:\\path\\to\\macos-build.key
"""

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

OPENSSL_MAGIC = b"Salted__"
OPENSSL_CIPHER_ARGS = ("-aes-256-cbc", "-pbkdf2", "-iter", "600000", "-md", "sha256")
PRIVATE_LINE_RE = re.compile(r"^\s+(\S+\.patch)\s*$")


def find_openssl(explicit: str | None) -> str:
    if explicit:
        path = Path(explicit)
        if not path.is_file():
            raise RuntimeError(f"openssl binary not found: {explicit}")
        return str(path)
    found = shutil.which("openssl")
    if found:
        return found
    for candidate in (
        Path(r"C:\Program Files\Git\usr\bin\openssl.exe"),
        Path(r"C:\Program Files\Git\mingw64\bin\openssl.exe"),
        Path(r"C:\Program Files (x86)\Git\usr\bin\openssl.exe"),
    ):
        if candidate.is_file():
            return str(candidate)
    raise RuntimeError(
        "openssl not found on PATH or in Git for Windows; pass --openssl <path>"
    )


def read_key(key_file: Path) -> str:
    if not key_file.is_file():
        raise RuntimeError(f"key file not found: {key_file}")
    key = key_file.read_text(encoding="utf-8").rstrip("\r\n")
    if not key:
        raise RuntimeError(f"key file is empty: {key_file}")
    return key


def parse_private_exclude(exclude_file: Path) -> list[str]:
    if not exclude_file.is_file():
        raise RuntimeError(f"PUBLIC-EXCLUDE.txt not found: {exclude_file}")
    private: list[str] = []
    for line in exclude_file.read_text(encoding="utf-8").splitlines():
        match = PRIVATE_LINE_RE.match(line)
        if match:
            private.append(match.group(1))
    if not private:
        raise RuntimeError(f"no private patch names found in {exclude_file}")
    return private


def encrypt_file(openssl_bin: str, src: Path, dst: Path, key: str) -> None:
    env = dict(os.environ)
    env["MACOS_BUILD_KEY"] = key
    cmd = [
        openssl_bin,
        "enc",
        *OPENSSL_CIPHER_ARGS,
        "-salt",
        "-pass",
        "env:MACOS_BUILD_KEY",
        "-in",
        str(src),
        "-out",
        str(dst),
    ]
    result = subprocess.run(
        cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"openssl enc failed (exit {result.returncode}) while encrypting {src.name}"
        )
    header = dst.read_bytes()[: len(OPENSSL_MAGIC)]
    if header != OPENSSL_MAGIC:
        raise RuntimeError(f"encrypted output missing OpenSSL Salted__ header: {dst}")


def verify_roundtrip(openssl_bin: str, src: Path, enc: Path, key: str) -> None:
    env = dict(os.environ)
    env["MACOS_BUILD_KEY"] = key
    cmd = [
        openssl_bin,
        "enc",
        "-d",
        *OPENSSL_CIPHER_ARGS,
        "-pass",
        "env:MACOS_BUILD_KEY",
        "-in",
        str(enc),
    ]
    result = subprocess.run(
        cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"openssl decrypt verification failed (exit {result.returncode}) for {enc.name}"
        )
    expected = hashlib.sha256(src.read_bytes()).hexdigest()
    actual = hashlib.sha256(result.stdout).hexdigest()
    if actual != expected:
        raise RuntimeError(f"round-trip digest mismatch for {enc.name}")


def stage_public(source: Path, public_dir: Path, private_set: set[str]) -> int:
    if public_dir.exists():
        shutil.rmtree(public_dir)
    public_dir.mkdir(parents=True, exist_ok=True)

    count = 0
    for patch_file in sorted(source.glob("*.patch")):
        if patch_file.name in private_set:
            continue
        shutil.copy2(patch_file, public_dir / patch_file.name)
        count += 1

    for subdir in ("v8", "skia", "build-fixes"):
        src_sub = source / subdir
        if src_sub.is_dir():
            dst_sub = public_dir / subdir
            dst_sub.mkdir(parents=True, exist_ok=True)
            for patch_file in sorted(src_sub.glob("*.patch")):
                shutil.copy2(patch_file, dst_sub / patch_file.name)
                count += 1

    # Copy curated ungoogled-chromium core/extra patches (skip windows/).
    src_uc = source / "ungoogled"
    if src_uc.is_dir():
        dst_uc = public_dir / "ungoogled"
        for sub in ("core", "extra"):
            if (src_uc / sub).is_dir():
                shutil.copytree(src_uc / sub, dst_uc / sub)
        series_file = src_uc / "series"
        if series_file.is_file():
            lines = [
                line.strip()
                for line in series_file.read_text(encoding="utf-8").splitlines()
                if line.strip()
                and not line.strip().startswith("#")
                and not line.strip().startswith("windows/")
            ]
            dst_uc.mkdir(parents=True, exist_ok=True)
            (dst_uc / "series").write_text(
                "\n".join(lines) + "\n", encoding="utf-8", newline="\n"
            )
            count += len(lines)

    return count


def stage_private(
    openssl_bin: str,
    source: Path,
    private_dir: Path,
    private_list: list[str],
    key: str,
    verify: bool,
) -> int:
    missing = [name for name in private_list if not (source / name).is_file()]
    if missing:
        raise RuntimeError(f"missing {len(missing)} private patch file(s) in {source}")

    if private_dir.exists():
        shutil.rmtree(private_dir)
    private_dir.mkdir(parents=True, exist_ok=True)

    for idx, name in enumerate(private_list, start=1):
        src = source / name
        dst = private_dir / f"{idx:04d}.patch.enc"
        encrypt_file(openssl_bin, src, dst, key)
        if verify:
            verify_roundtrip(openssl_bin, src, dst, key)

    return len(private_list)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Stage public patches and encrypt private patches."
    )
    parser.add_argument(
        "--source",
        required=True,
        type=Path,
        help="Path to the v158 patch export directory containing PUBLIC-EXCLUDE.txt",
    )
    parser.add_argument(
        "--key-file",
        required=True,
        type=Path,
        help="Path to a file holding MACOS_BUILD_KEY (never passed on CLI or stdin)",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Destination repository root (default: parent of tools/)",
    )
    parser.add_argument(
        "--openssl",
        default=None,
        help="Explicit path to openssl binary (auto-detected if omitted)",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip in-memory decrypt round-trip verification",
    )
    args = parser.parse_args()

    source = args.source.resolve()
    repo_root = args.repo_root.resolve()
    openssl_bin = find_openssl(args.openssl)
    key = read_key(args.key_file.resolve())
    private_list = parse_private_exclude(source / "PUBLIC-EXCLUDE.txt")
    private_set = set(private_list)

    public_count = stage_public(source, repo_root / "patches" / "public", private_set)
    private_count = stage_private(
        openssl_bin,
        source,
        repo_root / "private",
        private_list,
        key,
        verify=not args.no_verify,
    )

    print(
        f"Staged {public_count} public patch entries into {repo_root / 'patches' / 'public'}"
    )
    print(
        f"Encrypted {private_count} private patches into {repo_root / 'private'}"
        + (" (round-trip verified)" if not args.no_verify else "")
    )


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
