from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import tarfile
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile


package_release = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts/release-archive.py"),
)["package_release"]
REVISION = "a" * 40
VERSION = "0.1.0"
SOURCE = f"bare-app-proxy-{VERSION}-source.zip"


class ReleaseArchiveTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.staging = self.root / "staging"
        self.staging.mkdir()
        self.output = self.root / "release.tar.gz"
        self.make_staging()

    def make_staging(self, source_revision: str = REVISION) -> None:
        with ZipFile(self.staging / SOURCE, "w") as archive:
            archive.comment = source_revision.encode()
            archive.writestr("bare-app-proxy/LICENSE", "synthetic text")
        images = {}
        for arch in ("amd64", "arm64"):
            image = f"bare-app-proxy-linux-{arch}.oci.tar"
            sbom = f"bare-app-proxy-linux-{arch}.cdx.json"
            for name in (image, sbom):
                (self.staging / name).write_bytes(name.encode())
            images[arch] = {"file": image, "sha256": self.digest(image),
                            "sbom": sbom, "sbomSha256": self.digest(sbom)}
        (self.staging / "release.json").write_text(json.dumps({
            "name": "BareAppProxy", "version": VERSION, "revision": REVISION,
            "images": images, "source": {"file": SOURCE, "sha256": self.digest(SOURCE)},
        }))
        filenames = {entry.name for entry in self.staging.iterdir()} - {"SHA256SUMS"}
        (self.staging / "SHA256SUMS").write_text(
            "".join(f"{self.digest(name)}  {name}\n" for name in sorted(filenames)),
        )

    def digest(self, name: str) -> str:
        return sha256((self.staging / name).read_bytes()).hexdigest()

    def test_deterministic_headers_exact_payload_and_existing_output_preserved(self) -> None:
        package_release(self.staging, self.output, VERSION, REVISION)
        original = self.output.read_bytes()
        for path in self.staging.iterdir():
            os.utime(path, (1800000000, 1800000000))
            path.chmod(0o600)
        alternate = self.root / "other-name.tar.gz"
        package_release(self.staging, alternate, VERSION, REVISION)
        self.assertEqual(alternate.read_bytes(), original)
        with tarfile.open(self.output) as archive:
            self.assertEqual(archive.getnames(), sorted(path.name for path in self.staging.iterdir()))
            for entry in archive:
                self.assertEqual((entry.uid, entry.gid, entry.uname, entry.gname), (0, 0, "", ""))
                self.assertEqual((entry.mode, entry.mtime, entry.pax_headers), (0o644, 0, {}))
                with archive.extractfile(entry) as stream:
                    self.assertEqual(stream.read(), (self.staging / entry.name).read_bytes())
        with self.assertRaises(FileExistsError):
            package_release(self.staging, self.output, VERSION, REVISION)
        self.assertEqual(self.output.read_bytes(), original)

    def test_corrupt_payload_leaves_no_output(self) -> None:
        (self.staging / "bare-app-proxy-linux-arm64.oci.tar").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            package_release(self.staging, self.output, VERSION, REVISION)
        self.assertFalse(self.output.exists())
        self.assertEqual(set(self.root.iterdir()), {self.staging})

    def test_refuses_older_source_even_with_valid_checksums(self) -> None:
        self.make_staging(source_revision="b" * 40)
        with self.assertRaisesRegex(ValueError, "source ZIP does not match"):
            package_release(self.staging, self.output, VERSION, REVISION)
        self.assertFalse(self.output.exists())

    def test_refuses_extra_file_and_symlink(self) -> None:
        extra = self.staging / ".extra"
        extra.touch()
        with self.assertRaisesRegex(ValueError, "expected regular release files"):
            package_release(self.staging, self.output, VERSION, REVISION)
        extra.unlink()
        source = self.staging / SOURCE
        moved = self.root / SOURCE
        source.rename(moved)
        source.symlink_to(moved)
        with self.assertRaisesRegex(ValueError, "expected regular release files"):
            package_release(self.staging, self.output, VERSION, REVISION)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
