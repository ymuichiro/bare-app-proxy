#!/usr/bin/env python3
"""Check source syntax and configuration references offline."""

import ast
from collections.abc import Iterator
import json
import os
from pathlib import Path
import subprocess
import tomllib

import yaml

ROOT = Path(__file__).resolve().parents[1]
CONFIG_NAMES = ("demo.azure.toml", "demo.s3.toml", "production.example.toml")
LOCAL_DIRECTORIES = {
    ".aws", ".azure", ".git", ".local", ".venv", "__pycache__", "dist",
    "node_modules", "results", "target", "test-results",
}


def source_paths(root: Path) -> Iterator[Path]:
    if (root / ".git").exists():
        paths = subprocess.check_output(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--deduplicate", "-z"],
            cwd=root, timeout=10,
        )
        for path in paths.split(b"\0"):
            if path:
                yield root / os.fsdecode(path)
        return

    # Source ZIPs contain a manifest of their tracked files and omit Git metadata.
    manifest = root / "MANIFEST.sha256"
    if manifest.is_file():
        for line in manifest.read_text(encoding="utf-8").splitlines():
            _, name = line.split("  ", 1)
            path = Path(name)
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("source manifest contains a path outside the archive")
            yield root / path
        return

    for directory, subdirectories, names in os.walk(root):
        subdirectories[:] = sorted(set(subdirectories) - LOCAL_DIRECTORIES)
        yield from (Path(directory) / name for name in sorted(names))


def main() -> None:
    counts = {"toml": 0, "python": 0, "json": 0, "shell": 0, "yaml": 0}
    for path in source_paths(ROOT):
        if path.is_symlink() or not path.is_file():
            continue
        if path.suffix == ".toml":
            tomllib.loads(path.read_text(encoding="utf-8"))
            counts["toml"] += 1
        elif path.suffix == ".py":
            ast.parse(path.read_bytes(), filename=str(path))
            counts["python"] += 1
        elif path.suffix == ".json":
            json.loads(path.read_bytes())
            counts["json"] += 1
        elif path.suffix in {".yml", ".yaml"}:
            yaml.safe_load(path.read_bytes())
            counts["yaml"] += 1
        elif path.suffix == ".sh":
            subprocess.run(["bash", "-n", path], check=True)
            counts["shell"] += 1

    for name in CONFIG_NAMES:
        config = tomllib.loads((ROOT / "config" / name).read_text(encoding="utf-8"))
        assert config["config_version"] == 1, name
        pool_ids = {pool["id"] for pool in config["pools"]}
        backend_ids = {backend["id"] for backend in config["backends"]}
        assert all(route["pool"] in pool_ids and route["backend"] in backend_ids for route in config["routes"]), name
        assert config["storage"]["provider"] in {"azure", "s3"}, name
        session = config["auth"]["session"]
        assert session["jwt_ttl_seconds"] <= session["idle_ttl_seconds"], name

    print(json.dumps({
        "passed": True, "syntax_checks": counts, "config_cross_references": len(CONFIG_NAMES),
    }, indent=2))


if __name__ == "__main__":
    main()
