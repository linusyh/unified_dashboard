from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from app.services.brain_svc import brain_service
from app.services.chat_runner import (
    ChatRunHandle,
    build_resume_terminal_command,
    discover_harness_models,
    stream_harness_turn,
)
from app.services.chat_store import chat_store
from app.services.harness_svc import harness_registry
from app.services.tmux_pty import (
    ensure_tmux_session,
    list_tmux_sessions,
    release_interactive_cli_in_tmux,
)
from app.services.transcript_sync import load_native_transcript


router = APIRouter(tags=["chat"])


@dataclass
class ActiveThreadRun:
    thread_id: str
    assistant_msg_id: str
    handle: ChatRunHandle
    task: asyncio.Task | None = None
    content_parts: list[str] = field(default_factory=list)
    reasoning_parts: list[str] = field(default_factory=list)
    tool_events: list[dict[str, Any]] = field(default_factory=list)
    tool_index: dict[str, int] = field(default_factory=dict)

    def broadcast(self, event: dict[str, Any]) -> None:
        _broadcast_to_thread(self.thread_id, event)


_active_runs: dict[str, ActiveThreadRun] = {}

# WebSocket subscribers are tracked per thread (not per run) so every open client of a
# thread — other tabs/devices included — sees turns started elsewhere. Queues are unbounded:
# a bounded queue would have to drop deltas when a client lags, leaving holes in its text.
_thread_subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}


def _broadcast_to_thread(thread_id: str, event: dict[str, Any]) -> None:
    for q in list(_thread_subscribers.get(thread_id, ())):
        q.put_nowait(event)


class CreateThreadRequest(BaseModel):
    harness_id: str
    title: str | None = None
    workspace_path: str | None = None
    model: str | None = None
    effort: str | None = None
    permission_mode: str = "auto"


class UpdateThreadRequest(BaseModel):
    title: str | None = None
    model: str | None = None
    effort: str | None = None
    permission_mode: str | None = None
    archived: bool | None = None


class ForkThreadRequest(BaseModel):
    message_id: str | None = None
    harness_id: str | None = None
    title: str | None = None


def _overlay_active_run(thread: dict[str, Any]) -> dict[str, Any]:
    """Overlay live in-memory streaming state without any disk/subprocess I/O."""
    thread_id = thread["id"]
    run = _active_runs.get(thread_id)
    if run is not None:
        for m in thread.get("messages") or []:
            if m["id"] == run.assistant_msg_id:
                m["content"] = "".join(run.content_parts)
                m["reasoning"] = "".join(run.reasoning_parts)
                m["tool_events"] = list(run.tool_events)
                m["status"] = "streaming"
        thread["status"] = "running"
    return thread


def _sync_thread_from_native(thread: dict[str, Any]) -> dict[str, Any]:
    """Hydrate missing or terminal-originated turns from the harness's native transcript file."""
    thread_id = thread["id"]
    if thread_id in _active_runs:
        return _overlay_active_run(thread)

    # Forked threads carry copied ancestor turns from SQLite before their own provider session began.
    # Avoid replacing them with a shorter native transcript from only the post-fork turns.
    if thread.get("forked_from_thread_id"):
        return thread

    native = load_native_transcript(thread["harness_id"], thread.get("provider_session_id"))
    if not native:
        return thread

    existing = thread.get("messages") or []
    existing_nonempty = sum(1 for m in existing if m.get("role") == "assistant" and (m.get("content") or "").strip())
    native_nonempty = sum(1 for m in native if m.get("role") == "assistant" and (m.get("content") or "").strip())

    # Sync whenever native transcript has more messages or recovers previously empty assistant messages
    if len(native) > len(existing) or native_nonempty > existing_nonempty:
        synced = chat_store.replace_messages(thread_id, native)
        thread["messages"] = synced
    return thread


# Threads between "send" and the run being registered (terminal hand-back in progress).
_preparing_turns: set[str] = set()


def _terminal_session_name(thread: dict[str, Any]) -> str:
    return f"{thread['harness_id']}-{thread['id'][:8]}"


async def _terminal_session_exists(thread: dict[str, Any]) -> bool:
    name = _terminal_session_name(thread)
    return any(s["name"] == name for s in await list_tmux_sessions())


