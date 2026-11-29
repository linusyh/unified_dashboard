"""Origin check for WebSocket endpoints.

Browsers do not apply CORS to WebSockets, so without this any page the browser loads (another
site, or a sandboxed iframe such as an agent-made HTML preview, whose origin is "null") could
open /ws/terminal/<session> and type into a shell. Allowed: no Origin (non-browser clients),
the same host the request was made to, loopback origins, and this machine's own tailnet name
(exact match: other *.ts.net names include public Tailscale Funnel sites).
"""

from __future__ import annotations

import time
from urllib.parse import urlsplit

from fastapi import WebSocket

from app.services.telemetry import get_tailscale_status

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_TAILNET_TTL = 300.0
_tailnet: tuple[float, str | None] = (0.0, None)


async def _tailnet_name() -> str | None:
    global _tailnet
    at, name = _tailnet
    if time.monotonic() - at < _TAILNET_TTL:
        return name
    try:
        name = ((await get_tailscale_status()).get("dns_name") or "").rstrip(".").lower() or None
    except Exception:  # noqa: BLE001 - no tailscale: loopback/same-host still work
        name = None
    _tailnet = (time.monotonic(), name)
    return name


async def origin_allowed(origin: str | None, host: str) -> bool:
    if not origin:
        return True
    parts = urlsplit(origin)
    if parts.scheme not in ("http", "https"):
        return False  # includes "null" (sandboxed iframes, file://)
    if parts.netloc and parts.netloc.lower() == (host or "").lower():
        return True
    hostname = (parts.hostname or "").lower()
    if hostname in LOOPBACK_HOSTS:
        return True
    name = await _tailnet_name()
    return bool(name) and hostname == name


async def reject_foreign_origin(websocket: WebSocket) -> bool:
    """Close the socket (before accepting) if its Origin is not allowed. True = rejected."""
    if await origin_allowed(websocket.headers.get("origin"), websocket.headers.get("host", "")):
        return False
    await websocket.close(code=1008)
    return True
