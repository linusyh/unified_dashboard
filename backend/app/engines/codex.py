"""Codex engine: a thin JSON-RPC client of the Codex app-server.

Why this shape (verified against codex-cli 0.172.0):

* `codex app-server --listen unix://PATH` serves JSON-RPC over **WebSocket on a Unix socket**.
  The managed daemon (`codex app-server --listen unix:// --managed-daemon`) listens on
  `$CODEX_HOME/app-server-control/app-server-control.sock`.
* One app-server process owns a thread's writer lock (`$CODEX_HOME/thread-writer-locks`). Any
  number of *clients* of that process can subscribe to the same loaded thread
  (`thread/start` / `thread/resume`); every subscriber receives every item/turn event no matter
  which client started the turn, and approval requests are broadcast to all subscribers (first
  answer wins, the rest get `serverRequest/resolved`).
* The interactive TUI is itself such a client: by default it attaches to the running managed
  daemon (`--no-daemon` opts out), and `codex --remote unix://PATH` attaches it to any app-server.
  The legacy "thread already has an active writer" failure came from `codex exec resume`
  spawning a *second* in-process server next to the daemon that already held the thread.

So the engine is shared (`shared_terminal=True`): it connects to the managed daemon when one is
running, otherwise it starts a private app-server on its own socket, and `terminal_command`
returns `codex --remote <that socket> resume <id>` so the TUI joins the same live writer.

Configuration: `AOD_CODEX_APP_SERVER` = `auto` (default: daemon if running, else private) |
`daemon` | `private` | an explicit `unix://PATH` / `ws://HOST:PORT` endpoint.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import os
import shlex
import shutil
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .base import (
    EngineCapabilities,
    EngineSession,
    NativeSession,
    PermissionDecision,
    SessionEngine,
)

log = logging.getLogger(__name__)

REQUEST_TIMEOUT = 30.0
CONNECT_TIMEOUT = 10.0
SPAWN_TIMEOUT = 20.0
OUTPUT_LIMIT = 2000
# Thread sources Unified Chat may adopt: TUI (cli), app-server clients (vscode/appServer),
# and legacy dashboard `codex exec` runs. Sub-agent threads are excluded.
LIST_SOURCE_KINDS = ["cli", "vscode", "exec", "appServer"]
_APPROVAL_METHODS = {
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
    "item/permissions/requestApproval",
    "execCommandApproval",  # v1 shapes, kept for older servers
    "applyPatchApproval",
}


class EngineUnavailable(RuntimeError):
    pass


class CodexRpcError(RuntimeError):
    def __init__(self, code: int | None, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class Transport(Protocol):
    async def send(self, message: str) -> None: ...
    async def recv(self) -> str | bytes: ...
    async def close(self) -> None: ...


TransportFactory = Callable[[str], Awaitable[Transport]]
_DISCONNECTED: dict[str, Any] = {"method": "aod/disconnected"}


# --------------------------------------------------------------------------- transport
async def websocket_transport(endpoint: str) -> Transport:
    """Open the app-server WebSocket (Unix socket or loopback TCP)."""
    from websockets.asyncio.client import connect, unix_connect  # transitive via uvicorn[standard]

    kwargs: dict[str, Any] = {"max_size": 64 * 1024 * 1024, "ping_interval": None, "open_timeout": CONNECT_TIMEOUT}
    if endpoint.startswith("unix://"):
        return await unix_connect(endpoint[len("unix://") :], uri="ws://localhost/", **kwargs)
    return await connect(endpoint, **kwargs)


def _socket_alive(path: Path) -> bool:
    if not path.exists():
        return False
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        s.connect(str(path))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def daemon_socket_path() -> Path:
    return _codex_home() / "app-server-control" / "app-server-control.sock"


# --------------------------------------------------------------------------- rpc client
class AppServerClient:
    """One JSON-RPC connection. Notifications and server requests are routed per thread."""

    def __init__(self, transport: Transport):
        self._transport = transport
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._listeners: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}
        self.loaded: set[str] = set()  # threads this connection is subscribed to
        self.closed = False
        self._reader = asyncio.create_task(self._read_loop())

    async def initialize(self) -> dict[str, Any]:
        res = await self.request(
            "initialize",
            {
                "clientInfo": {"name": "agent-ops-dashboard", "title": "Agent Ops Dashboard", "version": "0.1"},
                "capabilities": {"experimentalApi": True, "requestAttestation": False},
            },
        )
        await self._send({"method": "initialized"})
        return res

    async def _send(self, msg: dict[str, Any]) -> None:
        if self.closed:
            raise EngineUnavailable("Codex app-server connection is closed")
        await self._transport.send(json.dumps(msg))

    async def request(self, method: str, params: dict[str, Any], timeout: float = REQUEST_TIMEOUT) -> Any:
        rid = next(self._ids)
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._send({"id": rid, "method": method, "params": params})
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(rid, None)

    async def respond(self, rpc_id: Any, result: Any) -> None:
        await self._send({"id": rpc_id, "result": result})

    async def respond_error(self, rpc_id: Any, code: int, message: str) -> None:
        await self._send({"id": rpc_id, "error": {"code": code, "message": message}})

    def subscribe(self, thread_id: str) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        if self.closed:
            q.put_nowait(_DISCONNECTED)
        self._listeners.setdefault(thread_id, set()).add(q)
        return q

    def unsubscribe(self, thread_id: str, q: asyncio.Queue[dict[str, Any]]) -> None:
        qs = self._listeners.get(thread_id)
        if qs:
            qs.discard(q)
            if not qs:
                self._listeners.pop(thread_id, None)

    async def _read_loop(self) -> None:
        try:
            while True:
                raw = await self._transport.recv()
                try:
                    msg = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    continue
                if isinstance(msg, dict):
                    await self._dispatch(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # connection closed / transport error
            log.info("codex app-server connection ended: %s", exc)
        finally:
            self._mark_closed()

    def _mark_closed(self) -> None:
        if self.closed:
            return
        self.closed = True
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(EngineUnavailable("Codex app-server connection lost"))
        for qs in self._listeners.values():
            for q in qs:
                q.put_nowait(_DISCONNECTED)

    async def _dispatch(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        if method is None and "id" in msg:  # response
            fut = self._pending.get(msg["id"])
            if fut and not fut.done():
                if "error" in msg:
                    err = msg["error"] or {}
                    fut.set_exception(CodexRpcError(err.get("code"), str(err.get("message") or err)))
                else:
                    fut.set_result(msg.get("result"))
            return
        params = msg.get("params") or {}
        thread_id = params.get("threadId") or params.get("conversationId")
        if method in ("thread/closed",) and thread_id:
            self.loaded.discard(thread_id)
        elif method == "thread/status/changed" and (params.get("status") or {}).get("type") == "notLoaded":
            self.loaded.discard(thread_id)
        listeners = self._listeners.get(thread_id) if thread_id else None
        if listeners:
            for q in list(listeners):
                q.put_nowait(msg)
        elif "id" in msg and not thread_id:
            # Thread-less server requests (auth refresh, attestation) are not ours to serve.
            await self.respond_error(msg["id"], -32601, f"{method} is not supported by this client")
        # Thread requests with no local listener are left for other clients (e.g. an attached TUI).

    async def close(self) -> None:
        self._reader.cancel()
        with contextlib.suppress(BaseException):
            await self._reader
        with contextlib.suppress(Exception):
            await self._transport.close()
        self._mark_closed()


# --------------------------------------------------------------------------- mapping helpers
def map_permission_mode(mode: str) -> tuple[str, str, dict[str, Any]]:
    """Dashboard permission mode -> (approvalPolicy, SandboxMode, SandboxPolicy).

    auto/acceptEdits use Codex's own "Auto" preset (workspace-write + on-request): the model
    runs freely inside the workspace and asks — via permission_request — only to escalate."""
    if mode == "plan":
        return "never", "read-only", {"type": "readOnly", "networkAccess": False}
    if mode == "bypass":
        return "never", "danger-full-access", {"type": "dangerFullAccess"}
    return (
        "on-request",
        "workspace-write",
        {
            "type": "workspaceWrite",
            "writableRoots": [],
            "networkAccess": False,
            "excludeTmpdirEnvVar": False,
            "excludeSlashTmp": False,
        },
    )


def map_effort(effort: str | None) -> str | None:
    if not effort:
        return None
    return "xhigh" if effort == "max" else effort


def _clip(text: Any, limit: int = OUTPUT_LIMIT) -> str:
    s = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, default=str)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _command_summary(item: dict[str, Any]) -> str:
    actions = item.get("commandActions") or []
    cmds = [a.get("command") for a in actions if isinstance(a, dict) and a.get("command")]
    if cmds:
        return _clip(" && ".join(cmds), 260)
    return _clip(str(item.get("command") or "shell"), 260)


def _mcp_result_text(item: dict[str, Any]) -> str:
    if item.get("error"):
        return str((item["error"] or {}).get("message") or item["error"])
    result = item.get("result") or {}
    parts = []
    for c in result.get("content") or []:
        if isinstance(c, dict) and c.get("type") == "text":
            parts.append(str(c.get("text") or ""))
        else:
            parts.append(json.dumps(c, ensure_ascii=False, default=str))
    if not parts and result.get("structuredContent") is not None:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False, default=str))
    return "\n".join(parts) or "done"


def tool_from_item(item: dict[str, Any]) -> tuple[str, str] | None:
    """(name, summary) for tool-like thread items; None for messages/reasoning/etc."""
    t = item.get("type")
    if t == "commandExecution":
        return "Shell", _command_summary(item)
    if t == "fileChange":
        changes = item.get("changes") or []
        paths = [f"{(c.get('kind') or {}).get('type', 'update')} {c.get('path')}" for c in changes if isinstance(c, dict)]
        return "Edit", _clip(", ".join(paths) or "file changes", 260)
    if t == "mcpToolCall":
        return f"mcp:{item.get('server')}.{item.get('tool')}", _clip(item.get("arguments") or {}, 260)
    if t == "dynamicToolCall":
        return str(item.get("tool") or "tool"), _clip(item.get("arguments") or {}, 260)
    if t == "webSearch":
        action = item.get("action") or {}
        return "WebSearch", _clip(item.get("query") or action.get("query") or action.get("url") or "", 260)
    if t == "collabAgentToolCall":
        return f"Agent:{item.get('tool')}", _clip(item.get("prompt") or "", 260)
    if t == "imageView":
        return "ViewImage", _clip(item.get("path") or "", 260)
    if t == "imageGeneration":
        return "ImageGeneration", ""
    return None


def tool_result_from_item(item: dict[str, Any]) -> tuple[bool, str]:
    t = item.get("type")
    status = item.get("status")
    is_error = status in ("failed", "declined", "interrupted")
    if t == "commandExecution":
        code = item.get("exitCode")
        is_error = is_error or code not in (None, 0)
        out = item.get("aggregatedOutput") or ""
        if status == "declined":
            out = out or "declined"
        return is_error, _clip(out or f"exit code {code}")
    if t == "fileChange":
        diffs = "\n".join(str(c.get("diff") or "") for c in item.get("changes") or [] if isinstance(c, dict))
        return is_error, _clip(diffs or status or "done")
    if t == "mcpToolCall":
        return is_error or bool(item.get("error")), _clip(_mcp_result_text(item))
    if t == "dynamicToolCall":
        items = item.get("contentItems") or []
        text = "\n".join(str(c.get("text") or "") for c in items if isinstance(c, dict)) or status or "done"
        return is_error or item.get("success") is False, _clip(text)
    return is_error, _clip(status or "done")


def _user_text(content: list[Any]) -> str:
    parts = []
    for c in content or []:
        if not isinstance(c, dict):
            continue
        if c.get("type") == "text":
            parts.append(str(c.get("text") or ""))
        elif c.get("type") in ("image", "localImage"):
            parts.append("[image]")
    return "\n".join(parts).strip()


def turns_to_messages(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert app-server Turn objects (itemsView=full) to dashboard message dicts."""
    messages: list[dict[str, Any]] = []
    for turn in turns:
        base_ts = float(turn.get("startedAt") or 0)
        assistant: dict[str, Any] | None = None
        texts: list[str] = []
        reasoning: list[str] = []
        for item in turn.get("items") or []:
            ts = (item.get("startedAtMs") or 0) / 1000.0 or base_ts
            t = item.get("type")
            if t == "userMessage":
                text = _user_text(item.get("content") or [])
                if text:
                    messages.append(
                        {"role": "user", "content": text, "reasoning": "", "tool_events": [],
                         "status": "complete", "error": None, "created_at": ts}
                    )
                continue
            if assistant is None:
                assistant = {"role": "assistant", "content": "", "reasoning": "", "tool_events": [],
                             "status": "complete", "error": None, "created_at": ts}
            if t == "agentMessage":
                if item.get("text"):
                    texts.append(str(item["text"]).strip())
            elif t == "reasoning":
                r = "\n".join([*(item.get("summary") or []), *(item.get("content") or [])]).strip()
                if r:
                    reasoning.append(r)
            else:
                tool = tool_from_item(item)
                if tool:
                    is_err, out = tool_result_from_item(item)
                    assistant["tool_events"].append(
                        {"id": str(item.get("id") or ""), "name": tool[0], "summary": tool[1],
                         "status": "error" if is_err else "done", "output": out}
                    )
        status = turn.get("status")
        err = (turn.get("error") or {}).get("message") if turn.get("error") else None
        if assistant is None and (status in ("failed", "interrupted", "inProgress")):
            assistant = {"role": "assistant", "content": "", "reasoning": "", "tool_events": [],
                         "status": "complete", "error": None, "created_at": base_ts}
        if assistant is not None:
            assistant["content"] = "\n\n".join(t for t in texts if t)
            assistant["reasoning"] = "\n\n".join(reasoning)
            if status == "failed":
                assistant["status"], assistant["error"] = "error", err or "Codex turn failed"
            elif status == "interrupted":
                assistant["status"], assistant["error"] = "cancelled", err
            elif status == "inProgress":
                assistant["status"] = "streaming"
            messages.append(assistant)
    return messages


