from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, AsyncIterator

import httpx

from app.services.tmux_pty import _clean_shell_env
from app.services.transcript_sync import load_native_transcript


class ChatRunHandle:
    """Tracks an active turn's subprocess so it can be cleanly cancelled."""

    def __init__(self) -> None:
        self.proc: asyncio.subprocess.Process | None = None
        self.cancelled = False

    async def cancel(self) -> None:
        self.cancelled = True
        if self.proc is not None and self.proc.returncode is None:
            await _stop_process(self.proc)


# Grace periods for turn shutdown (module-level so tests can shrink them).
PIPE_EOF_GRACE_S = 1.5
FINAL_EVENT_EXIT_GRACE_S = 5.0


async def _wait_exited(proc: asyncio.subprocess.Process, timeout: float | None = None) -> bool:
    """Wait for the process itself to exit. Unlike `proc.wait()` — which on CPython only
    resolves once every pipe is disconnected — this ignores grandchildren holding the pipes."""
    loop = asyncio.get_running_loop()
    deadline = None if timeout is None else loop.time() + timeout
    while proc.returncode is None:
        if deadline is not None and loop.time() >= deadline:
            return False
        await asyncio.sleep(0.05)
    return True


def _close_pipes(proc: asyncio.subprocess.Process) -> None:
    """Detach from the CLI's pipes: readers get EOF and `proc.wait()` can resolve."""
    transport = getattr(proc, "_transport", None)
    for fd in (0, 1, 2):
        pipe = transport.get_pipe_transport(fd) if transport is not None else None
        if pipe is not None and not pipe.is_closing():
            pipe.close()
    for stream in (proc.stdout, proc.stderr):
        if stream is not None and not stream.at_eof():
            stream.feed_eof()


async def _force_eof_after_exit(proc: asyncio.subprocess.Process) -> None:
    """Once the CLI exits, give its pipes a moment to drain, then detach from them.

    A background job the agent started (e.g. a `run_in_background` shell) inherits the CLI's
    stdout/stderr and keeps them open long after the CLI is gone. Then `readline()` never sees
    EOF and `proc.wait()` never resolves, so Unified Chat showed the turn running forever.
    """
    await _wait_exited(proc)
    await asyncio.sleep(PIPE_EOF_GRACE_S)
    _close_pipes(proc)


async def _stop_process(proc: asyncio.subprocess.Process, term_timeout: float = 2.0) -> None:
    for action, wait_s in (("terminate", term_timeout), ("kill", 2.0)):
        if proc.returncode is not None:
            return
        try:
            getattr(proc, action)()
        except ProcessLookupError:
            return
        if await _wait_exited(proc, wait_s):
            return


async def _reap_after_final_event(proc: asyncio.subprocess.Process) -> None:
    """The harness reported the turn finished: allow a clean exit, then stop the process so
    a lingering CLI can never hold the turn (or the provider session's writer lock) open."""
    if not await _wait_exited(proc, FINAL_EVENT_EXIT_GRACE_S):
        await _stop_process(proc)

def _summarize_tool_input(tool_input: Any) -> str:
    if isinstance(tool_input, str):
        return tool_input[:300]
    if isinstance(tool_input, dict):
        for key in ("command", "file_path", "path", "pattern", "query", "url", "description"):
            if key in tool_input and tool_input[key]:
                return f"{key}: {str(tool_input[key])[:240]}"
        return json.dumps(tool_input)[:260]
    return str(tool_input)[:260]


def _claude_perm_flag(permission_mode: str) -> str:
    if permission_mode == "bypass":
        return "bypassPermissions"
    if permission_mode in ("auto", "acceptEdits", "plan"):
        return permission_mode
    return "auto"


