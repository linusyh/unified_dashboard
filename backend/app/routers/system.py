from __future__ import annotations

import asyncio
import json
import time

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect

from app.config import settings
from app.services.telemetry import get_system_snapshot, get_tailscale_status
from app.services.ws_origin import reject_foreign_origin


router = APIRouter(tags=["system"])


@router.get("/api/system/snapshot")
async def system_snapshot() -> dict:
    return await get_system_snapshot()


@router.get("/api/system/tailscale")
async def tailscale_status() -> dict:
    return await get_tailscale_status()


@router.websocket("/ws/system")
async def system_telemetry_ws(websocket: WebSocket) -> None:
    if await reject_foreign_origin(websocket):
        return
    await websocket.accept()
    try:
        while True:
            snapshot = await get_system_snapshot()
            await websocket.send_json(snapshot)
            await asyncio.sleep(settings.telemetry_interval_sec)
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass


_CLIENT_LOG_MAX = 1_000_000  # bytes; the previous file is kept as .1


@router.post("/api/debug/client-log")
async def client_log(request: Request) -> dict:
    """Diagnostics the UI sends when something looks wrong (e.g. the chat scroll jumping to the
    top on a phone). Appended as one JSON line to <data_dir>/client-debug.log."""
    # JSON only: other sites cannot send that without a CORS preflight (which they fail).
    if not request.headers.get("content-type", "").startswith("application/json"):
        raise HTTPException(status_code=415, detail="Expected application/json.")
    raw = await request.body()
    if len(raw) > 64_000:
        raise HTTPException(status_code=413, detail="Too large.")
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Expected JSON.") from exc
    path = settings.data_dir / "client-debug.log"
    record = {"at": time.time(), "client": request.client.host if request.client else None, **payload}

    def _write() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > _CLIENT_LOG_MAX:
            path.replace(path.with_suffix(".log.1"))
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    await asyncio.to_thread(_write)
    return {"ok": True}
