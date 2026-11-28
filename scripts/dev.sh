#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKEND_PORT="${DASHBOARD_PORT:-8420}"

# If default port is occupied by a stray FD, fall back cleanly to 8421 without disrupting running tmux sessions
if ss -tln 2>/dev/null | grep -q ":${BACKEND_PORT} "; then
  BACKEND_PORT="8421"
fi

trap 'kill 0' EXIT

(cd "${ROOT_DIR}/backend" && uv run uvicorn app.main:app --host 127.0.0.1 --port "${BACKEND_PORT}" --loop asyncio --reload --reload-dir app --timeout-graceful-shutdown 2) &
(cd "${ROOT_DIR}/frontend" && VITE_BACKEND_PORT="${BACKEND_PORT}" npm run dev) &

wait
