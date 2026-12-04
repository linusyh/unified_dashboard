"""OpenCode engine: the dashboard is one client of a live `opencode serve` HTTP server.

One server process (bound to 127.0.0.1 on an ephemeral port, guarded by a random basic-auth
password) serves every workspace: OpenCode scopes each request to a project instance via the
`directory` query parameter, so no per-workspace server is needed. The terminal TUI joins the
same server with `opencode attach <url> --session <id>`, which makes the server the single
writer for the session while both UIs watch it live.

The server is NOT a child of the dashboard backend: it runs as a transient systemd --user unit
(`aod-opencode-server-<data-dir hash>`), so backend reloads, crashes and restarts never touch
it, in-flight turns keep running and attached TUIs stay connected. The engine persists the
connection state in a 0600 file and only re-attaches on start; `shutdown()` disconnects and
`stop_server()` is the explicit admin action that stops it.

Endpoints used (from the server's OpenAPI doc at `GET /doc`, opencode 1.19):
    GET  /global/health                         liveness
    GET  /global/event                          SSE: every instance's bus events, wrapped as
                                                {"directory", "project", "payload": {type, properties}}
    POST /session?directory=                    create session
    GET  /session/{id}                          session info (incl. its own directory)
    GET  /session/status?directory=             {sessionID: {"type": "busy"|"idle"|"retry"}}
    POST /session/{id}/prompt_async?directory=  start a turn (204, returns immediately)
    POST /session/{id}/abort?directory=         interrupt
    GET  /session/{id}/message?directory=       full history ([{info, parts}])
    POST /permission/{requestID}/reply          {"reply": "once" | "always" | "reject"}
    GET  /experimental/session?roots=true       sessions across all projects (filter: directory)

Turn completion is the server's own `session.idle` (or `session.status` idle) event.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import sys
import socket
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx

from app import detached
from app.services import chat_images

from .base import EngineCapabilities, EngineSession, NativeSession, PermissionDecision, SessionEngine

log = logging.getLogger(__name__)

_AUTH_USER = "opencode"
_EDIT_PERMISSIONS = {"edit", "write", "patch", "multiedit"}
_REPLY_TO_DECISION = {"once": "allow_once", "always": "allow_always", "reject": "deny"}
_DECISION_TO_REPLY = {v: k for k, v in _REPLY_TO_DECISION.items()}


def _summarize(inp: Any) -> str:
    if isinstance(inp, str):
        return inp[:300]
    if isinstance(inp, dict):
        for key in ("command", "filePath", "file_path", "path", "pattern", "query", "url", "description"):
            if inp.get(key):
                return f"{key}: {str(inp[key])[:240]}"
        return json.dumps(inp)[:260]
    return str(inp)[:260]


def _split_model(model: str | None) -> dict[str, str] | None:
    if not model or "/" not in model:
        return None
    provider, _, model_id = model.partition("/")
    return {"providerID": provider, "modelID": model_id}


def _error_message(err: Any) -> str:
    if isinstance(err, dict):
        data = err.get("data") if isinstance(err.get("data"), dict) else {}
        return str(data.get("message") or err.get("message") or err.get("name") or "OpenCode error")
    return str(err or "OpenCode error")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


# ----- detached hosting: systemd --user transient units -----------------------------------
# Harness servers must outlive the dashboard backend (uvicorn reloads, crashes, restarts), so
# they are never our children: `systemd-run --user` hands them to the user's service manager,
# in their own cgroup, and returns. The backend only (re)connects. Shared with the Codex engine.
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_UNIT_ENV_SKIP = {
    "INVOCATION_ID", "JOURNAL_STREAM", "MANAGERPID", "NOTIFY_SOCKET", "LISTEN_PID", "LISTEN_FDS",
    "LISTEN_FDNAMES", "WATCHDOG_PID", "WATCHDOG_USEC", "SYSTEMD_EXEC_PID", "TMUX", "TMUX_PANE",
    "OLDPWD", "SHLVL", "_",
}


def systemd_user_available() -> bool:
    return bool(shutil.which("systemd-run") and shutil.which("systemctl"))


def _use_detached() -> bool:
    """macOS has no systemd: host servers as detached sessions instead (app/detached.py)."""
    return sys.platform == "darwin"


async def _run_cmd(argv: list[str], env: dict[str, str] | None = None, timeout: float = 20.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env=env,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        return 124, "", f"{argv[0]} timed out"
    return proc.returncode or 0, out.decode(errors="replace").strip(), err.decode(errors="replace").strip()


async def start_detached_unit(
    unit: str, argv: list[str], env: dict[str, str], cwd: str, log_path: Path, scope: bool = False
) -> None:
    """Run `argv` as a transient systemd --user unit (not a descendant of this process).

    Environment values never appear on a command line: systemd-run gets them through its own
    environment and is told only the variable *names* (`--setenv=NAME`). With `scope=True` the
    command runs in a new scope instead (for self-daemonizing starters such as
    `codex app-server daemon start`): the starter exits, its daemon stays in the scope cgroup.
    """
    if _use_detached():
        if scope:  # the starter daemonizes itself; just keep it out of our process group
            with open(log_path, "ab") as logf:
                proc = await asyncio.create_subprocess_exec(
                    *argv, stdin=asyncio.subprocess.DEVNULL, stdout=logf, stderr=logf, env=env, cwd=cwd,
                    start_new_session=True,
                )
                try:
                    rc = await asyncio.wait_for(proc.wait(), 60.0)
                except TimeoutError:
                    rc = 124
            if rc != 0:
                raise RuntimeError(f"{' '.join(argv[:4])} failed (exit {rc}); see {log_path}")
            return
        clean = {k: v for k, v in env.items() if _ENV_NAME_RE.match(k) and k not in _UNIT_ENV_SKIP}
        await asyncio.to_thread(detached.start, unit, argv, clean, cwd, log_path)
        return
    if not systemd_user_available():
        raise RuntimeError("systemd-run/systemctl (systemd --user) is required to host harness servers")
    cmd = ["systemd-run", "--user", "--quiet", "--collect", f"--unit={unit}"]
    if scope:
        cmd.append("--scope")
    else:
        names = sorted(k for k in env if _ENV_NAME_RE.match(k) and k not in _UNIT_ENV_SKIP)
        cmd += [
            "--service-type=exec",
            f"--working-directory={cwd}",
            "-p", f"StandardOutput=append:{log_path}",
            "-p", f"StandardError=append:{log_path}",
            "-p", "TimeoutStopSec=10",
            *[f"--setenv={n}" for n in names],
        ]
    cmd += ["--", *argv]
    if scope:
        with open(log_path, "ab") as logf:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=logf, stderr=logf, env=env, cwd=cwd,
            )
            try:
                rc = await asyncio.wait_for(proc.wait(), 60.0)
            except TimeoutError:
                rc = 124
        if rc != 0:
            raise RuntimeError(f"{' '.join(argv[:4])} failed (exit {rc}); see {log_path}")
        return
    rc, _out, err = await _run_cmd(cmd, env=env)
    if rc != 0:
        raise RuntimeError(f"systemd-run failed for {unit} (exit {rc}): {err[:300]}")


async def unit_active(unit: str) -> bool:
    if _use_detached():
        return detached.main_pid(unit) is not None
    if not systemd_user_available():
        return False
    rc, _, _ = await _run_cmd(["systemctl", "--user", "is-active", "--quiet", unit], timeout=10.0)
    return rc == 0


async def unit_main_pid(unit: str) -> int | None:
    if _use_detached():
        return detached.main_pid(unit)
    rc, out, _ = await _run_cmd(["systemctl", "--user", "show", "-p", "MainPID", "--value", unit], timeout=10.0)
    return int(out) if rc == 0 and out.isdigit() and int(out) > 0 else None


async def stop_unit(unit: str) -> None:
    """Stop a unit this dashboard started (its name is recorded in our own state file)."""
    if _use_detached():
        await detached.stop(unit)
    elif systemd_user_available():
        await _run_cmd(["systemctl", "--user", "stop", unit], timeout=30.0)


def unit_suffix(data_dir: Path) -> str:
    """Stable per-data-dir suffix: one shared server per dashboard install, and test sandboxes
    (their own AOD_DATA_DIR) never collide with the live one."""
    return hashlib.sha1(str(Path(data_dir).expanduser().resolve()).encode()).hexdigest()[:8]


def write_private_file(path: Path, content: str, mode: int = 0o600) -> None:
    """Atomically write a file that is created with `mode` from the start (never world-readable)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


