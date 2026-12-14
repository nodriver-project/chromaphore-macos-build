#!/usr/bin/env python3
"""Decrypts and unpacks a downloaded `test-report-all` artifact on Windows.

Verifies SHA256SUMS.txt, decrypts the `.tar.zst.enc` archive using OpenSSL
AES-256-CBC + PBKDF2 (600,000 iterations, SHA-256), decompresses with `zstd`,
and extracts into a caller-chosen folder outside any git repository.

No third-party Python packages are required. Requires `openssl` and `zstd`
executables.

Usage (Windows):
  py -3 -I tools\\open_private_report.py ^
      --key-file C:\\path\\to\\macos-build.key ^
      --input C:\\path\\to\\test-report-all ^
      --output C:\\path\\outside\\git\\report-out
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from contextlib import contextmanager
from pathlib import Path

OPENSSL_CIPHER_ARGS = ("-aes-256-cbc", "-pbkdf2", "-iter", "600000", "-md", "sha256")
MIN_KEY_BYTES = 32
SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+)$")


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
        "openssl not found on PATH or in Git for Windows; install Git for Windows "
        "or pass --openssl <path>"
    )


def find_zstd(explicit: str | None) -> str | None:
    if explicit:
        path = Path(explicit)
        if not path.is_file():
            raise RuntimeError(f"zstd binary not found: {explicit}")
        return str(path)
    found = shutil.which("zstd")
    if found:
        return found
    for candidate in (
        Path(r"C:\Program Files\Git\usr\bin\zstd.exe"),
        Path(r"C:\Program Files\Git\mingw64\bin\zstd.exe"),
        Path(r"C:\Program Files\zstd\zstd.exe"),
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def _import_stdlib_zstd():
    try:
        from compression import zstd as stdlib_zstd  # type: ignore[import-not-found]
        return stdlib_zstd
    except ImportError:
        return None


def require_zstd_decoder(explicit: str | None) -> tuple[str | None, object | None]:
    zstd_bin = find_zstd(explicit)
    if zstd_bin is not None:
        return zstd_bin, None
    stdlib_zstd = _import_stdlib_zstd()
    if stdlib_zstd is not None:
        return None, stdlib_zstd
    raise RuntimeError(
        "zstd executable not found on PATH (and Python stdlib compression.zstd is unavailable). "
        "Install zstd (for example: `winget install facebook.zstd`, `scoop install zstd`, "
        "or `choco install zstandard`) or pass --zstd <path>"
    )


def read_key(key_file: Path) -> str:
    if not key_file.is_file():
        raise RuntimeError(f"key file not found: {key_file}")
    try:
        raw = key_file.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise RuntimeError(f"key file is not valid UTF-8/ASCII: {key_file}") from exc
    key = raw.rstrip("\r\n")
    if not key:
        raise RuntimeError(f"key file is empty: {key_file}")
    if not key.isascii():
        raise RuntimeError(f"key file must contain ASCII characters only: {key_file}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in key):
        raise RuntimeError(
            f"key file must be a single line of printable ASCII characters: {key_file}"
        )
    if len(key.encode("ascii")) < MIN_KEY_BYTES:
        raise RuntimeError(
            f"key must be at least {MIN_KEY_BYTES} bytes (got {len(key.encode('ascii'))}): {key_file}"
        )
    return key


@contextmanager
def temp_openssl_key_file(key: str):
    """Writes normalized ASCII+LF key to a 0600 temp file for `openssl -pass file:`."""
    fd, path = tempfile.mkstemp(prefix="cmacos-key-")
    try:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as fh:
            fh.write((key + "\n").encode("ascii"))
        yield Path(path)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def ensure_output_outside_git(output_dir: Path) -> None:
    """Refuses any output path inside a git repository (whether or not it already exists)."""
    resolved = output_dir.resolve()
    for parent in (resolved, *resolved.parents):
        if (parent / ".git").exists():
            raise RuntimeError(
                f"--output must not be inside any git repository: {resolved}"
            )

    probe = resolved
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if probe.is_dir():
        try:
            res = subprocess.run(
                ["git", "-C", str(probe), "rev-parse", "--is-inside-work-tree"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip() == "true":
                raise RuntimeError(
                    f"--output must not be inside any git repository: {resolved}"
                )
        except FileNotFoundError:
            pass


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def verify_and_find_archive(input_dir: Path) -> Path:
    if not input_dir.is_dir():
        raise RuntimeError(f"input directory not found: {input_dir}")
    sums_path = input_dir / "SHA256SUMS.txt"
    if not sums_path.is_file():
        raise RuntimeError(f"SHA256SUMS.txt not found in {input_dir}")

    entries: list[tuple[str, str]] = []
    for raw_line in sums_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = SHA256_LINE_RE.match(line)
        if not match:
            raise RuntimeError(f"invalid SHA256SUMS.txt line in {sums_path}")
        expected_hex = match.group(1).lower()
        name = match.group(2).strip()
        if "/" in name or "\\" in name or name in (".", ".."):
            raise RuntimeError(f"unsafe filename in SHA256SUMS.txt: {name!r}")
        entries.append((expected_hex, name))

    if len(entries) != 1:
        raise RuntimeError(
            f"expected exactly 1 entry in SHA256SUMS.txt, found {len(entries)}"
        )

    expected_hex, filename = entries[0]
    if not filename.endswith(".tar.zst.enc"):
        raise RuntimeError(
            f"expected a .tar.zst.enc archive in SHA256SUMS.txt, got {filename!r}"
        )

    archive_path = input_dir / filename
    if not archive_path.is_file():
        raise RuntimeError(f"archive listed in SHA256SUMS.txt not found: {archive_path}")

    actual_hex = sha256_file(archive_path)
    if not hmac.compare_digest(actual_hex, expected_hex):
        raise RuntimeError(
            f"SHA-256 mismatch for {filename}: expected {expected_hex}, got {actual_hex}"
        )
    return archive_path


def _safe_extract_member(tf: tarfile.TarFile, member: tarfile.TarInfo, dest_root: Path) -> bool:
    """Safely extracts a single tar member inside dest_root, blocking path traversal."""
    member_path = Path(member.name)
    if member_path.is_absolute() or ".." in member_path.parts:
        raise RuntimeError(f"refusing unsafe tar member path: {member.name!r}")
    target = (dest_root / member_path).resolve()
    try:
        target.relative_to(dest_root)
    except ValueError as exc:
        raise RuntimeError(f"tar member escapes output directory: {member.name!r}") from exc

    if member.issym() or member.islnk():
        raise RuntimeError(f"refusing link entry in report archive: {member.name!r}")
    if member.isdir():
        target.mkdir(parents=True, exist_ok=True)
        return False
    if not member.isfile():
        return False

    target.parent.mkdir(parents=True, exist_ok=True)
    src = tf.extractfile(member)
    if src is None:
        return False
    with src, target.open("wb") as out_fh:
        shutil.copyfileobj(src, out_fh)
    return True


def decrypt_and_unpack(
    openssl_bin: str,
    zstd_bin: str | None,
    stdlib_zstd: object | None,
    archive_path: Path,
    key: str,
    output_dir: Path,
) -> int:
    output_dir.mkdir(parents=True, exist_ok=True)
    dest_root = output_dir.resolve()
    extracted = 0

    with temp_openssl_key_file(key) as key_path:
        openssl_proc = subprocess.Popen(
            [
                openssl_bin,
                "enc",
                "-d",
                *OPENSSL_CIPHER_ARGS,
                "-pass",
                f"file:{key_path}",
                "-in",
                str(archive_path),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert openssl_proc.stdout is not None

        if zstd_bin is not None:
            zstd_proc = subprocess.Popen(
                [zstd_bin, "-d", "-c"],
                stdin=openssl_proc.stdout,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            # Allow openssl_proc to receive SIGPIPE/broken pipe if zstd exits early.
            openssl_proc.stdout.close()
            assert zstd_proc.stdout is not None

            tar_err: Exception | None = None
            try:
                with tarfile.open(fileobj=zstd_proc.stdout, mode="r|") as tf:
                    for member in tf:
                        if _safe_extract_member(tf, member, dest_root):
                            extracted += 1
            except Exception as exc:
                tar_err = exc
            finally:
                try:
                    zstd_proc.stdout.close()
                except Exception:
                    pass
                zstd_stderr = zstd_proc.stderr.read().decode("utf-8", errors="replace").strip() if zstd_proc.stderr else ""
                openssl_stderr = openssl_proc.stderr.read().decode("utf-8", errors="replace").strip() if openssl_proc.stderr else ""
                zstd_rc = zstd_proc.wait()
                openssl_rc = openssl_proc.wait()

            if openssl_rc != 0:
                raise RuntimeError(
                    f"openssl decrypt failed (exit {openssl_rc}): {openssl_stderr or 'wrong key or corrupted archive'}"
                )
            if zstd_rc != 0:
                raise RuntimeError(
                    f"zstd decompress failed (exit {zstd_rc}): {zstd_stderr or 'corrupted stream'}"
                )
            if tar_err is not None:
                raise RuntimeError(f"failed to unpack tar stream: {tar_err}") from tar_err
        else:
            assert stdlib_zstd is not None
            tar_err = None
            try:
                with stdlib_zstd.open(openssl_proc.stdout, mode="rb") as zstream:  # type: ignore[attr-defined]
                    with tarfile.open(fileobj=zstream, mode="r|") as tf:
                        for member in tf:
                            if _safe_extract_member(tf, member, dest_root):
                                extracted += 1
            except Exception as exc:
                tar_err = exc
            finally:
                try:
                    openssl_proc.stdout.close()
                except Exception:
                    pass
                openssl_stderr = openssl_proc.stderr.read().decode("utf-8", errors="replace").strip() if openssl_proc.stderr else ""
                openssl_rc = openssl_proc.wait()

            if openssl_rc != 0:
                raise RuntimeError(
                    f"openssl decrypt failed (exit {openssl_rc}): {openssl_stderr or 'wrong key or corrupted archive'}"
                )
            if tar_err is not None:
                raise RuntimeError(f"failed to decompress/unpack stream: {tar_err}") from tar_err

    return extracted


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Verify, decrypt, and unpack a downloaded test-report-all artifact."
    )
    parser.add_argument(
        "--key-file",
        required=True,
        type=Path,
        help="Path to the MACOS_BUILD_KEY file",
    )
    parser.add_argument(
        "--input",
        required=True,
        type=Path,
        help="Path to the downloaded test-report-all folder (containing *.tar.zst.enc and SHA256SUMS.txt)",
    )
    parser.add_argument(
        "--output",
        required=True,
        type=Path,
        help="Destination folder to unpack into (must be outside any git repository)",
    )
    parser.add_argument(
        "--openssl",
        default=None,
        help="Explicit path to openssl binary (auto-detected if omitted)",
    )
    parser.add_argument(
        "--zstd",
        default=None,
        help="Explicit path to zstd binary (auto-detected if omitted)",
    )
    args = parser.parse_args()

    output_dir = args.output.resolve()
    ensure_output_outside_git(output_dir)

    openssl_bin = find_openssl(args.openssl)
    zstd_bin, stdlib_zstd = require_zstd_decoder(args.zstd)
    key = read_key(args.key_file.resolve())
    archive_path = verify_and_find_archive(args.input.resolve())

    count = decrypt_and_unpack(openssl_bin, zstd_bin, stdlib_zstd, archive_path, key, output_dir)
    print(f"Verified checksum and unpacked {count} file(s) from {archive_path.name} into {output_dir}")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
