#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
cargo fmt --all -- --check
cargo test --locked
cargo clippy --locked --all-targets -- -D warnings
(cd examples/frontend && npm ci && npm test && npm run build)
python3 scripts/frontend-acceptance.py examples/frontend/dist
python3 -m unittest discover -s tests -p 'test_*.py' -v