async def _reclaim_from_terminal(thread_id: str) -> bool:
    """Hand a thread's provider session back from Drop to Terminal before a chat turn.

    Exits any CLI still open on the session in the thread's tmux pane (any harness), so the
    headless turn is the session's only writer, then imports turns typed in the terminal.
    Returns True if the stored messages changed.
    """
    thread = chat_store.get_thread(thread_id)
    if thread is None or not await _terminal_session_exists(thread):
        return False
    await release_interactive_cli_in_tmux(_terminal_session_name(thread), thread["harness_id"])
    if not thread.get("provider_session_id"):
        return False
    before = len(thread.get("messages") or [])
    synced = await asyncio.to_thread(_sync_thread_from_native, thread)
    return len(synced.get("messages") or []) != before


_MSG_REF_RE = re.compile(
    r"@ref\(\s*thread=([a-zA-Z0-9_-]+)\s*,\s*msg=([a-zA-Z0-9_-]+)(?:\s*,\s*mode=(message|context))?\s*\)"
)


def _start_background_turn(
    thread_id: str,
    prompt: str,
    context_thread_ids: list[str] | None = None,
) -> ActiveThreadRun:
    current = chat_store.get_thread(thread_id)
    if current is None:
        raise KeyError("Thread not found")

    if current["title"].startswith("New ") and not current.get("messages"):
        short_title = prompt.strip().splitlines()[0][:56]
        if short_title:
            chat_store.update_thread(thread_id, title=short_title)

    # Compile compact Cross-Harness Handoff Briefs (dragged threads) + pasted @ref(thread=..., msg=...) references
    brief_blocks: list[str] = []
    ref_tags: list[str] = []
    for cid in context_thread_ids or []:
        if cid == thread_id:
            continue
        try:
            brief = brain_service.compile_handoff_brief(cid)
            brief_blocks.append(brief["brief_markdown"])
            ref_tags.append(f"@{brief['harness_id']}:{brief['title'][:32]}")
        except KeyError:
            continue

    seen_msg_refs: set[tuple[str, str, str]] = set()
    for match in _MSG_REF_RE.finditer(prompt):
        ref_tid, ref_mid, ref_mode = match.group(1), match.group(2), match.group(3) or "message"
        key = (ref_tid, ref_mid, ref_mode)
        if key in seen_msg_refs:
            continue
        seen_msg_refs.add(key)
        try:
            resolved = brain_service.resolve_message_reference(
                ref_tid,
                ref_mid,
                include_context=(ref_mode == "context"),
            )
            brief_blocks.append(resolved["markdown"])
            mode_label = "+ctx" if ref_mode == "context" else "msg"
            ref_tags.append(f"@{resolved['harness_id']}:{ref_mid[:6]}({mode_label})")
        except KeyError:
            continue

    effective_prompt = prompt
    display_prompt = prompt

    # If this is the first live turn on a forked thread (no provider session bound yet,
    # but copied ancestor messages exist), seed the new session with the forked history
    # + `shared-brain` CLI pull pointers for any long turns.
    fork_preamble = ""
    prior_msgs = current.get("messages") or []
    if current.get("forked_from_thread_id") and not current.get("provider_session_id") and prior_msgs:
        per_msg_cap = 1500
        total_cap = 8000
        used = 0
        hist_lines = [
            "<forked_conversation_history>",
            f"This conversation was forked from thread `{current['forked_from_thread_id']}` "
            f"(new branch thread `{thread_id}`, {len(prior_msgs)} prior turns copied).",
            "Continue seamlessly from this exact point without repeating prior answers unless asked.",
            f"If any prior turn below is truncated, inspect the complete untruncated text via "
            f"`shared-brain read-message {thread_id} <msg_id>` or `shared-brain thread-outline {thread_id}`.\n",
        ]
        # Prefer the most recent turns if total_cap is tight, while keeping chronological order
        rendered_turns: list[str] = []
        for idx, pm in enumerate(prior_msgs):
            raw_c = (pm.get("content") or "").strip()
            if not raw_c:
                continue
            clipped = len(raw_c) > per_msg_cap
            body = raw_c[:per_msg_cap].rstrip() if clipped else raw_c
            note = (
                f"\n[Truncated: {len(body)}/{len(raw_c)} chars — run `shared-brain read-message {thread_id} {pm['id']}`]"
                if clipped
                else ""
            )
            block = f"### Turn #{idx + 1} ({pm['role']} · msg `{pm['id']}`)\n{body}{note}"
            rendered_turns.append(block)
        kept: list[str] = []
        for blk in reversed(rendered_turns):
            if used + len(blk) > total_cap and kept:
                break
            kept.append(blk)
            used += len(blk)
        kept.reverse()
        if len(kept) < len(rendered_turns):
            hist_lines.append(
                f"*(Showing last {len(kept)} of {len(rendered_turns)} prior turns. "
                f"Use `shared-brain read-turns {thread_id}` for earlier turns.)*\n"
            )
        hist_lines.extend(kept)
        hist_lines.append("</forked_conversation_history>")
        fork_preamble = "\n\n".join(hist_lines)

    if brief_blocks:
        joined_briefs = "\n\n---\n\n".join(brief_blocks)
        effective_prompt = (
            "<shared_context_handoff>\n"
            "The user attached or referenced context from another agent conversation:\n\n"
            f"{joined_briefs}\n"
            "</shared_context_handoff>\n\n"
            f"{prompt}"
        )
        if context_thread_ids:
            display_prompt = f"[Attached context: {', '.join(ref_tags)}]\n\n{prompt}"

    if fork_preamble:
        effective_prompt = f"{fork_preamble}\n\n{effective_prompt}"

    user_msg = chat_store.add_message(thread_id, role="user", content=display_prompt, status="complete")
    asst_msg = chat_store.add_message(thread_id, role="assistant", content="", status="streaming")
    chat_store.update_thread(thread_id, status="running")

    run = ActiveThreadRun(
        thread_id=thread_id,
        assistant_msg_id=asst_msg["id"],
        handle=ChatRunHandle(),
    )
    _active_runs[thread_id] = run

    async def _worker() -> None:
        err_msg: str | None = None
        was_cancelled = False
        last_flush_len = 0
        bound_sid = current.get("provider_session_id")

        def _flush() -> None:
            chat_store.update_message(
                asst_msg["id"],
                content="".join(run.content_parts),
                reasoning="".join(run.reasoning_parts),
                tool_events=run.tool_events,
            )

        try:
            async for evt in stream_harness_turn(
                harness_id=current["harness_id"],
                prompt=effective_prompt,
                workspace=current["workspace_path"],
                provider_session_id=current.get("provider_session_id"),
                model=current.get("model"),
                permission_mode=current.get("permission_mode") or "auto",
                effort=current.get("effort"),
                handle=run.handle,
            ):
                etype = evt.get("type")
                if etype == "session_bound":
                    # Runners re-announce the session id on every stream event; only act on changes.
                    sid = evt["provider_session_id"]
                    if sid != bound_sid:
                        bound_sid = sid
                        chat_store.update_thread(thread_id, provider_session_id=sid)
                        run.broadcast({"type": "session_bound", "provider_session_id": sid})

                elif etype == "text_delta":
                    chunk = evt["text"]
                    run.content_parts.append(chunk)
                    run.broadcast({"type": "text_delta", "message_id": asst_msg["id"], "text": chunk})
                    total_len = sum(len(p) for p in run.content_parts)
                    if total_len - last_flush_len >= 256:
                        last_flush_len = total_len
                        _flush()

                elif etype == "reasoning_delta":
                    chunk = evt["text"]
                    run.reasoning_parts.append(chunk)
                    run.broadcast({"type": "reasoning_delta", "message_id": asst_msg["id"], "text": chunk})

                elif etype == "tool_use":
                    item = {
                        "id": evt.get("id") or f"tool-{len(run.tool_events)}",
                        "name": evt.get("name") or "tool",
                        "summary": evt.get("summary") or "",
                        "status": "running",
                        "output": "",
                    }
                    run.tool_index[item["id"]] = len(run.tool_events)
                    run.tool_events.append(item)
                    run.broadcast({"type": "tool_use", "message_id": asst_msg["id"], "tool": item})
                    _flush()

                elif etype == "tool_result":
                    tid = evt.get("id") or ""
                    is_err = bool(evt.get("is_error"))
                    output = evt.get("output") or ""
                    idx = run.tool_index.get(tid)
                    if idx is not None:
                        run.tool_events[idx]["status"] = "error" if is_err else "done"
                        run.tool_events[idx]["output"] = output
                    run.broadcast(
                        {
                            "type": "tool_result",
                            "message_id": asst_msg["id"],
                            "id": tid,
                            "is_error": is_err,
                            "output": output,
                        }
                    )
                    _flush()

                elif etype == "usage":
                    chat_store.update_thread(
                        thread_id,
                        add_cost_usd=float(evt.get("cost_usd") or 0.0),
                        add_input_tokens=int(evt.get("input_tokens") or 0),
                        add_output_tokens=int(evt.get("output_tokens") or 0),
                    )

                elif etype == "cancelled":
                    was_cancelled = True

                elif etype == "error":
                    raw_err = str(evt.get("message") or "").strip()
                    if raw_err:
                        err_msg = raw_err
                        run.broadcast({"type": "error", "message_id": asst_msg["id"], "message": err_msg})
        except Exception as exc:
            err_msg = str(exc) or "Unexpected error running agent turn."
            run.broadcast({"type": "error", "message_id": asst_msg["id"], "message": err_msg})
        finally:
            final_status = "cancelled" if was_cancelled else ("error" if err_msg else "complete")
            chat_store.update_message(
                asst_msg["id"],
                content="".join(run.content_parts),
                reasoning="".join(run.reasoning_parts),
                tool_events=run.tool_events,
                status=final_status,
                error=err_msg,
            )
            updated_thread = chat_store.update_thread(thread_id, status="idle")
            _active_runs.pop(thread_id, None)
            run.broadcast(
                {
                    "type": "turn_completed",
                    "message_id": asst_msg["id"],
                    "status": final_status,
                    "thread": updated_thread,
                }
            )

    # Announce before the worker task gets a chance to run, so every subscriber sees
    # turn_started ahead of the first delta.
    run.broadcast(
        {
            "type": "turn_started",
            "user_message": user_msg,
            "assistant_message": asst_msg,
        }
    )
    run.task = asyncio.create_task(_worker())
    return run


