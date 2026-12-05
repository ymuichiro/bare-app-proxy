#!/usr/bin/env bash
set -euo pipefail

if [[ ${1:-} == --help || $# -gt 1 ]]; then
  echo 'Usage: bash scripts/rust-audit.sh [path/to/Cargo.lock]'
  if (( $# > 1 )); then exit 2; fi
  exit 0
fi

repo=$(cd -- "$(dirname -- "$0")/.." && pwd)
lockfile=${1:-"$repo/Cargo.lock"}
if [[ ! -f $lockfile || ! -r $lockfile ]]; then
  echo 'Rust dependency audit requires a readable, existing lockfile.' >&2
  exit 2
fi

case "$(uname -s):$(uname -m)" in
  Linux:x86_64)
    target=x86_64-unknown-linux-gnu
    checksum=b77993532b253fcbf550996d7716465ec3d734d4e74e7f87bfb65a19add0fb59 ;;
  Linux:aarch64)
    target=aarch64-unknown-linux-gnu
    checksum=00eff3158429b9629abe8748e971f29f99ee53d4cff54a25072cbb15167bdda8 ;;
  Darwin:arm64)
    target=aarch64-apple-darwin
    checksum=84101204e5b8013c9a8d7251766aebdef3e7fa1a3ef040cde44d65b48b8c4056 ;;
  Darwin:x86_64)
    target=x86_64-apple-darwin
    checksum=845ec02452dd233c292be887700ac99a38a697299423081ee0d8ea1a0c961464 ;;
  *) echo 'Rust dependency audit supports Linux and macOS on ARM64 and AMD64.' >&2; exit 2 ;;
esac

sha256() {
  openssl dgst -sha256 -r "$1" | cut -d ' ' -f 1
}

audit_dir=$(mktemp -d)
trap 'rm -rf -- "$audit_dir"' EXIT
cp -- "$lockfile" "$audit_dir/Cargo.lock"
cd -- "$audit_dir"

version=0.23.0
release="cargo-audit-$target-v$version"
archive="$release.tgz"
curl --disable --fail --silent --show-error --location --retry 3 --max-time 90 \
  --output "$archive" "https://github.com/RustSec/rustsec/releases/download/cargo-audit/v$version/$archive"
archive_checksum=$(sha256 "$archive")
if [[ $archive_checksum != "$checksum" ]]; then
  echo 'Rust dependency audit stopped because the cargo-audit archive checksum did not match.' >&2
  exit 2
fi
tar -xzf "$archive" --no-same-owner --strip-components=1 "$release/cargo-audit"

lockfile_checksum=$(sha256 Cargo.lock)
printf 'cargo-audit %s\nLockfile SHA-256 %s\n' "$version" "$lockfile_checksum"

# Use cargo-audit defaults regardless of workstation-level audit settings.
mkdir .cargo
touch .cargo/audit.toml
audit_exit=0
./cargo-audit audit --file Cargo.lock --db "$audit_dir/advisory-db" || audit_exit=$?
if advisory_commit=$(git --git-dir=advisory-db/.git rev-parse --verify HEAD 2>/dev/null); then
  printf 'RustSec advisory DB commit %s\n' "$advisory_commit"
else
  echo 'Rust dependency audit could not identify the advisory database revision.' >&2
  exit 2
fi
exit "$audit_exit"
