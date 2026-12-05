#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
cargo generate-lockfile
(cd examples/frontend && npm install --package-lock-only --ignore-scripts)
echo 'Review and commit Cargo.lock and examples/frontend/package-lock.json before publishing.'