@contextlib.asynccontextmanager
async def file_lock(path: Path) -> AsyncIterator[None]:
    """Cross-process lock so two backends (e.g. a reload racing a shutdown) never start two servers."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def read_env_state(path: Path) -> dict[str, str] | None:
    """Parse our `KEY='value'` state file (sh-sourceable, so the attach wrapper can use it)."""
    try:
        text = path.read_text()
    except OSError:
        return None
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, raw = line.partition("=")
        try:
            vals = shlex.split(raw)
        except ValueError:
            continue
        out[key.strip()] = vals[0] if vals else ""
    return out or None


def format_env_state(values: dict[str, Any], header: str) -> str:
    lines = [f"# {header}"]
    lines += [f"{k}={shlex.quote(str(v))}" for k, v in values.items() if v is not None]
    return "\n".join(lines) + "\n"


class _Turn:
    """Per-session subscriber state while send_turn is running."""

    def __init__(self, session_id: str, directory: str, permission_mode: str) -> None:
        self.session_id = session_id
        self.directory = directory
        self.permission_mode = permission_mode
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.cancelled = False


class OpencodeEngine(SessionEngine):
    harness_id = "opencode"
    capabilities = EngineCapabilities(
        shared_terminal=True, permission_prompts=True, token_streaming=True, list_sessions=True
    )

    # Seconds of event silence before send_turn polls /session/status as a fallback.
    idle_poll_interval = 20.0
    start_timeout = 30.0
    request_timeout = 15.0

    def __init__(
        self,
        binary: str | None = None,
        unit_name: str | None = None,
        state_dir: Path | None = None,
    ) -> None:
        self._binary = binary
        self._unit_name = unit_name
        self._state_dir = state_dir
        self._state: dict[str, str] | None = None  # connection state (mirrors the 0600 file)
        self._client: httpx.AsyncClient | None = None
        self._events_task: asyncio.Task[None] | None = None
        self._stream_ready = asyncio.Event()
        self._start_lock = asyncio.Lock()
        self._turns: dict[str, _Turn] = {}
        self._directories: dict[str, str] = {}  # session id -> its own directory

    # ----- lifecycle -------------------------------------------------------------------
    # The server runs as a transient systemd --user unit, never as a child of the backend, so a
    # backend reload/crash/restart leaves it (and every in-flight turn and attached TUI) alive.
    # Connection state lives in `<data_dir>/run/opencode-server.env` (0600, sh-sourceable):
    #   AOD_OPENCODE_URL, AOD_OPENCODE_PORT, AOD_OPENCODE_UNIT, AOD_OPENCODE_PID,
    #   AOD_OPENCODE_BIN, AOD_OPENCODE_STARTED_AT, OPENCODE_SERVER_USERNAME, OPENCODE_SERVER_PASSWORD
    @property
    def run_dir(self) -> Path:
        if self._state_dir is not None:
            return Path(self._state_dir)
        from app.config import settings

        return Path(settings.data_dir) / "run"

    @property
    def state_path(self) -> Path:
        return self.run_dir / "opencode-server.env"

    @property
    def attach_script(self) -> Path:
        return self.run_dir / "opencode-attach"

    @property
    def unit_name(self) -> str:
        if self._unit_name is None:
            self._unit_name = f"aod-opencode-server-{unit_suffix(self.run_dir.parent)}"
        return self._unit_name

    @property
    def base_url(self) -> str:
        return (self._state or {}).get("AOD_OPENCODE_URL", "")

    @property
    def _password(self) -> str:
        return (self._state or {}).get("OPENCODE_SERVER_PASSWORD", "")

    def _server_alive(self) -> bool:
        return self._state is not None

    def _use_state(self, state: dict[str, str] | None) -> None:
        if state != self._state:
            self._state = state
            self._reset_client()

    async def start(self) -> None:
        """Connect to the shared server, starting it only if no healthy one is recorded."""
        async with self._start_lock:
            if not (self._state is not None and await self._healthy()):
                await self._ensure_server()
            self._ensure_event_task()
        await asyncio.wait_for(self._stream_ready.wait(), timeout=self.start_timeout)

    async def _healthy(self) -> bool:
        if self._state is None:
            return False
        try:
            res = await self._http().get("/global/health", timeout=3.0)
            return res.status_code == 200
        except httpx.HTTPError:
            return False

    async def _ensure_server(self) -> None:
        async with file_lock(self.run_dir / "opencode-server.lock"):
            state = read_env_state(self.state_path)
            if state and state.get("AOD_OPENCODE_URL") and state.get("OPENCODE_SERVER_PASSWORD"):
                self._use_state(state)
                if await self._healthy():
                    log.info("opencode: reconnected to %s (%s)", self.base_url, state.get("AOD_OPENCODE_UNIT"))
                    self.ensure_attach_script()
                    return
                unit = state.get("AOD_OPENCODE_UNIT") or ""
                if unit and await unit_active(unit):
                    deadline = time.monotonic() + 5.0  # may still be starting up
                    while time.monotonic() < deadline:
                        await asyncio.sleep(0.25)
                        if await self._healthy():
                            self.ensure_attach_script()
                            return
            await self._spawn_server()

    async def _spawn_server(self) -> None:
        binary = self._binary or shutil.which("opencode")
        if not binary:
            raise RuntimeError("OpenCode CLI (`opencode`) is not installed.")
        binary = os.path.abspath(binary)
        from app.services.tmux_pty import _clean_shell_env

        unit = self.unit_name
        # Our unit, but without usable credentials (state lost) or hung: replace it.
        if await unit_active(unit):
            log.warning("opencode: replacing unhealthy server unit %s", unit)
            await stop_unit(unit)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.run_dir.parent / "opencode-serve.log"
        home = str(Path.home())
        last_error = "unknown error"
        for _attempt in range(3):
            port = _free_port()
            password = secrets.token_urlsafe(24)
            state = {
                "AOD_OPENCODE_URL": f"http://127.0.0.1:{port}",
                "AOD_OPENCODE_PORT": str(port),
                "AOD_OPENCODE_UNIT": unit,
                "AOD_OPENCODE_PID": "",
                "AOD_OPENCODE_BIN": binary,
                "AOD_OPENCODE_STARTED_AT": str(int(time.time())),
                "OPENCODE_SERVER_USERNAME": _AUTH_USER,
                "OPENCODE_SERVER_PASSWORD": password,
            }
            # Record the unit before it exists so a crash right after spawning can't orphan it.
            self._write_state(state)
            self._use_state(state)
            env = _clean_shell_env()
            env["OPENCODE_SERVER_PASSWORD"] = password
            env["OPENCODE_SERVER_USERNAME"] = _AUTH_USER
            env["PWD"] = home  # opencode resolves its default directory from $PWD
            try:
                await start_detached_unit(
                    unit, [binary, "serve", "--hostname", "127.0.0.1", "--port", str(port)],
                    env=env, cwd=home, log_path=log_path,
                )
            except RuntimeError as exc:
                last_error = str(exc)
                await stop_unit(unit)
                continue
            deadline = time.monotonic() + self.start_timeout
            checks = 0
            while time.monotonic() < deadline:
                if await self._healthy():
                    state["AOD_OPENCODE_PID"] = str(await unit_main_pid(unit) or "")
                    self._write_state(state)
                    self._state = state
                    self.ensure_attach_script()
                    log.info("opencode serve started on %s (unit %s, pid %s)", self.base_url, unit, state["AOD_OPENCODE_PID"])
                    return
                checks += 1
                if checks % 4 == 0 and not await unit_active(unit):
                    last_error = f"opencode serve exited (see {log_path})"
                    break
                await asyncio.sleep(0.25)
            else:
                last_error = "opencode serve did not become healthy in time"
            await stop_unit(unit)
        with contextlib.suppress(FileNotFoundError):
            self.state_path.unlink()
        self._use_state(None)
        raise RuntimeError(last_error)

    def _write_state(self, state: dict[str, str]) -> None:
        write_private_file(
            self.state_path,
            format_env_state(state, "Agent Ops Dashboard: shared `opencode serve` connection state (0600, do not edit)"),
        )

    def ensure_attach_script(self) -> Path:
        """0700 wrapper that sources the 0600 state file and execs `opencode attach`, so the
        password is passed via OPENCODE_SERVER_PASSWORD and never typed into a pane/history."""
        content = (
            "#!/bin/sh\n"
            "# Agent Ops Dashboard: attach the OpenCode TUI to the dashboard's shared server.\n"
            "# Credentials come from the 0600 state file, never from the command line.\n"
            "set -e\n"
            "set -a\n"
            f". {shlex.quote(str(self.state_path))}\n"
            "set +a\n"
            'exec "${AOD_OPENCODE_BIN:-opencode}" attach "$AOD_OPENCODE_URL" "$@"\n'
        )
        path = self.attach_script
        try:
            current = path.read_text()
        except OSError:
            current = None
        if current != content or (path.stat().st_mode & 0o777) != 0o700:
            write_private_file(path, content, mode=0o700)
        return path

    async def shutdown(self) -> None:
        """Disconnect only. The server (and every turn/TUI on it) keeps running."""
        if self._events_task is not None:
            self._events_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._events_task
            self._events_task = None
        self._stream_ready.clear()
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def stop_server(self) -> bool:
        """Admin action: stop the shared server (ends every running OpenCode turn and attached
        TUI). Returns True if a recorded server unit was stopped."""
        await self.shutdown()
        async with self._start_lock, file_lock(self.run_dir / "opencode-server.lock"):
            state = read_env_state(self.state_path) or self._state or {}
            unit = state.get("AOD_OPENCODE_UNIT") or ""
            stopped = False
            if unit:
                stopped = await unit_active(unit)
                await stop_unit(unit)
            with contextlib.suppress(FileNotFoundError):
                self.state_path.unlink()
            self._use_state(None)
            return stopped

    def _reset_client(self) -> None:
        old, self._client = self._client, None
        if old is not None:
            with contextlib.suppress(RuntimeError):
                asyncio.ensure_future(old.aclose())

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            if self._state is None:
                raise RuntimeError("opencode server is not connected")
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                auth=(_AUTH_USER, self._password),
                timeout=self.request_timeout,
            )
        return self._client

    async def _request(
        self, method: str, path: str, params: dict[str, Any] | None = None, body: Any = None
    ) -> Any:
        res = await self._http().request(method, path, params=params, json=body)
        if res.status_code >= 400:
            raise RuntimeError(f"opencode {method} {path} -> {res.status_code}: {res.text[:300]}")
        if res.status_code == 204 or not res.content:
            return None
        try:
            return res.json()
        except ValueError:
            return res.text

    # ----- event stream ----------------------------------------------------------------
    def _ensure_event_task(self) -> None:
        if self._events_task is None or self._events_task.done():
            self._stream_ready.clear()
            self._events_task = asyncio.create_task(self._event_loop())

    async def _event_loop(self) -> None:
        while True:
            try:
                timeout = httpx.Timeout(self.request_timeout, read=60.0)  # heartbeats every ~10s
                async with self._http().stream("GET", "/global/event", timeout=timeout) as res:
                    res.raise_for_status()
                    data_lines: list[str] = []
                    async for line in res.aiter_lines():
                        if line.startswith("data:"):
                            data_lines.append(line[5:].lstrip())
                        elif not line and data_lines:
                            raw = "\n".join(data_lines)
                            data_lines = []
                            try:
                                evt = json.loads(raw)
                            except json.JSONDecodeError:
                                continue
                            self._dispatch(evt)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # disconnect / server restart
                log.debug("opencode event stream dropped: %s", exc)
            self._stream_ready.clear()
            for turn in list(self._turns.values()):
                turn.queue.put_nowait({"type": "_stream_lost", "properties": {}})
            await asyncio.sleep(0.5)
            if not await self._healthy():
                # Server gone (crash / admin stop): reconnect to a recorded healthy one or start one.
                with contextlib.suppress(Exception):
                    async with self._start_lock:
                        if not await self._healthy():
                            await self._ensure_server()

    def _dispatch(self, evt: dict[str, Any]) -> None:
        payload = evt.get("payload") if isinstance(evt.get("payload"), dict) else evt
        etype = payload.get("type")
        if etype == "server.connected":
            self._stream_ready.set()
            for turn in list(self._turns.values()):
                turn.queue.put_nowait({"type": "_resync", "properties": {}})
            return
        props = payload.get("properties") if isinstance(payload.get("properties"), dict) else {}
        sid = props.get("sessionID")
        if not sid and isinstance(props.get("part"), dict):
            sid = props["part"].get("sessionID")
        if not sid and isinstance(props.get("info"), dict):
            sid = props["info"].get("sessionID")
        turn = self._turns.get(str(sid)) if sid else None
        if turn is not None:
            turn.queue.put_nowait(payload)

    # ----- helpers ---------------------------------------------------------------------
    async def _session_directory(self, session_id: str, fallback: str | None = None) -> str | None:
        if session_id in self._directories:
            return self._directories[session_id]
        info = await self._request("GET", f"/session/{session_id}")
        directory = (info or {}).get("directory") or fallback
        if directory:
            self._directories[session_id] = directory
        return directory

    async def _session_status(self, session_id: str, directory: str) -> str:
        statuses = await self._request("GET", "/session/status", params={"directory": directory}) or {}
        st = statuses.get(session_id) if isinstance(statuses, dict) else None
        return str((st or {}).get("type") or "idle")

    def _auto_reply(self, permission_mode: str, permission: str) -> str | None:
        if permission_mode in ("auto", "bypass"):
            return "once"
        if permission_mode == "acceptEdits" and permission in _EDIT_PERMISSIONS:
            return "once"
        return None

    # ----- turns -----------------------------------------------------------------------
    async def send_turn(self, session: EngineSession, prompt: str) -> AsyncIterator[dict[str, Any]]:
        try:
            await self.start()
        except Exception as exc:
            yield {"type": "error", "message": f"Could not start opencode server: {exc}"}
            return

        try:
            sid = session.provider_session_id
            if sid:
                directory = await self._session_directory(sid, session.workspace)
            else:
                directory = session.workspace
                created = await self._request("POST", "/session", params={"directory": directory}, body={})
                sid = str(created["id"])
                self._directories[sid] = directory
            directory = directory or session.workspace
            yield {"type": "session_bound", "provider_session_id": sid}

            if await self._session_status(sid, directory) != "idle":
                yield {
                    "type": "error",
                    "message": "This OpenCode session is already running a turn (likely from the "
                    "attached terminal). Wait for it to finish or interrupt it first.",
                }
                return
        except Exception as exc:
            yield {"type": "error", "message": f"OpenCode server error: {exc}"}
            return

        if sid in self._turns:
            yield {"type": "error", "message": "A dashboard turn is already running on this session."}
            return
        turn = _Turn(sid, directory, session.permission_mode)
        self._turns[sid] = turn
        try:
            body: dict[str, Any] = {
                "parts": [
                    {"type": "text", "text": prompt},
                    *(
                        {"type": "file", "mime": chat_images.mime(p), "filename": p.name, "url": p.as_uri()}
                        for p in chat_images.attached(prompt)
                    ),
                ]
            }
            if (model := _split_model(session.model)) is not None:
                body["model"] = model
            if session.effort:
                body["variant"] = session.effort
            if session.permission_mode == "plan":
                body["agent"] = "plan"
            started_ms = time.time() * 1000.0
            try:
                await self._request(
                    "POST", f"/session/{sid}/prompt_async", params={"directory": directory}, body=body
                )
            except Exception as exc:
                yield {"type": "error", "message": f"OpenCode rejected the prompt: {exc}"}
                return
            async for out in self._consume(turn, started_ms):
                yield out
        finally:
            self._turns.pop(sid, None)

    async def _consume(self, turn: _Turn, started_ms: float) -> AsyncIterator[dict[str, Any]]:
        sid, directory = turn.session_id, turn.directory
        roles: dict[str, str] = {}
        part_types: dict[str, str] = {}
        emitted: dict[str, str] = {}
        tools_started: set[str] = set()
        tools_done: set[str] = set()
        surfaced_perms: set[str] = set()
        text_blocks = 0
        reasoning_blocks = 0
        aborted = False

        def emit_text(pid: str, ptype: str, full: str) -> dict[str, Any] | None:
            nonlocal text_blocks, reasoning_blocks
            prev = emitted.get(pid, "")
            if not full.startswith(prev) or len(full) == len(prev):
                return None
            chunk = full[len(prev):]
            emitted[pid] = full
            if not prev:
                if ptype == "text":
                    chunk = ("\n\n" if text_blocks else "") + chunk
                    text_blocks += 1
                else:
                    chunk = ("\n" if reasoning_blocks else "") + chunk
                    reasoning_blocks += 1
            return {"type": "text_delta" if ptype == "text" else "reasoning_delta", "text": chunk}

        def handle_part(part: dict[str, Any]) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            pid = str(part.get("id") or "")
            ptype = str(part.get("type") or "")
            if roles.get(str(part.get("messageID"))) != "assistant":
                return out
            part_types[pid] = ptype
            if ptype in ("text", "reasoning"):
                if part.get("synthetic") or part.get("ignored"):
                    return out
                ev = emit_text(pid, ptype, str(part.get("text") or ""))
                if ev:
                    out.append(ev)
            elif ptype == "tool":
                tid = str(part.get("callID") or pid)
                state = part.get("state") if isinstance(part.get("state"), dict) else {}
                status = str(state.get("status") or "")
                if tid not in tools_started and status in ("running", "completed", "error"):
                    tools_started.add(tid)
                    out.append({
                        "type": "tool_use",
                        "id": tid,
                        "name": str(part.get("tool") or "tool"),
                        "summary": _summarize(state.get("input") or state.get("title") or part.get("tool") or ""),
                        "status": "running",
                    })
                if tid not in tools_done and status in ("completed", "error"):
                    tools_done.add(tid)
                    output = state.get("output") if status == "completed" else state.get("error")
                    out.append({
                        "type": "tool_result",
                        "id": tid,
                        "is_error": status == "error",
                        "output": str(output or status)[:2000],
                    })
            elif ptype == "step-finish":
                tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
                out.append({
                    "type": "usage",
                    "cost_usd": float(part.get("cost") or 0.0),
                    "input_tokens": int(tokens.get("input") or 0),
                    "output_tokens": int(tokens.get("output") or 0),
                })
            return out

        async def reconcile() -> list[dict[str, Any]]:
            """Catch up from the message list after a stream gap."""
            out: list[dict[str, Any]] = []
            try:
                msgs = await self._request("GET", f"/session/{sid}/message", params={"directory": directory})
            except Exception:
                return out
            for entry in msgs or []:
                info = entry.get("info") or {}
                created = float((info.get("time") or {}).get("created") or 0)
                if info.get("role") != "assistant" or created < started_ms - 2000:
                    continue
                roles[str(info.get("id"))] = "assistant"
                for part in entry.get("parts") or []:
                    if part.get("type") == "step-finish":
                        continue  # usage already counted (or unknowable without duplicates)
                    out.extend(handle_part(part))
            return out

        while True:
            try:
                evt = await asyncio.wait_for(turn.queue.get(), timeout=self.idle_poll_interval)
            except TimeoutError:
                evt = {"type": "_poll", "properties": {}}
            etype = evt.get("type")
            props = evt.get("properties") if isinstance(evt.get("properties"), dict) else {}

            if etype in ("_poll", "_resync", "_stream_lost"):
                if etype == "_stream_lost":
                    continue  # wait for _resync (or the poll timeout)
                try:
                    status = await self._session_status(sid, directory)
                except Exception:
                    continue
                if status == "idle":
                    for ev in await reconcile():
                        yield ev
                    break
                continue

            if etype == "message.updated":
                info = props.get("info") if isinstance(props.get("info"), dict) else {}
                mid = str(info.get("id") or "")
                roles[mid] = str(info.get("role") or "")
                err = info.get("error")
                if info.get("role") == "assistant" and isinstance(err, dict):
                    if err.get("name") == "MessageAbortedError":
                        aborted = True
            elif etype == "message.part.updated":
                part = props.get("part") if isinstance(props.get("part"), dict) else {}
                for ev in handle_part(part):
                    yield ev
            elif etype == "message.part.delta":
                pid = str(props.get("partID") or "")
                ptype = part_types.get(pid)
                if (
                    ptype in ("text", "reasoning")
                    and props.get("field") == "text"
                    and roles.get(str(props.get("messageID"))) == "assistant"
                ):
                    ev = emit_text(pid, ptype, emitted.get(pid, "") + str(props.get("delta") or ""))
                    if ev:
                        yield ev
            elif etype == "permission.asked":
                rid = str(props.get("id") or "")
                permission = str(props.get("permission") or "permission")
                reply = self._auto_reply(turn.permission_mode, permission)
                if reply:
                    try:
                        await self._request(
                            "POST", f"/permission/{rid}/reply", params={"directory": directory}, body={"reply": reply}
                        )
                        continue
                    except Exception as exc:
                        log.warning("opencode auto-approve failed: %s", exc)
                surfaced_perms.add(rid)
                patterns = props.get("patterns") or []
                meta = props.get("metadata") if isinstance(props.get("metadata"), dict) else {}
                summary = ", ".join(str(p) for p in patterns) or _summarize(meta)
                yield {
                    "type": "permission_request",
                    "request_id": rid,
                    "tool": permission,
                    "summary": summary[:300],
                    "options": ["allow_once", "allow_always", "deny"],
                }
            elif etype == "permission.replied":
                rid = str(props.get("requestID") or "")
                if rid in surfaced_perms:
                    surfaced_perms.discard(rid)
                    yield {
                        "type": "permission_resolved",
                        "request_id": rid,
                        "decision": _REPLY_TO_DECISION.get(str(props.get("reply")), "deny"),
                    }
            elif etype == "session.error":
                err = props.get("error")
                if isinstance(err, dict) and err.get("name") == "MessageAbortedError":
                    aborted = True
                elif not turn.cancelled:
                    yield {"type": "error", "message": _error_message(err)}
            elif etype == "session.status":
                st = props.get("status") if isinstance(props.get("status"), dict) else {}
                if st.get("type") == "idle":
                    break
            elif etype == "session.idle":
                break

        if aborted or turn.cancelled:
            yield {"type": "cancelled"}

    async def interrupt(self, session: EngineSession) -> None:
        sid = session.provider_session_id
        if not sid:
            return
        turn = self._turns.get(sid)
        if turn is not None:
            turn.cancelled = True
        directory = turn.directory if turn else (self._directories.get(sid) or session.workspace)
        if not self._server_alive():
            return
        await self._request("POST", f"/session/{sid}/abort", params={"directory": directory})

    async def respond_permission(
        self, session: EngineSession, request_id: str, decision: PermissionDecision
    ) -> None:
        sid = session.provider_session_id or ""
        turn = self._turns.get(sid)
        directory = turn.directory if turn else (self._directories.get(sid) or session.workspace)
        await self.start()
        await self._request(
            "POST",
            f"/permission/{request_id}/reply",
            params={"directory": directory},
            body={"reply": _DECISION_TO_REPLY[decision]},
        )

    # ----- ground truth ----------------------------------------------------------------
    async def load_history(self, provider_session_id: str) -> list[dict[str, Any]]:
        await self.start()
        directory = await self._session_directory(provider_session_id)
        params = {"directory": directory} if directory else None
        raw = await self._request("GET", f"/session/{provider_session_id}/message", params=params)
        return [m for m in (self._map_message(entry, idx) for idx, entry in enumerate(raw or [])) if m]

    @staticmethod
    def _map_message(entry: dict[str, Any], idx: int) -> dict[str, Any] | None:
        info = entry.get("info") if isinstance(entry.get("info"), dict) else {}
        role = info.get("role")
        if role not in ("user", "assistant"):
            return None
        times = info.get("time") if isinstance(info.get("time"), dict) else {}
        created = times.get("created")
        texts: list[str] = []
        reasoning: list[str] = []
        tools: list[dict[str, Any]] = []
        for p_idx, part in enumerate(entry.get("parts") or []):
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text" and part.get("text") and not part.get("synthetic") and not part.get("ignored"):
                texts.append(str(part["text"]))
            elif ptype == "reasoning" and part.get("text"):
                reasoning.append(str(part["text"]))
            elif ptype == "tool":
                state = part.get("state") if isinstance(part.get("state"), dict) else {}
                st = str(state.get("status") or "")
                tools.append({
                    "id": str(part.get("callID") or part.get("id") or f"oc-{idx}-{p_idx}"),
                    "name": str(part.get("tool") or "tool"),
                    "summary": _summarize(state.get("input") or state.get("title") or ""),
                    "status": "error" if st == "error" else ("running" if st in ("pending", "running") else "done"),
                    "output": str(state.get("output") or state.get("error") or "")[:2000],
                })
        content = "\n\n".join(texts).strip()
        reasoning_text = "\n".join(reasoning).strip()
        err = info.get("error")
        if not content and not reasoning_text and not tools and not err:
            return None
        status, error = "complete", None
        if isinstance(err, dict):
            if err.get("name") == "MessageAbortedError":
                status = "cancelled"
            else:
                status, error = "error", _error_message(err)
        elif role == "assistant" and not times.get("completed"):
            status = "streaming"
        return {
            "role": role,
            "content": content,
            "reasoning": reasoning_text,
            "tool_events": tools,
            "status": status,
            "error": error,
            "created_at": float(created) / 1000.0 if isinstance(created, (int, float)) else float(idx),
            **({"native_key": str(info["id"])} if info.get("id") else {}),
        }

    async def list_native_sessions(
        self, workspace: str | None = None, limit: int = 50
    ) -> list[NativeSession]:
        await self.start()
        params: dict[str, Any] = {"roots": "true", "limit": limit}
        if workspace:
            params["directory"] = workspace
        try:
            raw = await self._request("GET", "/experimental/session", params=params)
        except RuntimeError:
            raw = await self._request("GET", "/session", params=params)  # project-scoped fallback
        out: list[NativeSession] = []
        for s in raw or []:
            if not isinstance(s, dict) or not s.get("id") or s.get("parentID"):
                continue
            if workspace and s.get("directory") and s["directory"] != workspace:
                continue
            times = s.get("time") if isinstance(s.get("time"), dict) else {}
            updated = times.get("updated") or times.get("created") or 0
            if s.get("directory"):
                self._directories[str(s["id"])] = str(s["directory"])
            model = s.get("model") if isinstance(s.get("model"), dict) else {}
            out.append(NativeSession(
                harness_id=self.harness_id,
                provider_session_id=str(s["id"]),
                title=str(s.get("title") or s.get("slug") or s["id"]),
                workspace=s.get("directory"),
                updated_at=float(updated) / 1000.0,
                extra={
                    "slug": s.get("slug"),
                    "project_id": s.get("projectID"),
                    "model": f"{model['providerID']}/{model['id']}" if model.get("providerID") and model.get("id") else None,
                    "agent": s.get("agent"),
                },
            ))
        out.sort(key=lambda n: n.updated_at, reverse=True)
        return out[:limit]

    # ----- terminal --------------------------------------------------------------------
    def terminal_command(self, session: EngineSession) -> str:
        """`opencode attach` to the shared server through the 0700 wrapper script, which reads
        the URL and password from the 0600 state file at exec time: no secret is typed into the
        tmux pane or shell history, and the command stays valid if the server is replaced."""
        sid = session.provider_session_id
        directory = (self._directories.get(sid) if sid else None) or session.workspace
        parts = [str(self.ensure_attach_script())]
        if directory:
            parts.extend(["--dir", directory])
        if sid:
            parts.extend(["--session", sid])
        return shlex.join(parts)


ENGINE_CLASS = OpencodeEngine
