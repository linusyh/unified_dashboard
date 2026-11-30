"""Antigravity (`agy`) live engine over the Agent Client Protocol (`agy acp`).

Why ACP (verified against agy 1.5.19):

* `initialize` advertises `loadSession`, `sessionCapabilities.{resume,load,list,close}`.
  `session/resume` re-opens an existing conversation without replaying it, and the ids it
  takes are the same conversation ids `agy --resume=<id>` and `agy conversations list` use
  (one id space, one transcript: turns from ACP and from the TUI interleave linearly).
* One `agy acp` process serves many prompts, so it is a persistent single writer.
* It streams `session/update` notifications (`agent_message_chunk`, `agent_thought_chunk`,
  `tool_call`, `tool_call_update`), asks `session/request_permission` (options with kinds
  `allow_once` / `reject_once`), and honours `session/cancel` (prompt resolves with
  `stopReason: "cancelled"`).
* Model / effort / mode are per-process session state: `session/set_model` (ids from
  `agy models`, e.g. `gemini-3.8-flash-low`), `session/set_config_option` `thought_level`
  (low|medium|high|xhigh) and `session/set_mode` (default|accept-edits|auto|plan). They are
  NOT restored by `session/resume`, so they are applied every time a process opens a session.

Single-writer protocol: agy's TUI takes an exclusive `flock` on
`~/.gemini/antigravity-cli/presence/<id>.lock` and warns "Conversation already open" when it
finds it held. `agy acp` does not take that lock, so this engine takes it on the worker's
behalf while the dashboard owns the session — a TUI opened by hand then warns instead of
silently forking — and uses `/proc/locks` plus command lines to find other writers.

The TUI exits cleanly on SIGTERM (prints "Resume with ...", conversation intact); keystroke
injection (`/exit`) is not used because it gets appended to whatever is in the composer.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import logging
import os
import shlex
import shutil
import signal
import sqlite3
import time
from collections.abc import AsyncIterator
from datetime import datetime, timezone, UTC
from pathlib import Path
from typing import Any

import psutil

from app.services.tmux_pty import _clean_shell_env, _run_tmux, resolve_thread_tmux_name
from app.services.transcript_sync import _agy_key, _unwrap_agy_user_content

from .base import (
    EngineCapabilities,
    EngineSession,
    NativeSession,
    PermissionDecision,
    SessionEngine,
)

log = logging.getLogger(__name__)

HARNESS_ID = "antigravity"

# Dashboard permission_mode -> agy mode id. Anything else (incl. "default") -> "default".
_MODE_MAP = {"auto": "auto", "acceptEdits": "accept-edits", "plan": "plan", "bypass": "default"}
_TERMINAL_MODE_FLAG = {"auto": "auto", "acceptEdits": "accept-edits", "plan": "plan"}
_EFFORT_MAP = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "xhigh"}

_STOP_ERRORS = {
    "max_tokens": "The model hit its output token limit.",
    "max_turn_requests": "The turn hit agy's model-request limit.",
    "refusal": "The model refused to continue.",
}


class WriterConflictError(RuntimeError):
    """Another live writer (not managed by the dashboard) holds the conversation."""


def _agy_data_dir() -> Path:
    return Path.home() / ".gemini" / "antigravity-cli"


def _is_agy_argv(argv: list[str]) -> bool:
    return bool(argv) and os.path.basename(argv[0]) in ("agy", "antigravity", "antigravity-cli")


class _AcpError(RuntimeError):
    def __init__(self, method: str, error: dict[str, Any]):
        self.code = error.get("code")
        self.data = error.get("data")
        super().__init__(f"{method}: {error.get('message') or error}")


class _Worker:
    """One `agy acp` process owning one conversation for one dashboard thread."""

    def __init__(self, thread_id: str) -> None:
        self.thread_id = thread_id
        self.proc: asyncio.subprocess.Process | None = None
        self.session_id: str | None = None
        self.workspace: str | None = None
        self.bypass = False
        self.applied: dict[str, str | None] = {}
        self.last_used = time.monotonic()
        self.turn_queue: asyncio.Queue[dict[str, Any]] | None = None
        self.busy = False
        self.interrupted = False
        self.turn_seq = 0
        self.lock = asyncio.Lock()
        self.permissions: dict[str, tuple[Any, list[dict[str, Any]]]] = {}
        self.presence_fd: int | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._reader: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self.stderr_tail: list[str] = []
        self.eof = False

    # ----- process & JSON-RPC plumbing ---------------------------------------------------
    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None and not self.eof

    async def spawn(self, cmd: list[str], cwd: str) -> None:
        self.proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_clean_shell_env(),
            limit=64 * 1024 * 1024,
            close_fds=True,
            start_new_session=True,  # no dashboard-terminal signals; we stop it explicitly
        )
        self._reader = asyncio.create_task(self._read_loop())
        self._stderr_task = asyncio.create_task(self._drain_stderr())

    async def _drain_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        while True:
            line = await self.proc.stderr.readline()
            if not line:
                return
            self.stderr_tail.append(line.decode("utf-8", errors="replace").rstrip())
            del self.stderr_tail[:-20]

    async def _write(self, obj: dict[str, Any]) -> None:
        if not self.alive or self.proc is None or self.proc.stdin is None:
            raise RuntimeError("agy acp process is not running")
        self.proc.stdin.write((json.dumps(obj) + "\n").encode())
        await self.proc.stdin.drain()

    async def call(self, method: str, params: dict[str, Any], timeout: float | None = 60.0) -> Any:
        self._next_id += 1
        rid = self._next_id
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            msg = await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(rid, None)
        if "error" in msg:
            raise _AcpError(method, msg["error"] or {})
        return msg.get("result")

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._write({"jsonrpc": "2.0", "method": method, "params": params})

    async def respond(self, rid: Any, result: dict[str, Any] | None = None, error: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": rid}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result or {}
        with contextlib.suppress(Exception):
            await self._write(msg)

    async def _read_loop(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                raw = await self.proc.stdout.readline()
                if not raw:
                    break
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                method = msg.get("method")
                if method is None and "id" in msg:
                    fut = self._pending.get(msg["id"])
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
                elif method == "session/update":
                    if self.turn_queue is not None:
                        self.turn_queue.put_nowait({"kind": "update", "params": msg.get("params") or {}})
                elif method == "session/request_permission" and "id" in msg:
                    await self._on_permission(msg)
                elif "id" in msg:
                    # fs/* and terminal/*: we advertise neither capability.
                    await self.respond(msg["id"], error={"code": -32601, "message": f"{method} not supported"})
        finally:
            self.eof = True
            err = RuntimeError("agy acp exited: " + (" | ".join(self.stderr_tail[-4:]) or "no output"))
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(err)
            if self.turn_queue is not None:
                self.turn_queue.put_nowait({"kind": "exited"})

    async def _on_permission(self, msg: dict[str, Any]) -> None:
        params = msg.get("params") or {}
        options = [o for o in params.get("options") or [] if isinstance(o, dict)]
        if self.turn_queue is None or not self.busy:
            await self.respond(msg["id"], {"outcome": {"outcome": "cancelled"}})
            return
        request_id = str(msg["id"])
        self.permissions[request_id] = (msg["id"], options)
        self.turn_queue.put_nowait(
            {"kind": "permission", "request_id": request_id, "tool": params.get("toolCall") or {}, "options": options}
        )

    async def cancel_pending_permissions(self) -> None:
        for request_id, (rid, _opts) in list(self.permissions.items()):
            self.permissions.pop(request_id, None)
            await self.respond(rid, {"outcome": {"outcome": "cancelled"}})

    def acquire_presence(self, data_dir: Path) -> bool:
        """Take agy's own per-conversation presence lock (what the TUI uses)."""
        if self.presence_fd is not None or not self.session_id:
            return True
        lock_dir = data_dir / "presence"
        try:
            lock_dir.mkdir(parents=True, exist_ok=True)
            fd = os.open(lock_dir / f"{self.session_id}.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        except OSError:
            return True  # best effort: the lock is a courtesy signal for TUIs
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self.presence_fd = fd
        return True

    def release_presence(self) -> None:
        if self.presence_fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self.presence_fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(self.presence_fd)
            self.presence_fd = None

    async def close(self) -> None:
        """End the owned process cleanly: EOF on stdin, then SIGTERM, then SIGKILL."""
        proc = self.proc
        if proc is not None and proc.returncode is None:  # also after stdout EOF
            with contextlib.suppress(Exception):
                await self.cancel_pending_permissions()
            if proc.stdin is not None:
                with contextlib.suppress(Exception):
                    proc.stdin.close()
            for action, wait_s in ((None, 3.0), ("terminate", 3.0), ("kill", 2.0)):
                if action is not None and proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        getattr(proc, action)()
                try:
                    await asyncio.wait_for(proc.wait(), wait_s)
                    break
                except TimeoutError:
                    continue
        for task in (self._reader, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        self.release_presence()
        self.proc = None


class AntigravityEngine(SessionEngine):
    harness_id = HARNESS_ID
    capabilities = EngineCapabilities(
        shared_terminal=False, permission_prompts=True, token_streaming=True, list_sessions=True
    )

    # Overridable (tests point these at fakes / sandboxes).
    agy_command: list[str] | None = None  # default: [which("agy"), "acp"]
    idle_timeout_s = 900.0
    reap_interval_s = 30.0
    init_timeout_s = 90.0
    cancel_grace_s = 10.0

    def __init__(self) -> None:
        self._workers: dict[str, _Worker] = {}
        self._reaper: asyncio.Task[None] | None = None
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self.data_dir: Path = _agy_data_dir()
        self.ide_data_dir: Path = Path.home() / ".gemini" / "antigravity"

    # ----- lifecycle -------------------------------------------------------------------
    async def start(self) -> None:
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.create_task(self._reap_loop())

    async def shutdown(self) -> None:
        if self._reaper is not None:
            self._reaper.cancel()
            with contextlib.suppress(BaseException):
                await self._reaper
            self._reaper = None
        for task in list(self._bg_tasks):
            task.cancel()
        workers = list(self._workers.values())
        self._workers.clear()
        for w in workers:
            if w.busy:
                with contextlib.suppress(Exception):
                    await self._send_cancel(w)
            await w.close()

    async def _reap_loop(self) -> None:
        while True:
            await asyncio.sleep(self.reap_interval_s)
            await self.reap_idle()

    async def reap_idle(self) -> int:
        """Close workers idle longer than `idle_timeout_s`. Returns how many were closed."""
        now = time.monotonic()
        closed = 0
        for tid, w in list(self._workers.items()):
            if not w.alive and not w.busy:
                self._workers.pop(tid, None)
                await w.close()
            elif not w.busy and not w.lock.locked() and now - w.last_used > self.idle_timeout_s:
                self._workers.pop(tid, None)
                await w.close()
                closed += 1
        return closed

    def _command(self, bypass: bool) -> list[str] | None:
        if self.agy_command is not None:
            cmd = list(self.agy_command)
        else:
            agy = shutil.which("agy")
            if not agy:
                return None
            cmd = [agy, "acp"]
        if bypass:
            cmd.append("--dangerously-skip-permissions")
        return cmd

    def worker_pid(self, thread_id: str) -> int | None:
        w = self._workers.get(thread_id)
        return w.proc.pid if w is not None and w.alive and w.proc is not None else None

    # ----- worker setup ----------------------------------------------------------------
    async def _ensure_worker(self, session: EngineSession) -> tuple[_Worker, list[dict[str, Any]]]:
        """Return a ready worker bound to the session's conversation, plus events to emit."""
        events: list[dict[str, Any]] = []
        bypass = session.permission_mode == "bypass"
        w = self._workers.get(session.thread_id)
        if w is not None and (
            not w.alive
            or w.bypass != bypass
            or w.workspace != session.workspace
            or (session.provider_session_id and w.session_id and w.session_id != session.provider_session_id)
        ):
            self._workers.pop(session.thread_id, None)
            await w.close()
            w = None

        if w is None:
            if session.provider_session_id:
                self._assert_no_foreign_writer(session.provider_session_id, session.thread_id)
            cmd = self._command(bypass)
            if cmd is None:
                raise RuntimeError("`agy` CLI not found on PATH")
            w = _Worker(session.thread_id)
            w.workspace = session.workspace
            w.bypass = bypass
            try:
                await w.spawn(cmd, session.workspace)
                await w.call(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                        "clientInfo": {"name": "agent-ops-dashboard", "version": "0.1"},
                    },
                    self.init_timeout_s,
                )
                open_params = {"cwd": session.workspace, "mcpServers": []}
                if session.provider_session_id:
                    w.session_id = session.provider_session_id
                    try:
                        await w.call("session/resume", {**open_params, "sessionId": w.session_id}, self.init_timeout_s)
                    except _AcpError as exc:
                        if exc.code != -32601:  # resume unsupported -> load (replays history; ignored)
                            raise
                        await w.call("session/load", {**open_params, "sessionId": w.session_id}, self.init_timeout_s)
                else:
                    res = await w.call("session/new", open_params, self.init_timeout_s)
                    w.session_id = str((res or {}).get("sessionId") or "")
                    if not w.session_id:
                        raise RuntimeError("agy acp returned no sessionId")
                    events.append({"type": "session_bound", "provider_session_id": w.session_id})
                if not w.acquire_presence(self.data_dir):
                    raise WriterConflictError(
                        f"Antigravity conversation {w.session_id} is already open in another agy instance "
                        "(presence lock held). Close that terminal first."
                    )
            except BaseException:
                await w.close()
                raise
            self._workers[session.thread_id] = w
        elif session.provider_session_id is None and w.session_id:
            events.append({"type": "session_bound", "provider_session_id": w.session_id})

        await self._apply_settings(w, session)
        return w, events

    async def _apply_settings(self, w: _Worker, session: EngineSession) -> None:
        sid = w.session_id
        assert sid
        if session.model and w.applied.get("model") != session.model:
            try:
                await w.call("session/set_model", {"sessionId": sid, "modelId": session.model}, 20)
            except _AcpError:
                await w.call(
                    "session/set_config_option", {"sessionId": sid, "configId": "model", "value": session.model}, 20
                )
            w.applied["model"] = session.model
            w.applied.pop("effort", None)  # model ids carry a thinking level; re-apply effort
        effort = _EFFORT_MAP.get(session.effort or "")
        if effort and w.applied.get("effort") != effort:
            try:
                await w.call(
                    "session/set_config_option",
                    {"sessionId": sid, "configId": "thought_level", "value": effort},
                    20,
                )
            except _AcpError as exc:
                log.info("agy: thought_level=%s rejected (%s); keeping model default", effort, exc)
            w.applied["effort"] = effort
        mode = _MODE_MAP.get(session.permission_mode, "default")
        if w.applied.get("mode_requested") != mode:
            applied = mode
            try:
                await w.call("session/set_mode", {"sessionId": sid, "modeId": mode}, 20)
            except _AcpError as exc:
                # e.g. "auto is not available for this account": fall back like the CLI does.
                log.info("agy: mode %s unavailable (%s); continuing in default mode", mode, exc)
                applied = "default"
                with contextlib.suppress(_AcpError):
                    await w.call("session/set_mode", {"sessionId": sid, "modeId": "default"}, 20)
            w.applied["mode_requested"] = mode
            w.applied["mode"] = applied

    # ----- turns -----------------------------------------------------------------------
    async def send_turn(self, session: EngineSession, prompt: str) -> AsyncIterator[dict[str, Any]]:  # type: ignore[override]
        await self.start()
        w0 = self._workers.get(session.thread_id)
        if w0 is not None and w0.busy:
            yield {"type": "error", "message": "A turn is already running on this thread."}
            return
        try:
            w, events = await self._ensure_worker(session)
        except Exception as exc:
            yield {"type": "error", "message": str(exc) or exc.__class__.__name__}
            return
        for evt in events:
            yield evt

        async with w.lock:
            w.busy = True
            w.interrupted = False
            w.turn_seq += 1
            w.turn_queue = asyncio.Queue()
            w.last_used = time.monotonic()
            queue = w.turn_queue
            prompt_task = asyncio.create_task(
                w.call(
                    "session/prompt",
                    {"sessionId": w.session_id, "prompt": [{"type": "text", "text": prompt}]},
                    timeout=None,
                )
            )
            prompt_task.add_done_callback(lambda _t: queue.put_nowait({"kind": "done"}))
            tools: dict[str, dict[str, Any]] = {}
            finished = False
            try:
                while True:
                    item = await queue.get()
                    kind = item["kind"]
                    if kind == "update":
                        for evt in self._map_update(item["params"], tools):
                            yield evt
                    elif kind == "permission":
                        yield self._permission_event(item)
                    elif kind == "resolved":
                        yield {"type": "permission_resolved", "request_id": item["request_id"], "decision": item["decision"]}
                    elif kind == "done":
                        # Drain anything the reader queued before the response.
                        while not queue.empty():
                            extra = queue.get_nowait()
                            if extra["kind"] == "update":
                                for evt in self._map_update(extra["params"], tools):
                                    yield evt
                        for evt in self._finish(prompt_task, w):
                            yield evt
                        finished = True
                        return
                    elif kind == "exited":
                        if not prompt_task.done():
                            prompt_task.cancel()
                        if w.interrupted:
                            yield {"type": "cancelled"}
                        else:
                            tail = " | ".join(w.stderr_tail[-6:])
                            yield {"type": "error", "message": f"agy acp exited mid-turn{': ' + tail if tail else ''}"}
                        finished = True
                        return
            finally:
                w.busy = False
                w.turn_queue = None
                w.last_used = time.monotonic()
                await w.cancel_pending_permissions()
                if not finished and not prompt_task.done():
                    # Consumer went away mid-turn: stop the turn so the writer is idle again.
                    with contextlib.suppress(Exception):
                        await w.notify("session/cancel", {"sessionId": w.session_id})
                    with contextlib.suppress(BaseException):
                        await asyncio.wait_for(asyncio.shield(prompt_task), self.cancel_grace_s)
                if not prompt_task.done():
                    prompt_task.cancel()
                elif not prompt_task.cancelled():
                    prompt_task.exception()  # mark retrieved
                if not w.alive:
                    self._workers.pop(session.thread_id, None)
                    await w.close()

    def _finish(self, prompt_task: asyncio.Task[Any], w: _Worker) -> list[dict[str, Any]]:
        exc = prompt_task.exception() if not prompt_task.cancelled() else None
        if prompt_task.cancelled() or (exc is not None and w.interrupted):
            return [{"type": "cancelled"}]
        if exc is not None:
            return [{"type": "error", "message": str(exc)}]
        result = prompt_task.result() or {}
        out: list[dict[str, Any]] = []
        usage = result.get("usage") or {}
        if usage:
            out.append(
                {
                    "type": "usage",
                    "cost_usd": 0.0,
                    "input_tokens": int(usage.get("inputTokens") or 0),
                    "output_tokens": int(usage.get("outputTokens") or 0),
                }
            )
        stop = result.get("stopReason")
        if stop == "cancelled" or w.interrupted:
            out.append({"type": "cancelled"})
        elif stop in _STOP_ERRORS:
            out.append({"type": "error", "message": _STOP_ERRORS[stop]})
        return out

    @staticmethod
    def _tool_summary(u: dict[str, Any]) -> str:
        raw = u.get("rawInput") or u.get("args") or {}
        if isinstance(raw, dict) and raw.get("toolSummary") and u.get("title"):
            return f"{raw['toolSummary']}: {u['title']}"[:220]
        return str(u.get("title") or (raw.get("toolSummary") if isinstance(raw, dict) else "") or u.get("kind") or "")[:220]

    @staticmethod
    def _tool_output(u: dict[str, Any]) -> str:
        raw = u.get("rawOutput")
        if isinstance(raw, dict) and raw.get("output") is not None:
            return str(raw["output"])[:2000]
        parts: list[str] = []
        for c in u.get("content") or []:
            inner = c.get("content") if isinstance(c, dict) else None
            if isinstance(inner, dict) and inner.get("type") == "text":
                parts.append(str(inner.get("text") or ""))
            elif isinstance(c, dict) and c.get("type") == "diff":
                parts.append(f"diff: {c.get('path')}")
        if parts:
            return "\n".join(parts)[:2000]
        if raw is not None:
            return (raw if isinstance(raw, str) else json.dumps(raw))[:2000]
        return str(u.get("status") or "")

    def _map_update(self, params: dict[str, Any], tools: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        u = params.get("update") or {}
        kind = u.get("sessionUpdate")
        content = u.get("content")
        if kind == "agent_message_chunk" and isinstance(content, dict) and content.get("type") == "text":
            return [{"type": "text_delta", "text": str(content.get("text") or "")}] if content.get("text") else []
        if kind == "agent_thought_chunk" and isinstance(content, dict) and content.get("type") == "text":
            return [{"type": "reasoning_delta", "text": str(content.get("text") or "")}] if content.get("text") else []
        if kind in ("tool_call", "tool_call_update"):
            tid = str(u.get("toolCallId") or "")
            if not tid:
                return []
            out: list[dict[str, Any]] = []
            state = tools.get(tid)
            if state is None:
                state = tools[tid] = {"done": False}
                out.append(
                    {
                        "type": "tool_use",
                        "id": tid,
                        "name": str(u.get("name") or u.get("kind") or "tool"),
                        "summary": self._tool_summary(u),
                        "status": "running",
                    }
                )
            status = u.get("status")
            if status in ("completed", "failed") and not state["done"]:
                state["done"] = True
                out.append(
                    {"type": "tool_result", "id": tid, "is_error": status == "failed", "output": self._tool_output(u)}
                )
            return out
        return []

    @staticmethod
    def _permission_event(item: dict[str, Any]) -> dict[str, Any]:
        tool = item["tool"] if isinstance(item["tool"], dict) else {}
        kinds = {o.get("kind") for o in item["options"]}
        options: list[str] = []
        if "allow_once" in kinds:
            options.append("allow_once")
        if "allow_always" in kinds:
            options.append("allow_always")
        if kinds & {"reject_once", "reject_always"}:
            options.append("deny")
        raw = tool.get("rawInput") or tool.get("args") or {}
        summary = str(tool.get("title") or (raw.get("toolSummary") if isinstance(raw, dict) else "") or "")
        return {
            "type": "permission_request",
            "request_id": item["request_id"],
            "tool": str(tool.get("name") or tool.get("kind") or "tool"),
            "summary": summary[:300],
            "options": options or ["allow_once", "deny"],
        }

    async def respond_permission(
        self, session: EngineSession, request_id: str, decision: PermissionDecision
    ) -> None:
        w = self._workers.get(session.thread_id)
        if w is None or request_id not in w.permissions:
            raise KeyError(f"No pending Antigravity permission request {request_id!r}")
        rid, options = w.permissions.pop(request_id)
        wanted = {
            "allow_once": ("allow_once", "allow_always"),
            "allow_always": ("allow_always", "allow_once"),
            "deny": ("reject_once", "reject_always"),
        }[decision]
        option_id = None
        for kind in wanted:
            option_id = next((o.get("optionId") for o in options if o.get("kind") == kind), None)
            if option_id:
                break
        if option_id is None:
            await w.respond(rid, {"outcome": {"outcome": "cancelled"}})
        else:
            await w.respond(rid, {"outcome": {"outcome": "selected", "optionId": option_id}})
        if w.turn_queue is not None:
            w.turn_queue.put_nowait({"kind": "resolved", "request_id": request_id, "decision": decision})

    async def _send_cancel(self, w: _Worker) -> None:
        w.interrupted = True
        await w.cancel_pending_permissions()
        await w.notify("session/cancel", {"sessionId": w.session_id})

    async def interrupt(self, session: EngineSession) -> None:
        w = self._workers.get(session.thread_id)
        if w is None or not w.busy:
            return
        seq = w.turn_seq
        with contextlib.suppress(Exception):
            await self._send_cancel(w)

        async def _watchdog() -> None:
            # If agy ignores session/cancel, end the process so send_turn still returns.
            await asyncio.sleep(self.cancel_grace_s)
            if w.busy and w.turn_seq == seq and w.alive and w.proc is not None:
                with contextlib.suppress(ProcessLookupError):
                    w.proc.terminate()

        task = asyncio.create_task(_watchdog())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    # ----- ground truth ----------------------------------------------------------------
    def _transcript_path(self, provider_session_id: str) -> Path | None:
        for root in (self.data_dir, self.ide_data_dir):
            logs = root / "brain" / provider_session_id / ".system_generated" / "logs"
            for name in ("transcript_full.jsonl", "transcript.jsonl"):
                if (logs / name).is_file():
                    return logs / name
        return None

    async def load_history(self, provider_session_id: str) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._load_history_sync, provider_session_id)

    def _load_history_sync(self, provider_session_id: str) -> list[dict[str, Any]]:
        if not _safe_id(provider_session_id):
            return []
        path = self._transcript_path(provider_session_id)
        if path is None:
            return []
        messages: list[dict[str, Any]] = []
        base_ts = path.stat().st_mtime
        current: dict[str, Any] | None = None
        open_tools: list[dict[str, Any]] = []

        def assistant(ts: float, rec: dict[str, Any]) -> dict[str, Any]:
            nonlocal current
            if current is None:
                current = {
                    "role": "assistant",
                    "content": "",
                    "reasoning": "",
                    "tool_events": [],
                    "status": "complete",
                    "error": None,
                    "created_at": ts,
                    **_agy_key(rec),
                }
                messages.append(current)
            return current

        for idx, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines()):
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            rtype = rec.get("type")
            ts = _parse_ts(rec.get("created_at"), base_ts + idx * 0.001)
            if rtype == "USER_INPUT":
                text = _unwrap_agy_user_content(str(rec.get("content") or ""))
                current, open_tools = None, []
                if text:
                    messages.append(
                        {
                            "role": "user",
                            "content": text,
                            "reasoning": "",
                            "tool_events": [],
                            "status": "complete",
                            "error": None,
                            "created_at": ts,
                            **_agy_key(rec),
                        }
                    )
            elif rtype == "PLANNER_RESPONSE":
                msg = assistant(ts, rec)
                content = str(rec.get("content") or "").strip()
                thinking = str(rec.get("thinking") or "").strip()
                if content:
                    msg["content"] = f"{msg['content']}\n\n{content}".strip()
                if thinking:
                    msg["reasoning"] = f"{msg['reasoning']}\n\n{thinking}".strip()
                for n, call in enumerate(rec.get("tool_calls") or []):
                    if not isinstance(call, dict):
                        continue
                    args = call.get("args") or {}
                    summary = ""
                    if isinstance(args, dict):
                        summary = str(
                            args.get("toolSummary") or args.get("CommandLine") or args.get("AbsolutePath") or ""
                        )
                    item = {
                        "id": f"agy-step-{rec.get('step_index', idx)}-{n}",
                        "name": str(call.get("name") or "tool"),
                        "summary": summary[:160],
                        "status": "running",
                        "output": "",
                    }
                    msg["tool_events"].append(item)
                    open_tools.append(item)
            elif rtype in ("SYSTEM_MESSAGE", "CHECKPOINT", "EPHEMERAL_MESSAGE"):
                continue
            elif rtype:
                output = str(rec.get("content") or "")[:2000]
                status = "error" if rec.get("status") == "ERROR" else "done"
                if open_tools:
                    item = open_tools.pop(0)
                    item["status"], item["output"] = status, output
                elif output:
                    assistant(ts, rec)["tool_events"].append(
                        {
                            "id": f"agy-step-{rec.get('step_index', idx)}",
                            "name": str(rec.get("tool_name") or rtype.replace("_", " ").title()),
                            "summary": output.splitlines()[0][:160] if output else "",
                            "status": status,
                            "output": output,
                        }
                    )
        for item in open_tools:
            item["status"] = "done"
        return messages

    async def list_native_sessions(self, workspace: str | None = None, limit: int = 50) -> list[NativeSession]:
        return await asyncio.to_thread(self._list_sync, workspace, limit)

    def _list_sync(self, workspace: str | None, limit: int) -> list[NativeSession]:
        db = self.data_dir / "conversation_summaries.db"
        if not db.is_file():
            return []
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
        except sqlite3.Error:
            return []
        try:
            rows = con.execute(
                "SELECT conversation_id, title, preview, step_count, last_modified_time, last_user_input_time,"
                " workspace_uris, status, project_id, app_data_dir, parent_conversation_id"
                " FROM conversation_summaries"
            ).fetchall()
        except sqlite3.Error:
            return []
        finally:
            con.close()
        want = os.path.normpath(workspace) if workspace else None
        conv_dir = self.data_dir / "conversations"
        out: list[NativeSession] = []
        for cid, title, preview, steps, modified, user_ts, uris, status, project, app_dir, parent in rows:
            if not cid or not _safe_id(cid) or not steps:
                continue
            # Only conversations the CLI itself can resume (the IDE keeps its own store).
            if not (conv_dir / f"{cid}.db").is_file():
                continue
            if parent:
                continue  # subagent conversations
            paths = _workspace_paths(uris)
            if want and want not in paths:
                continue
            updated = max(_parse_ts(modified, 0.0), _parse_ts(user_ts, 0.0))
            out.append(
                NativeSession(
                    harness_id=HARNESS_ID,
                    provider_session_id=cid,
                    title=(title or preview or "(untitled)").strip()[:200],
                    workspace=paths[0] if paths else None,
                    updated_at=updated,
                    message_count=None,
                    extra={"step_count": steps, "status": status, "project_id": project, "app_data_dir": app_dir},
                )
            )
        out.sort(key=lambda s: s.updated_at, reverse=True)
        return out[:limit]

    # ----- terminal --------------------------------------------------------------------
    def terminal_command(self, session: EngineSession) -> str:
        parts = ["agy"]
        if session.model:
            parts.append(f"--model={session.model}")
        effort = _EFFORT_MAP.get(session.effort or "")
        if effort:
            parts.append(f"--effort={effort}")
        if session.permission_mode == "bypass":
            parts.append("--dangerously-skip-permissions")
        elif session.permission_mode in _TERMINAL_MODE_FLAG:
            parts.append(f"--mode={_TERMINAL_MODE_FLAG[session.permission_mode]}")
        if session.provider_session_id:
            parts.append(f"--resume={session.provider_session_id}")
        return " ".join(shlex.quote(p) for p in parts)

    async def release_for_terminal(self, session: EngineSession) -> None:
        w = self._workers.pop(session.thread_id, None)
        if w is None:
            return
        if w.busy:
            with contextlib.suppress(Exception):
                await self._send_cancel(w)
            # Let send_turn observe the cancel before the process goes away.
            deadline = time.monotonic() + self.cancel_grace_s
            while w.busy and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
        await w.close()

    async def reclaim_from_terminal(self, session: EngineSession) -> None:
        sid = session.provider_session_id
        if not sid:
            return
        managed_name = await resolve_thread_tmux_name(session.thread_id, f"{HARNESS_ID}-{session.thread_id[:8]}")
        own = self.worker_pid(session.thread_id)
        writers = [p for p in self._find_writers(sid) if p != own]
        if not writers:
            return
        pane_pids = await self._managed_pane_pids(managed_name)
        unmanaged = [p for p in writers if not _has_ancestor(p, pane_pids)]
        if unmanaged:
            raise WriterConflictError(_conflict_message(sid, unmanaged))
        for pid in writers:
            await _terminate_pid(pid)
        leftover = [p for p in self._find_writers(sid) if p != own]
        if leftover:
            raise WriterConflictError(_conflict_message(sid, leftover))

    # ----- writer detection ------------------------------------------------------------
    def _assert_no_foreign_writer(self, sid: str, thread_id: str) -> None:
        own = self.worker_pid(thread_id)
        others = [p for p in self._find_writers(sid) if p != own]
        if others:
            raise WriterConflictError(_conflict_message(sid, others))

    def _find_writers(self, sid: str) -> list[int]:
        """PIDs of agy processes on this conversation: holders of agy's presence lock, plus
        agy processes whose command line names the id (e.g. `agy --resume=<id>`)."""
        me = os.getpid()
        pids: set[int] = set()
        lock = self.data_dir / "presence" / f"{sid}.lock"
        with contextlib.suppress(OSError):
            st = lock.stat()
            pids.update(_flock_holders(st.st_dev, st.st_ino))
        for proc in psutil.process_iter(["pid", "cmdline"]):
            try:
                argv = proc.info.get("cmdline") or []
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            if _is_agy_argv(argv) and any(sid in a for a in argv[1:]):
                pids.add(proc.info["pid"])
        pids.discard(me)
        return sorted(p for p in pids if psutil.pid_exists(p))

    async def _managed_pane_pids(self, session_name: str) -> set[int]:
        code, out, _ = await _run_tmux(["list-panes", "-s", "-t", f"={session_name}", "-F", "#{pane_pid}"])
        if code != 0:
            return set()
        return {int(x) for x in out.split() if x.strip().isdigit()}


