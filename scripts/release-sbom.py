#!/usr/bin/env python3
"""Generate a CycloneDX inventory for a local distribution image or the locked demo frontend."""

import argparse
from collections.abc import Iterator
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import tomllib
from urllib.parse import quote


ROOT = Path(__file__).resolve().parents[1]
REVISION_LABEL = "org.opencontainers.image.revision"
CARGO_LOCK = "/app/build/Cargo.lock"
NOTICE_INDEX = "/app/build/licenses/rust/index.json"
IMAGE_INVENTORY = f"""grep -Ex 'ID=(debian|ubuntu)' /etc/os-release
printf '\\000'
sha256sum {CARGO_LOCK}
printf '\\000'
cat {NOTICE_INDEX}
printf '\\000'
dpkg-query -W -f='${{db:Status-Abbrev}}\\t${{Package}}\\t${{Version}}\\t${{Architecture}}\\n'
"""


def sha256(content):
    return hashlib.sha256(content).hexdigest()


def properties(**values):
    return [{"name": f"bare-app-proxy:{key}", "value": value} for key, value in values.items()]


def cargo_components(lock, notice_index):
    locked = {(pkg["name"], pkg["version"]): pkg for pkg in lock["package"]}
    seen = set()
    for notice in notice_index:
        name, version = notice["name"], notice["version"]
        key = (name, version)
        if key not in locked or key in seen or not notice["files"]:
            raise ValueError("Rust notice index does not match the locked dependencies")
        seen.add(key)
        component = {
            "type": "library", "name": name, "version": version,
            "purl": f"pkg:cargo/{quote(name, safe='')}@{quote(version, safe='')}",
        }
        if notice["license"]:
            expression = re.sub(r"\s*/\s*", " OR ", notice["license"])
            component["licenses"] = [{"expression": expression}]
        if not locked[key].get("source"):
            component["properties"] = properties(source="vendored")
        yield component
    if not seen:
        raise ValueError("Rust notice index is empty")


def deb_components(inventory: str, distribution: str) -> Iterator[dict[str, str]]:
    seen = set()
    for line in inventory.splitlines():
        status, name, version, arch = line.split("\t")
        if status[1:] != "i ":
            continue
        key = (name, arch)
        if key in seen or not name or not version or not arch:
            raise ValueError("invalid installed deb package inventory")
        seen.add(key)
        yield {
            "type": "library", "name": name, "version": version,
            "purl": f"pkg:deb/{distribution}/{quote(name, safe='')}@{quote(version, safe='')}?arch={quote(arch, safe='')}",
        }
    if not seen:
        raise ValueError("deb package inventory is empty")


def distribution_sbom(image, inventory, commit, manifest, cargo_lock):
    image_id = image["Id"]
    platform = "/".join((image["Os"], image["Architecture"]))
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) or image["Os"] != "linux":
        raise ValueError("expected a locally built single-platform Linux image")
    if (image["Config"].get("Labels") or {}).get(REVISION_LABEL) != commit:
        raise ValueError("image revision label does not match the requested commit")
    os_release, checksum, notice_data, packages = inventory(image_id, platform).split(b"\0")
    distribution: str = os_release.decode().strip().removeprefix("ID=")
    if distribution not in {"debian", "ubuntu"}:
        raise ValueError("unsupported distribution for deb package inventory")
    lock_hash = sha256(cargo_lock)
    if checksum.decode().split() != [lock_hash, CARGO_LOCK]:
        raise ValueError("image Cargo.lock does not match the requested commit")
    rust = list(cargo_components(tomllib.loads(cargo_lock.decode()), json.loads(notice_data)))
    packages_sbom = list(deb_components(packages.decode(), distribution))
    return {
        "$schema": "http://cyclonedx.org/schema/bom-1.6.schema.json",
        "bomFormat": "CycloneDX", "specVersion": "1.6", "version": 1,
        "metadata": {
            "component": {"type": "container", "name": manifest["package"]["name"],
                          "version": manifest["package"]["version"]},
            "properties": properties(revision=commit, image_id=image_id, platform=platform, distribution=distribution,
                                     cargo_lock_sha256=lock_hash, notice_index_sha256=sha256(notice_data)),
        },
        "components": sorted(rust + packages_sbom, key=lambda component: component["purl"]),
    }


def image_inventory(image_id, platform):
    return subprocess.check_output([
        "docker", "run", "--rm", "--pull", "never", "--network", "none", "--read-only",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--platform", platform,
        "--entrypoint", "/bin/sh", image_id, "-ec", IMAGE_INVENTORY,
    ], timeout=90)


def git_show(commit, path):
    return subprocess.check_output(["git", "show", f"{commit}:{path}"], cwd=ROOT, timeout=15)


def frontend_sbom(commit):
    with tempfile.TemporaryDirectory(prefix="bap-frontend-sbom-") as directory:
        root = Path(directory)
        for name in ("package.json", "package-lock.json"):
            (root / name).write_bytes(git_show(commit, f"examples/frontend/{name}"))
        lock_hash = sha256((root / "package-lock.json").read_bytes())
        data = json.loads(subprocess.check_output([
            "npm", "sbom", "--offline", "--package-lock-only", "--sbom-format", "cyclonedx",
            "--sbom-type", "application", "--include=dev", "--include=optional", "--include=peer",
        ], cwd=root, timeout=90))
    if data.get("bomFormat") != "CycloneDX" or not data.get("components"):
        raise ValueError("npm did not produce a CycloneDX dependency inventory")
    data["metadata"].setdefault("properties", []).extend(
        properties(revision=commit, npm_lock_sha256=lock_hash)
    )
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", default="HEAD", help="source revision to identify in the inventory")
    parser.add_argument("--check", action="store_true", help="print a summary instead of the SBOM JSON")
    modes = parser.add_subparsers(dest="artifact", required=True)
    image = modes.add_parser("image", help="inventory a locally built distribution image")
    image.add_argument("image", help="distribution image tag or ID")
    modes.add_parser("frontend", help="inventory the committed demo frontend lockfile")
    args = parser.parse_args()
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "--verify", "--end-of-options", f"{args.revision}^{{commit}}"],
            cwd=ROOT, text=True, timeout=15,
        ).strip()
        if args.artifact == "image":
            [image_data] = json.loads(subprocess.check_output(
                ["docker", "image", "inspect", "--", args.image], timeout=30,
            ))
            manifest = tomllib.loads(git_show(commit, "Cargo.toml").decode())
            data = distribution_sbom(
                image_data, image_inventory, commit, manifest, git_show(commit, "Cargo.lock"),
            )
        else:
            data = frontend_sbom(commit)
    except (KeyError, TypeError, AttributeError, UnicodeError, json.JSONDecodeError):
        parser.exit(1, "SBOM generation failed: malformed inventory data\n")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"SBOM generation failed: {error}\n")
    if args.check:
        print(f"{args.artifact} SBOM for {commit}: {len(data['components'])} components listed")
    else:
        print(json.dumps(data, indent=2))


if __name__ == "__main__":
    main()
