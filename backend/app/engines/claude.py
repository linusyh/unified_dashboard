"""Claude Code engine: one persistent headless `claude -p` process per active thread.

Wire protocol (verified live against Claude Code 2.1.332; it is the Claude Agent SDK's
stdio protocol). The process is started as

    claude -p --input-format stream-json --output-format stream-json --verbose
           --include-partial-messages --permission-prompts host --permission-prompt-tool stdio
           --permission-mode <mode> [--model M] [--effort E] (--resume <id> | --session-id <uuid>)

`--permission-prompts host` alone is not enough: without `--permission-prompt-tool stdio`
the CLI has no host to ask and auto-denies (`system/permission_denied`). Every stdin/stdout
line is one JSON object:

host -> CLI
    {"type":"user","message":{"role":"user","content":"<text>"},"parent_tool_use_id":null,"session_id":""}
    {"type":"control_request","request_id":"<id>","request":{"subtype":"initialize","hooks":null}}
    {"type":"control_request","request_id":"<id>","request":{"subtype":"interrupt"}}
    {"type":"control_response","response":{"subtype":"success","request_id":"<cli id>",
        "response":{"behavior":"allow","updatedInput":{...},"updatedPermissions":[...]?}}}
    {"type":"control_response","response":{"subtype":"success","request_id":"<cli id>",
        "response":{"behavior":"deny","message":"...","interrupt":false}}}

CLI -> host (besides system/init, stream_event, assistant, user, rate_limit_event, result)
    {"type":"control_response","response":{"subtype":"success"|"error","request_id":"<id>",
        "response":{...}|"error":"..."}}
    {"type":"control_request","request_id":"<uuid>","request":{"subtype":"can_use_tool",
        "tool_name":"Bash","input":{...},"description":"...","permission_suggestions":[...],
        "blocked_path":"...","tool_use_id":"toolu_..."}}
    {"type":"control_cancel_request","request_id":"<uuid>"}

A turn always ends with exactly one `result` event. `total_cost_usd` on it is cumulative for
the process; the per-turn cost is in `model_usage_since_last_result`. An interrupted turn ends
with `result` subtype `error_during_execution` / `terminal_reason: aborted_streaming`, and the
process stays alive for the next turn. Closing stdin makes the CLI exit cleanly (~0.5 s).

Single-writer rule: before a dashboard write, every other process attached to the session is
found (command lines containing the session id, plus Claude's own live-session registry
`~/.claude/sessions/<pid>.json`, which also catches `claude -c` and picker resumes). A TUI in
the thread's managed tmux session (`claude-<thread_id[:8]>`) gets SIGTERM; any other
writer makes the turn fail with `ClaudeWriterConflict`. Nothing this engine did not start is
ever signalled.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import shlex
import shutil
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.services.transcript_sync import compaction_meta
from app.services.tmux_pty import _clean_shell_env, _run_tmux, resolve_thread_tmux_name

from .base import (
    EngineCapabilities,
    EngineSession,
    NativeSession,
    PermissionDecision,
    SessionEngine,
)

log = logging.getLogger(__name__)

# Tunables (module level so tests can shrink them).
INIT_TIMEOUT_S = 30.0
CONTROL_TIMEOUT_S = 10.0
CLOSE_GRACE_S = 10.0  # wait for a clean exit after closing stdin
TERM_GRACE_S = 3.0
INTERRUPT_GRACE_S = 15.0  # interrupted turn must end within this, else the owned process is stopped
EXIT_EOF_GRACE_S = 1.0  # after the CLI exits, give buffered stdout this long before failing the turn
TUI_EXIT_TIMEOUT_S = 10.0
DEFAULT_IDLE_MINUTES = 15.0

_INTERRUPT_MARKERS = ("[Request interrupted by user]", "[Request interrupted by user for tool use]")
_NON_PROMPT_PREFIXES = (
    "<task-notification>",
    "<command-name>",
    "<command-message>",
    "<local-command-stdout>",
    "<local-command-stderr>",
    "<local-command-caveat>",
    "<system-reminder>",
)


class ClaudeWriterConflict(RuntimeError):
    """Another live process is attached to the Claude session and is not ours to stop."""


# --------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------
def _claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))


def _perm_mode(permission_mode: str | None) -> str:
    mode = permission_mode or "auto"
    if mode == "bypass":
        return "bypassPermissions"
    if mode in ("auto", "acceptEdits", "plan", "manual", "dontAsk", "bypassPermissions"):
        return mode
    if mode == "default":
        return "manual"
    return "auto"


def _summarize(tool_input: Any) -> str:
    if isinstance(tool_input, str):
        return tool_input[:300]
    if isinstance(tool_input, dict):
        for key in ("command", "file_path", "path", "pattern", "query", "url", "description"):
            if tool_input.get(key):
                return f"{key}: {str(tool_input[key])[:240]}"
        return json.dumps(tool_input)[:260]
    return str(tool_input)[:260]


def _tool_output(raw: Any) -> str:
    if isinstance(raw, list):
        return "\n".join(str(x.get("text", "")) for x in raw if isinstance(x, dict))
    return "" if raw is None else str(raw)


def _encode_project_dir(workspace: str) -> str:
    """Claude's project-dir naming: every non-alphanumeric char of the cwd becomes '-'."""
    return "".join(c if c.isalnum() else "-" for c in workspace)


