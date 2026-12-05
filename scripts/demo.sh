#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
provider="${1:-azure}"
case "$provider" in azure|s3) ;; *) echo 'Usage: scripts/demo.sh [azure|s3]' >&2; exit 2;; esac
python3 scripts/setup.py
export STORAGE_PROVIDER="$provider"
docker compose --project-name "bap-$provider" --env-file .local/demo.env --profile "$provider" up --build -d --wait
echo "Open https://localhost:9443/app/ . Trust the generated local certificate for this test."
echo "The IdP on http://localhost:9000 is a test fixture, not a production identity service."
