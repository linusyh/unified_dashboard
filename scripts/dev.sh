#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

trap 'kill 0' EXIT

(cd "${ROOT_DIR}/backend" && uv run uvicorn app.main:app --host 127.0.0.1 --port 8420 --reload --timeout-graceful-shutdown 2) &
(cd "${ROOT_DIR}/frontend" && npm run dev) &

wait
