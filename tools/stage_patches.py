#!/usr/bin/env python3
"""Stages public patches and encrypts private patches for chromaphore-macos-build.

Reads the v158 patch export directory (which contains PUBLIC-EXCLUDE.txt,
top-level *.patch files, and v8/, skia/, ungoogled/ subdirectories):
  - Copies public patches into <repo-root>/patches/public/ (note: the two
    required build fixes live permanently in <repo-root>/patches/build-fixes/).
  - Encrypts each private patch listed in PUBLIC-EXCLUDE.txt into
    <repo-root>/private/NNNN.patch.enc (numbered in apply order, omitting
    private patch names from the public repo) using OpenSSL AES-256-CBC with
    PBKDF2 (600,000 iterations, SHA-256), matching the GitHub Actions workflow.
  - With --mac-port-source <dir>, encrypts every *.patch in <dir> (sorted by
    name, read as raw bytes, refusing all-CRLF files) into
    <repo-root>/private/mac-port/NNNN.patch.enc with the same cipher and
    round-trip check. Without --mac-port-source, private/mac-port/ is untouched.
  - With --test-data-source <dir>, encrypts every regular file in <dir> (each
    named NNNN-<name>, refusing dotfiles, duplicate numbers, or other names;
    read as raw bytes, refusing BOM/NUL/all-CRLF/non-UTF-8 files) into
    <repo-root>/private/test/NNNN.enc with the same cipher and round-trip check.
    Without --test-data-source, private/test/ is untouched.

Can also generate a fresh 32-random-byte ASCII key file (no BOM) via
`--generate-key --key-file <path>`.

The encryption key is read from --key-file (UTF-8 with optional BOM stripped,
strictly ASCII, >= 32 bytes) and passed to OpenSSL only through a temporary
key file (`-pass file:...`, never on the command line, stdin, or environment,
and never printed).

Usage (Windows):
  py -3 -I tools\\stage_patches.py ^
      --generate-key --key-file C:\\path\\to\\macos-build.key

  py -3 -I tools\\stage_patches.py ^
      --source C:\\path\\to\\series-export ^
      --key-file C:\\path\\to\\macos-build.key
"""

import argparse
import hashlib
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

OPENSSL_MAGIC = b"Salted__"
OPENSSL_CIPHER_ARGS = ("-aes-256-cbc", "-pbkdf2", "-iter", "600000", "-md", "sha256")
MIN_KEY_BYTES = 32
PRIVATE_LINE_RE = re.compile(r"^\s+(\S+\.patch)\s*$")
PATCH_ENTRY_RE = re.compile(r"\S+\.patch\b")
TEST_DATA_NAME_RE = re.compile(r"^([0-9]{4})-.+$")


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


def generate_key_file(key_file: Path, force: bool = False) -> None:
    if key_file.exists() and not force:
        raise RuntimeError(
            f"key file already exists (pass --force to overwrite): {key_file}"
        )
    key_file.parent.mkdir(parents=True, exist_ok=True)
    # 32 random bytes encoded as 64 lowercase ASCII hex characters, no BOM, LF.
    token = secrets.token_hex(MIN_KEY_BYTES)
    key_file.write_text(token + "\n", encoding="ascii", newline="\n")
    try:
        os.chmod(key_file, 0o600)
    except OSError:
        pass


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


def parse_private_exclude(exclude_file: Path) -> list[str]:
    if not exclude_file.is_file():
        raise RuntimeError(f"PUBLIC-EXCLUDE.txt not found: {exclude_file}")
    text = exclude_file.read_text(encoding="utf-8")
    lines = text.splitlines()
    private: list[str] = []
    for line in lines:
        match = PRIVATE_LINE_RE.match(line)
        if match:
            private.append(match.group(1))
    total_patch_entries = len(PATCH_ENTRY_RE.findall(text))
    lines_with_patch = sum(1 for line in lines if ".patch" in line)
    if not private:
        raise RuntimeError(f"no private patch names found in {exclude_file}")
    if len(private) != total_patch_entries or len(private) != lines_with_patch:
        raise RuntimeError(
            f"strict parser mismatch in {exclude_file}: parsed {len(private)} private "
            f"entries, found {total_patch_entries} .patch tokens across "
            f"{lines_with_patch} lines"
        )
    if len(private) != len(set(private)):
        raise RuntimeError(f"duplicate private patch entries in {exclude_file}")
    for idx, entry in enumerate(private, start=1):
        if "/" in entry or "\\" in entry:
            raise RuntimeError(
                f"private patch entry #{idx} in {exclude_file} contains a path separator; "
                "sub-folder entries are not supported"
            )
    return private


