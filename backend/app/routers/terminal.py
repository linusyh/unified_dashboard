from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from app.services import file_policy, session_cleanup
from app.services.chat_store import chat_store
from app.services.tmux_pty import (
    TmuxPtyBridge,
    capture_tmux_pane,
    cd_idle_shell,
    describe_tmux_sessions,
    ensure_tmux_session,
    kill_tmux_session,
    rename_tmux_session,
)
from app.services.ws_origin import reject_foreign_origin


router = APIRouter(tags=["terminal"])


class CreateSessionRequest(BaseModel):
    name: str
    cwd: str | None = None
    command: str | None = None
    # Tag the new session with its harness (claude|codex|opencode|antigravity|shell) so it keeps
    # its group after a rename.
    harness: str | None = None


class RenameSessionRequest(BaseModel):
    new_name: str


class EndSessionsRequest(BaseModel):
    names: list[str]
    # Protected sessions (attached, user-created, mid-turn) are only ended when named here too.
    include_protected: list[str] = []


class CdRequest(BaseModel):
    path: str


@router.post("/api/terminal/sessions/{session_name}/cd")
async def cd_session(session_name: str, req: CdRequest) -> dict:
    """Follow a folder (Files' shell panel): cd the shell if it is idle at its prompt."""
    try:
        path = file_policy.resolve(req.path)
        file_policy.check_listable(path)
    except file_policy.PolicyError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if not path.is_dir():
        raise HTTPException(status_code=404, detail="Not a folder.")
    try:
        sent = await cd_idle_shell(session_name, str(path))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True, "changed": sent, "path": str(path)}


@router.get("/api/terminal/cleanup")
async def cleanup_inventory() -> dict:
    """Every tmux session with idle time, memory of its process tree, and protection."""
    return await session_cleanup.inventory()


@router.post("/api/terminal/cleanup/end")
async def cleanup_end(req: EndSessionsRequest) -> dict:
    if not req.names:
        raise HTTPException(status_code=400, detail="No sessions named.")
    return await session_cleanup.end_sessions(req.names, req.include_protected)


@router.get("/api/terminal/sessions")
async def get_sessions() -> dict:
    sessions = await describe_tmux_sessions()
    for s in sessions:
        # Untagged agent session (e.g. renamed, or started by hand): match the running CLI's
        # provider session to a chat thread.
        if not s.get("thread_id") and s.get("provider_session_id") and s.get("harness"):
            thread = chat_store.find_thread_by_session(s["harness"], s["provider_session_id"])
            s["thread_id"] = thread["id"] if thread else None
    return {"sessions": sessions}


@router.post("/api/terminal/sessions")
async def create_session(req: CreateSessionRequest) -> dict:
    try:
        session = await ensure_tmux_session(req.name, cwd=req.cwd, command=req.command, harness=req.harness)
        return {"session": session}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.patch("/api/terminal/sessions/{session_name}")
async def rename_session(session_name: str, req: RenameSessionRequest) -> dict:
    try:
        session = await rename_tmux_session(session_name, req.new_name.strip())
        return {"ok": True, "old_name": session_name, "new_name": session["name"], "session": session}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/api/terminal/sessions/{session_name}/capture")
async def capture_session_text(
    session_name: str,
    lines: int = 1000,
    join_wrapped: bool = True,
) -> dict:
    try:
        return await capture_tmux_pane(session_name, lines=lines, join_wrapped=join_wrapped)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.delete("/api/terminal/sessions/{session_name}")
async def delete_session(session_name: str) -> dict:
    try:
        await kill_tmux_session(session_name)
        return {"ok": True, "name": session_name}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.websocket("/ws/terminal/{session_name}")
async def terminal_ws(websocket: WebSocket, session_name: str, rows: int = 30, cols: int = 120) -> None:
    if await reject_foreign_origin(websocket):
        return
    await websocket.accept()
    bridge: TmuxPtyBridge | None = None
    try:
        bridge = TmuxPtyBridge(session_name=session_name, rows=rows, cols=cols)

        async def _send_output(data: bytes) -> None:
            await websocket.send_text(data.decode("utf-8", errors="replace"))

        await bridge.start(_send_output)

        while True:
            msg = await websocket.receive_text()
            if msg.startswith("{"):
                try:
                    payload = json.loads(msg)
                    msg_type = payload.get("type")
                    if msg_type == "resize":
                        bridge.resize(int(payload.get("rows", 30)), int(payload.get("cols", 120)))
                        continue
                    if msg_type == "input":
                        bridge.write(str(payload.get("data", "")).encode("utf-8"))
                        continue
                except (ValueError, TypeError):
                    pass
            bridge.write(msg.encode("utf-8"))
    except ValueError as exc:
        await websocket.send_text(f"\r\n[invalid session] {exc}\r\n")
        await websocket.close(code=1008)
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    except Exception as exc:
        try:
            await websocket.send_text(f"\r\n[terminal error] {exc}\r\n")
        except Exception:
            pass
    finally:
        if bridge is not None:
            await bridge.close()
