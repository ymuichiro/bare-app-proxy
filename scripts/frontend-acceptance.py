#!/usr/bin/env python3
"""Verify the production build of the bundled Vite example."""

import argparse
from html.parser import HTMLParser
import json
from pathlib import Path, PurePosixPath
import re


PUBLIC_PREFIX = "/static/"
SOURCE_MAP = re.compile(rb"(?://|/\*)[#@]\s*sourceMappingURL\s*=")
PRIVATE_KEY = re.compile(rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")


class PageAssets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.styles = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and "src" in attrs:
            self.scripts.append(attrs["src"])
        if tag == "link" and "stylesheet" in (attrs.get("rel") or "").split():
            self.styles.append(attrs.get("href") or "")


def asset_url(root, value, extension):
    relative = PurePosixPath(value)
    if (
        relative.parts[:1] != ("assets",) or relative.as_posix() != value
        or any(part.startswith(".") for part in relative.parts)
        or any(character in value for character in "?#\\")
    ):
        raise ValueError("manifest contains a nonlocal asset path")
    if relative.suffix != extension:
        raise ValueError("manifest asset type differs from its entry")
    asset = root.joinpath(*relative.parts)
    if not asset.is_file():
        raise ValueError("manifest references a missing asset")
    if asset.stat().st_size == 0:
        raise ValueError("manifest references an empty asset")
    return PUBLIC_PREFIX + value


def inspect_build(root):
    if not root.is_dir() or root.is_symlink():
        raise ValueError("frontend build directory is missing")
    for entry in root.rglob("*"):
        if entry.is_symlink():
            raise ValueError("unexpected symlink in frontend build")
        lower_name = entry.name.lower()
        if lower_name in {".local", ".env"} or lower_name.startswith(".env."):
            raise ValueError("environment file in frontend build")
        if entry.suffix.lower() in {".map", ".pem", ".key", ".p12", ".pfx"}:
            raise ValueError("source map or key file in frontend build")
        if entry.is_file():
            contents = entry.read_bytes()
            if PRIVATE_KEY.search(contents):
                raise ValueError("private key header in frontend build")
            if entry.suffix.lower() in {".js", ".mjs", ".css"} and SOURCE_MAP.search(contents):
                raise ValueError("source map directive in frontend asset")

    manifest = json.loads((root / ".vite" / "manifest.json").read_text(encoding="utf-8"))
    entry = manifest["index.html"]
    if entry.get("isEntry") is not True:
        raise ValueError("index.html is not marked as a manifest entry")
    script = asset_url(root, entry["file"], ".js")
    styles = [asset_url(root, value, ".css") for value in entry.get("css", [])]
    if not styles:
        raise ValueError("manifest does not list a stylesheet")
    page = PageAssets()
    page.feed((root / "index.html").read_text(encoding="utf-8"))
    page.close()
    if page.scripts != [script] or sorted(page.styles) != sorted(styles):
        raise ValueError("HTML script or stylesheet references differ from the manifest")
    return 1 + len(styles)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="the generated Vite dist directory")
    args = parser.parse_args()
    try:
        count = inspect_build(args.directory)
    except (KeyError, AttributeError, TypeError, UnicodeError, json.JSONDecodeError):
        parser.exit(1, "Frontend build check failed: malformed HTML or manifest\n")
    except FileNotFoundError:
        parser.exit(1, "Frontend build check failed: HTML or manifest is missing\n")
    except OSError:
        parser.exit(1, "Frontend build check failed: an output file could not be read\n")
    except ValueError as error:
        parser.exit(1, f"Frontend build check failed: {error}\n")
    print(f"Frontend build: {count} HTML/manifest asset references verified")


if __name__ == "__main__":
    main()
