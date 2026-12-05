# Repository Agent Instructions

This file defines shared project conventions for all AI coding agents working in this repository (Antigravity, Claude Code, Codex, and future harnesses).

## Project Overview

Personal CachyOS management dashboard (`backend/`: Python 3.13 + FastAPI + `uv`; `frontend/`: React 19 + TypeScript + Vite + Tailwind CSS v4 + `xterm.js`), accessed privately over Tailscale.

## Git Branching & Release Conventions

Follow these branch naming conventions strictly:

- **Mainline**: `master`
- **Release staging**: `staging/v<version>` (e.g., `staging/v0.3.10`) — integration/deploy branch where feature work is rebased, merged, and tested live before merging into `master`
- **Release UI refinements**: `staging/v<version>_ui_refinement` (e.g., `staging/v0.3.10_ui_refinement`) — holds small iterative UI refinement commits for a staging release; squashed into `staging/v<version>` at release time before merging into `master`
- **Long-term feature building**: `trunk/<feature_name>` (e.g., `trunk/unified-chat`, `trunk/shared-brain`)
- **Short-term fixes / patches**: `tmp/<name>` (e.g., `tmp/docker-log-fix`)
- **Gradual feature merges**: `merge/<src_branch>/<target_branch>`
- **Releases**: Mark with Git tags (e.g., `v0.3.9`, `v0.3.10`, `v1.0.0`)

Do not commit directly to `master` for feature work or patches; develop on the appropriate branch above and merge into `master`.

## Architecture & Security Rules

- **Loopback-only binding**: Keep backend (`127.0.0.1:8420`) and Vite dev (`127.0.0.1:5173`) bound to `127.0.0.1`; publish privately via `tailscale serve`.
- **Delegated authentication**: Never store raw subscription passwords or scrape vendor auth tokens. Delegate login to each harness's native CLI/OAuth flow.
- **Pluggable harnesses**: Extend `HarnessAdapter` in `backend/app/services/harness_svc.py` for new AI agent providers.
- **UI Review Comments**: Comment sets are stored as JSON files under `.comments/<set_name>.json` (active set tracked in `.comments/_state.json`, exposed via `GET /api/comments/active`). When replying to UI comments as an agent, post via `POST /api/comments/sets/<set_name>/items/<comment_id>/replies` with `author_type: "agent"` and `author: "Gemini 4 Neon Agent (<Name>)"` (or your harness/model name).

## Build & Verification Commands

```bash
# Backend tests
cd backend && uv run pytest -v

# Frontend type-check & production build
cd frontend && npm run build

# Dev mode (hot reload) / Production single-port server
./scripts/dev.sh
./scripts/start.sh
```