@router.get("/api/chat/models")
async def list_models(refresh: bool = False) -> dict:
    models = await asyncio.to_thread(discover_harness_models, refresh)
    return {
        "models": models,
        "efforts": ["low", "medium", "high", "xhigh", "max"],
    }


@router.get("/api/chat/threads")
async def list_threads(harness_id: str | None = None, include_archived: bool = True) -> dict:
    threads = chat_store.list_threads(harness_id=harness_id, include_archived=include_archived)
    for t in threads:
        if t["id"] in _active_runs:
            t["status"] = "running"
    return {"threads": threads}


@router.post("/api/chat/threads")
async def create_thread(req: CreateThreadRequest) -> dict:
    if harness_registry.get(req.harness_id) is None:
        raise HTTPException(status_code=400, detail=f"Unknown harness: {req.harness_id}")
    thread = chat_store.create_thread(
        harness_id=req.harness_id,
        title=req.title,
        workspace_path=req.workspace_path,
        model=req.model,
        effort=req.effort,
        permission_mode=req.permission_mode,
    )
    return {"thread": thread}


@router.get("/api/chat/threads/{thread_id}")
async def get_thread(thread_id: str, sync: bool = False) -> dict:
    thread = chat_store.get_thread(thread_id)
    if thread is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    if sync:
        thread = await asyncio.to_thread(_sync_thread_from_native, thread)
    else:
        thread = _overlay_active_run(thread)
    return {"thread": thread}


