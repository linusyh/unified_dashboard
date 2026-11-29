from __future__ import annotations

import asyncio

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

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
