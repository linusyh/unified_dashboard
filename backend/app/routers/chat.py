from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from app.services.chat_runner import (
    ChatRunHandle,
    build_resume_terminal_command,
    stream_harness_turn,
)
from app.services.chat_store import chat_store
from app.services.harness_svc import harness_registry
from app.services.tmux_pty import ensure_tmux_session


router = APIRouter(tags=["chat"])

_active_runs: dict[str, ChatRunHandle] = {}


class CreateThreadRequest(BaseModel):
    harness_id: str
    title: str | None = None
    workspace_path: str | None = None
    model: str | None = None


class UpdateThreadRequest(BaseModel):
    title: str


@router.get("/api/chat/threads")
async def list_threads(harness_id: str | None = None) -> dict:
    return {"threads": chat_store.list_threads(harness_id=harness_id)}


@router.post("/api/chat/threads")
async def create_thread(req: CreateThreadRequest) -> dict:
    if harness_registry.get(req.harness_id) is None:
        raise HTTPException(status_code=400, detail=f"Unknown harness: {req.harness_id}")
    thread = chat_store.create_thread(
        harness_id=req.harness_id,
        title=req.title,
        workspace_path=req.workspace_path,
        model=req.model,
    )
    return {"thread": thread}


@router.get("/api/chat/threads/{thread_id}")
async def get_thread(thread_id: str) -> dict:
    thread = chat_store.get_thread(thread_id)
    if thread is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    return {"thread": thread}


@router.patch("/api/chat/threads/{thread_id}")
async def patch_thread(thread_id: str, req: UpdateThreadRequest) -> dict:
    updated = chat_store.update_thread(thread_id, title=req.title.strip())
    if updated is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    return {"thread": updated}