@router.post("/api/chat/threads/{thread_id}/sync")
async def sync_thread(thread_id: str) -> dict:
    thread = chat_store.get_thread(thread_id)
    if thread is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    thread = await asyncio.to_thread(_sync_thread_from_native, thread)
    return {"thread": thread}


@router.post("/api/chat/threads/{thread_id}/fork")
async def fork_thread(thread_id: str, req: ForkThreadRequest) -> dict:
    if req.harness_id and harness_registry.get(req.harness_id) is None:
        raise HTTPException(status_code=400, detail=f"Unknown harness: {req.harness_id}")
    try:
        forked = chat_store.fork_thread(
            thread_id,
            up_to_message_id=req.message_id,
            harness_id=req.harness_id,
            title=req.title,
        )
        return {"thread": forked}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.patch("/api/chat/threads/{thread_id}")
async def patch_thread(thread_id: str, req: UpdateThreadRequest) -> dict:
    kwargs: dict[str, Any] = {}
    if "title" in req.model_fields_set and req.title is not None:
        clean = req.title.strip()
        if clean:
            kwargs["title"] = clean[:120]
    if "model" in req.model_fields_set:
        kwargs["model"] = req.model
    if "effort" in req.model_fields_set:
        kwargs["effort"] = req.effort
    if "permission_mode" in req.model_fields_set and req.permission_mode is not None:
        kwargs["permission_mode"] = req.permission_mode
    if "archived" in req.model_fields_set and req.archived is not None:
        kwargs["archived"] = req.archived

    updated = chat_store.update_thread(thread_id, **kwargs)
    if updated is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    return {"thread": updated}


