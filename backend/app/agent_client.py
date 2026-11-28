"""HTTP client used by `shared-brain` (and the MCP server) to talk to the running dashboard
backend for agent-to-agent messaging. Reading the brain works straight off SQLite, but sending
needs the backend, which owns the single live writer for every session."""

from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from app.config import settings

HARNESS_MARKERS = (
    ("claude", "claude"),
    ("codex", "codex"),
    ("opencode", "opencode"),
    ("antigravity", "antigravity"),
    ("agy", "antigravity"),
    ("language_server", "antigravity"),
    ("hermes", "hermes"),
)
# Process names (/proc/<pid>/comm) that identify a harness even when its argv does not: Hermes's
# launcher is `python3 -I -c <bootstrap>` renamed to `hermes` (its gateway daemon, which runs the
# agent's tools and MCP servers, too).
COMM_MARKERS = {"hermes": "hermes"}


class AgentApiError(RuntimeError):
    pass


def _health(url: str) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(f"{url}/api/health", timeout=2) as res:
            return json.loads(res.read().decode())
    except (OSError, ValueError):
        return None


def backend_url() -> str:
    """The backend that owns this CLI's data dir: $AOD_API_URL, else <data_dir>/run/backend.json,
    else the usual local ports - each checked against /api/health's data_dir."""
    explicit = os.environ.get("AOD_API_URL")
    if explicit:
        return explicit.rstrip("/")
    want = str(settings.data_dir)
    candidates: list[str] = []
    try:
        candidates.append(json.loads((settings.data_dir / "run" / "backend.json").read_text())["url"])
    except (OSError, ValueError, KeyError):
        pass
    candidates += [f"http://127.0.0.1:{p}" for p in (settings.port, 8420, 8421)]
    seen: set[str] = set()
    for url in candidates:
        if url in seen:
            continue
        seen.add(url)
        info = _health(url)
        if info and info.get("app") == settings.app_name and info.get("data_dir", want) == want:
            return url
    raise AgentApiError(
        "Could not reach the Agent Ops Dashboard backend (is it running?). Set AOD_API_URL to override."
    )


def request(method: str, path: str, body: dict[str, Any] | None = None, timeout: float = 30) -> dict[str, Any]:
    url = backend_url() + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode()).get("detail")
        except ValueError:
            detail = None
        raise AgentApiError(str(detail or f"HTTP {exc.code}")) from None
    except OSError as exc:
        raise AgentApiError(f"Backend request failed: {exc}") from None


# ----------------------------------------------------------------------------- sender identity


def _tmux_thread_tag() -> str | None:
    pane = os.environ.get("TMUX_PANE")
    if not pane or not os.environ.get("TMUX"):
        return None
    try:
        out = subprocess.run(
            ["tmux", "display-message", "-p", "-t", pane, "#{@aod_thread}"],
            capture_output=True, text=True, timeout=2,
        ).stdout.strip()  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    return out or None


def _harness_from_ancestry() -> tuple[str | None, int | None]:
    """(harness, pid of the harness process) from the nearest matching ancestor."""
    pid = os.getppid()
    for _ in range(25):
        if pid <= 1:
            return None, None
        proc = Path(f"/proc/{pid}")
        try:
            cmd = (proc / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").lower()
            stat = (proc / "stat").read_text()
        except OSError:
            return None, None
        argv0 = Path(cmd.split(" ", 1)[0]).name if cmd else ""
        head = " ".join([argv0, *cmd.split(" ")[1:2]])
        try:
            comm = (proc / "comm").read_text().strip()
        except OSError:
            comm = ""
        if comm in COMM_MARKERS:
            return COMM_MARKERS[comm], pid
        for marker, harness in HARNESS_MARKERS:
            if marker in argv0 or (argv0 in ("node", "bun", "python", "python3") and marker in head):
                return harness, pid
        pid = int(stat.rsplit(")", 1)[1].split()[1])
    return None, None


def _native_session_id(harness: str | None, harness_pid: int | None) -> str | None:
    """The calling agent's own provider session id, from what each CLI exposes to tools:
    Codex exports CODEX_THREAD_ID; Hermes binds HERMES_SESSION_ID into every tool subprocess (its
    terminal tool; MCP servers get a filtered env without it); Claude Code lists running TUIs in
    ~/.claude/sessions/<pid>.json (a plain registry; the *.key files next to it are never read)."""
    if harness == "codex":
        return os.environ.get("CODEX_THREAD_ID") or None
    if harness == "hermes":
        return os.environ.get("HERMES_SESSION_ID") or None
    if harness == "claude" and harness_pid:
        try:
            data = json.loads((Path.home() / ".claude" / "sessions" / f"{harness_pid}.json").read_text())
            return str(data.get("sessionId") or "") or None
        except (OSError, ValueError):
            return None
    return None


def sender_hints(explicit_thread: str | None = None) -> dict[str, Any]:
    """Who is calling: an explicit --from, $AOD_THREAD_ID (hosted TUIs), the tmux session tag,
    and otherwise the harness from our process ancestry + cwd so the backend can match the
    thread that is mid-turn right now."""
    harness, harness_pid = _harness_from_ancestry()
    if harness == "hermes" or os.environ.get("HERMES_SESSION_ID"):
        # Hermes runs tools and MCP servers in its gateway daemon, which serves every session and
        # inherited AOD_THREAD_ID / TMUX_PANE from whichever terminal happened to start it: only
        # HERMES_SESSION_ID (bound per tool call) identifies the calling session.
        thread = explicit_thread
    else:
        thread = explicit_thread or os.environ.get("AOD_THREAD_ID") or _tmux_thread_tag()
    # Sandboxed tool shells (Codex) may hide the parent processes; trust the CLI's own env marker.
    if harness is None and os.environ.get("CODEX_THREAD_ID"):
        harness = "codex"
    if harness is None and os.environ.get("HERMES_SESSION_ID"):
        harness = "hermes"
    harness = os.environ.get("AOD_HARNESS") or harness
    return {
        "from_thread_id": thread or None,
        "from_harness": harness,
        "from_session_id": None if thread else _native_session_id(harness, harness_pid),
        "from_cwd": os.getcwd(),
    }
