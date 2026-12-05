import hashlib
import json
import runpy
import tempfile
import unittest
from pathlib import Path


collect = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/collect-rust-notices.py"))["collect"]


class RustNoticesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.packages = []
        self.nodes = []

    def package(self, name, dependencies=(), license_file=None):
        source = self.root / name
        source.mkdir()
        self.packages.append({
            "id": name, "name": name, "version": "1.0.0", "license": "MIT",
            "license_file": license_file, "manifest_path": str(source / "Cargo.toml"),
        })
        self.nodes.append({
            "id": name, "deps": [
                {"pkg": dependency, "dep_kinds": [{"kind": kind}]} for dependency, kind in dependencies
            ],
        })
        return source

    def generate(self):
        metadata = {"packages": self.packages, "resolve": {"root": "proxy", "nodes": self.nodes}}
        output = self.root / "output"
        collect(metadata, self.root / "overrides", output)
        return output

    def test_collects_transitive_and_build_notices_with_original_bytes(self):
        self.package("proxy", [("runtime", None), ("generator", "build"), ("tests", "dev")])
        runtime = self.package("runtime", [("shared", None)], "TERMS.txt")
        source_files = {"TERMS.txt": b"License\r\n", "NOTICE": b"Copyright\n", "vendor/COPYING": b"Bundled\n"}
        for relative, contents in source_files.items():
            path = runtime / relative
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(contents)
        for name in ("generator", "shared"):
            (self.package(name) / "LICENSE").write_bytes(b"License\n")
        self.package("tests")

        output = self.generate()

        index = json.loads((output / "index.json").read_text())
        self.assertEqual([entry["name"] for entry in index], ["generator", "runtime", "shared"])
        for relative, contents in source_files.items():
            self.assertEqual((output / "runtime-1.0.0" / relative).read_bytes(), contents)
            self.assertEqual(index[1]["files"][relative], hashlib.sha256(contents).hexdigest())

    def test_missing_license_requires_an_override_for_the_locked_version(self):
        self.package("proxy", [("dependency", None)])
        source = self.package("dependency")
        (source / "fixtures").mkdir()
        (source / "fixtures/LICENSE").write_bytes(b"Fixture license\n")
        override = self.root / "overrides" / "dependency-1.0.0" / "LICENSE"
        override.parent.mkdir(parents=True)
        override.write_bytes(b"Verified upstream\n")

        output = self.generate()

        self.assertEqual((output / "dependency-1.0.0/LICENSE").read_bytes(), b"Verified upstream\n")

    def test_notice_alone_does_not_satisfy_license_requirement(self):
        self.package("proxy", [("dependency", None)])
        (self.package("dependency") / "NOTICE").write_bytes(b"Copyright\n")

        with self.assertRaisesRegex(ValueError, "No license text for dependency-1.0.0"):
            self.generate()
