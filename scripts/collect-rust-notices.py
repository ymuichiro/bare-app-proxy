"""Collect the published notices for a locked Cargo dependency graph."""

import argparse
import hashlib
import json
import re
import shutil
from pathlib import Path


LICENSE_NAME = re.compile(r"^(?:licen[cs]e|unlicense|copying)(?:[._-]|$)", re.I)
NOTICE_NAME = re.compile(r"^(?:copyright|notice|authors)(?:[._-]|$)", re.I)


def release_dependencies(metadata):
    resolution = metadata["resolve"]
    root = resolution["root"]
    nodes = {node["id"]: node for node in resolution["nodes"]}
    pending = [root]
    visited = set()
    while pending:
        package_id = pending.pop()
        if package_id in visited:
            continue
        visited.add(package_id)
        pending.extend(
            dependency["pkg"] for dependency in nodes[package_id]["deps"]
            if any(edge["kind"] in (None, "build") for edge in dependency["dep_kinds"])
        )
    visited.remove(root)
    return sorted(
        (package for package in metadata["packages"] if package["id"] in visited),
        key=lambda package: (package["name"], package["version"]),
    )


def collect(metadata, overrides, output):
    output.mkdir()
    entries = []
    for package in release_dependencies(metadata):
        key = f'{package["name"]}-{package["version"]}'
        source = Path(package["manifest_path"]).parent
        files = {}
        has_license = False
        for path in source.rglob("*"):
            if path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(source)
            if LICENSE_NAME.match(path.name) or any(part.casefold() == "licenses" for part in relative.parts[:-1]):
                has_license |= len(relative.parts) == 1 or relative.parts[0].casefold() == "licenses"
            elif not NOTICE_NAME.match(path.name):
                continue
            files[relative] = path
        if package["license_file"]:
            path = (source / package["license_file"]).resolve(strict=True)
            relative = path.relative_to(source.resolve())
            has_license = True
            files[relative] = path
        fallback = overrides / key / "LICENSE"
        if not has_license:
            if not fallback.is_file():
                raise ValueError(f"No license text for {key}")
            files[Path("LICENSE")] = fallback

        directory = output / key
        directory.mkdir()
        inventory = {}
        for relative, path in sorted(files.items()):
            target = directory / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            inventory[relative.as_posix()] = hashlib.sha256(target.read_bytes()).hexdigest()
        entries.append({
            "name": package["name"], "version": package["version"],
            "license": package["license"], "files": inventory,
        })
    (output / "index.json").write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")
    print(f"Collected notices for {len(entries)} Rust dependencies")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("metadata", type=Path)
    parser.add_argument("overrides", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    collect(json.loads(args.metadata.read_text(encoding="utf-8")), args.overrides, args.output)