async def stream_claude_turn(
    prompt: str,
    workspace: str,
    provider_session_id: str | None,
    model: str | None,
    effort: str | None,
    permission_mode: str,
    handle: ChatRunHandle,
) -> AsyncIterator[dict[str, Any]]:
    binary = shutil.which("claude")
    if not binary:
        yield {"type": "error", "message": "Claude Code CLI (`claude`) is not installed."}
        return

    claude_perm = _claude_perm_flag(permission_mode)
    cmd = [
        binary,
        "-p",
        "--verbose",
        "--output-format",
        "stream-json",
        "--include-partial-messages",
        "--permission-mode",
        claude_perm,
    ]
    if claude_perm == "bypassPermissions":
        cmd.append("--allow-dangerously-skip-permissions")
    if provider_session_id:
        cmd.extend(["--resume", provider_session_id])
    if model:
        cmd.extend(["--model", model])
    if effort:
        claude_effort = "high" if effort == "xhigh" else effort
        cmd.extend(["--effort", claude_effort])
    cmd.append(prompt)

    env = _clean_shell_env()
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=workspace,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        limit=1024 * 1024 * 4,
        close_fds=True,
    )
    handle.proc = proc
    assert proc.stdout is not None and proc.stderr is not None

    saw_deltas_in_current_msg = False
    emitted_any_text = False
    stderr_lines: list[str] = []
    final_seen = False

    async def _drain_stderr() -> None:
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            stderr_lines.append(line.decode("utf-8", errors="replace").rstrip())

    stderr_task = asyncio.create_task(_drain_stderr())
    eof_task = asyncio.create_task(_force_eof_after_exit(proc))

    try:
        while True:
            raw_line = await proc.stdout.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue

            etype = evt.get("type")

            sid = evt.get("session_id")
            if sid:
                yield {"type": "session_bound", "provider_session_id": sid}

            if etype == "stream_event":
                inner = evt.get("event") or {}
                inner_type = inner.get("type")
                if inner_type == "message_start":
                    if emitted_any_text:
                        yield {"type": "text_delta", "text": "\n\n"}
                    saw_deltas_in_current_msg = False
                elif inner_type == "content_block_delta":
                    delta = inner.get("delta") or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        saw_deltas_in_current_msg = True
                        emitted_any_text = True
                        yield {"type": "text_delta", "text": delta["text"]}
                    elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
                        yield {"type": "reasoning_delta", "text": delta["thinking"]}

            elif etype == "assistant":
                msg = evt.get("message") or {}
                blocks = msg.get("content") or []
                for blk in blocks:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "tool_use":
                        yield {
                            "type": "tool_use",
                            "id": blk.get("id") or "",
                            "name": blk.get("name") or "tool",
                            "summary": _summarize_tool_input(blk.get("input")),
                            "status": "running",
                        }
                    elif btype == "text" and blk.get("text") and not saw_deltas_in_current_msg:
                        emitted_any_text = True
                        yield {"type": "text_delta", "text": blk["text"]}
                    elif btype == "thinking" and blk.get("thinking") and not saw_deltas_in_current_msg:
                        yield {"type": "reasoning_delta", "text": blk["thinking"]}

            elif etype == "user":
                msg = evt.get("message") or {}
                blocks = msg.get("content") or []
                for blk in blocks:
                    if isinstance(blk, dict) and blk.get("type") == "tool_result":
                        raw_content = blk.get("content", "")
                        if isinstance(raw_content, list):
                            output = "\n".join(
                                str(item.get("text", "")) for item in raw_content if isinstance(item, dict)
                            )
                        else:
                            output = str(raw_content)
                        yield {
                            "type": "tool_result",
                            "id": blk.get("tool_use_id") or "",
                            "is_error": bool(blk.get("is_error")),
                            "output": output[:2000],
                        }

            elif etype == "result":
                usage = evt.get("usage") or {}
                res_text = str(evt.get("result") or "").strip()
                if evt.get("is_error"):
                    err_detail = res_text or evt.get("subtype") or "Claude returned an error."
                    yield {"type": "error", "message": str(err_detail)}
                else:
                    if res_text and not emitted_any_text:
                        emitted_any_text = True
                        yield {"type": "text_delta", "text": res_text}
                    yield {
                        "type": "usage",
                        "cost_usd": float(evt.get("total_cost_usd") or 0.0),
                        "input_tokens": int(usage.get("input_tokens") or 0),
                        "output_tokens": int(usage.get("output_tokens") or 0),
                    }
                # `result` is Claude's end-of-turn marker: finish now instead of waiting on
                # process/pipe exit, which background jobs can delay indefinitely.
                final_seen = True
                break

        if final_seen:
            await _reap_after_final_event(proc)
        code = await proc.wait()
        await stderr_task
        if handle.cancelled:
            yield {"type": "cancelled"}
        elif code != 0 and not final_seen:
            err_text = "\n".join(stderr_lines[-8:]).strip() or f"claude exited with status {code}"
            yield {"type": "error", "message": err_text}
    finally:
        if not stderr_task.done():
            stderr_task.cancel()
        eof_task.cancel()


