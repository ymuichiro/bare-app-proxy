#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
provider="${1:-azure}"
case "$provider" in azure|s3) ;; *) echo 'Usage: scripts/demo.sh [azure|s3]' >&2; exit 2;; esac
exec python3 scripts/setup.py --start "$provider"