def _parse_ts(val: Any, fallback: float) -> float:
    if isinstance(val, (int, float)):
        return float(val) / (1000.0 if val > 1e12 else 1.0)
    if isinstance(val, str) and val:
        from datetime import datetime

        try:
            return datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return fallback


def _proc_cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [p.decode("utf-8", errors="replace") for p in raw.split(b"\0") if p]


def _proc_stat(pid: int) -> tuple[int, int] | None:
    """(ppid, starttime) from /proc/<pid>/stat."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        fields = stat[stat.rindex(")") + 2 :].split()
        return int(fields[1]), int(fields[19])
    except (OSError, ValueError, IndexError):
        return None


def _pid_alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        state = stat[stat.rindex(")") + 2 :].split()[0]
    except (OSError, ValueError, IndexError):
        return False
    return state not in ("Z", "X")


def _is_descendant(pid: int, ancestor: int) -> bool:
    seen = 0
    while pid > 1 and seen < 64:
        if pid == ancestor:
            return True
        st = _proc_stat(pid)
        if st is None:
            return False
        pid = st[0]
        seen += 1
    return pid == ancestor


def _looks_like_claude(argv: list[str]) -> bool:
    return any("claude" in os.path.basename(a) for a in argv[:2])


@dataclass
class SessionWriter:
    pid: int
    cmdline: str
    source: str  # "cmdline" | "registry"
    tmux: str | None = None  # tmux session name, when known
    status: str | None = None  # registry status: idle | busy | waiting


def find_session_writers(session_id: str, claude_home: Path | None = None) -> list[SessionWriter]:
    """Every live Claude process attached to `session_id` (read-only scan, never signals)."""
    found: dict[int, SessionWriter] = {}
    me = os.getpid()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == me:
            continue
        argv = _proc_cmdline(pid)
        if not argv or not _looks_like_claude(argv):
            continue
        if any(session_id in a for a in argv) and _pid_alive(pid):
            found[pid] = SessionWriter(pid=pid, cmdline=" ".join(argv)[:300], source="cmdline")

    reg_dir = (claude_home or _claude_home()) / "sessions"
    if reg_dir.is_dir():
        for path in reg_dir.glob("*.json"):
            try:
                data = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or data.get("sessionId") != session_id:
                continue
            try:
                pid = int(data.get("pid"))
            except (TypeError, ValueError):
                continue
            if pid == me or not _pid_alive(pid):
                continue
            st = _proc_stat(pid)
            proc_start = str(data.get("procStart") or "")
            if st is None or (proc_start.isdigit() and int(proc_start) != st[1]):
                continue  # stale entry whose pid was reused
            tmux = str(data.get("tmux") or "").split(":", 1)[0] or None
            w = found.get(pid) or SessionWriter(
                pid=pid, cmdline=" ".join(_proc_cmdline(pid))[:300], source="registry"
            )
            w.tmux = tmux
            w.status = data.get("status")
            found[pid] = w
    return sorted(found.values(), key=lambda w: w.pid)


def find_transcript(session_id: str, claude_home: Path | None = None) -> Path | None:
    root = (claude_home or _claude_home()) / "projects"
    if not root.is_dir():
        return None
    for project in root.iterdir():
        cand = project / f"{session_id}.jsonl"
        if cand.is_file():
            return cand
    return None


def _read_records(path: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out


def _chain_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The active branch: walk parent links back from the newest main-chain record."""
    by_uuid: dict[str, dict[str, Any]] = {}
    leaf: dict[str, Any] | None = None
    for rec in records:
        uid = rec.get("uuid")
        if not uid or rec.get("isSidechain"):
            continue
        by_uuid[uid] = rec
        leaf = rec
    chain: list[dict[str, Any]] = []
    seen: set[str] = set()
    cur = leaf
    while cur is not None and cur["uuid"] not in seen:
        seen.add(cur["uuid"])
        chain.append(cur)
        parent = cur.get("parentUuid") or cur.get("logicalParentUuid")
        cur = by_uuid.get(parent) if parent else None
    chain.reverse()
    return chain


def transcript_branch_points(session_id: str, claude_home: Path | None = None) -> list[str]:
    """uuids of main-chain records with more than one child — i.e. where the conversation forked."""
    path = find_transcript(session_id, claude_home)
    if path is None:
        return []
    children: dict[str, int] = {}
    for rec in _read_records(path):
        if not rec.get("uuid") or rec.get("isSidechain"):
            continue
        parent = rec.get("parentUuid")
        if parent:
            children[parent] = children.get(parent, 0) + 1
    return [uid for uid, n in children.items() if n > 1]