async def stream_codex_turn(
    prompt: str,
    workspace: str,
    provider_session_id: str | None,
    model: str | None,
    effort: str | None,
    permission_mode: str,
    handle: ChatRunHandle,
) -> AsyncIterator[dict[str, Any]]:
    binary = shutil.which("codex")
    if not binary:
        yield {"type": "error", "message": "Codex CLI (`codex`) is not installed."}
        return

    perm_flags: list[str] = []
    if permission_mode == "plan":
        perm_flags = ["-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"']
    elif permission_mode == "bypass":
        perm_flags = ["--dangerously-bypass-approvals-and-sandbox"]
    else:
        # "auto" / "acceptEdits": allow workspace edits & shell commands cleanly without blocking on TTY approvals
        perm_flags = ["-c", 'sandbox_mode="workspace-write"', "-c", 'approval_policy="never"']

    if effort:
        codex_effort = "xhigh" if effort == "max" else effort
        perm_flags.extend(["-c", f'model_reasoning_effort="{codex_effort}"'])

    if provider_session_id:
        cmd = [binary, "exec", "resume", "--json", "--skip-git-repo-check", *perm_flags]
        if model:
            cmd.extend(["-m", model])
        cmd.extend([provider_session_id, prompt])
    else:
        cmd = [binary, "exec", "--json", "--skip-git-repo-check", *perm_flags]
        if model:
            cmd.extend(["-m", model])
        cmd.append(prompt)

    env = _clean_shell_env()
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=workspace,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        limit=1024 * 1024 * 4,
        close_fds=True,
    )
    handle.proc = proc
    assert proc.stdout is not None and proc.stderr is not None

    emitted_blocks = 0
    stderr_lines: list[str] = []
    final_seen = False

    async def _drain_stderr() -> None:
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            stderr_lines.append(line.decode("utf-8", errors="replace").rstrip())

    stderr_task = asyncio.create_task(_drain_stderr())
    eof_task = asyncio.create_task(_force_eof_after_exit(proc))

    try:
        while True:
            raw_line = await proc.stdout.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue

            etype = evt.get("type")

            if etype == "thread.started" and evt.get("thread_id"):
                yield {"type": "session_bound", "provider_session_id": evt["thread_id"]}

            elif etype in ("item.started", "item.updated", "item.completed"):
                item = evt.get("item") or {}
                itype = item.get("type")
                item_id = item.get("id") or ""

                if itype == "agent_message" and etype == "item.completed":
                    text = str(item.get("text") or "").strip()
                    if text:
                        prefix = "\n\n" if emitted_blocks > 0 else ""
                        emitted_blocks += 1
                        yield {"type": "text_delta", "text": prefix + text}
                elif itype == "reasoning" and etype == "item.completed":
                    text = str(item.get("text") or "").strip()
                    if text:
                        yield {"type": "reasoning_delta", "text": text + "\n"}
                elif itype == "command_execution":
                    command = item.get("command") or "shell"
                    if etype == "item.started":
                        yield {
                            "type": "tool_use",
                            "id": item_id,
                            "name": "Shell",
                            "summary": str(command)[:260],
                            "status": "running",
                        }
                    elif etype == "item.completed":
                        exit_code = item.get("exit_code")
                        output = item.get("aggregated_output") or ""
                        yield {
                            "type": "tool_result",
                            "id": item_id,
                            "is_error": bool(exit_code not in (None, 0)),
                            "output": str(output)[:2000] or f"exit code {exit_code}",
                        }
                elif itype in ("file_change", "mcp_tool_call"):
                    if etype == "item.started":
                        yield {
                            "type": "tool_use",
                            "id": item_id,
                            "name": str(item.get("tool") or itype),
                            "summary": _summarize_tool_input(item.get("changes") or item.get("arguments") or item),
                            "status": "running",
                        }
                    elif etype == "item.completed":
                        yield {
                            "type": "tool_result",
                            "id": item_id,
                            "is_error": item.get("status") == "failed",
                            "output": _summarize_tool_input(item.get("result") or item.get("changes") or "done"),
                        }

            elif etype == "turn.completed":
                usage = evt.get("usage") or {}
                yield {
                    "type": "usage",
                    "cost_usd": 0.0,
                    "input_tokens": int(usage.get("input_tokens") or 0),
                    "output_tokens": int(usage.get("output_tokens") or 0),
                }
                final_seen = True
                break
            elif etype == "turn.failed":
                err = evt.get("error") or {}
                yield {"type": "error", "message": str(err.get("message") or evt)}
                final_seen = True
                break

        if final_seen:
            # Also releases Codex's per-thread writer lock promptly for the next turn / terminal.
            await _reap_after_final_event(proc)
        code = await proc.wait()
        await stderr_task
        if handle.cancelled:
            yield {"type": "cancelled"}
        elif code != 0 and not final_seen:
            err_text = "\n".join(stderr_lines[-8:]).strip() or f"codex exited with status {code}"
            yield {"type": "error", "message": err_text}
    finally:
        if not stderr_task.done():
            stderr_task.cancel()
        eof_task.cancel()