def encrypt_file(
    openssl_bin: str,
    src: Path,
    dst: Path,
    key_path: Path,
    label: str | None = None,
) -> None:
    cmd = [
        openssl_bin,
        "enc",
        *OPENSSL_CIPHER_ARGS,
        "-salt",
        "-pass",
        f"file:{key_path}",
        "-in",
        str(src),
        "-out",
        str(dst),
    ]
    result = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode != 0:
        what = label if label is not None else src.name
        raise RuntimeError(
            f"openssl enc failed (exit {result.returncode}) while encrypting {what}"
        )
    header = dst.read_bytes()[: len(OPENSSL_MAGIC)]
    if header != OPENSSL_MAGIC:
        raise RuntimeError(f"encrypted output missing OpenSSL Salted__ header: {dst.name}")


def decrypt_bytes(openssl_bin: str, enc: Path, key_path: Path) -> bytes | None:
    cmd = [
        openssl_bin,
        "enc",
        "-d",
        *OPENSSL_CIPHER_ARGS,
        "-pass",
        f"file:{key_path}",
        "-in",
        str(enc),
    ]
    result = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode != 0:
        return None
    return result.stdout


def verify_roundtrip(openssl_bin: str, src: Path, enc: Path, key_path: Path) -> None:
    cmd = [
        openssl_bin,
        "enc",
        "-d",
        *OPENSSL_CIPHER_ARGS,
        "-pass",
        f"file:{key_path}",
        "-in",
        str(enc),
    ]
    result = subprocess.run(
        cmd,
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


def canonical_patch_bytes(src: Path, label: str | None = None) -> bytes:
    """The patch as git stores it.

    A Windows checkout (core.autocrlf) gives the working copy CRLF line endings, and a patch
    carrying those does not apply to Chromium's LF sources: the first series=all run failed at
    its first private patch for exactly that reason. So read the committed blob when the file
    is in a git repository, and refuse a file that differs from it by more than line endings.
    """
    what = label if label is not None else src.name
    raw = src.read_bytes()
    blob = None
    try:
        top = subprocess.run(
            ["git", "-C", str(src.parent), "rev-parse", "--show-toplevel"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
        ).stdout.strip()
        rel = src.resolve().relative_to(Path(top).resolve()).as_posix()
        blob = subprocess.run(
            ["git", "-C", top, "cat-file", "blob", f"HEAD:{rel}"],
            stdin=subprocess.DEVNULL, capture_output=True, check=True,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError, ValueError):
        blob = None
    if blob is not None:
        if blob != raw and blob != raw.replace(b"\r\n", b"\n"):
            raise RuntimeError(
                f"{what}: the working copy differs from the committed patch by more than line endings"
            )
        return blob
    crlf = raw.count(b"\r\n")
    if crlf and crlf == raw.count(b"\n"):
        raise RuntimeError(
            f"{what}: every line ends in CRLF and the file is not in git; stage from LF patches"
        )
    return raw


def copy_canonical(src: Path, dst: Path, label: str | None = None) -> None:
    dst.write_bytes(canonical_patch_bytes(src, label=label))


def ensure_clean_private_dir(private_dir: Path) -> None:
    """Refuses to run if private/ contains any file that is not *.enc."""
    if not private_dir.exists():
        return
    stray = sum(
        1
        for entry in private_dir.rglob("*")
        if not entry.is_dir() and not entry.name.endswith(".enc")
    )
    if stray:
        raise RuntimeError(
            f"refusing to run: private/ contains {stray} non-.enc file(s); "
            "remove plain-text files from private/ first"
        )


def ensure_source_outside_git(
    src_dir: Path, repo_root: Path, flag: str, allow_other_repo: bool = False
) -> None:
    """Refuses a source directory under repo_root, and (unless allow_other_repo) inside any git tree.

    The series export lives in another, private git repository and is read from its committed
    blobs, so --source passes allow_other_repo. Mac-port fixes for private code must sit outside
    every repository.
    """
    if not src_dir.is_dir():
        raise RuntimeError(f"{flag} directory not found")
    try:
        src_dir.relative_to(repo_root)
    except ValueError:
        pass
    else:
        raise RuntimeError(f"{flag} must not lie under the repository root")

    if allow_other_repo:
        return

    for parent in (src_dir, *src_dir.parents):
        if (parent / ".git").exists():
            raise RuntimeError(f"{flag} must not be inside a git working tree")

    try:
        res = subprocess.run(
            ["git", "-C", str(src_dir), "rev-parse", "--is-inside-work-tree"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip() == "true":
            raise RuntimeError(f"{flag} must not be inside a git working tree")
    except FileNotFoundError:
        pass


def validate_patch_bytes(data: bytes, label: str) -> None:
    """Validates a plain-text unified diff patch before staging."""
    if data.startswith(
        (b"\xef\xbb\xbf", b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff", b"\xff\xfe", b"\xfe\xff")
    ):
        raise RuntimeError(f"{label}: patch contains a byte-order mark (BOM)")
    if b"\x00" in data:
        raise RuntimeError(f"{label}: patch contains a NUL byte")
    crlf = data.count(b"\r\n")
    if crlf and crlf == data.count(b"\n"):
        raise RuntimeError(f"{label}: every line ends in CRLF; stage from LF patches")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError(f"{label}: patch is not valid UTF-8") from exc
    lines = text.splitlines()
    has_target = any(
        line.startswith("+++ b/") and line[6:].split("\t", 1)[0].strip()
        for line in lines
    )
    if not has_target:
        raise RuntimeError(f"{label}: patch has no '+++ b/' header line")
    if not any(line.startswith("@@") for line in lines):
        raise RuntimeError(f"{label}: patch has no '@@' hunk header line")


def read_plain_patch_bytes(src: Path, label: str) -> bytes:
    """Reads and validates a patch as raw bytes from disk."""
    try:
        raw = src.read_bytes()
    except OSError as exc:
        raise RuntimeError(f"{label}: failed to read file") from exc
    validate_patch_bytes(raw, label)
    return raw


def validate_test_data_bytes(data: bytes, label: str) -> None:
    """Validates a plain-text private test-data file before staging."""
    if data.startswith(
        (b"\xef\xbb\xbf", b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff", b"\xff\xfe", b"\xfe\xff")
    ):
        raise RuntimeError(f"{label}: file contains a byte-order mark (BOM)")
    if b"\x00" in data:
        raise RuntimeError(f"{label}: file contains a NUL byte")
    crlf = data.count(b"\r\n")
    if crlf and crlf == data.count(b"\n"):
        raise RuntimeError(f"{label}: every line ends in CRLF; stage from LF files")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError(f"{label}: file is not valid UTF-8") from exc


def read_plain_test_data_bytes(src: Path, label: str) -> bytes:
    """Reads and validates a private test-data file as raw bytes from disk."""
    try:
        raw = src.read_bytes()
    except OSError as exc:
        raise RuntimeError(f"{label}: failed to read file") from exc
    validate_test_data_bytes(raw, label)
    return raw


def stage_public(source: Path, public_dir: Path, private_set: set[str]) -> int:
    if public_dir.exists():
        shutil.rmtree(public_dir)
    public_dir.mkdir(parents=True, exist_ok=True)

    count = 0
    for patch_file in sorted(source.glob("*.patch")):
        if patch_file.name in private_set:
            continue
        copy_canonical(
            patch_file,
            public_dir / patch_file.name,
            label=f"public patch {patch_file.name}",
        )
        count += 1

    # Note: build-fixes/ are committed directly in patches/build-fixes/ for all series.
    for subdir in ("v8", "skia"):
        src_sub = source / subdir
        if src_sub.is_dir():
            dst_sub = public_dir / subdir
            dst_sub.mkdir(parents=True, exist_ok=True)
            for patch_file in sorted(src_sub.glob("*.patch")):
                if patch_file.name in private_set:
                    continue
                copy_canonical(
                    patch_file,
                    dst_sub / patch_file.name,
                    label=f"public patch {subdir}/{patch_file.name}",
                )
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

    private_dir.mkdir(parents=True, exist_ok=True)
    expected_names: set[str] = set()

    with temp_openssl_key_file(key) as key_path:
        for idx, name in enumerate(private_list, start=1):
            dst = private_dir / f"{idx:04d}.patch.enc"
            expected_names.add(dst.name)
            data = canonical_patch_bytes(source / name, label=f"private patch #{idx}")
            if dst.is_file():
                existing = decrypt_bytes(openssl_bin, dst, key_path)
                if existing is not None and existing == data:
                    continue
            with tempfile.TemporaryDirectory() as plain_dir:
                plain = Path(plain_dir) / "patch"
                plain.write_bytes(data)
                encrypt_file(openssl_bin, plain, dst, key_path, label=f"private patch #{idx}")
                if verify:
                    verify_roundtrip(openssl_bin, plain, dst, key_path)

    for old in private_dir.glob("*.enc"):
        if old.is_file() and old.name not in expected_names:
            old.unlink()

    return len(private_list)


def stage_private_mac_port(
    openssl_bin: str,
    mac_port_source: Path,
    mac_port_dir: Path,
    key: str,
    verify: bool,
    allow_empty: bool = False,
) -> int:
    if not mac_port_source.is_dir():
        raise RuntimeError("mac-port source directory not found")

    patches = sorted(mac_port_source.glob("*.patch"), key=lambda p: p.name)
    if not patches:
        if not allow_empty:
            raise RuntimeError(
                "mac-port source directory contains no *.patch files "
                "(pass --allow-empty-mac-port to clear private/mac-port/)"
            )
        if mac_port_dir.exists():
            for old in mac_port_dir.glob("*.enc"):
                if old.is_file():
                    old.unlink()
            try:
                mac_port_dir.rmdir()
            except OSError:
                pass
        return 0

    payloads = [
        read_plain_patch_bytes(p, f"mac-port patch #{idx}")
        for idx, p in enumerate(patches, start=1)
    ]

    mac_port_dir.mkdir(parents=True, exist_ok=True)
    expected_names: set[str] = set()

    with temp_openssl_key_file(key) as key_path:
        for idx, data in enumerate(payloads, start=1):
            dst = mac_port_dir / f"{idx:04d}.patch.enc"
            expected_names.add(dst.name)
            if dst.is_file():
                existing = decrypt_bytes(openssl_bin, dst, key_path)
                if existing is not None and existing == data:
                    continue
            with tempfile.TemporaryDirectory() as plain_dir:
                plain = Path(plain_dir) / "patch"
                plain.write_bytes(data)
                encrypt_file(
                    openssl_bin, plain, dst, key_path, label=f"mac-port patch #{idx}"
                )
                if verify:
                    verify_roundtrip(openssl_bin, plain, dst, key_path)

    for old in mac_port_dir.glob("*.enc"):
        if old.is_file() and old.name not in expected_names:
            old.unlink()

    return len(payloads)


def stage_private_test_data(
    openssl_bin: str,
    test_data_source: Path,
    test_data_dir: Path,
    key: str,
    verify: bool,
    allow_empty: bool = False,
) -> int:
    if not test_data_source.is_dir():
        raise RuntimeError("test-data source directory not found")

    entries = sorted(test_data_source.iterdir(), key=lambda p: p.name)
    if not entries:
        if not allow_empty:
            raise RuntimeError(
                "test-data source directory contains no files "
                "(pass --allow-empty-test-data to clear private/test/)"
            )
        if test_data_dir.exists():
            for old in test_data_dir.glob("*.enc"):
                if old.is_file():
                    old.unlink()
            try:
                test_data_dir.rmdir()
            except OSError:
                pass
        return 0

    numbered_files: list[tuple[int, str, Path]] = []
    seen_numbers: set[str] = set()
    for idx, entry in enumerate(entries, start=1):
        if entry.name.startswith("."):
            raise RuntimeError(
                f"test-data entry #{idx} is a dotfile; only NNNN-<name> files are allowed"
            )
        if not entry.is_file():
            raise RuntimeError(
                f"test-data entry #{idx} is not a regular file; only NNNN-<name> files are allowed"
            )
        match = TEST_DATA_NAME_RE.match(entry.name)
        if not match:
            raise RuntimeError(
                f"test-data entry #{idx} does not match required NNNN-<name> format"
            )
        num = match.group(1)
        if num in seen_numbers:
            raise RuntimeError(
                f"test-data entry #{idx} duplicates number {num}"
            )
        seen_numbers.add(num)
        numbered_files.append((idx, num, entry))

    payloads = [
        (idx, num, read_plain_test_data_bytes(path, f"test-data file #{idx}"))
        for idx, num, path in numbered_files
    ]

    test_data_dir.mkdir(parents=True, exist_ok=True)
    expected_names: set[str] = set()

    with temp_openssl_key_file(key) as key_path:
        for idx, num, data in payloads:
            dst = test_data_dir / f"{num}.enc"
            expected_names.add(dst.name)
            if dst.is_file():
                existing = decrypt_bytes(openssl_bin, dst, key_path)
                if existing is not None and existing == data:
                    continue
            with tempfile.TemporaryDirectory() as plain_dir:
                plain = Path(plain_dir) / "data"
                plain.write_bytes(data)
                encrypt_file(
                    openssl_bin, plain, dst, key_path, label=f"test-data file #{idx}"
                )
                if verify:
                    verify_roundtrip(openssl_bin, plain, dst, key_path)

    for old in test_data_dir.glob("*.enc"):
        if old.is_file() and old.name not in expected_names:
            old.unlink()

    return len(payloads)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Stage public patches and encrypt private patches."
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=None,
        help="Path to the v158 patch export directory containing PUBLIC-EXCLUDE.txt",
    )
    parser.add_argument(
        "--mac-port-source",
        type=Path,
        default=None,
        help="Path to a folder of plain-text private mac-port *.patch files to encrypt into private/mac-port/",
    )
    parser.add_argument(
        "--test-data-source",
        type=Path,
        default=None,
        help="Path to a folder of plain-text private test-data files to encrypt into private/test/",
    )
    parser.add_argument(
        "--key-file",
        required=True,
        type=Path,
        help="Path to a file holding MACOS_BUILD_KEY (never passed on CLI or stdin)",
    )
    parser.add_argument(
        "--generate-key",
        action="store_true",
        help="Generate a 32-random-byte ASCII key (no BOM) into --key-file",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow --generate-key to overwrite an existing --key-file",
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
    parser.add_argument(
        "--allow-empty-mac-port",
        action="store_true",
        help="Allow --mac-port-source with no *.patch files (clears private/mac-port/)",
    )
    parser.add_argument(
        "--allow-empty-test-data",
        action="store_true",
        help="Allow --test-data-source with no files (clears private/test/)",
    )
    args = parser.parse_args()

    key_file = args.key_file.resolve()
    if args.generate_key:
        generate_key_file(key_file, force=args.force)
        print(f"Generated 32-byte random ASCII key at {key_file}")
        if args.source is None and args.mac_port_source is None and args.test_data_source is None:
            return

    if args.source is None and args.mac_port_source is None and args.test_data_source is None:
        raise RuntimeError(
            "--source, --mac-port-source, or --test-data-source is required "
            "unless --generate-key is used alone"
        )

    repo_root = args.repo_root.resolve()
    ensure_clean_private_dir(repo_root / "private")
    if args.source is not None:
        ensure_source_outside_git(
            args.source.resolve(), repo_root, "--source", allow_other_repo=True
        )
    if args.mac_port_source is not None:
        ensure_source_outside_git(
            args.mac_port_source.resolve(), repo_root, "--mac-port-source"
        )
    if args.test_data_source is not None:
        ensure_source_outside_git(
            args.test_data_source.resolve(), repo_root, "--test-data-source"
        )

    openssl_bin = find_openssl(args.openssl)
    key = read_key(key_file)

    if args.source is not None:
        source = args.source.resolve()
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

    if args.mac_port_source is not None:
        mac_port_count = stage_private_mac_port(
            openssl_bin,
            args.mac_port_source.resolve(),
            repo_root / "private" / "mac-port",
            key,
            verify=not args.no_verify,
            allow_empty=args.allow_empty_mac_port,
        )
        print(
            f"Encrypted {mac_port_count} private mac-port patches into "
            f"{repo_root / 'private' / 'mac-port'}"
            + (" (round-trip verified)" if not args.no_verify else "")
        )

    if args.test_data_source is not None:
        test_data_count = stage_private_test_data(
            openssl_bin,
            args.test_data_source.resolve(),
            repo_root / "private" / "test",
            key,
            verify=not args.no_verify,
            allow_empty=args.allow_empty_test_data,
        )
        print(
            f"Encrypted {test_data_count} private test-data files into "
            f"{repo_root / 'private' / 'test'}"
            + (" (round-trip verified)" if not args.no_verify else "")
        )


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
