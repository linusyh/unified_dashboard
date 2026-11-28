from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from app.services.tmux_pty import (
    TmuxPtyBridge,
    capture_tmux_pane,
    ensure_tmux_session,
    kill_tmux_session,
    list_tmux_sessions,
    rename_tmux_session,
)


router = APIRouter(tags=["terminal"])


class CreateSessionRequest(BaseModel):
    name: str
    cwd: str | None = None
    command: str | None = None


class RenameSessionRequest(BaseModel):
    new_name: str


@router.get("/api/terminal/sessions")
async def get_sessions() -> dict:
    sessions = await list_tmux_sessions()
    return {"sessions": sessions}


@router.post("/api/terminal/sessions")
async def create_session(req: CreateSessionRequest) -> dict:
    try:
        session = await ensure_tmux_session(req.name, cwd=req.cwd, command=req.command)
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