async def stream_antigravity_turn(
    prompt: str,
    workspace: str,
    provider_session_id: str | None,
    model: str | None,
    effort: str | None,
    permission_mode: str,
    handle: ChatRunHandle,
) -> AsyncIterator[dict[str, Any]]:
    agy_bin = shutil.which("agy")
    if agy_bin:
        agy_mode = "plan" if permission_mode == "plan" else ("accept-edits" if permission_mode == "acceptEdits" else "auto")
        cmd = [agy_bin, "--output-format=stream-json", f"--mode={agy_mode}"]
        if permission_mode == "bypass":
            cmd.append("--dangerously-skip-permissions")
        if provider_session_id:
            cmd.append(f"--resume={provider_session_id}")
        if model:
            cmd.append(f"--model={model}")
        if effort:
            cmd.append(f"--effort={effort}")
        cmd.append(f"-p={prompt}")

        env = _clean_shell_env()
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=workspace,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            limit=1024 * 1024 * 4,
            close_fds=True,
        )
        handle.proc = proc
        assert proc.stdout is not None and proc.stderr is not None

        emitted_text = False
        seen_tools: set[str] = set()
        stderr_lines: list[str] = []

        async def _drain_stderr() -> None:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                stderr_lines.append(line.decode("utf-8", errors="replace").rstrip())

        stderr_task = asyncio.create_task(_drain_stderr())
        eof_task = asyncio.create_task(_force_eof_after_exit(proc))

        try:
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    evt = json.loads(line)
                except json.JSONDecodeError:
                    continue

                ename = evt.get("event")
                cid = evt.get("conversation_id")
                if cid:
                    yield {"type": "session_bound", "provider_session_id": cid}

                if ename == "step_update":
                    su = evt.get("step_update") or {}
                    scid = su.get("conversation_id")
                    if scid:
                        yield {"type": "session_bound", "provider_session_id": scid}

                    step_type = str(su.get("step_type") or "")
                    state = str(su.get("state") or "")
                    step_idx = su.get("step_index")
                    tool_id = f"agy-step-{step_idx}"

                    if su.get("thinking_delta"):
                        yield {"type": "reasoning_delta", "text": str(su["thinking_delta"])}
                    if su.get("text_delta"):
                        emitted_text = True
                        yield {"type": "text_delta", "text": str(su["text_delta"])}

                    if step_type and step_type not in ("user_input", "agent_response"):
                        if tool_id not in seen_tools:
                            seen_tools.add(tool_id)
                            yield {
                                "type": "tool_use",
                                "id": tool_id,
                                "name": str(su.get("tool_name") or step_type.replace("_", " ").title()),
                                "summary": str(su.get("summary") or su.get("title") or step_type)[:220],
                                "status": "running",
                            }
                        if state in ("DONE", "ERROR", "CANCELLED"):
                            yield {
                                "type": "tool_result",
                                "id": tool_id,
                                "is_error": state == "ERROR",
                                "output": str(su.get("output") or su.get("summary") or state)[:2000],
                            }

                elif ename == "result":
                    res = evt.get("result") or {}
                    rcid = res.get("conversation_id")
                    if rcid:
                        yield {"type": "session_bound", "provider_session_id": rcid}
                    status = str(res.get("status") or "")
                    if status and status not in ("SUCCESS", "OK"):
                        yield {"type": "error", "message": str(res.get("error") or res.get("response") or f"agy status: {status}")}
                    else:
                        final_resp = str(res.get("response") or "")
                        if final_resp and not emitted_text:
                            emitted_text = True
                            yield {"type": "text_delta", "text": final_resp}
                        usage = res.get("usage") or {}
                        yield {
                            "type": "usage",
                            "cost_usd": 0.0,
                            "input_tokens": int(usage.get("input_tokens") or 0),
                            "output_tokens": int(usage.get("output_tokens") or 0),
                        }

            code = await proc.wait()
            await stderr_task
            if handle.cancelled:
                yield {"type": "cancelled"}
            elif code != 0:
                err_text = "\n".join(stderr_lines[-8:]).strip() or f"agy exited with status {code}"
                yield {"type": "error", "message": err_text}
        finally:
            if not stderr_task.done():
                stderr_task.cancel()
            eof_task.cancel()
        return

    # Fallback: local ConversationService HTTP API if `agy` CLI is unavailable
    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
    if not ls_addr or not csrf:
        yield {"type": "error", "message": "Neither `agy` CLI nor ANTIGRAVITY_LS_ADDRESS is available."}
        return

    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": csrf,
    }
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            body: dict[str, Any] = {
                "title": prompt[:60],
                "prompt": [{"text": f"[Workspace: {workspace}]\n\n{prompt}"}],
                "tags": ["agent-ops-dashboard"],
            }
            if model:
                body["model"] = model
            resp = await client.post(
                f"http://{ls_addr}/product.v1.ConversationService/CreateConversation",
                headers=headers,
                json=body,
            )
            if resp.status_code != 200:
                yield {"type": "error", "message": f"Antigravity HTTP {resp.status_code}: {resp.text[:300]}"}
                return

            conv_id = ((resp.json() or {}).get("conversation") or {}).get("id")
            if not conv_id:
                yield {"type": "error", "message": "Antigravity returned no conversation ID."}
                return
            yield {"type": "session_bound", "provider_session_id": conv_id}

            for _ in range(180):
                if handle.cancelled:
                    yield {"type": "cancelled"}
                    return
                await asyncio.sleep(1.0)
                st = await client.post(
                    f"http://{ls_addr}/product.v1.ConversationService/GetConversation",
                    headers=headers,
                    json={"conversationId": conv_id},
                )
                if st.status_code == 200:
                    run_state = (((st.json() or {}).get("conversation") or {}).get("state") or {}).get("runState")
                    if run_state == "RUN_STATE_IDLE":
                        break

            synced = load_native_transcript("antigravity", conv_id)
            reply_text = next((m["content"] for m in reversed(synced) if m["role"] == "assistant" and m["content"]), "")
            yield {"type": "text_delta", "text": reply_text or f"Conversation `{conv_id}` completed."}
    except Exception as exc:
        yield {"type": "error", "message": f"Antigravity API error: {exc}"}


