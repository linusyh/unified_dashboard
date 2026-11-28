from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Any, AsyncIterator

import httpx

from app.services.tmux_pty import _clean_shell_env


class ChatRunHandle:
    """Tracks an active turn's subprocess so it can be cleanly cancelled."""

    def __init__(self) -> None:
        self.proc: asyncio.subprocess.Process | None = None
        self.cancelled = False

    async def cancel(self) -> None:
        self.cancelled = True
        if self.proc is not None and self.proc.returncode is None:
            try:
                self.proc.terminate()
                await asyncio.wait_for(self.proc.wait(), timeout=2.0)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass


def _summarize_tool_input(tool_input: Any) -> str:
    if isinstance(tool_input, str):
        return tool_input[:300]
    if isinstance(tool_input, dict):
        for key in ("command", "file_path", "path", "pattern", "query", "url", "description"):
            if key in tool_input and tool_input[key]:
                return f"{key}: {str(tool_input[key])[:240]}"
        return json.dumps(tool_input)[:260]
    return str(tool_input)[:260]


async def stream_claude_turn(
    prompt: str,
    workspace: str,
    provider_session_id: str | None,
    model: str | None,
    handle: ChatRunHandle,
) -> AsyncIterator[dict[str, Any]]:
    binary = shutil.which("claude")
    if not binary:
        yield {"type": "error", "message": "Claude Code CLI (`claude`) is not installed."}
        return

    cmd = [
        binary,
        "-p",
        "--verbose",
        "--output-format",
        "stream-json",
        "--include-partial-messages",
    ]
    if provider_session_id:
        cmd.extend(["--resume", provider_session_id])
    if model:
        cmd.extend(["--model", model])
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

    saw_stream_deltas = False
    stderr_lines: list[str] = []

    async def _drain_stderr() -> None:
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            stderr_lines.append(line.decode("utf-8", errors="replace").rstrip())

    stderr_task = asyncio.create_task(_drain_stderr())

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

            # Capture session id on init or any top-level event carrying one
            sid = evt.get("session_id")
            if sid:
                yield {"type": "session_bound", "provider_session_id": sid}

            if etype == "stream_event":
                inner = evt.get("event") or {}
                inner_type = inner.get("type")
                if inner_type == "content_block_delta":
                    delta = inner.get("delta") or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        saw_stream_deltas = True
                        yield {"type": "text_delta", "text": delta["text"]}
                    elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
                        yield {"type": "reasoning_delta", "text": delta["thinking"]}

            elif etype == "assistant":
                msg = evt.get("message") or {}
                blocks = msg.get("content") or []
                for blk in blocks:
                    btype = blk.get("type")
                    if btype == "tool_use":
                        yield {
                            "type": "tool_use",
                            "id": blk.get("id") or "",
                            "name": blk.get("name") or "tool",
                            "summary": _summarize_tool_input(blk.get("input")),
                            "status": "running",
                        }
                    elif btype == "text" and blk.get("text") and not saw_stream_deltas:
                        yield {"type": "text_delta", "text": blk["text"]}
                    elif btype == "thinking" and blk.get("thinking") and not saw_stream_deltas:
                        yield {"type": "reasoning_delta", "text": blk["thinking"]}

            elif etype == "user":
                msg = evt.get("message") or {}
                blocks = msg.get("content") or []
                for blk in blocks:
                    if blk.get("type") == "tool_result":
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
                if evt.get("is_error"):
                    yield {"type": "error", "message": str(evt.get("result") or "Claude returned an error.")}
                else:
                    if evt.get("result") and not saw_stream_deltas:
                        yield {"type": "text_delta", "text": str(evt["result"])}
                    yield {
                        "type": "usage",
                        "cost_usd": float(evt.get("total_cost_usd") or 0.0),
                        "input_tokens": int(usage.get("input_tokens") or 0),
                        "output_tokens": int(usage.get("output_tokens") or 0),
                    }

        code = await proc.wait()
        await stderr_task
        if handle.cancelled:
            yield {"type": "cancelled"}
        elif code != 0:
            err_text = "\n".join(stderr_lines[-8:]).strip() or f"claude exited with status {code}"
            yield {"type": "error", "message": err_text}
    finally:
        if not stderr_task.done():
            stderr_task.cancel()


