import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest


inspect_build = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts/frontend-acceptance.py")
)["inspect_build"]


class FrontendAcceptanceTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.script = "assets/index-Fixture.js"
        self.css = "assets/index-Fixture.css"
        self.entry = {"isEntry": True, "file": self.script, "css": [self.css]}
        self.write_manifest()
        self.write(self.script, b"export {};")
        self.write(self.css, b"body { color: black; }")
        self.write("index.html", (
            f'<script type="module" src="/static/{self.script}"></script>'
            f'<link rel="stylesheet" href="/static/{self.css}">'
        ).encode())

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def write_manifest(self):
        self.write(".vite/manifest.json", json.dumps({"index.html": self.entry}).encode())

    def test_script_and_stylesheet_match_the_built_html(self):
        self.assertEqual(inspect_build(self.root), 2)

    def test_stale_html_is_rejected(self):
        page = self.root / "index.html"
        page.write_text(page.read_text().replace(self.css, "assets/index-Stale.css"))
        with self.assertRaisesRegex(ValueError, "references differ from the manifest"):
            inspect_build(self.root)

    def test_missing_and_empty_assets_are_rejected(self):
        (self.root / self.script).unlink()
        with self.assertRaisesRegex(ValueError, "missing asset"):
            inspect_build(self.root)
        self.write(self.script, b"")
        with self.assertRaisesRegex(ValueError, "empty asset"):
            inspect_build(self.root)

    def test_manifest_requires_a_stylesheet(self):
        del self.entry["css"]
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, "does not list a stylesheet"):
            inspect_build(self.root)

    def test_nonlocal_and_wrong_type_manifest_paths_are_rejected(self):
        self.entry["file"] = "https://assets.example.invalid/index.js"
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, "nonlocal asset path"):
            inspect_build(self.root)
        self.entry["file"] = self.css
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, "asset type differs"):
            inspect_build(self.root)

    def test_build_only_and_sensitive_files_are_rejected(self):
        cases = {
            "assets/index.CSS.MAP": (b"{}", "source map or key file"),
            ".env.production": (b"SYNTHETIC_MARKER=not-a-real-secret", "environment file"),
            "assets/fixture.PEM": (b"synthetic fixture", "source map or key file"),
            "assets/fixture.txt": (b"-----BEGIN " + b"PRIVATE KEY-----", "private key header"),
        }
        for path, (contents, error) in cases.items():
            with self.subTest(path=path):
                self.write(path, contents)
                with self.assertRaisesRegex(ValueError, error):
                    inspect_build(self.root)
                (self.root / path).unlink()

    def test_inline_source_maps_are_rejected_in_js_and_css(self):
        for path, contents in (
            (self.script, b"//# sourceMappingURL=data:application/json;base64,e30="),
            (self.css, b"/*# sourceMappingURL=data:application/json;base64,e30= */"),
        ):
            with self.subTest(path=path):
                original = (self.root / path).read_bytes()
                self.write(path, contents)
                with self.assertRaisesRegex(ValueError, "source map directive"):
                    inspect_build(self.root)
                self.write(path, original)

    def test_symlink_is_rejected(self):
        (self.root / "assets" / "copy.js").symlink_to(self.root / self.script)
        with self.assertRaisesRegex(ValueError, "unexpected symlink"):
            inspect_build(self.root)