async def stream_opencode_turn(
    prompt: str,
    workspace: str,
    provider_session_id: str | None,
    model: str | None,
    effort: str | None,
    permission_mode: str,
    handle: ChatRunHandle,
) -> AsyncIterator[dict[str, Any]]:
    binary = shutil.which("opencode")
    if not binary:
        yield {"type": "error", "message": "OpenCode CLI (`opencode`) is not installed."}
        return

    cmd = [binary, "run", "--format", "json", "--thinking"]
    if permission_mode in ("auto", "bypass"):
        cmd.append("--auto")
    if provider_session_id:
        cmd.extend(["--session", provider_session_id])
    if model:
        cmd.extend(["--model", model])
    if effort:
        cmd.extend(["--variant", effort])
    cmd.append(prompt)

    env = _clean_shell_env()
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=workspace,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        limit=1024 * 1024 * 4,
        close_fds=True,
    )
    handle.proc = proc
    assert proc.stdout is not None and proc.stderr is not None

    emitted_blocks = 0
    seen_tools: set[str] = set()
    stderr_lines: list[str] = []

    async def _drain_stderr() -> None:
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            stderr_lines.append(line.decode("utf-8", errors="replace").rstrip())

    stderr_task = asyncio.create_task(_drain_stderr())
    eof_task = asyncio.create_task(_force_eof_after_exit(proc))

    try:
        while True:
            raw_line = await proc.stdout.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue

            etype = evt.get("type")
            part = evt.get("part") if isinstance(evt.get("part"), dict) else {}
            sid = evt.get("sessionID") or part.get("sessionID")
            if sid:
                yield {"type": "session_bound", "provider_session_id": str(sid)}

            if etype == "text":
                text = str(part.get("text") or evt.get("text") or "").strip()
                if text:
                    prefix = "\n\n" if emitted_blocks > 0 else ""
                    emitted_blocks += 1
                    yield {"type": "text_delta", "text": prefix + text}

            elif etype == "reasoning":
                text = str(part.get("text") or evt.get("text") or "").strip()
                if text:
                    yield {"type": "reasoning_delta", "text": text + "\n"}

            elif etype == "tool_use":
                tid = str(part.get("callID") or part.get("id") or f"oc-tool-{len(seen_tools)}")
                state = part.get("state") if isinstance(part.get("state"), dict) else {}
                tool_name = str(part.get("tool") or "tool")
                status = str(state.get("status") or "")

                if tid not in seen_tools:
                    seen_tools.add(tid)
                    yield {
                        "type": "tool_use",
                        "id": tid,
                        "name": tool_name,
                        "summary": _summarize_tool_input(state.get("input") or state.get("title") or tool_name),
                        "status": "running",
                    }
                if status in ("completed", "error"):
                    out = state.get("output") or state.get("error") or status
                    yield {
                        "type": "tool_result",
                        "id": tid,
                        "is_error": status == "error",
                        "output": str(out)[:2000],
                    }

            elif etype == "step_finish":
                tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
                yield {
                    "type": "usage",
                    "cost_usd": float(part.get("cost") or 0.0),
                    "input_tokens": int(tokens.get("input") or 0),
                    "output_tokens": int(tokens.get("output") or 0),
                }

            elif etype == "error":
                err_obj = evt.get("error") or {}
                if isinstance(err_obj, dict):
                    msg = (err_obj.get("data") or {}).get("message") or err_obj.get("message") or err_obj.get("name")
                else:
                    msg = str(err_obj)
                yield {"type": "error", "message": str(msg or "OpenCode returned an error.")}

        code = await proc.wait()
        await stderr_task
        if handle.cancelled:
            yield {"type": "cancelled"}
        elif code != 0:
            err_text = "\n".join(stderr_lines[-8:]).strip() or f"opencode exited with status {code}"
            yield {"type": "error", "message": err_text}
    finally:
        if not stderr_task.done():
            stderr_task.cancel()
        eof_task.cancel()


