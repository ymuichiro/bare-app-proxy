"""Package the checked BareAppProxy release files with portable tar metadata."""

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tarfile
from tempfile import TemporaryDirectory
from typing import BinaryIO
from zipfile import BadZipFile, ZipFile


ARCHITECTURES = ("amd64", "arm64")
CHECKSUMS = "SHA256SUMS"
METADATA = "release.json"


class CheckedInput:
    def __init__(self, stream: BinaryIO) -> None:
        self.stream = stream
        self.digest = hashlib.sha256()

    def read(self, size: int) -> bytes:
        data = self.stream.read(size)
        self.digest.update(data)
        return data


def package_release(directory: Path, output: Path, version: str, revision: str) -> None:
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("expected a numeric release version")
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("expected a full lowercase Git revision")

    source = f"bare-app-proxy-{version}-source.zip"
    filenames = {source, METADATA} | {
        f"bare-app-proxy-linux-{arch}.{suffix}"
        for arch in ARCHITECTURES for suffix in ("cdx.json", "oci.tar")
    }
    entries = filenames | {CHECKSUMS}
    if {path.name for path in directory.iterdir()} != entries or any(
        not stat.S_ISREG((directory / name).lstat().st_mode) for name in entries
    ):
        raise ValueError("staging directory must contain only the expected regular release files")

    checksums = {}
    checksum_content = (directory / CHECKSUMS).read_bytes()
    for line in checksum_content.decode("ascii").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
        if not match or match[2] not in filenames or match[2] in checksums:
            raise ValueError("unexpected or duplicate checksum entry")
        checksums[match[2]] = match[1]
    if checksums.keys() != filenames:
        raise ValueError("checksum list does not cover the release files")
    checksums[CHECKSUMS] = hashlib.sha256(checksum_content).hexdigest()

    meta_bytes = (directory / METADATA).read_bytes()
    metadata = json.loads(meta_bytes)
    if hashlib.sha256(meta_bytes).hexdigest() != checksums[METADATA]:
        raise ValueError("checksum mismatch for release metadata")
    if (metadata["name"], metadata["version"], metadata["revision"]) != (
        "BareAppProxy", version, revision,
    ):
        raise ValueError("release metadata does not match the requested version and revision")
    if metadata["source"] != {"file": source, "sha256": checksums[source]}:
        raise ValueError("release metadata does not match the source checksum")
    if set(metadata["images"]) != set(ARCHITECTURES):
        raise ValueError("release metadata does not cover both architectures")
    for arch in ARCHITECTURES:
        image = metadata["images"][arch]
        container = f"bare-app-proxy-linux-{arch}.oci.tar"
        sbom = f"bare-app-proxy-linux-{arch}.cdx.json"
        if (image["file"], image["sha256"], image["sbom"], image["sbomSha256"]) != (
            container, checksums[container], sbom, checksums[sbom],
        ):
            raise ValueError(f"release metadata does not match the {arch} checksums")
    with ZipFile(directory / source) as archive:
        if archive.comment != revision.encode("ascii"):
            raise ValueError("source ZIP does not match the requested Git revision")

    with TemporaryDirectory(prefix=".release-archive-", dir=output.parent) as temporary:
        candidate = Path(temporary) / "archive.tar.gz"
        with candidate.open("wb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w|", format=tarfile.USTAR_FORMAT) as archive:
                for name in sorted(entries):
                    with (directory / name).open("rb") as stream:
                        entry = tarfile.TarInfo(name)
                        entry.size = os.fstat(stream.fileno()).st_size
                        entry.mode = 0o644
                        checked = CheckedInput(stream)
                        archive.addfile(entry, checked)
                        if checked.digest.hexdigest() != checksums[name]:
                            raise ValueError(f"checksum mismatch for {name}")
        os.link(candidate, output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="directory containing the seven release files")
    parser.add_argument("--output", required=True, type=Path, help="new .tar.gz file outside the staging directory")
    parser.add_argument("--version", required=True, help="numeric release version")
    parser.add_argument("--revision", required=True, help="full Git commit for the release")
    args = parser.parse_args()
    try:
        package_release(args.directory, args.output, args.version, args.revision)
    except (OSError, KeyError, TypeError, ValueError, BadZipFile, tarfile.TarError) as error:
        parser.exit(1, f"Release packaging failed: {error}\n")


if __name__ == "__main__":
    main()