def _message(role: str, content: str, ts: float, **kw: Any) -> dict[str, Any]:
    return {
        "role": role,
        "content": content,
        "reasoning": kw.get("reasoning", ""),
        "tool_events": kw.get("tool_events", []),
        "status": kw.get("status", "complete"),
        "error": None,
        "created_at": ts,
        **({"meta": kw["meta"]} if kw.get("meta") else {}),
        **({"native_key": kw["native_key"]} if kw.get("native_key") else {}),
    }


def load_claude_history(session_id: str, claude_home: Path | None = None) -> list[dict[str, Any]]:
    path = find_transcript(session_id, claude_home)
    if path is None:
        return []
    base_ts = path.stat().st_mtime
    messages: list[dict[str, Any]] = []
    tools: dict[str, dict[str, Any]] = {}
    boundary: dict[str, Any] | None = None
    for idx, rec in enumerate(_chain_records(_read_records(path))):
        if rec.get("isMeta"):
            continue
        rtype = rec.get("type")
        ts = _parse_ts(rec.get("timestamp"), base_ts + idx * 0.001)
        msg = rec.get("message") or {}
        content = msg.get("content")
        if rtype == "system" and rec.get("subtype") == "compact_boundary":
            boundary = rec
            continue
        if rtype == "user" and rec.get("isCompactSummary"):
            # Claude Code's context-compaction summary: written as a user record, not typed by anyone.
            text = content if isinstance(content, str) else "\n".join(
                str(b.get("text") or "") for b in (content or []) if isinstance(b, dict) and b.get("type") == "text"
            )
            messages.append(_message("system", text.strip(), ts, meta=compaction_meta(boundary), native_key=rec.get("uuid")))
            boundary = None
            continue
        if rtype == "attachment":
            # A message the user queued while the TUI was busy, absorbed mid-turn.
            att = rec.get("attachment") or {}
            prompt = str(att.get("prompt") or "").strip()
            if (
                att.get("type") == "queued_command"
                and att.get("commandMode", "prompt") == "prompt"
                and prompt
                and not prompt.startswith(_NON_PROMPT_PREFIXES)
            ):
                messages.append(_message("user", prompt, ts, native_key=rec.get("uuid")))
            continue
        if rtype == "user":
            texts: list[str] = []
            if isinstance(content, str):
                texts.append(content)
            elif isinstance(content, list):
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    if blk.get("type") == "tool_result":
                        item = tools.get(str(blk.get("tool_use_id") or ""))
                        if item is not None:
                            item["status"] = "error" if blk.get("is_error") else "done"
                            item["output"] = _tool_output(blk.get("content"))[:2000]
                    elif blk.get("type") == "text" and blk.get("text"):
                        texts.append(str(blk["text"]))
            text = "\n".join(texts).strip()
            if not text:
                continue
            if text in _INTERRUPT_MARKERS:
                if messages and messages[-1]["role"] == "assistant":
                    messages[-1]["status"] = "cancelled"
                continue
            if text.startswith(_NON_PROMPT_PREFIXES):
                continue
            messages.append(_message("user", text, ts, native_key=rec.get("uuid")))
        elif rtype == "assistant" and isinstance(content, list):
            text_parts: list[str] = []
            thinking_parts: list[str] = []
            new_tools: list[dict[str, Any]] = []
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "text" and blk.get("text"):
                    text_parts.append(str(blk["text"]))
                elif btype == "thinking" and blk.get("thinking"):
                    thinking_parts.append(str(blk["thinking"]))
                elif btype == "tool_use":
                    tid = str(blk.get("id") or f"tool-{idx}-{len(new_tools)}")
                    item = {
                        "id": tid,
                        "name": str(blk.get("name") or "tool"),
                        "summary": _summarize(blk.get("input")),
                        "status": "running",
                        "output": "",
                    }
                    tools[tid] = item
                    new_tools.append(item)
            text = "\n".join(text_parts).strip()
            thinking = "\n".join(thinking_parts).strip()
            if not (text or thinking or new_tools):
                continue
            if messages and messages[-1]["role"] == "assistant":
                last = messages[-1]
                if text:
                    last["content"] = f"{last['content']}\n\n{text}" if last["content"] else text
                if thinking:
                    last["reasoning"] = (
                        f"{last['reasoning']}\n\n{thinking}" if last["reasoning"] else thinking
                    )
                last["tool_events"].extend(new_tools)
            else:
                messages.append(_message("assistant", text, ts, reasoning=thinking, tool_events=new_tools, native_key=rec.get("uuid")))
    for item in tools.values():
        if item["status"] == "running":
            item["status"] = "done"
    return messages


