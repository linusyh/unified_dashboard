# Agent Ops Dashboard (Phase 1)

Personal CachyOS control plane for **System Telemetry**, **Docker Containers**, **Multi-Subscription AI Harness Auth** (`Antigravity`, `Claude Code`, `Codex`), and **Persistent Web Terminals** (`xterm.js` + `tmux`), built to run privately on `127.0.0.1` and publish over **Tailscale**.

## Platforms

- **Linux** (developed on CachyOS): supported.
- **macOS: experimental.** The backend test suite passes on an Apple Silicon Mac, but real agent
  sessions have not been tested there. Not available on macOS: temperatures, GPU power and the
  Desktop tab (GNOME only).

## Quick Start

### 1. Run Production Server (Single Port)
```bash
chmod +x scripts/start.sh scripts/dev.sh
./scripts/start.sh
```
Open: `http://127.0.0.1:8420`

### 2. Run Dev Mode (Hot Reload)
```bash
./scripts/dev.sh
```
- Frontend dev server: `http://127.0.0.1:5173` (proxies `/api` and `/ws` to `8420`)
- Backend API: `http://127.0.0.1:8420`

### 3. Publish Privately Over Tailscale
Bind strictly to loopback (`127.0.0.1`) and expose via Tailscale HTTPS with zero public ports:

```bash
# Ensure tailscaled is running
sudo systemctl enable --now tailscaled

# Serve the local dashboard over your tailnet with automatic HTTPS
tailscale serve --bg http://127.0.0.1:8420

# Check published URL
tailscale serve status
```

To stop publishing later:
```bash
tailscale serve --https=443 off
```

### Remote Desktop

Open **Desktop → Open Desktop** in the dashboard to start a separate GNOME session. Sign in to Guacamole with your gateway account, then use your Linux account at the GNOME login screen.

The gateway runs from [scripts/desktop/compose.yaml](scripts/desktop/compose.yaml) and reads its user mapping from `~/.config/agent-ops/desktop/`. On this host, the generated gateway password is in that directory's `gateway-password` file. Tailscale Serve routes `/guacamole/` to the loopback gateway. The GNOME Remote Desktop systemd service uses a loopback-only IP allow list.

On a fresh installation, run `bash scripts/desktop/build-guacd.sh` before `docker compose -f scripts/desktop/compose.yaml up -d`. The local image backports Apache's RDP Wave2 audio support so GNOME can send sound to the browser.

## Architecture
- **Backend (`/backend`)**: Python 3.13 + FastAPI + WebSockets (`psutil`, `nvidia-smi`, `docker-py`, pluggable Harness Adapters, Linux PTY + `tmux` bridge).
- **Frontend (`/frontend`)**: React 19 + TypeScript + Vite + Tailwind CSS v4 + `@xterm/xterm` (desktop-first multi-pane layout, mobile-capable drawer + touch terminal modifiers).

## Roadmap
- **Phase 1 (Implemented)**: Host & GPU Telemetry, Docker Ops & Live Logs, Harness Auth & Accounts Panel, Persistent `xterm.js` + `tmux` Web Terminal.
- **Phase 2 (Next)**: Unified Structured Chat UI across Antigravity, Claude Code, and Codex with one-click Chat ↔ Terminal toggle.
- **Phase 3 (Planned)**: Shared Brain — Canonical Context Store, Drag-and-Drop Handoff Briefs, Common Memory & Skills Editors, and Local Context MCP Server.
