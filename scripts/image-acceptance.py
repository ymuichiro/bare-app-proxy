#!/usr/bin/env python3
"""Check a locally built distribution image and every layer it ships."""

import argparse
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile
from tempfile import TemporaryDirectory


LOCAL_DIRS = {".local", ".aws", ".azure"}
APP_BUILD_DIRS = {".git", "__pycache__", "dist", "node_modules", "target", "test-results"}
APP_LOCAL_SUFFIXES = {".key", ".pem", ".p12", ".pfx", ".pyc", ".sqlite", ".sqlite3", ".zip"}
CREDENTIAL_ENV = {
    "REDIS_URL", "REDIS_PASSWORD", "OIDC_CLIENT_SECRET", "SESSION_SIGNING_KEY",
    "REFRESH_ENCRYPTION_KEY", "CSRF_SECRET", "BACKEND_SERVICE_SECRET", "HOOK_SERVICE_SECRET",
    "AZURE_STORAGE_KEY", "AZURITE_ACCOUNTS", "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "MINIO_ROOT_PASSWORD",
}
CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?<![\w.-])(" + "|".join(sorted(CREDENTIAL_ENV)) + r""")=("[^"\r\n]*"|'[^'\r\n]*'|[^\s]+)"""
)
PRIVATE_KEY_HEADER = re.compile(
    rb"-----BEGIN (?:(?:[A-Z0-9]{1,32} ){0,4}PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----"
)
PRIVATE_KEY_LINE = re.compile(rb"(?m)^" + PRIVATE_KEY_HEADER.pattern + rb"\r?\n")
READ_SIZE = 64 * 1024


def open_member(archive, name):
    member = archive.getmember(name)
    if not member.isfile():
        raise ValueError("image metadata or layer is not a regular file")
    return archive.extractfile(member)


def forbidden_path(path):
    parts = path.parts
    if LOCAL_DIRS.intersection(parts) or any(
        part == ".env" or part.startswith(".env.") for part in parts
    ):
        return True
    if parts[:3] == ("run", "bap", "tls"):
        return True
    return parts[:1] == ("app",) and (
        bool(APP_BUILD_DIRS.intersection(parts)) or path.suffix.lower() in APP_LOCAL_SUFFIXES
    )


def has_private_key(source):
    tail = b""
    for chunk in iter(lambda: source.read(READ_SIZE), b""):
        sample = tail + chunk
        # A binary can contain the text of a PEM header as a constant.
        # Skip the artificial start of the retained suffix.
        if PRIVATE_KEY_LINE.search(sample, 1 if tail else 0):
            return True
        # The longest supported header fits in the retained suffix.
        tail = sample[-256:]
    return False


def inspect_image_metadata(config):
    if PRIVATE_KEY_HEADER.search(json.dumps(config).encode()):
        raise ValueError("private key header in image metadata")
    settings = config["config"]
    environment = settings.get("Env")
    if environment is None:
        environment = []
    if not isinstance(environment, list) or not all(
        isinstance(assignment, str) and "=" in assignment for assignment in environment
    ):
        raise ValueError("malformed image environment")
    for assignment in environment:
        name, _, value = assignment.partition("=")
        if name in CREDENTIAL_ENV and value:
            raise ValueError(f"embedded deployment credential in image environment ({name})")

    labels = settings.get("Labels")
    if labels is None:
        labels = {}
    if not isinstance(labels, dict) or not all(isinstance(value, str) for value in labels.values()):
        raise ValueError("malformed image labels")
    for name in sorted(CREDENTIAL_ENV.intersection(labels)):
        if labels[name]:
            raise ValueError(f"embedded deployment credential in image label ({name})")

    history = config.get("history", [])
    if not isinstance(history, list) or not all(
        isinstance(layer, dict) and isinstance(layer.get("created_by", ""), str) for layer in history
    ):
        raise ValueError("malformed image history")
    for layer in history:
        for match in CREDENTIAL_ASSIGNMENT.finditer(layer.get("created_by", "")):
            name, value = match.groups()
            if value not in ('""', "''"):
                raise ValueError(f"embedded deployment credential in image history ({name})")


def inspect_saved_image(path):
    """Inspect Docker save format without extracting paths onto the host."""
    with tarfile.open(path) as saved:
        with open_member(saved, "manifest.json") as file:
            manifest = json.load(file)
        if not isinstance(manifest, list) or len(manifest) != 1:
            raise ValueError("image archive must describe one image")
        image = manifest[0]
        with open_member(saved, image["Config"]) as file:
            inspect_image_metadata(json.load(file))

        layers = image["Layers"]
        if not isinstance(layers, list) or not all(isinstance(name, str) for name in layers):
            raise ValueError("malformed image layer list")
        if not layers:
            raise ValueError("image archive has no filesystem layers")
        for number, name in enumerate(layers, 1):
            with open_member(saved, name) as blob, tarfile.open(fileobj=blob, mode="r|*") as layer:
                for entry in layer:
                    path = PurePosixPath(entry.name)
                    if path.is_absolute() or ".." in path.parts:
                        raise ValueError(f"invalid filesystem path in layer {number}")
                    # A whiteout hides an entry at runtime. Its contents still ship in earlier layers.
                    if path.parts in {("usr", "bin", "pebble"), ("bin", "pebble")}:
                        raise ValueError(f"unused Pebble supervisor in layer {number}")
                    if not path.name.startswith(".wh.") and forbidden_path(path):
                        raise ValueError(f"local state or build output in layer {number}")
                    if entry.isfile():
                        with layer.extractfile(entry) as content:
                            if has_private_key(content):
                                raise ValueError(f"private key header in layer {number}")
        return len(layers)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", help="local single-platform distribution image tag or ID")
    args = parser.parse_args()
    try:
        with TemporaryDirectory(prefix="bap-image-") as directory:
            archive = Path(directory) / "image.tar"
            subprocess.run(["docker", "image", "save", "--output", archive, "--", args.image],
                           check=True, timeout=180)
            layers = inspect_saved_image(archive)
    except (KeyError, AttributeError, TypeError, UnicodeError, tarfile.TarError):
        parser.exit(1, "Distribution image check failed: malformed image archive\n")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Distribution image check failed: {error}\n")
    print(f"Distribution image {args.image}: image metadata and {layers} filesystem layers checked")


if __name__ == "__main__":
    main()