def _hermes_bin() -> str | None:
    return shutil.which("hermes", path=_clean_shell_env().get("PATH"))


async def stream_hermes_turn(
    prompt: str,
    workspace: str,
    provider_session_id: str | None,
    model: str | None,
    effort: str | None,
    permission_mode: str,
    handle: ChatRunHandle,
) -> AsyncIterator[dict[str, Any]]:
    """One headless Hermes turn: `hermes chat --query-file - --oneshot --format stream-json`.

    The prompt goes through stdin (`--query-file -`), so text starting with "-" is never parsed
    as a flag. Hermes v0.23 runs the turn on its gateway; this process is only a client.
    Events: system/init, text, tool_use, tool_result, result (the end-of-turn marker, with
    session_id, tokens and error). Non-JSON lines ("Session: <id>") are skipped."""
    from app.engines.hermes import creation_args

    binary = _hermes_bin()
    if not binary:
        yield {"type": "error", "message": "Hermes Agent CLI (`hermes`) is not installed."}
        return
    cmd = [binary, "chat", "--query-file", "-", "--oneshot", "--format", "stream-json"]
    if provider_session_id:
        cmd += ["--resume", provider_session_id]  # creation options are frozen into the session
    else:
        cmd += creation_args(model, effort, permission_mode)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=workspace,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_clean_shell_env(),
        limit=1024 * 1024 * 4,
        close_fds=True,
    )
    handle.proc = proc
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        proc.stdin.write(prompt.encode("utf-8"))
        await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    proc.stdin.close()

    stderr_lines: list[str] = []
    bound: str | None = provider_session_id
    emitted_text = False
    final_seen = False

    async def _drain_stderr() -> None:
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            stderr_lines.append(line.decode("utf-8", errors="replace").rstrip())

    stderr_task = asyncio.create_task(_drain_stderr())
    eof_task = asyncio.create_task(_force_eof_after_exit(proc))
    try:
        while True:
            raw_line = await proc.stdout.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                if line.startswith("Session:"):
                    sid = line.split(":", 1)[1].strip()
                    if sid and sid != bound:
                        bound = sid
                        yield {"type": "session_bound", "provider_session_id": sid}
                continue
            if not isinstance(evt, dict):
                continue
            etype = evt.get("type")
            sid = str(evt.get("session_id") or "")
            if sid and sid != bound:
                bound = sid
                yield {"type": "session_bound", "provider_session_id": sid}
            if etype == "text" and evt.get("text"):
                text = str(evt["text"])
                if not emitted_text:
                    text = text.lstrip("\n")
                if text:
                    emitted_text = True
                    yield {"type": "text_delta", "text": text}
            elif etype == "tool_use":
                yield {
                    "type": "tool_use",
                    "id": str(evt.get("tool_call_id") or evt.get("id") or ""),
                    "name": str(evt.get("name") or "tool"),
                    "summary": _summarize_tool_input(evt.get("input")),
                    "status": "running",
                }
            elif etype == "tool_result":
                yield {
                    "type": "tool_result",
                    "id": str(evt.get("tool_call_id") or evt.get("id") or ""),
                    "is_error": bool(evt.get("is_error")),
                    "output": str(evt.get("output") or "")[:2000],
                }
            elif etype == "result":
                final_seen = True
                err = str(evt.get("error") or "").strip()
                if err or int(evt.get("exit_code") or 0) != 0:
                    if not handle.cancelled:
                        yield {"type": "error", "message": err or f"hermes exited with status {evt.get('exit_code')}"}
                else:
                    res_text = str(evt.get("text") or "").strip()
                    if res_text and not emitted_text:
                        emitted_text = True
                        yield {"type": "text_delta", "text": res_text}
                    tokens = evt.get("tokens") if isinstance(evt.get("tokens"), dict) else {}
                    yield {
                        "type": "usage",
                        "cost_usd": 0.0,
                        "input_tokens": int(tokens.get("input") or 0),
                        "output_tokens": int(tokens.get("output") or 0),
                    }
                break

        if final_seen:
            await _reap_after_final_event(proc)
        code = await proc.wait()
        await stderr_task
        if handle.cancelled:
            yield {"type": "cancelled"}
        elif code != 0 and not final_seen:
            err_text = "\n".join(stderr_lines[-8:]).strip() or f"hermes exited with status {code}"
            yield {"type": "error", "message": err_text}
    finally:
        if not stderr_task.done():
            stderr_task.cancel()
        eof_task.cancel()


