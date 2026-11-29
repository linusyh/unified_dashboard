"""WebSocket Origin check: only the dashboard's own pages may open /ws/* (no CORS for WS)."""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.main import app
from app.services import ws_origin


@pytest.fixture(autouse=True)
def tailnet(monkeypatch):
    monkeypatch.setattr(ws_origin, "_tailnet", (0.0, None))

    async def status():
        return {"dns_name": "box.tail123.ts.net."}

    monkeypatch.setattr(ws_origin, "get_tailscale_status", status)


@pytest.mark.parametrize(
    ("origin", "ok"),
    [
        (None, True),  # non-browser client
        ("http://dash.local:8000", True),  # same host as the request
        ("http://127.0.0.1:5173", True),
        ("http://localhost:4000", True),
        ("https://box.tail123.ts.net", True),
        ("https://evil.example", False),
        ("null", False),  # sandboxed iframe / file://
        ("https://other.tail123.ts.net", False),  # e.g. a public Funnel site
        ("https://box.tail123.ts.net.evil.com", False),
    ],
)
def test_origin_allowed(origin, ok):
    assert asyncio.run(ws_origin.origin_allowed(origin, "dash.local:8000")) is ok


def test_terminal_ws_refuses_foreign_origin():
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws/terminal/anything", headers={"origin": "https://evil.example"}):
            pass
    assert exc.value.code == 1008
