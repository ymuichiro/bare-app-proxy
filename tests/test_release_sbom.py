import hashlib
import json
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch


script = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/release-sbom.py"))
distribution_sbom = script["distribution_sbom"]
frontend_sbom = script["frontend_sbom"]


class ReleaseSbomTest(unittest.TestCase):
    def setUp(self):
        self.commit = "1" * 40
        self.image_id = "sha256:" + "a" * 64
        self.image = {"Id": self.image_id, "Os": "linux", "Architecture": "arm64",
                      "Config": {"Labels": {script["REVISION_LABEL"]: self.commit}}}
        self.manifest = {"package": {"name": "fixture-proxy", "version": "1.2.3"}}
        self.lock = b'[[package]]\nname = "fixture-crate"\nversion = "0.2.0"\n'
        self.notices = [{"name": "fixture-crate", "version": "0.2.0", "license": "MIT OR Apache-2.0",
                         "files": {"LICENSE": "fixture"}}]
        self.os_release: bytes = b"ID=debian\n"
        self.packages = b"ii \tlibfixture\t1:2.0-1\tarm64\nrc \toldfixture\t1.0-1\tall\n"
        self.checksum = hashlib.sha256(self.lock).hexdigest()

    def inventory(self, image_id, platform):
        self.assertEqual((image_id, platform), (self.image_id, "linux/arm64"))
        return b"\0".join((self.os_release, f"{self.checksum}  {script['CARGO_LOCK']}\n".encode(),
                          json.dumps(self.notices).encode(), self.packages))

    def make_sbom(self):
        return distribution_sbom(self.image, self.inventory, self.commit, self.manifest, self.lock)

    def test_image_components_are_bound_to_the_commit_and_image(self):
        sbom = self.make_sbom()
        self.assertEqual(sbom, self.make_sbom())
        self.assertEqual(sbom["metadata"]["component"]["name"], "fixture-proxy")
        properties = {item["name"]: item["value"] for item in sbom["metadata"]["properties"]}
        self.assertEqual(properties["bare-app-proxy:revision"], self.commit)
        self.assertEqual(properties["bare-app-proxy:image_id"], self.image_id)
        self.assertEqual(properties["bare-app-proxy:platform"], "linux/arm64")
        self.assertEqual(properties["bare-app-proxy:cargo_lock_sha256"], self.checksum)
        self.assertEqual([item["purl"] for item in sbom["components"]],
                         ["pkg:cargo/fixture-crate@0.2.0", "pkg:deb/debian/libfixture@1%3A2.0-1?arch=arm64"])
        self.assertEqual(sbom["components"][0]["licenses"], [{"expression": "MIT OR Apache-2.0"}])

    def test_ubuntu_packages_use_the_ubuntu_namespace(self) -> None:
        self.os_release = b"ID=ubuntu\n"
        sbom = self.make_sbom()
        self.assertEqual(sbom["components"][1]["purl"], "pkg:deb/ubuntu/libfixture@1%3A2.0-1?arch=arm64")
        properties = {item["name"]: item["value"] for item in sbom["metadata"]["properties"]}
        self.assertEqual(properties["bare-app-proxy:distribution"], "ubuntu")

    def test_unknown_distribution_is_rejected(self) -> None:
        self.os_release = b"ID=unknown\n"
        with self.assertRaisesRegex(ValueError, "unsupported distribution"):
            self.make_sbom()

    def test_legacy_cargo_license_uses_an_spdx_or_expression(self):
        self.notices[0]["license"] = "MIT / Apache-2.0"
        self.assertEqual(self.make_sbom()["components"][0]["licenses"], [{"expression": "MIT OR Apache-2.0"}])

    def test_another_build_revision_is_rejected_before_running_the_image(self):
        self.image["Config"]["Labels"][script["REVISION_LABEL"]] = "2" * 40
        with self.assertRaisesRegex(ValueError, "revision label"):
            distribution_sbom(self.image, self.fail, self.commit, self.manifest, self.lock)

    def test_different_embedded_lockfile_is_rejected(self):
        self.checksum = "3" * 64
        with self.assertRaisesRegex(ValueError, "Cargo.lock does not match"):
            self.make_sbom()

    def test_empty_duplicate_or_unlocked_rust_inventory_is_rejected(self):
        valid = self.notices[0]
        for cases in ([], [valid, valid], [valid | {"version": "0.3.0"}]):
            with self.subTest(notices=cases):
                self.notices = cases
                with self.assertRaisesRegex(ValueError, "Rust notice index"):
                    self.make_sbom()

    def test_debian_inventory_requires_installed_unique_packages(self):
        for packages in (b"rc \tlibfixture\t1.0-1\tall\n", self.packages * 2):
            with self.subTest(packages=packages):
                self.packages = packages
                with self.assertRaisesRegex(ValueError, "deb package inventory"):
                    self.make_sbom()

    def test_frontend_sbom_reads_only_the_requested_revision(self):
        committed = {"package.json": b'{"name":"demo"}', "package-lock.json": b'{"name":"demo","lockfileVersion":3}'}

        def git_show(commit, path):
            self.assertEqual(commit, self.commit)
            self.assertEqual(Path(path).parent.as_posix(), "examples/frontend")
            return committed[Path(path).name]

        def npm(command, *, cwd, timeout):
            self.assertEqual(command[:3], ["npm", "sbom", "--offline"])
            self.assertIn("--package-lock-only", command)
            self.assertEqual({path.name: path.read_bytes() for path in cwd.iterdir()}, committed)
            return b'{"bomFormat":"CycloneDX","metadata":{},"components":[{"name":"fixture"}]}'

        with patch.dict(frontend_sbom.__globals__, {"git_show": git_show}), \
             patch.object(script["subprocess"], "check_output", side_effect=npm):
            sbom = frontend_sbom(self.commit)
        properties = {item["name"]: item["value"] for item in sbom["metadata"]["properties"]}
        self.assertEqual(properties["bare-app-proxy:revision"], self.commit)
        self.assertEqual(properties["bare-app-proxy:npm_lock_sha256"],
                         hashlib.sha256(committed["package-lock.json"]).hexdigest())