def build_resume_terminal_command(
    harness_id: str,
    provider_session_id: str | None,
    permission_mode: str = "auto",
    model: str | None = None,
    effort: str | None = None,
) -> str:
    if harness_id == "claude":
        perm = _claude_perm_flag(permission_mode)
        parts = ["claude", "--permission-mode", perm]
        if perm == "bypassPermissions":
            parts.append("--allow-dangerously-skip-permissions")
        if model:
            parts.extend(["--model", model])
        if effort:
            parts.extend(["--effort", "high" if effort == "xhigh" else effort])
        if provider_session_id:
            parts.extend(["--resume", provider_session_id])
        return " ".join(parts)
    if harness_id == "codex":
        parts = ["codex"]
        if model:
            parts.extend(["-m", model])
        if effort:
            codex_effort = "xhigh" if effort == "max" else effort
            parts.extend(["-c", f'model_reasoning_effort="{codex_effort}"'])
        if provider_session_id:
            parts.extend(["resume", provider_session_id])
        return " ".join(parts)
    if harness_id == "antigravity":
        parts = ["agy"]
        if model:
            parts.append(f"--model={model}")
        if effort:
            parts.append(f"--effort={effort}")
        if provider_session_id:
            parts.extend(["--resume", provider_session_id])
        return " ".join(parts)
    if harness_id == "hermes":
        from app.engines.hermes import creation_args

        parts = ["hermes", "chat", "--cli"]
        if provider_session_id:
            parts.extend(["--resume", provider_session_id])
        else:
            parts.extend(creation_args(model, effort, permission_mode))
        return shlex.join(parts)
    if harness_id == "opencode":
        parts = ["opencode"]
        if model:
            parts.extend(["-m", model])
        if provider_session_id:
            parts.extend(["-s", provider_session_id])
        return " ".join(parts)
    raise ValueError(f"{harness_id} does not support CLI terminal fallback.")


async def stream_harness_turn(
    harness_id: str,
    prompt: str,
    workspace: str,
    provider_session_id: str | None,
    model: str | None,
    handle: ChatRunHandle,
    permission_mode: str = "auto",
    effort: str | None = None,
) -> AsyncIterator[dict[str, Any]]:
    if harness_id == "claude":
        async for evt in stream_claude_turn(prompt, workspace, provider_session_id, model, effort, permission_mode, handle):
            yield evt
    elif harness_id == "codex":
        async for evt in stream_codex_turn(prompt, workspace, provider_session_id, model, effort, permission_mode, handle):
            yield evt
    elif harness_id == "antigravity":
        async for evt in stream_antigravity_turn(prompt, workspace, provider_session_id, model, effort, permission_mode, handle):
            yield evt
    elif harness_id == "opencode":
        async for evt in stream_opencode_turn(prompt, workspace, provider_session_id, model, effort, permission_mode, handle):
            yield evt
    elif harness_id == "hermes":
        async for evt in stream_hermes_turn(prompt, workspace, provider_session_id, model, effort, permission_mode, handle):
            yield evt
    else:
        yield {"type": "error", "message": f"Unsupported harness for chat: {harness_id}"}


_MODEL_CACHE: tuple[float, dict[str, list[dict[str, str]]]] | None = None