# ----- helpers -----------------------------------------------------------------------------
def _safe_id(value: str) -> bool:
    return bool(value) and len(value) <= 128 and all(c.isalnum() or c in "-_" for c in value)


def _parse_ts(value: Any, default: float) -> float:
    if not value or not isinstance(value, str) or value.startswith("0001-"):
        return default
    text = value.strip().replace(" ", "T", 1)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Trim nanoseconds to microseconds for fromisoformat.
    if "." in text:
        head, rest = text.split(".", 1)
        digits = "".join(ch for ch in rest if ch.isdigit())
        tz = rest[len(digits):]
        text = f"{head}.{digits[:6]}{tz}"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return default
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _workspace_paths(uris: Any) -> list[str]:
    try:
        items = json.loads(uris) if uris else []
    except (TypeError, json.JSONDecodeError):
        return []
    out = []
    for u in items if isinstance(items, list) else []:
        if isinstance(u, str) and u.startswith("file://"):
            out.append(os.path.normpath(u[len("file://") :]))
    return out


def _flock_holders(dev: int, ino: int) -> set[int]:
    """PIDs holding a lock on (dev, ino), from /proc/locks."""
    holders: set[int] = set()
    try:
        text = Path("/proc/locks").read_text()
    except OSError:
        return holders
    major, minor = os.major(dev), os.minor(dev)
    for line in text.splitlines():
        parts = line.split()
        # "1: FLOCK  ADVISORY  WRITE 204256 00:20:2812539 0 EOF" (blocked waiters have "->")
        if "->" in parts:
            continue
        try:
            pid = int(parts[4])
            dmaj, dmin, lino = parts[5].split(":")
        except (IndexError, ValueError):
            continue
        if int(lino) == ino and int(dmaj, 16) == major and int(dmin, 16) == minor:
            holders.add(pid)
    return holders


def _has_ancestor(pid: int, ancestors: set[int]) -> bool:
    if not ancestors:
        return False
    try:
        proc = psutil.Process(pid)
        chain = [proc, *proc.parents()]
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False
    return any(p.pid in ancestors for p in chain)


def _describe(pid: int) -> str:
    try:
        return " ".join(psutil.Process(pid).cmdline())[:120] or "?"
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return "?"


def _conflict_message(sid: str, pids: list[int]) -> str:
    who = "; ".join(f"pid {p}: {_describe(p)}" for p in pids)
    return (
        f"Antigravity conversation {sid} is open in another agy process not managed by the "
        f"dashboard ({who}). Exit it before continuing here, to avoid two writers on one conversation."
    )


async def _terminate_pid(pid: int) -> None:
    """Graceful stop of a managed TUI: SIGTERM (agy saves and prints 'Resume with ...'), then SIGKILL."""
    for sig, wait_s in ((signal.SIGTERM, 5.0), (signal.SIGKILL, 2.0)):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return
        except PermissionError:
            return
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if not psutil.pid_exists(pid) or _is_zombie(pid):
                return
            await asyncio.sleep(0.05)


def _is_zombie(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


ENGINE_CLASS = AntigravityEngine