# --------------------------------------------------------------------------- engine
@dataclass
class _Pending:
    rpc_id: Any
    method: str
    params: dict[str, Any]


@dataclass
class _ActiveTurn:
    thread_id: str
    queue: asyncio.Queue[dict[str, Any]]
    turn_id: str | None = None
    started: asyncio.Event = field(default_factory=asyncio.Event)
    interrupt_requested: bool = False
    pending: dict[str, _Pending] = field(default_factory=dict)


class CodexEngine(SessionEngine):
    harness_id = "codex"
    capabilities = EngineCapabilities(
        shared_terminal=True, permission_prompts=True, token_streaming=True, list_sessions=True
    )

    def __init__(
        self,
        endpoint: str | None = None,
        transport_factory: TransportFactory | None = None,
        private_socket: Path | None = None,
        binary: str | None = None,
    ):
        self._mode = endpoint or os.environ.get("AOD_CODEX_APP_SERVER") or "auto"
        self._transport_factory = transport_factory or websocket_transport
        if private_socket is None:
            from app.config import settings

            private_socket = Path(settings.data_dir) / "run" / "codex-app-server.sock"
        self._private_socket = private_socket
        self._binary = binary
        self._client: AppServerClient | None = None
        self._endpoint: str | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._connect_lock = asyncio.Lock()
        self._active: dict[str, _ActiveTurn] = {}

    # ----- endpoint / lifecycle ---------------------------------------------------------
    def _resolve_endpoint(self) -> str:
        if self._proc is not None and self._proc.returncode is None:
            return f"unix://{self._private_socket}"
        mode = self._mode
        if mode.startswith(("unix://", "ws://", "wss://")):
            return mode
        if mode in ("auto", "daemon"):
            sock = daemon_socket_path()
            if _socket_alive(sock):
                return f"unix://{sock}"
            if mode == "daemon":
                raise EngineUnavailable(f"Codex app-server daemon is not running ({sock})")
        return f"unix://{self._private_socket}"

    def _codex_binary(self) -> str:
        binary = self._binary or shutil.which("codex")
        if not binary:
            raise EngineUnavailable("Codex CLI (`codex`) is not installed.")
        return binary

    async def _spawn_private(self) -> None:
        path = self._private_socket
        if _socket_alive(path):
            return  # left running by an earlier dashboard process; reuse it
        binary = self._codex_binary()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink() or path.exists():
            path.unlink()
        from app.services.tmux_pty import _clean_shell_env

        with open(path.parent / "codex-app-server.log", "ab") as logf:
            self._proc = await asyncio.create_subprocess_exec(
                binary, "app-server", "--listen", f"unix://{path}",
                stdin=asyncio.subprocess.DEVNULL, stdout=logf, stderr=logf,
                env=_clean_shell_env(), cwd=str(Path.home()), start_new_session=True,
            )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SPAWN_TIMEOUT
        while loop.time() < deadline:
            if self._proc.returncode is not None:
                raise EngineUnavailable(f"codex app-server exited with status {self._proc.returncode}")
            if _socket_alive(path):
                return
            await asyncio.sleep(0.1)
        raise EngineUnavailable("codex app-server did not open its socket in time")

    async def _get_client(self) -> AppServerClient:
        async with self._connect_lock:
            if self._client is not None and not self._client.closed:
                return self._client
            endpoint = self._resolve_endpoint()
            if endpoint == f"unix://{self._private_socket}" and self._transport_factory is websocket_transport:
                await self._spawn_private()
            try:
                transport = await asyncio.wait_for(self._transport_factory(endpoint), CONNECT_TIMEOUT)
            except (OSError, asyncio.TimeoutError) as exc:
                raise EngineUnavailable(f"cannot connect to codex app-server at {endpoint}: {exc}") from exc
            client = AppServerClient(transport)
            try:
                await client.initialize()
            except Exception:
                await client.close()
                raise
            self._client, self._endpoint = client, endpoint
            return client

    async def start(self) -> None:
        await self._get_client()

    async def shutdown(self) -> None:
        if self._client is not None:
            await self._client.close()
            self._client = None
        proc, self._proc = self._proc, None
        if proc is not None and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 5.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()

    # ----- turns ------------------------------------------------------------------------
    def _writer_conflict_hint(self, thread_id: str, exc: CodexRpcError) -> str:
        if "active writer" in exc.message:
            return (
                f"Codex thread {thread_id} is held by another Codex process that is not sharing the "
                "app-server (e.g. `codex --no-daemon`, `codex exec`, or a different server). Close it, "
                f"or reopen it as a shared client: {self.terminal_command(EngineSession(thread_id='', workspace='', provider_session_id=thread_id))}"
            )
        return f"Codex: {exc.message}"

    async def _ensure_loaded(self, client: AppServerClient, thread_id: str) -> None:
        if thread_id in client.loaded:
            return
        # Joins the live thread if this server already runs it (e.g. an attached TUI),
        # otherwise loads it from its rollout. Settings are applied per turn, not here.
        await client.request("thread/resume", {"threadId": thread_id, "excludeTurns": True})
        client.loaded.add(thread_id)

    def _turn_params(self, session: EngineSession, thread_id: str, prompt: str) -> dict[str, Any]:
        approval, _mode, sandbox_policy = map_permission_mode(session.permission_mode)
        params: dict[str, Any] = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": prompt, "text_elements": []}],
            "approvalPolicy": approval,
            "sandboxPolicy": sandbox_policy,
        }
        if session.model:
            params["model"] = session.model
        if effort := map_effort(session.effort):
            params["effort"] = effort
        return params

    async def send_turn(self, session: EngineSession, prompt: str) -> AsyncIterator[dict[str, Any]]:
        try:
            client = await self._get_client()
        except (EngineUnavailable, CodexRpcError) as exc:
            yield {"type": "error", "message": str(exc)}
            return

        thread_id = session.provider_session_id
        try:
            if not thread_id:
                approval, sandbox_mode, _ = map_permission_mode(session.permission_mode)
                start: dict[str, Any] = {"cwd": session.workspace, "approvalPolicy": approval, "sandbox": sandbox_mode}
                if session.model:
                    start["model"] = session.model
                res = await client.request("thread/start", start)
                thread_id = res["thread"]["id"]
                client.loaded.add(thread_id)
                session.provider_session_id = thread_id
                yield {"type": "session_bound", "provider_session_id": thread_id}
            else:
                await self._ensure_loaded(client, thread_id)
        except CodexRpcError as exc:
            yield {"type": "error", "message": self._writer_conflict_hint(thread_id or "?", exc)}
            return
        except EngineUnavailable as exc:
            yield {"type": "error", "message": str(exc)}
            return

        queue = client.subscribe(thread_id)
        active = _ActiveTurn(thread_id=thread_id, queue=queue)
        self._active[thread_id] = active
        try:
            try:
                res = await client.request("turn/start", self._turn_params(session, thread_id, prompt))
            except CodexRpcError as exc:
                yield {"type": "error", "message": self._writer_conflict_hint(thread_id, exc)}
                return
            except EngineUnavailable as exc:
                yield {"type": "error", "message": str(exc)}
                return
            active.turn_id = res["turn"]["id"]
            active.started.set()
            if active.interrupt_requested:
                with contextlib.suppress(Exception):
                    await client.request("turn/interrupt", {"threadId": thread_id, "turnId": active.turn_id})
            async for evt in self._pump(client, active):
                yield evt
        finally:
            client.unsubscribe(thread_id, queue)
            if self._active.get(thread_id) is active:
                self._active.pop(thread_id, None)

    async def _pump(self, client: AppServerClient, active: _ActiveTurn) -> AsyncIterator[dict[str, Any]]:
        turn_id = active.turn_id
        streamed: set[str] = set()  # items whose text arrived as deltas
        text_items: list[str] = []  # agentMessage item ids in order seen
        reasoning_items: set[str] = set()
        tools_started: set[str] = set()
        usage_in = usage_out = 0
        last_error: str | None = None

        def text_prefix(item_id: str) -> str:
            if item_id in text_items:
                return ""
            text_items.append(item_id)
            return "\n\n" if len(text_items) > 1 else ""

        while True:
            msg = await active.queue.get()
            if msg is _DISCONNECTED:
                yield {"type": "error", "message": "Lost connection to the Codex app-server during the turn."}
                return
            method = msg.get("method")
            params = msg.get("params") or {}

            if method == "aod/permissionResolved":
                yield {"type": "permission_resolved", **params}
                continue

            if "id" in msg:  # server -> client request
                if params.get("turnId") not in (None, turn_id):
                    continue  # another client's turn; let that client answer
                evt = await self._handle_server_request(client, active, msg)
                if evt:
                    yield evt
                continue

            if method == "serverRequest/resolved":
                rpc_id = params.get("requestId")
                for rid, p in list(active.pending.items()):
                    if p.rpc_id == rpc_id:
                        active.pending.pop(rid, None)
                        yield {"type": "permission_resolved", "request_id": rid, "decision": "external"}
                continue

            if method == "turn/completed":
                turn = params.get("turn") or {}
                if turn.get("id") != turn_id:
                    continue
                status = turn.get("status")
                if status == "interrupted" or (active.interrupt_requested and status != "completed"):
                    yield {"type": "cancelled"}
                    return
                if status == "failed":
                    err = (turn.get("error") or {}).get("message") or last_error or "Codex turn failed"
                    yield {"type": "error", "message": err}
                    return
                yield {"type": "usage", "cost_usd": 0.0, "input_tokens": usage_in, "output_tokens": usage_out}
                return

            if params.get("turnId") != turn_id:
                continue

            if method == "item/agentMessage/delta":
                item_id = params.get("itemId") or ""
                delta = params.get("delta") or ""
                if delta:
                    prefix = text_prefix(item_id)
                    streamed.add(item_id)
                    yield {"type": "text_delta", "text": prefix + delta}
            elif method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
                item_id = params.get("itemId") or ""
                if params.get("delta"):
                    streamed.add(item_id)
                    reasoning_items.add(item_id)
                    yield {"type": "reasoning_delta", "text": params["delta"]}
            elif method == "item/reasoning/summaryPartAdded":
                if params.get("itemId") in reasoning_items:
                    yield {"type": "reasoning_delta", "text": "\n\n"}
            elif method == "item/started":
                item = params.get("item") or {}
                tool = tool_from_item(item)
                if tool and item.get("id") not in tools_started:
                    tools_started.add(item.get("id"))
                    yield {"type": "tool_use", "id": str(item.get("id")), "name": tool[0],
                           "summary": tool[1], "status": "running"}
            elif method == "item/completed":
                item = params.get("item") or {}
                item_id = str(item.get("id") or "")
                itype = item.get("type")
                if itype == "agentMessage":
                    if item_id not in streamed and item.get("text"):
                        yield {"type": "text_delta", "text": text_prefix(item_id) + str(item["text"])}
                elif itype == "reasoning":
                    if item_id not in streamed:
                        text = "\n".join([*(item.get("summary") or []), *(item.get("content") or [])]).strip()
                        if text:
                            yield {"type": "reasoning_delta", "text": text + "\n"}
                    else:
                        yield {"type": "reasoning_delta", "text": "\n"}
                else:
                    tool = tool_from_item(item)
                    if tool:
                        if item_id not in tools_started:
                            tools_started.add(item_id)
                            yield {"type": "tool_use", "id": item_id, "name": tool[0],
                                   "summary": tool[1], "status": "running"}
                        is_err, out = tool_result_from_item(item)
                        yield {"type": "tool_result", "id": item_id, "is_error": is_err, "output": out}
            elif method == "thread/tokenUsage/updated":
                last = (params.get("tokenUsage") or {}).get("last") or {}
                usage_in += int(last.get("inputTokens") or 0)
                usage_out += int(last.get("outputTokens") or 0)
            elif method == "error":
                if not params.get("willRetry"):
                    last_error = str((params.get("error") or {}).get("message") or "Codex error")

    async def _handle_server_request(
        self, client: AppServerClient, active: _ActiveTurn, msg: dict[str, Any]
    ) -> dict[str, Any] | None:
        method = msg.get("method") or ""
        params = msg.get("params") or {}
        rpc_id = msg["id"]
        if method not in _APPROVAL_METHODS:
            # The dashboard can't render these yet; decline so the turn doesn't hang.
            if method == "mcpServer/elicitation/request":
                await client.respond(rpc_id, {"action": "decline", "content": None, "_meta": None})
            elif method == "item/tool/requestUserInput":
                await client.respond(rpc_id, {"answers": {}})
            elif method == "item/tool/call":
                await client.respond(rpc_id, {"contentItems": [], "success": False})
            else:
                await client.respond_error(rpc_id, -32601, f"{method} is not supported by this client")
            return None

        request_id = f"{active.turn_id}:{rpc_id}"
        active.pending[request_id] = _Pending(rpc_id=rpc_id, method=method, params=params)
        reason = params.get("reason")
        options: list[str] = ["allow_once", "allow_always", "deny"]
        if method == "item/commandExecution/requestApproval":
            tool = "Shell"
            summary = _command_summary(params) if params.get("commandActions") else str(params.get("command") or "")
            avail = params.get("availableDecisions")
            if isinstance(avail, list) and not any(
                d == "acceptForSession" or (isinstance(d, dict) and "acceptWithExecpolicyAmendment" in d) for d in avail
            ):
                options.remove("allow_always")
        elif method == "item/fileChange/requestApproval":
            tool, summary = "Edit", params.get("grantRoot") or "apply file changes"
        elif method == "item/permissions/requestApproval":
            tool, summary = "Permissions", _clip(params.get("permissions") or {}, 400)
        elif method == "execCommandApproval":
            tool, summary = "Shell", " ".join(map(str, params.get("command") or []))
        else:  # applyPatchApproval
            tool, summary = "Edit", ", ".join((params.get("fileChanges") or {}).keys())
        if reason:
            summary = f"{summary}\n{reason}" if summary else str(reason)
        return {"type": "permission_request", "request_id": request_id, "tool": tool,
                "summary": _clip(summary, 1000), "options": options}

    @staticmethod
    def _decision_payload(pending: _Pending, decision: PermissionDecision) -> Any:
        m, p = pending.method, pending.params
        if m == "item/commandExecution/requestApproval":
            avail = p.get("availableDecisions")
            if decision == "allow_once":
                choice: Any = "accept"
            elif decision == "allow_always":
                choice = "accept"
                if not isinstance(avail, list) or "acceptForSession" in avail:
                    choice = "acceptForSession"
                else:
                    choice = next(
                        (d for d in avail if isinstance(d, dict) and "acceptWithExecpolicyAmendment" in d), "accept"
                    )
            else:
                choice = "decline" if not isinstance(avail, list) or "decline" in avail else "cancel"
            return {"decision": choice}
        if m == "item/fileChange/requestApproval":
            return {"decision": {"allow_once": "accept", "allow_always": "acceptForSession", "deny": "decline"}[decision]}
        if m == "item/permissions/requestApproval":
            if decision == "deny":
                return {"permissions": {}, "scope": "turn"}
            requested = {k: v for k, v in (p.get("permissions") or {}).items() if v is not None}
            return {"permissions": requested, "scope": "session" if decision == "allow_always" else "turn"}
        # v1 execCommandApproval / applyPatchApproval
        return {
            "decision": {
                "allow_once": "approved",
                "allow_always": "approved_for_session",
                "deny": {"denied": {"rejection": "Denied from the dashboard"}},
            }[decision]
        }

    async def respond_permission(
        self, session: EngineSession, request_id: str, decision: PermissionDecision
    ) -> None:
        active = self._active.get(session.provider_session_id or "")
        pending = active.pending.pop(request_id, None) if active else None
        if active is None or pending is None:
            raise KeyError(f"no pending Codex approval {request_id!r}")
        client = await self._get_client()
        await client.respond(pending.rpc_id, self._decision_payload(pending, decision))
        active.queue.put_nowait(
            {"method": "aod/permissionResolved", "params": {"request_id": request_id, "decision": decision}}
        )

    async def interrupt(self, session: EngineSession) -> None:
        active = self._active.get(session.provider_session_id or "")
        if active is None:
            return
        active.interrupt_requested = True
        if not active.started.is_set():
            return  # send_turn interrupts as soon as turn/start returns
        client = await self._get_client()
        try:
            await client.request("turn/interrupt", {"threadId": active.thread_id, "turnId": active.turn_id})
        except CodexRpcError as exc:
            log.info("codex turn/interrupt failed: %s", exc)

    # ----- ground truth -----------------------------------------------------------------
    async def load_history(self, provider_session_id: str) -> list[dict[str, Any]]:
        turns: list[dict[str, Any]] = []
        try:
            client = await self._get_client()
            cursor: str | None = None
            for _ in range(500):
                params: dict[str, Any] = {
                    "threadId": provider_session_id, "itemsView": "full", "sortDirection": "asc", "limit": 100,
                }
                if cursor:
                    params["cursor"] = cursor
                res = await client.request("thread/turns/list", params)
                turns.extend(res.get("data") or [])
                cursor = res.get("nextCursor")
                if not cursor:
                    break
        except (EngineUnavailable, CodexRpcError, asyncio.TimeoutError) as exc:
            log.info("codex thread/turns/list failed for %s: %s; falling back to rollout", provider_session_id, exc)
            turns = []
        if turns:
            return turns_to_messages(turns)
        from app.services.transcript_sync import _load_codex_transcript

        return await asyncio.to_thread(_load_codex_transcript, provider_session_id)

    async def list_native_sessions(self, workspace: str | None = None, limit: int = 50) -> list[NativeSession]:
        try:
            client = await self._get_client()
        except (EngineUnavailable, CodexRpcError) as exc:
            log.info("codex list_native_sessions unavailable: %s", exc)
            return []
        out: list[NativeSession] = []
        cursor: str | None = None
        while len(out) < limit:
            params: dict[str, Any] = {
                "limit": min(100, limit - len(out)),
                "sortKey": "updated_at",
                "sortDirection": "desc",
                "sourceKinds": LIST_SOURCE_KINDS,
            }
            if workspace:
                params["cwd"] = workspace
            if cursor:
                params["cursor"] = cursor
            res = await client.request("thread/list", params)
            for t in res.get("data") or []:
                if t.get("parentThreadId"):
                    continue
                title = (t.get("name") or t.get("preview") or t["id"]).strip().splitlines()[0][:120]
                out.append(
                    NativeSession(
                        harness_id=self.harness_id,
                        provider_session_id=t["id"],
                        title=title,
                        workspace=t.get("cwd"),
                        updated_at=float(t.get("updatedAt") or t.get("createdAt") or 0),
                        extra={
                            "source": t.get("source"),
                            "model": t.get("model"),
                            "status": (t.get("status") or {}).get("type"),
                            "created_at": t.get("createdAt"),
                            "path": t.get("path"),
                            "cli_version": t.get("cliVersion"),
                            "originator": t.get("originator"),
                        },
                    )
                )
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return out[:limit]

    # ----- terminal ---------------------------------------------------------------------
    def terminal_command(self, session: EngineSession) -> str:
        """Attach the TUI to the same app-server as a second client of the live thread."""
        try:
            endpoint = self._endpoint if self._client is not None and not self._client.closed else self._resolve_endpoint()
        except EngineUnavailable:
            endpoint = f"unix://{self._private_socket}"
        parts = ["codex", "--remote", shlex.quote(endpoint)]
        if session.provider_session_id:
            parts += ["resume", shlex.quote(session.provider_session_id)]
        elif session.workspace:
            parts += ["-C", shlex.quote(session.workspace)]
        return " ".join(parts)

    async def release_for_terminal(self, session: EngineSession) -> None:
        """Shared engine: the TUI joins the same server, nothing to release."""

    async def reclaim_from_terminal(self, session: EngineSession) -> None:
        """Shared engine: nothing to reclaim; a non-shared writer surfaces as a turn error."""


ENGINE_CLASS = CodexEngine
