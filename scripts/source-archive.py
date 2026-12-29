#!/usr/bin/env python3
"""Build and inspect a source ZIP from a Git commit."""

import argparse
import hashlib
from io import BytesIO
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
PREFIX = "bare-app-proxy/"
MANIFEST = "MANIFEST.sha256"
REQUIRED_FILES = {
    "Cargo.lock", "Cargo.toml", "Dockerfile", "LICENSE", "LICENSE-NOTICE.md", "README.md", "SECURITY.md",
    "compose.yaml", "config/production.example.toml", "examples/frontend/package-lock.json",
    "rust-toolchain.toml", "src/main.rs",
    "public/vendor/notelligent-ui/notelligent-ui.css",
    "vendor/notelligent-ui/README.md", "vendor/notelligent-ui/SHA256SUMS",
    "vendor/notelligent-ui/notelligent-ui.mjs", "vendor/notelligent-ui/notelligent-ui.d.mts",
    "vendor/h2/LICENSE", "vendor/openidconnect/LICENSE",
    "vendor/pingora-core/LICENSE", "vendor/pingora-proxy/LICENSE",
}
LOCAL_PATHS = {".git", ".local", ".aws", ".azure", "__pycache__", "dist", "node_modules", "target", "test-results"}
LOCAL_SUFFIXES = {".key", ".pem", ".p12", ".pfx", ".pyc", ".sqlite", ".sqlite3", ".zip"}
PRIVATE_KEY_HEADER = re.compile(rb"(?m)^-----BEGIN (?:(?:[A-Z0-9]+ )*PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----\r?$")


def build_archive(root, revision):
    commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"],
        cwd=root, text=True, timeout=10,
    ).strip()
    data = BytesIO(subprocess.check_output(
        ["git", "archive", "--format=zip", f"--prefix={PREFIX}", commit],
        cwd=root, env=os.environ | {"TZ": "UTC"}, timeout=30,
    ))
    files = {}
    with ZipFile(data, "a") as archive:
        for entry in archive.infolist():
            path = PurePosixPath(entry.filename).relative_to(PREFIX)
            if LOCAL_PATHS.intersection(path.parts) or any(
                part == ".env" or part.startswith(".env.") for part in path.parts
            ):
                raise ValueError(f"local state or build output in source archive {str(path)!r}")
            if entry.is_dir():
                continue
            name = path.as_posix()
            if name == MANIFEST or any(character in name for character in "\n\r\\"):
                raise ValueError(f"unexpected manifest path {name!r}")
            if stat.S_ISLNK(entry.external_attr >> 16) or path.suffix.lower() in LOCAL_SUFFIXES:
                raise ValueError(f"unexpected file type in source archive {name!r}")
            content = archive.read(entry)
            if PRIVATE_KEY_HEADER.search(content):
                raise ValueError(f"private key header in source archive {name!r}")
            files[name] = hashlib.sha256(content).hexdigest()

        missing = sorted(REQUIRED_FILES.difference(files))
        if missing:
            raise ValueError(f"source archive is missing {', '.join(missing)}")
        contents = "".join(f"{digest}  {path}\n" for path, digest in sorted(files.items()))
        manifest = ZipInfo(PREFIX + MANIFEST, date_time=archive.getinfo(PREFIX).date_time)
        manifest.create_system = 3
        manifest.external_attr = (stat.S_IFREG | 0o644) << 16
        archive.writestr(manifest, contents, compress_type=ZIP_DEFLATED)
    return commit, data.getvalue(), len(files)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("revision", nargs="?", default="HEAD", help="commit or ref to archive")
    parser.add_argument("--output", type=Path, help="write the validated ZIP to a new file")
    args = parser.parse_args()
    try:
        commit, data, count = build_archive(ROOT, args.revision)
        if args.output:
            with args.output.open("xb") as output:
                output.write(data)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Source archive check failed: {error}\n")
    print(f"Source archive for {commit}: {count} files verified and listed in {MANIFEST}")
    print(f"ZIP SHA-256 {hashlib.sha256(data).hexdigest()}")


if __name__ == "__main__":
    main()