@router.delete("/api/chat/threads/{thread_id}")
async def delete_thread(thread_id: str) -> dict:
    run = _active_runs.pop(thread_id, None)
    if run:
        await run.handle.cancel()
    ok = chat_store.delete_thread(thread_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Thread not found")
    return {"ok": True, "id": thread_id}


@router.post("/api/chat/threads/{thread_id}/cancel")
async def cancel_turn(thread_id: str) -> dict:
    run = _active_runs.get(thread_id)
    if run:
        await run.handle.cancel()
        return {"ok": True, "cancelled": True}
    chat_store.update_thread(thread_id, status="idle")
    return {"ok": True, "cancelled": False}


@router.post("/api/chat/threads/{thread_id}/terminal")
async def drop_to_terminal(thread_id: str) -> dict:
    thread = chat_store.get_thread(thread_id)
    if thread is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    if thread_id in _active_runs or thread_id in _preparing_turns:
        # Resuming while the headless turn still writes to the session forks it (Claude) or
        # fails on the writer lock (Codex). Make the user finish or stop the turn first.
        raise HTTPException(
            status_code=409,
            detail="A chat turn is still running on this thread. Wait for it to finish or press Stop, then Drop to Terminal.",
        )
    try:
        cmd = build_resume_terminal_command(
            thread["harness_id"],
            thread.get("provider_session_id"),
            permission_mode=thread.get("permission_mode") or "auto",
            model=thread.get("model"),
            effort=thread.get("effort"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    session_name = f"{thread['harness_id']}-{thread_id[:8]}"
    session = await ensure_tmux_session(
        session_name,
        cwd=thread["workspace_path"],
        command=cmd,
        send_if_idle_shell=True,
    )
    return {"session": session, "command": cmd}


@router.websocket("/ws/chat/{thread_id}")
async def chat_ws(websocket: WebSocket, thread_id: str) -> None:
    await websocket.accept()
    if chat_store.get_thread(thread_id) is None:
        await websocket.send_json({"type": "error", "message": "Thread not found"})
        await websocket.close(code=1008)
        return

    # Returning from Drop to Terminal: pull turns typed there into the store first (read-only;
    # the terminal CLI is left running). Done before subscribing so the snapshot includes them.
    idle_thread = chat_store.get_thread(thread_id)
    if (
        idle_thread is not None
        and thread_id not in _active_runs
        and idle_thread.get("provider_session_id")
        and await _terminal_session_exists(idle_thread)
    ):
        await asyncio.to_thread(_sync_thread_from_native, idle_thread)

    # Subscribe and snapshot in the same event-loop tick (no await in between): the snapshot
    # then contains exactly the deltas broadcast so far, and every later delta lands in the
    # queue behind it. Clients replace their state with this frame on connect and reconnect.
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    _thread_subscribers.setdefault(thread_id, set()).add(queue)
    snapshot = chat_store.get_thread(thread_id)
    if snapshot is not None:
        queue.put_nowait({"type": "sync", "thread": _overlay_active_run(snapshot)})

    async def _sender() -> None:
        try:
            while True:
                evt = await queue.get()
                await websocket.send_json(evt)
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass

    sender_task = asyncio.create_task(_sender())

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                continue

            action = payload.get("type")
            if action == "send":
                prompt = str(payload.get("prompt") or "").strip()
                if not prompt:
                    continue
                if thread_id in _active_runs or thread_id in _preparing_turns:
                    queue.put_nowait({"type": "error", "message": "A turn is already running on this thread."})
                    continue
                ctx_ids = payload.get("context_thread_ids")
                clean_ctx = [str(x) for x in ctx_ids] if isinstance(ctx_ids, list) else None
                _preparing_turns.add(thread_id)
                try:
                    if await _reclaim_from_terminal(thread_id):
                        refreshed = chat_store.get_thread(thread_id)
                        if refreshed is not None:
                            _broadcast_to_thread(thread_id, {"type": "sync", "thread": refreshed})
                    _start_background_turn(thread_id, prompt, context_thread_ids=clean_ctx)
                finally:
                    _preparing_turns.discard(thread_id)
            elif action == "cancel":
                run = _active_runs.get(thread_id)
                if run:
                    await run.handle.cancel()
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    finally:
        # IMPORTANT: Unsubscribe this WebSocket ONLY — never cancel the running agent turn!
        subs = _thread_subscribers.get(thread_id)
        if subs is not None:
            subs.discard(queue)
            if not subs:
                _thread_subscribers.pop(thread_id, None)
        sender_task.cancel()