def _session_summary(path: Path) -> NativeSession | None:
    title = ""
    summary = ""
    cwd: str | None = None
    count = 0
    first_ts: float | None = None
    try:
        records = _read_records(path)
    except OSError:
        return None
    for rec in records:
        rtype = rec.get("type")
        if rtype in ("summary",) and rec.get("summary"):
            summary = str(rec["summary"])
        elif rtype in ("custom-title", "ai-title"):
            summary = str(rec.get("customTitle") or rec.get("aiTitle") or rec.get("title") or summary)
        if rec.get("isSidechain") or rec.get("isMeta") or rec.get("isCompactSummary") or rtype not in ("user", "assistant"):
            continue
        cwd = cwd or rec.get("cwd")
        if first_ts is None:
            first_ts = _parse_ts(rec.get("timestamp"), 0.0) or None
        if rtype == "assistant":
            count += 1
            continue
        content = (rec.get("message") or {}).get("content")
        text = ""
        if isinstance(content, str):
            text = content.strip()
        elif isinstance(content, list):
            text = "\n".join(
                str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text"
            ).strip()
        if not text or text in _INTERRUPT_MARKERS or text.startswith(_NON_PROMPT_PREFIXES):
            continue
        count += 1
        if not title:
            title = " ".join(text.split())[:120]
    if not title:
        return None  # nothing a person typed: sidechain-only / meta-only / empty session
    return NativeSession(
        harness_id="claude",
        provider_session_id=path.stem,
        title=summary or title,
        workspace=cwd,
        updated_at=path.stat().st_mtime,
        message_count=count,
        extra={"first_prompt": title, "created_at": first_ts},
    )


# --------------------------------------------------------------------------------------
# owned process
# --------------------------------------------------------------------------------------
@dataclass
class _Owned:
    thread_id: str
    session_id: str
    config: tuple[Any, ...]
    proc: asyncio.subprocess.Process
    events: asyncio.Queue = field(default_factory=asyncio.Queue)
    turn_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    control_waiters: dict[str, asyncio.Future] = field(default_factory=dict)
    pending_perms: dict[str, dict[str, Any]] = field(default_factory=dict)
    stderr_tail: list[str] = field(default_factory=list)
    tasks: list[asyncio.Task] = field(default_factory=list)
    last_used: float = field(default_factory=time.monotonic)
    last_total_cost: float = 0.0
    turn_active: bool = False
    interrupted: bool = False
    closing: bool = False

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None and not self.closing

    def write(self, obj: dict[str, Any]) -> None:
        if self.proc.stdin is None or self.proc.stdin.is_closing():
            raise RuntimeError("Claude process stdin is closed")
        self.proc.stdin.write((json.dumps(obj) + "\n").encode())