def discover_harness_models(force_refresh: bool = False) -> dict[str, list[dict[str, str]]]:
    """Discover real available models per harness (cached for 5 minutes)."""
    global _MODEL_CACHE
    now = time.time()
    if not force_refresh and _MODEL_CACHE is not None and (now - _MODEL_CACHE[0]) < 300:
        return _MODEL_CACHE[1]

    home = Path.home()
    env = _clean_shell_env()
    catalog: dict[str, list[dict[str, str]]] = {
        "claude": [],
        "codex": [],
        "antigravity": [],
        "opencode": [],
        "hermes": [],
    }

    # 1. Claude: read configured default from ~/.claude/settings.json + standard aliases
    claude_seen: set[str] = set()
    claude_cfg = home / ".claude" / "settings.json"
    if claude_cfg.is_file():
        try:
            cfg = json.loads(claude_cfg.read_text(encoding="utf-8"))
            m = str(cfg.get("model") or "").strip()
            if m and m not in claude_seen:
                claude_seen.add(m)
                catalog["claude"].append({"id": m, "label": f"{m} (configured)"})
        except Exception:
            pass
    for mid, label in [
        ("opus", "Claude Opus (latest)"),
        ("sonnet", "Claude Sonnet (latest)"),
        ("haiku", "Claude Haiku (latest)"),
    ]:
        if mid not in claude_seen:
            claude_seen.add(mid)
            catalog["claude"].append({"id": mid, "label": label})

    # 2. Codex: read configured model + NUX models from ~/.codex/config.toml
    codex_seen: set[str] = set()
    codex_cfg = home / ".codex" / "config.toml"
    if codex_cfg.is_file():
        try:
            raw = codex_cfg.read_text(encoding="utf-8", errors="replace")
            m_match = re.search(r'^\s*model\s*=\s*"([^"]+)"', raw, re.MULTILINE)
            if m_match:
                cm = m_match.group(1).strip()
                if cm and cm not in codex_seen:
                    codex_seen.add(cm)
                    catalog["codex"].append({"id": cm, "label": f"{cm} (configured)"})
            for extra in re.findall(r'"(gpt-[^"]+)"\s*=\s*\d+', raw):
                if extra not in codex_seen:
                    codex_seen.add(extra)
                    catalog["codex"].append({"id": extra, "label": extra})
        except Exception:
            pass
    for mid in ("gpt-5.4", "o3", "o4-mini"):
        if mid not in codex_seen:
            codex_seen.add(mid)
            catalog["codex"].append({"id": mid, "label": mid})

    # 3. Antigravity: query `agy models`
    agy_bin = shutil.which("agy")
    if agy_bin:
        try:
            res = subprocess.run(
                [agy_bin, "models"],
                capture_output=True,
                text=True,
                timeout=6,
                env=env,
                close_fds=True,
            )
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    if "\t" in line:
                        mid, label = line.split("\t", 1)
                        mid, label = mid.strip(), label.strip()
                        if mid:
                            catalog["antigravity"].append({"id": mid, "label": label or mid})
        except Exception:
            pass

    # 4. OpenCode: query `opencode models`
    oc_bin = shutil.which("opencode")
    if oc_bin:
        try:
            res = subprocess.run(
                [oc_bin, "models"],
                capture_output=True,
                text=True,
                timeout=6,
                env=env,
                close_fds=True,
            )
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    mid = line.strip()
                    if "/" in mid and " " not in mid:
                        catalog["opencode"].append({"id": mid, "label": mid})
        except Exception:
            pass

    # 5. Hermes: the configured default (via `hermes config get`, never by reading config.yaml,
    #    which may hold keys) + the model picker's cached provider lists (model ids only).
    catalog["hermes"] = _discover_hermes_models(env)

    _MODEL_CACHE = (now, catalog)
    return catalog


HERMES_MODELS_PER_PROVIDER = 40


def _discover_hermes_models(env: dict[str, str]) -> list[dict[str, str]]:
    from app.engines.hermes import KNOWN_PROVIDERS, hermes_home

    out: list[dict[str, str]] = []
    seen: set[str] = set()
    hermes_bin = shutil.which("hermes", path=env.get("PATH"))
    default_provider = ""
    if hermes_bin:
        values: dict[str, str] = {}
        for key in ("model.default", "model.provider"):
            try:
                res = subprocess.run(
                    [hermes_bin, "config", "get", key],
                    capture_output=True, text=True, timeout=8, env=env, close_fds=True,
                    stdin=subprocess.DEVNULL,
                )  # fmt: skip
            except Exception:
                continue
            val = res.stdout.strip().splitlines()[-1].strip() if res.returncode == 0 and res.stdout.strip() else ""
            if val and " " not in val and len(val) < 200:
                values[key] = val
        default_provider = values.get("model.provider", "")
        configured = values.get("model.default")
        if configured:
            seen.add(configured)
            label = f"{configured} (configured" + (f", {default_provider})" if default_provider else ")")
            out.append({"id": configured, "label": label})
    try:
        cache = json.loads((hermes_home() / "provider_models_cache.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    if isinstance(cache, dict):
        for provider, entry in cache.items():
            models = entry.get("models") if isinstance(entry, dict) else None
            if not isinstance(models, list) or provider not in KNOWN_PROVIDERS:
                continue
            for mid in models[:HERMES_MODELS_PER_PROVIDER]:
                if not isinstance(mid, str) or not mid or " " in mid:
                    continue
                full = mid if provider == default_provider else f"{provider}:{mid}"
                if full not in seen:
                    seen.add(full)
                    out.append({"id": full, "label": f"{mid} ({provider})"})
    return out
