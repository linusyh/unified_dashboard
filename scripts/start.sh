#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${DASHBOARD_HOST:-127.0.0.1}"
PORT="${DASHBOARD_PORT:-8420}"

echo "Starting Agent Ops Dashboard on http://${HOST}:${PORT}"
cd "${ROOT_DIR}/backend"
exec uv run uvicorn app.main:app --host "${HOST}" --port "${PORT}"
