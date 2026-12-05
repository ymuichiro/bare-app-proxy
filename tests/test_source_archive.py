import hashlib
from io import BytesIO
from pathlib import Path
import runpy
import subprocess
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile


archive_script = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/source-archive.py"))
build_archive = archive_script["build_archive"]
PREFIX = archive_script["PREFIX"]
MANIFEST = archive_script["MANIFEST"]


class SourceArchiveTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.git("init", "--quiet")
        for name in archive_script["REQUIRED_FILES"]:
            self.write(name, b"committed fixture\n")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Source Archive Test", "-c", "user.email=archive@example.invalid",
             "-c", "core.hooksPath=/dev/null", *args],
            cwd=self.root, text=True, timeout=10,
        ).strip()

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def commit(self):
        self.git("add", "--force", ".")
        self.git("commit", "--quiet", "-m", "Fixture commit")
        return self.git("rev-parse", "HEAD")

    def test_commit_archive_has_complete_manifest_and_ignores_working_files(self):
        expected_commit = self.commit()
        self.write("README.md", b"unsaved release draft\n")
        self.write(".local/demo.env", b"synthetic local configuration\n")
        self.write("target/generated", b"synthetic build output\n")
        commit, data, count = build_archive(self.root, "HEAD")
        self.assertEqual(commit, expected_commit)
        self.assertEqual(build_archive(self.root, expected_commit)[1], data)
        with ZipFile(BytesIO(data)) as archive:
            files = {item.filename.removeprefix(PREFIX) for item in archive.infolist() if not item.is_dir()}
            self.assertEqual(files, archive_script["REQUIRED_FILES"] | {MANIFEST})
            self.assertEqual(archive.read(PREFIX + "README.md"), b"committed fixture\n")
            manifest = archive.read(PREFIX + MANIFEST).decode().splitlines()
            self.assertEqual(count, len(manifest))
            self.assertEqual(
                {name: digest for digest, name in (line.split("  ", 1) for line in manifest)},
                {name: hashlib.sha256(archive.read(PREFIX + name)).hexdigest() for name in files - {MANIFEST}},
            )

    def test_tracked_local_state_is_rejected(self):
        for name in (".local/demo.env", ".aws/credentials", "workspace/.azure/azureProfile.json"):
            with self.subTest(name=name):
                self.write(name, b"synthetic local configuration\n")
                self.commit()
                with self.assertRaisesRegex(ValueError, "local state or build output"):
                    build_archive(self.root, "HEAD")
                (self.root / name).unlink()

    def test_private_key_marker_in_an_ordinary_file_is_rejected(self):
        for marker in (b"PRIVATE KEY", b"PGP PRIVATE KEY BLOCK"):
            with self.subTest(marker=marker):
                self.write("unexpected.txt", b"-----BEGIN " + marker + b"-----\nsynthetic marker\n")
                self.commit()
                with self.assertRaisesRegex(ValueError, "private key header"):
                    build_archive(self.root, "HEAD")

    def test_commit_without_the_lockfile_is_rejected(self):
        (self.root / "Cargo.lock").unlink()
        self.commit()
        with self.assertRaisesRegex(ValueError, "missing Cargo.lock"):
            build_archive(self.root, "HEAD")
