from __future__ import annotations

import asyncio
import json
import os
import shutil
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


def build_resume_terminal_command(
    harness_id: str,
    provider_session_id: str | None,
    permission_mode: str = "auto",
) -> str:
    if harness_id == "claude":
        perm = _claude_perm_flag(permission_mode)
        extra = f"--permission-mode {perm}"
        if perm == "bypassPermissions":
            extra += " --allow-dangerously-skip-permissions"
        return f"claude {extra} --resume {provider_session_id}" if provider_session_id else f"claude {extra}"
    if harness_id == "codex":
        return f"codex resume {provider_session_id}" if provider_session_id else "codex"
    if harness_id == "antigravity":
        return f"agy --resume {provider_session_id}" if provider_session_id else "agy"
    if harness_id == "opencode":
        return f"opencode -s {provider_session_id}" if provider_session_id else "opencode"
    raise ValueError(f"{harness_id} does not support CLI terminal fallback.")


async def stream_harness_turn(
    harness_id: str,
    prompt: str,
    workspace: str,
    provider_session_id: str | None,
    model: str | None,
    handle: ChatRunHandle,
    permission_mode: str = "auto",
) -> AsyncIterator[dict[str, Any]]:
    if harness_id == "claude":
        async for evt in stream_claude_turn(prompt, workspace, provider_session_id, model, permission_mode, handle):
            yield evt
    elif harness_id == "codex":
        async for evt in stream_codex_turn(prompt, workspace, provider_session_id, model, permission_mode, handle):
            yield evt
    elif harness_id == "antigravity":
        async for evt in stream_antigravity_turn(prompt, workspace, provider_session_id, model, permission_mode, handle):
            yield evt
    elif harness_id == "opencode":
        async for evt in stream_opencode_turn(prompt, workspace, provider_session_id, model, permission_mode, handle):
            yield evt
    else:
        yield {"type": "error", "message": f"Unsupported harness for chat: {harness_id}"}