async def stream_codex_turn(
    prompt: str,
    workspace: str,
    provider_session_id: str | None,
    model: str | None,
    handle: ChatRunHandle,
) -> AsyncIterator[dict[str, Any]]:
    binary = shutil.which("codex")
    if not binary:
        yield {"type": "error", "message": "Codex CLI (`codex`) is not installed."}
        return

    if provider_session_id:
        cmd = [binary, "exec", "resume", "--json", "--skip-git-repo-check"]
        if model:
            cmd.extend(["-m", model])
        cmd.extend([provider_session_id, prompt])
    else:
        cmd = [binary, "exec", "--json", "--skip-git-repo-check"]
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

    stderr_lines: list[str] = []

    async def _drain_stderr() -> None:
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            stderr_lines.append(line.decode("utf-8", errors="replace").rstrip())

    stderr_task = asyncio.create_task(_drain_stderr())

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
                    text = item.get("text") or ""
                    if text:
                        yield {"type": "text_delta", "text": text}
                elif itype == "reasoning" and etype == "item.completed":
                    text = item.get("text") or ""
                    if text:
                        yield {"type": "reasoning_delta", "text": text + "\n"}
                elif itype == "command_execution":
                    command = item.get("command") or "shell"
                    if etype == "item.started":
                        yield {
                            "type": "tool_use",
                            "id": item_id,
                            "name": "Shell",
                            "summary": command[:260],
                            "status": "running",
                        }
                    elif etype == "item.completed":
                        exit_code = item.get("exit_code")
                        output = item.get("aggregated_output") or ""
                        yield {
                            "type": "tool_result",
                            "id": item_id,
                            "is_error": bool(exit_code not in (None, 0)),
                            "output": output[:2000] or f"exit code {exit_code}",
                        }
                elif itype in ("file_change", "mcp_tool_call"):
                    if etype == "item.started":
                        yield {
                            "type": "tool_use",
                            "id": item_id,
                            "name": item.get("tool") or itype,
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
            elif etype == "turn.failed":
                err = evt.get("error") or {}
                yield {"type": "error", "message": str(err.get("message") or evt)}

        code = await proc.wait()
        await stderr_task
        if handle.cancelled:
            yield {"type": "cancelled"}
        elif code != 0:
            err_text = "\n".join(stderr_lines[-8:]).strip() or f"codex exited with status {code}"
            yield {"type": "error", "message": err_text}
    finally:
        if not stderr_task.done():
            stderr_task.cancel()


async def stream_antigravity_turn(
    prompt: str,
    workspace: str,
    provider_session_id: str | None,
    model: str | None,
    handle: ChatRunHandle,
) -> AsyncIterator[dict[str, Any]]:
    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
    if not ls_addr or not csrf:
        yield {
            "type": "error",
            "message": (
                "Local Antigravity ConversationService is not configured in this server process. "
                "Export ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN (or start the dashboard from Antigravity) to drive Antigravity turns."
            ),
        }
        return

    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": csrf,
    }

    if provider_session_id:
        yield {
            "type": "error",
            "message": (
                f"Antigravity ConversationService supports creating new conversations from external callers "
                f"(active conversation: {provider_session_id}). Start a new Antigravity chat or continue this one in the Antigravity UI."
            ),
        }
        return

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
                yield {"type": "error", "message": f"Antigravity CreateConversation HTTP {resp.status_code}: {resp.text[:300]}"}
                return

            conv = (resp.json() or {}).get("conversation") or {}
            conv_id = conv.get("id")
            if not conv_id:
                yield {"type": "error", "message": "Antigravity returned no conversation ID."}
                return

            yield {"type": "session_bound", "provider_session_id": conv_id}
            yield {"type": "tool_use", "id": conv_id, "name": "Antigravity Session", "summary": f"Conversation {conv_id}", "status": "running"}

            # Poll GetConversation until RUN_STATE_IDLE (up to 120s)
            summary = ""
            for _ in range(120):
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
                    cobj = (st.json() or {}).get("conversation") or {}
                    state = cobj.get("state") or {}
                    run_state = state.get("runState")
                    summary = state.get("summary") or summary
                    if run_state == "RUN_STATE_IDLE":
                        break

            yield {"type": "tool_result", "id": conv_id, "is_error": False, "output": f"Completed ({conv_id})"}

            # Attempt to extract the last assistant response from Antigravity's local transcript if present
            transcript = Path.home() / ".gemini" / "antigravity" / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
            reply_text = ""
            if transcript.is_file():
                try:
                    for raw in reversed(transcript.read_text(encoding="utf-8", errors="replace").splitlines()):
                        rec = json.loads(raw)
                        if rec.get("role") in ("assistant", "model") and rec.get("text"):
                            reply_text = str(rec["text"])
                            break
                except Exception:
                    pass

            final_text = reply_text or summary or f"Antigravity conversation `{conv_id}` finished. Open it in Antigravity for full transcript."
            yield {"type": "text_delta", "text": final_text}
    except Exception as exc:
        yield {"type": "error", "message": f"Antigravity API error: {exc}"}


def build_resume_terminal_command(harness_id: str, provider_session_id: str | None) -> str:
    if harness_id == "claude":
        return f"claude --resume {provider_session_id}" if provider_session_id else "claude"
    if harness_id == "codex":
        return f"codex resume {provider_session_id}" if provider_session_id else "codex"
    raise ValueError(f"{harness_id} does not support CLI terminal fallback.")


async def stream_harness_turn(
    harness_id: str,
    prompt: str,
    workspace: str,
    provider_session_id: str | None,
    model: str | None,
    handle: ChatRunHandle,
) -> AsyncIterator[dict[str, Any]]:
    if harness_id == "claude":
        async for evt in stream_claude_turn(prompt, workspace, provider_session_id, model, handle):
            yield evt
    elif harness_id == "codex":
        async for evt in stream_codex_turn(prompt, workspace, provider_session_id, model, handle):
            yield evt
    elif harness_id == "antigravity":
        async for evt in stream_antigravity_turn(prompt, workspace, provider_session_id, model, handle):
            yield evt
    else:
        yield {"type": "error", "message": f"Unsupported harness for chat: {harness_id}"}
