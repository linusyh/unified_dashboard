"""OpenCode engine: the dashboard is one client of a live `opencode serve` HTTP server.

One server process (owned by this engine, bound to 127.0.0.1 on an ephemeral port, guarded
by a random basic-auth password) serves every workspace: OpenCode scopes each request to a
project instance via the `directory` query parameter, so no per-workspace server is needed.
The terminal TUI joins the same server with `opencode attach <url> --session <id>`, which
makes the server the single writer for the session while both UIs watch it live.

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
import json
import logging
import os
import secrets
import shlex
import shutil
import signal
import socket
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx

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


def _set_pdeathsig() -> None:  # pragma: no cover - runs in the child
    """Linux: have the server die with the dashboard instead of leaking on a crash."""
    try:
        import ctypes

        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except Exception:
        pass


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

    def __init__(self, binary: str | None = None) -> None:
        self._binary = binary
        self._password = secrets.token_urlsafe(24)
        self._port: int | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._client: httpx.AsyncClient | None = None
        self._events_task: asyncio.Task[None] | None = None
        self._stream_ready = asyncio.Event()
        self._start_lock = asyncio.Lock()
        self._turns: dict[str, _Turn] = {}
        self._directories: dict[str, str] = {}  # session id -> its own directory

    # ----- lifecycle -------------------------------------------------------------------
    @property
    def base_url(self) -> str:
        if self._port is None:
            self._port = _free_port()
        return f"http://127.0.0.1:{self._port}"

    def _server_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self) -> None:
        async with self._start_lock:
            if self._server_alive() and await self._healthy():
                self._ensure_event_task()
                return
            await self._stop_server()
            await self._spawn_server()
            self._ensure_event_task()
        await asyncio.wait_for(self._stream_ready.wait(), timeout=self.start_timeout)

    async def _healthy(self) -> bool:
        try:
            res = await self._http().get("/global/health", timeout=3.0)
            return res.status_code == 200
        except httpx.HTTPError:
            return False

    async def _spawn_server(self) -> None:
        binary = self._binary or shutil.which("opencode")
        if not binary:
            raise RuntimeError("OpenCode CLI (`opencode`) is not installed.")
        from app.config import settings
        from app.services.tmux_pty import _clean_shell_env

        env = _clean_shell_env()
        env["OPENCODE_SERVER_PASSWORD"] = self._password
        env["OPENCODE_SERVER_USERNAME"] = _AUTH_USER
        env["PWD"] = str(Path.home())  # opencode resolves its default directory from $PWD
        log_dir = Path(settings.data_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        last_error = "unknown error"
        for attempt in range(3):
            port = self._port if (attempt == 0 and self._port) else _free_port()
            self._port = port
            with open(log_dir / "opencode-serve.log", "ab") as log_file:
                self._proc = await asyncio.create_subprocess_exec(
                    binary, "serve", "--hostname", "127.0.0.1", "--port", str(port),
                    cwd=str(Path.home()),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=log_file,
                    stderr=log_file,
                    env=env,
                    start_new_session=True,
                    preexec_fn=_set_pdeathsig,
                )
            self._reset_client()
            deadline = time.monotonic() + self.start_timeout
            while time.monotonic() < deadline:
                if self._proc.returncode is not None:
                    last_error = f"opencode serve exited with status {self._proc.returncode}"
                    break
                if await self._healthy():
                    log.info("opencode serve started on %s (pid %s)", self.base_url, self._proc.pid)
                    return
                await asyncio.sleep(0.25)
            else:
                last_error = "opencode serve did not become healthy in time"
            await self._stop_server()
        raise RuntimeError(last_error)

    async def _stop_server(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()

    async def shutdown(self) -> None:
        if self._events_task is not None:
            self._events_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._events_task
            self._events_task = None
        await self._stop_server()
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _reset_client(self) -> None:
        old, self._client = self._client, None
        if old is not None:
            asyncio.ensure_future(old.aclose())

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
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
            if not self._server_alive():
                with contextlib.suppress(Exception):
                    async with self._start_lock:
                        if not self._server_alive():
                            await self._spawn_server()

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
            body: dict[str, Any] = {"parts": [{"type": "text", "text": prompt}]}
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
        """`opencode attach` to this engine's server. Valid while the server runs (callers
        should `await start()` first; the port is reserved so a later start() reuses it)."""
        sid = session.provider_session_id
        directory = (self._directories.get(sid) if sid else None) or session.workspace
        parts = ["opencode", "attach", self.base_url, "--password", self._password]
        if directory:
            parts.extend(["--dir", directory])
        if sid:
            parts.extend(["--session", sid])
        return shlex.join(parts)


ENGINE_CLASS = OpencodeEngine
