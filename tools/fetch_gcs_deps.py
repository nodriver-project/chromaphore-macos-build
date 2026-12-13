#!/usr/bin/env python3
"""Fetches DEPS entries of type gcs for a macOS arm64 host.

Reads DEPS in <src>, selects objects whose condition holds on macOS arm64,
downloads each from storage.googleapis.com, verifies size and SHA-256 against
DEPS, and unpacks it into the entry's directory. Directories that already have
content (e.g. already bundled in the release tarball) are left untouched.

Usage: python3 fetch_gcs_deps.py <src> <path relative to src>...
"""

import hashlib
import io
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path


class FalseIfMissing(dict):
    """DEPS condition variables; any name DEPS does not define reads False."""

    def __missing__(self, key):
        return False


def load_deps(src: Path) -> dict:
    ns = {"Str": str}
    ns["Var"] = lambda name: ns["vars"][name]
    exec(compile((src / "DEPS").read_text(encoding="utf-8"), "DEPS", "exec"), ns)
    return ns


def holds(condition, env: dict) -> bool:
    return not condition or bool(eval(condition, {}, env))


def unpack(data: bytes, dest: Path, name: str) -> str:
    buf = io.BytesIO(data)
    if tarfile.is_tarfile(buf):
        buf.seek(0)
        with tarfile.open(fileobj=buf) as archive:
            archive.extractall(dest, filter="data")
        return "tar"
    buf.seek(0)
    if zipfile.is_zipfile(buf):
        buf.seek(0)
        with zipfile.ZipFile(buf) as archive:
            archive.extractall(dest)
        return "zip"
    (dest / name).write_bytes(data)
    return "file"


def main() -> None:
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    src = Path(sys.argv[1])
    ns = load_deps(src)
    env = FalseIfMissing(ns["vars"])
    env.update(
        host_os="mac",
        host_cpu="arm64",
        checkout_mac=True,
        checkout_arm64=True,
        non_git_source=True,
    )
    for rel in sys.argv[2:]:
        dest = src / rel
        if dest.is_dir() and any(dest.iterdir()):
            print(f"{rel}: present, left alone")
            continue
        entry = ns["deps"].get("src/" + rel)
        if not isinstance(entry, dict) or entry.get("dep_type") != "gcs":
            sys.exit(f"{rel}: no gcs entry in DEPS")
        if not holds(entry.get("condition"), env):
            sys.exit(f"{rel}: its DEPS condition is false on a macOS arm64 host")
        objects = [o for o in entry["objects"] if holds(o.get("condition"), env)]
        if not objects:
            sys.exit(f"{rel}: no object for a macOS arm64 host")
        dest.mkdir(parents=True, exist_ok=True)
        for obj in objects:
            url = f"https://storage.googleapis.com/{entry['bucket']}/{obj['object_name']}"
            with urllib.request.urlopen(url) as response:
                data = response.read()
            if "size_bytes" in obj and len(data) != obj["size_bytes"]:
                sys.exit(
                    f"{rel}: {url} is {len(data)} bytes, DEPS says {obj['size_bytes']}"
                )
            digest = hashlib.sha256(data).hexdigest()
            if digest != obj["sha256sum"]:
                sys.exit(
                    f"{rel}: {url} has SHA-256 {digest}, DEPS says {obj['sha256sum']}"
                )
            kind = unpack(data, dest, Path(obj["object_name"]).name)
            print(f"{rel}: {obj['object_name']} ({len(data)} bytes, SHA-256 verified, {kind})")


if __name__ == "__main__":
    main()