class ClaudeEngine(SessionEngine):
    harness_id = "claude"
    capabilities = EngineCapabilities(
        shared_terminal=False, permission_prompts=True, token_streaming=True, list_sessions=True
    )

    def __init__(self, idle_minutes: float | None = None, claude_home: Path | None = None) -> None:
        if idle_minutes is None:
            try:
                idle_minutes = float(os.environ.get("AOD_CLAUDE_IDLE_MINUTES", DEFAULT_IDLE_MINUTES))
            except ValueError:
                idle_minutes = DEFAULT_IDLE_MINUTES
        self.idle_seconds = max(1.0, idle_minutes * 60.0)
        self._claude_home = claude_home
        self._owned: dict[str, _Owned] = {}  # thread_id -> process
        self._spawn_lock = asyncio.Lock()
        self._reaper: asyncio.Task | None = None

    @property
    def claude_home(self) -> Path:
        return self._claude_home or _claude_home()

    # ----- lifecycle -------------------------------------------------------------------
    async def start(self) -> None:
        self._ensure_reaper()

    async def shutdown(self) -> None:
        if self._reaper is not None:
            self._reaper.cancel()
            self._reaper = None
        for owned in list(self._owned.values()):
            await self._close(owned)
        self._owned.clear()

    def _ensure_reaper(self) -> None:
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.create_task(self._reap_loop())

    async def _reap_loop(self) -> None:
        interval = min(60.0, max(0.2, self.idle_seconds / 4))
        while True:
            await asyncio.sleep(interval)
            await self.reap_idle()

    async def reap_idle(self) -> list[str]:
        """Close owned processes idle longer than the configured limit; returns thread ids."""
        now = time.monotonic()
        reaped: list[str] = []
        for thread_id, owned in list(self._owned.items()):
            if not owned.alive:
                self._owned.pop(thread_id, None)
                continue
            if owned.turn_active or owned.turn_lock.locked() or owned.pending_perms:
                continue
            if now - owned.last_used >= self.idle_seconds:
                self._owned.pop(thread_id, None)
                await self._close(owned)
                reaped.append(thread_id)
        return reaped

    def owned_pid(self, thread_id: str) -> int | None:
        owned = self._owned.get(thread_id)
        return owned.proc.pid if owned and owned.alive else None

    # ----- process management ----------------------------------------------------------
    def _config(self, session: EngineSession) -> tuple[Any, ...]:
        return (session.workspace, session.model, session.effort, _perm_mode(session.permission_mode))

    def _build_cmd(self, binary: str, session: EngineSession, session_id: str, resume: bool) -> list[str]:
        perm = _perm_mode(session.permission_mode)
        cmd = [
            binary, "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--permission-prompts", "host",
            "--permission-prompt-tool", "stdio",
            "--permission-mode", perm,
        ]  # fmt: skip
        if perm == "bypassPermissions":
            cmd.append("--allow-dangerously-skip-permissions")
        if session.model:
            cmd += ["--model", session.model]
        if session.effort:
            cmd += ["--effort", session.effort]
        cmd += ["--resume", session_id] if resume else ["--session-id", session_id]
        return cmd

    async def _ensure_process(self, session: EngineSession) -> _Owned:
        async with self._spawn_lock:
            owned = self._owned.get(session.thread_id)
            sid = session.provider_session_id or (owned.session_id if owned else None)
            if owned is not None:
                if owned.alive and owned.config == self._config(session) and owned.session_id == sid:
                    return owned
                # Config or session changed (or the process died): restart, resuming the session.
                self._owned.pop(session.thread_id, None)
                async with owned.turn_lock:
                    await self._close(owned)
            binary = shutil.which("claude", path=_clean_shell_env().get("PATH"))
            if not binary:
                raise RuntimeError("Claude Code CLI (`claude`) is not installed.")
            if not sid:
                sid = str(uuid.uuid4())
            resume = find_transcript(sid, self.claude_home) is not None
            workspace = session.workspace if Path(session.workspace).is_dir() else str(Path.home())
            proc = await asyncio.create_subprocess_exec(
                *self._build_cmd(binary, session, sid, resume),
                cwd=workspace,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_clean_shell_env(),
                limit=1024 * 1024 * 16,
                close_fds=True,
            )
            owned = _Owned(
                thread_id=session.thread_id, session_id=sid, config=self._config(session), proc=proc
            )
            owned.tasks = [
                asyncio.create_task(self._read_stdout(owned)),
                asyncio.create_task(self._read_stderr(owned)),
                asyncio.create_task(self._watch_exit(owned)),
            ]
            self._owned[session.thread_id] = owned
            self._ensure_reaper()
            try:
                await self._control(owned, {"subtype": "initialize", "hooks": None}, INIT_TIMEOUT_S)
            except Exception as exc:
                self._owned.pop(session.thread_id, None)
                await self._close(owned)
                tail = "\n".join(owned.stderr_tail[-8:]).strip()
                raise RuntimeError(f"Claude failed to start: {tail or exc}") from exc
            return owned

    async def _read_stdout(self, owned: _Owned) -> None:
        stream = owned.proc.stdout
        assert stream is not None
        try:
            while True:
                line = await stream.readline()
                if not line:
                    break
                try:
                    evt = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(evt, dict):
                    continue
                etype = evt.get("type")
                if etype == "control_response":
                    resp = evt.get("response") or {}
                    fut = owned.control_waiters.pop(str(resp.get("request_id")), None)
                    if fut is not None and not fut.done():
                        if resp.get("subtype") == "error":
                            fut.set_exception(
                                RuntimeError(str(resp.get("error") or "control request failed"))
                            )
                        else:
                            fut.set_result(resp.get("response") or {})
                    continue
                if etype == "control_request":
                    req = evt.get("request") or {}
                    rid = str(evt.get("request_id"))
                    if req.get("subtype") == "can_use_tool":
                        owned.pending_perms[rid] = req
                        await owned.events.put({"type": "_permission", "request_id": rid, "request": req})
                    else:  # hooks/MCP callbacks we never registered: answer so the CLI never blocks
                        owned.write(
                            {
                                "type": "control_response",
                                "response": {
                                    "subtype": "error",
                                    "request_id": rid,
                                    "error": f"unsupported control request {req.get('subtype')}",
                                },
                            }
                        )
                    continue
                if etype == "control_cancel_request":
                    rid = str(evt.get("request_id"))
                    if owned.pending_perms.pop(rid, None) is not None:
                        await owned.events.put(
                            {"type": "permission_resolved", "request_id": rid, "decision": "deny"}
                        )
                    continue
                await owned.events.put(evt)
        except (asyncio.CancelledError, RuntimeError, ValueError):
            pass
        finally:
            await owned.events.put({"type": "_eof"})

    async def _read_stderr(self, owned: _Owned) -> None:
        stream = owned.proc.stderr
        assert stream is not None
        try:
            while True:
                line = await stream.readline()
                if not line:
                    break
                owned.stderr_tail.append(line.decode("utf-8", errors="replace").rstrip())
                del owned.stderr_tail[:-50]
        except (asyncio.CancelledError, ValueError):
            pass

    async def _watch_exit(self, owned: _Owned) -> None:
        """A background job can inherit the CLI's stdout and hold it open after the CLI exits,
        so stdout EOF is not a reliable exit signal: watch the process itself."""
        while owned.proc.returncode is None:
            await asyncio.sleep(0.1)
        await asyncio.sleep(EXIT_EOF_GRACE_S)
        for fut in owned.control_waiters.values():
            if not fut.done():
                fut.set_exception(RuntimeError("Claude process exited"))
        await owned.events.put({"type": "_exit", "code": owned.proc.returncode})

    async def _control(self, owned: _Owned, request: dict[str, Any], timeout: float) -> dict[str, Any]:
        rid = f"aod-{uuid.uuid4().hex[:12]}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        owned.control_waiters[rid] = fut
        try:
            owned.write({"type": "control_request", "request_id": rid, "request": request})
            await owned.proc.stdin.drain()  # type: ignore[union-attr]
            return await asyncio.wait_for(fut, timeout)
        finally:
            owned.control_waiters.pop(rid, None)

    async def _close(self, owned: _Owned) -> None:
        """Close stdin and let the CLI exit by itself; escalate only if it hangs.
        Only ever called on processes this engine spawned."""
        owned.closing = True
        proc = owned.proc
        if proc.returncode is None and proc.stdin is not None and not proc.stdin.is_closing():
            try:
                proc.stdin.close()
            except (OSError, RuntimeError):
                pass
        for action, wait_s in ((None, CLOSE_GRACE_S), ("terminate", TERM_GRACE_S), ("kill", 2.0)):
            if action is not None and proc.returncode is None:
                log.warning("claude pid %s did not exit; sending %s", proc.pid, action)
                try:
                    getattr(proc, action)()
                except ProcessLookupError:
                    pass
            deadline = time.monotonic() + wait_s
            while proc.returncode is None and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            if proc.returncode is not None:
                break
        for task in owned.tasks:
            task.cancel()
        transport = getattr(proc, "_transport", None)
        if transport is not None:
            try:
                transport.close()
            except Exception:  # pragma: no cover - best effort
                pass

    # ----- turns -----------------------------------------------------------------------
    async def send_turn(self, session: EngineSession, prompt: str) -> AsyncIterator[dict[str, Any]]:
        try:
            await self.reclaim_from_terminal(session)
            owned = await self._ensure_process(session)
        except (ClaudeWriterConflict, RuntimeError, OSError) as exc:
            yield {"type": "error", "message": str(exc)}
            return

        async with owned.turn_lock:
            while not owned.events.empty():  # drop leftovers from between turns
                stale = owned.events.get_nowait()
                if stale.get("type") in ("_eof", "_exit"):
                    yield {"type": "error", "message": "Claude process exited before the turn started."}
                    return
            owned.turn_active = True
            owned.interrupted = False
            owned.last_used = time.monotonic()
            finished = False
            try:
                owned.write(
                    {
                        "type": "user",
                        "message": {"role": "user", "content": prompt},
                        "parent_tool_use_id": None,
                        "session_id": owned.session_id,
                    }
                )
                async for out in self._turn_events(owned):
                    yield out
                finished = True
            except (RuntimeError, OSError, ConnectionError) as exc:
                finished = True
                yield {"type": "error", "message": f"Claude process failed: {exc}"}
            finally:
                owned.turn_active = False
                owned.last_used = time.monotonic()
                if not finished and owned.alive:
                    # Consumer went away mid-turn: stop the turn rather than leave it unattended,
                    # and consume its `result` so it can't be mistaken for the next turn's.
                    try:
                        await self._abandon_turn(owned)
                    except Exception:  # pragma: no cover - best effort
                        pass

    async def _turn_events(self, owned: _Owned) -> AsyncIterator[dict[str, Any]]:
        saw_deltas = False
        emitted_text = False
        bound = False
        while True:
            evt = await owned.events.get()
            etype = evt.get("type")
            if etype in ("_eof", "_exit"):
                if owned.interrupted:
                    yield {"type": "cancelled"}
                    return
                code = owned.proc.returncode
                tail = "\n".join(owned.stderr_tail[-8:]).strip()
                yield {"type": "error", "message": tail or f"claude exited with status {code}"}
                return
            sid = evt.get("session_id")
            if sid and not bound:
                bound = True
                owned.session_id = sid
                yield {"type": "session_bound", "provider_session_id": sid}
            if etype == "_permission":
                req = evt["request"]
                options = ["allow_once", "deny"]
                if any(
                    s.get("type") in ("addRules", "addDirectories")
                    for s in req.get("permission_suggestions") or []
                ):
                    options.insert(1, "allow_always")
                yield {
                    "type": "permission_request",
                    "request_id": evt["request_id"],
                    "tool": str(req.get("tool_name") or req.get("display_name") or "tool"),
                    "summary": _summarize(req.get("input")),
                    "options": options,
                }
            elif etype == "permission_resolved":
                yield evt
            elif etype == "stream_event":
                inner = evt.get("event") or {}
                itype = inner.get("type")
                if itype == "message_start":
                    if emitted_text:
                        yield {"type": "text_delta", "text": "\n\n"}
                    saw_deltas = False
                elif itype == "content_block_delta":
                    delta = inner.get("delta") or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        saw_deltas = emitted_text = True
                        yield {"type": "text_delta", "text": delta["text"]}
                    elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
                        saw_deltas = True
                        yield {"type": "reasoning_delta", "text": delta["thinking"]}
            elif etype == "assistant":
                for blk in (evt.get("message") or {}).get("content") or []:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "tool_use":
                        yield {
                            "type": "tool_use",
                            "id": blk.get("id") or "",
                            "name": blk.get("name") or "tool",
                            "summary": _summarize(blk.get("input")),
                            "status": "running",
                        }
                    elif btype == "text" and blk.get("text") and not saw_deltas:
                        emitted_text = True
                        yield {"type": "text_delta", "text": blk["text"]}
                    elif btype == "thinking" and blk.get("thinking") and not saw_deltas:
                        yield {"type": "reasoning_delta", "text": blk["thinking"]}
            elif etype == "user":
                content = (evt.get("message") or {}).get("content")
                for blk in content if isinstance(content, list) else []:
                    if isinstance(blk, dict) and blk.get("type") == "tool_result":
                        yield {
                            "type": "tool_result",
                            "id": blk.get("tool_use_id") or "",
                            "is_error": bool(blk.get("is_error")),
                            "output": _tool_output(blk.get("content"))[:2000],
                        }
            elif etype == "result":
                # `result` is the end-of-turn marker: return now, never wait on pipes/process.
                total = float(evt.get("total_cost_usd") or 0.0)
                per_model = evt.get("model_usage_since_last_result")
                if isinstance(per_model, dict) and per_model:
                    cost = sum(float((m or {}).get("costUSD") or 0.0) for m in per_model.values())
                else:
                    cost = max(0.0, total - owned.last_total_cost)
                owned.last_total_cost = total
                usage = evt.get("usage") or {}
                if owned.interrupted:
                    yield {"type": "cancelled"}
                    return
                if evt.get("is_error"):
                    errs = evt.get("errors")
                    detail = str(evt.get("result") or "").strip() or (
                        "; ".join(map(str, errs)) if isinstance(errs, list) and errs else evt.get("subtype")
                    )
                    yield {"type": "error", "message": str(detail or "Claude returned an error.")}
                    return
                res_text = str(evt.get("result") or "").strip()
                if res_text and not emitted_text:
                    yield {"type": "text_delta", "text": res_text}
                yield {
                    "type": "usage",
                    "cost_usd": cost,
                    "input_tokens": int(usage.get("input_tokens") or 0),
                    "output_tokens": int(usage.get("output_tokens") or 0),
                }
                return

    async def _send_interrupt(self, owned: _Owned) -> None:
        owned.interrupted = True
        for rid in list(owned.pending_perms):
            self._answer_permission(owned, rid, "deny", interrupt=True)
        try:
            await self._control(owned, {"subtype": "interrupt"}, CONTROL_TIMEOUT_S)
        except (TimeoutError, RuntimeError, OSError) as exc:
            log.warning("claude interrupt control request failed: %s", exc)

    async def _interrupt_owned(self, owned: _Owned) -> None:
        """Interrupt a turn whose send_turn iterator is still being consumed."""
        await self._send_interrupt(owned)
        # Escalate only if the turn does not wind down: the process is ours, the session survives.
        deadline = time.monotonic() + INTERRUPT_GRACE_S
        while owned.turn_active and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        if owned.turn_active and owned.alive:
            self._owned.pop(owned.thread_id, None)
            await self._close(owned)

    async def _abandon_turn(self, owned: _Owned) -> None:
        """Interrupt a turn nobody is consuming any more and swallow its remaining events."""
        await self._send_interrupt(owned)
        deadline = time.monotonic() + INTERRUPT_GRACE_S
        while time.monotonic() < deadline:
            try:
                evt = await asyncio.wait_for(owned.events.get(), max(0.01, deadline - time.monotonic()))
            except TimeoutError:
                break
            if evt.get("type") in ("result", "_eof", "_exit"):
                return
        self._owned.pop(owned.thread_id, None)
        await self._close(owned)

    async def interrupt(self, session: EngineSession) -> None:
        owned = self._owned.get(session.thread_id)
        if owned is None or not owned.alive or not owned.turn_active:
            return
        await self._interrupt_owned(owned)

    def _answer_permission(
        self, owned: _Owned, request_id: str, decision: str, interrupt: bool = False
    ) -> None:
        req = owned.pending_perms.pop(request_id, None)
        if req is None:
            raise KeyError(f"No pending permission request {request_id}")
        if decision in ("allow_once", "allow_always"):
            response: dict[str, Any] = {"behavior": "allow", "updatedInput": req.get("input") or {}}
            if decision == "allow_always":
                rules = [
                    s
                    for s in req.get("permission_suggestions") or []
                    if s.get("type") in ("addRules", "addDirectories")
                ]
                if rules:
                    response["updatedPermissions"] = rules
        else:
            response = {"behavior": "deny", "message": "The user denied this action in the dashboard."}
            if interrupt:
                response["interrupt"] = True
        owned.write(
            {
                "type": "control_response",
                "response": {"subtype": "success", "request_id": request_id, "response": response},
            }
        )
        owned.events.put_nowait(
            {"type": "permission_resolved", "request_id": request_id, "decision": decision}
        )

    async def respond_permission(
        self, session: EngineSession, request_id: str, decision: PermissionDecision
    ) -> None:
        if decision not in ("allow_once", "allow_always", "deny"):
            raise ValueError(f"Unknown permission decision {decision!r}")
        owned = self._owned.get(session.thread_id)
        if owned is None or not owned.alive:
            raise KeyError(f"No live Claude process for thread {session.thread_id}")
        self._answer_permission(owned, request_id, decision)
        owned.last_used = time.monotonic()
        await owned.proc.stdin.drain()  # type: ignore[union-attr]

    # ----- ground truth ----------------------------------------------------------------
    async def load_history(self, provider_session_id: str) -> list[dict[str, Any]]:
        return await asyncio.to_thread(load_claude_history, provider_session_id, self.claude_home)

    async def list_native_sessions(
        self, workspace: str | None = None, limit: int = 50
    ) -> list[NativeSession]:
        return await asyncio.to_thread(self._list_sessions, workspace, limit)

    def _list_sessions(self, workspace: str | None, limit: int) -> list[NativeSession]:
        root = self.claude_home / "projects"
        if not root.is_dir():
            return []
        dirs = (
            [root / _encode_project_dir(workspace.rstrip("/") or "/")] if workspace else list(root.iterdir())
        )
        files: list[tuple[float, Path]] = []
        for d in dirs:
            if not d.is_dir():
                continue
            for f in d.glob("*.jsonl"):  # top level only: subagent transcripts live in subdirs
                try:
                    files.append((f.stat().st_mtime, f))
                except OSError:
                    continue
        files.sort(key=lambda x: x[0], reverse=True)
        out: list[NativeSession] = []
        for _, f in files:
            ns = _session_summary(f)
            if ns is None:
                continue
            if workspace and ns.workspace and os.path.normpath(ns.workspace) != os.path.normpath(workspace):
                continue
            out.append(ns)
            if len(out) >= limit:
                break
        return out

    # ----- terminal --------------------------------------------------------------------
    def terminal_command(self, session: EngineSession) -> str:
        perm = _perm_mode(session.permission_mode)
        parts = ["claude", "--permission-mode", perm]
        if perm == "bypassPermissions":
            parts.append("--allow-dangerously-skip-permissions")
        if session.model:
            parts += ["--model", session.model]
        if session.effort:
            parts += ["--effort", session.effort]
        sid = session.provider_session_id or (
            self._owned[session.thread_id].session_id if session.thread_id in self._owned else None
        )
        if sid:
            parts += ["--resume", sid]
        cmd = " ".join(shlex.quote(p) for p in parts)
        if session.workspace and Path(session.workspace).is_dir():
            # Claude stores sessions per project dir: resume from the session's own cwd.
            cmd = f"cd {shlex.quote(session.workspace)} && {cmd}"
        return cmd

    async def release_for_terminal(self, session: EngineSession) -> None:
        owned = self._owned.pop(session.thread_id, None)
        if owned is None:
            return
        if owned.turn_active and owned.alive:
            await self._interrupt_owned(owned)
        await self._close(owned)

    @staticmethod
    def managed_tmux_name(thread_id: str) -> str:
        return f"claude-{thread_id[:8]}"

    async def _tmux_pane_pid(self, name: str) -> int | None:
        code, out, _ = await _run_tmux(["display-message", "-p", "-t", f"={name}:", "#{pane_pid}"])
        return int(out) if code == 0 and out.strip().isdigit() else None

    async def reclaim_from_terminal(self, session: EngineSession) -> None:
        sid = session.provider_session_id
        if not sid:
            return
        ours = {o.proc.pid for o in self._owned.values() if o.proc.returncode is None}
        writers = [
            w
            for w in await asyncio.to_thread(find_session_writers, sid, self.claude_home)
            if w.pid not in ours
        ]
        if not writers:
            return
        default_name = self.managed_tmux_name(session.thread_id)
        # Follow the thread's `@aod_thread`-tagged session even if the user renamed it.
        managed_name = await resolve_thread_tmux_name(session.thread_id, default_name)
        pane_pid = await self._tmux_pane_pid(managed_name)
        managed: list[SessionWriter] = []
        for w in writers:
            if w.tmux in (managed_name, default_name) or (pane_pid is not None and _is_descendant(w.pid, pane_pid)):
                managed.append(w)
            else:
                raise ClaudeWriterConflict(
                    f"Claude session {sid} is already open in another process (pid {w.pid}: {w.cmdline}). "
                    "Exit it (type /exit there) before continuing from the dashboard."
                )
        if any(w.status in ("busy", "waiting") for w in managed):
            raise ClaudeWriterConflict(
                f"The terminal Claude session in tmux '{managed_name}' is still working or waiting on you. "
                "Let it finish (or exit it) before continuing from the dashboard."
            )
        # SIGTERM, not a typed `/exit`: keystrokes get appended to whatever the user left
        # half-typed in the composer and would be sent as a prompt. The TUI exits cleanly on
        # SIGTERM (~0.8s, transcript untouched). Only processes proven to live in this thread's
        # managed tmux pane are signalled.
        for w in managed:
            try:
                os.kill(w.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + TUI_EXIT_TIMEOUT_S
        while time.monotonic() < deadline:
            if not any(_pid_alive(w.pid) for w in managed):
                return
            await asyncio.sleep(0.1)
        still = [w.pid for w in managed if _pid_alive(w.pid)]
        raise ClaudeWriterConflict(
            f"The terminal Claude session in tmux '{managed_name}' did not exit (pid {still}). "
            "Close it there before continuing from the dashboard."
        )


ENGINE_CLASS = ClaudeEngine