@router.delete("/api/chat/threads/{thread_id}")
async def delete_thread(thread_id: str) -> dict:
    handle = _active_runs.pop(thread_id, None)
    if handle:
        await handle.cancel()
    ok = chat_store.delete_thread(thread_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Thread not found")
    return {"ok": True, "id": thread_id}


@router.post("/api/chat/threads/{thread_id}/cancel")
async def cancel_turn(thread_id: str) -> dict:
    handle = _active_runs.get(thread_id)
    if handle:
        await handle.cancel()
        chat_store.update_thread(thread_id, status="idle")
        return {"ok": True, "cancelled": True}
    return {"ok": True, "cancelled": False}


@router.post("/api/chat/threads/{thread_id}/terminal")
async def drop_to_terminal(thread_id: str) -> dict:
    thread = chat_store.get_thread(thread_id)
    if thread is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    try:
        cmd = build_resume_terminal_command(thread["harness_id"], thread.get("provider_session_id"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    session_name = f"{thread['harness_id']}-{thread_id[:8]}"
    session = await ensure_tmux_session(
        session_name,
        cwd=thread["workspace_path"],
        command=cmd,
    )
    return {"session": session, "command": cmd}


@router.websocket("/ws/chat/{thread_id}")
async def chat_ws(websocket: WebSocket, thread_id: str) -> None:
    await websocket.accept()
    thread = chat_store.get_thread(thread_id)
    if thread is None:
        await websocket.send_json({"type": "error", "message": "Thread not found"})
        await websocket.close(code=1008)
        return

    run_task: asyncio.Task | None = None

    async def _run_turn(prompt: str) -> None:
        current = chat_store.get_thread(thread_id)
        if current is None:
            return

        # Auto-title new threads from the first user prompt
        if current["title"].startswith("New ") and not current.get("messages"):
            short_title = prompt.strip().splitlines()[0][:56]
            if short_title:
                chat_store.update_thread(thread_id, title=short_title)

        user_msg = chat_store.add_message(thread_id, role="user", content=prompt, status="complete")
        asst_msg = chat_store.add_message(thread_id, role="assistant", content="", status="streaming")
        chat_store.update_thread(thread_id, status="running")

        await websocket.send_json(
            {
                "type": "turn_started",
                "user_message": user_msg,
                "assistant_message": asst_msg,
            }
        )

        handle = ChatRunHandle()
        _active_runs[thread_id] = handle

        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_events: list[dict[str, Any]] = []
        tool_index: dict[str, int] = {}
        err_msg: str | None = None
        was_cancelled = False

        try:
            async for evt in stream_harness_turn(
                harness_id=current["harness_id"],
                prompt=prompt,
                workspace=current["workspace_path"],
                provider_session_id=current.get("provider_session_id"),
                model=current.get("model"),
                handle=handle,
            ):
                etype = evt.get("type")
                if etype == "session_bound":
                    sid = evt["provider_session_id"]
                    chat_store.update_thread(thread_id, provider_session_id=sid)
                    await websocket.send_json({"type": "session_bound", "provider_session_id": sid})

                elif etype == "text_delta":
                    chunk = evt["text"]
                    content_parts.append(chunk)
                    await websocket.send_json(
                        {"type": "text_delta", "message_id": asst_msg["id"], "text": chunk}
                    )

                elif etype == "reasoning_delta":
                    chunk = evt["text"]
                    reasoning_parts.append(chunk)
                    await websocket.send_json(
                        {"type": "reasoning_delta", "message_id": asst_msg["id"], "text": chunk}
                    )

                elif etype == "tool_use":
                    item = {
                        "id": evt.get("id") or f"tool-{len(tool_events)}",
                        "name": evt.get("name") or "tool",
                        "summary": evt.get("summary") or "",
                        "status": "running",
                        "output": "",
                    }
                    tool_index[item["id"]] = len(tool_events)
                    tool_events.append(item)
                    await websocket.send_json(
                        {"type": "tool_use", "message_id": asst_msg["id"], "tool": item}
                    )

                elif etype == "tool_result":
                    tid = evt.get("id") or ""
                    is_err = bool(evt.get("is_error"))
                    output = evt.get("output") or ""
                    idx = tool_index.get(tid)
                    if idx is not None:
                        tool_events[idx]["status"] = "error" if is_err else "done"
                        tool_events[idx]["output"] = output
                    await websocket.send_json(
                        {
                            "type": "tool_result",
                            "message_id": asst_msg["id"],
                            "id": tid,
                            "is_error": is_err,
                            "output": output,
                        }
                    )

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
                    err_msg = evt.get("message") or "Unknown agent error"
                    await websocket.send_json(
                        {"type": "error", "message_id": asst_msg["id"], "message": err_msg}
                    )
        except Exception as exc:
            err_msg = str(exc)
            try:
                await websocket.send_json({"type": "error", "message_id": asst_msg["id"], "message": err_msg})
            except Exception:
                pass
        finally:
            _active_runs.pop(thread_id, None)
            final_status = "cancelled" if was_cancelled else ("error" if err_msg else "complete")
            chat_store.update_message(
                asst_msg["id"],
                content="".join(content_parts),
                reasoning="".join(reasoning_parts),
                tool_events=tool_events,
                status=final_status,
                error=err_msg,
            )
            updated_thread = chat_store.update_thread(thread_id, status="idle")
            try:
                await websocket.send_json(
                    {
                        "type": "turn_completed",
                        "message_id": asst_msg["id"],
                        "status": final_status,
                        "thread": updated_thread,
                    }
                )
            except Exception:
                pass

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
                if run_task and not run_task.done():
                    await websocket.send_json(
                        {"type": "error", "message": "A turn is already running on this thread."}
                    )
                    continue
                run_task = asyncio.create_task(_run_turn(prompt))
            elif action == "cancel":
                handle = _active_runs.get(thread_id)
                if handle:
                    await handle.cancel()
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    finally:
        handle = _active_runs.get(thread_id)
        if handle:
            await handle.cancel()
        if run_task and not run_task.done():
            run_task.cancel()
