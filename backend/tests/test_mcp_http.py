"""Remote shared-brain MCP over HTTP: token auth and scopes, the JSON-RPC surface, and remote
agent messaging that never borrows a local thread's identity."""

from __future__ import annotations

import stat

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.routers import mcp_http
from app.services.chat_store import chat_store
from app.services.mcp_tokens import mcp_token_store
from tests.test_engine_integration import fake_engine  # noqa: F401  (fixture)


@pytest.fixture()
def c(fake_engine):  # noqa: F811  (delivered messages go to the fake engine, never a real harness)
    with TestClient(app) as client:
        yield client


def _token(c, name: str, scope: str) -> str:
    res = c.post("/api/mcp/tokens", json={"name": name, "scope": scope})
    assert res.status_code == 200, res.text
    return res.json()["token"]


def _rpc(c, token: str | None, method: str, params: dict | None = None, rid: int | None = 1, **headers):
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if rid is not None:
        body["id"] = rid
    return c.post("/mcp", json=body, headers=headers)


def _call(c, token, name, **args):
    res = _rpc(c, token, "tools/call", {"name": name, "arguments": args})
    assert res.status_code == 200, res.text
    return res.json()["result"]


def test_tokens_are_hashed_listed_and_revocable(c):
    token = _token(c, "laptop-ro", "read")
    assert token.startswith("sbmcp_")
    raw = mcp_token_store.path.read_text()
    assert token not in raw  # only a hash is stored
    assert stat.S_IMODE(mcp_token_store.path.stat().st_mode) == 0o600
    listed = {t["name"]: t for t in c.get("/api/mcp/tokens").json()["tokens"]}
    assert listed["laptop-ro"]["scope"] == "read" and listed["laptop-ro"]["hint"] == token[-4:]
    assert "hash" not in listed["laptop-ro"]
    assert c.post("/api/mcp/tokens", json={"name": "laptop-ro", "scope": "read"}).status_code == 400
    assert c.post("/api/mcp/tokens", json={"name": "x", "scope": "admin"}).status_code == 400
    assert _rpc(c, token, "ping").status_code == 200
    assert c.delete(f"/api/mcp/tokens/{listed['laptop-ro']['id']}").status_code == 200
    assert _rpc(c, token, "ping").status_code == 401


def test_auth_and_origin_guard(c):
    token = _token(c, "guarded", "read")
    assert _rpc(c, None, "ping").status_code == 401
    assert _rpc(c, "sbmcp_wrong", "ping").status_code == 401
    assert _rpc(c, token, "ping", Origin="https://evil.example").status_code == 403
    assert _rpc(c, token, "ping", Origin="http://testserver").status_code == 200  # same origin
    assert c.get("/mcp").status_code == 405


def test_initialize_tools_and_scopes(c):
    ro, rw = _token(c, "reader", "read"), _token(c, "writer", "write")
    init = _rpc(c, ro, "initialize", {"protocolVersion": "2025-03-26"}).json()["result"]
    assert init["protocolVersion"] == "2025-03-26" and init["serverInfo"]["name"] == "shared-brain"
    assert _rpc(c, ro, "initialize", {"protocolVersion": "1999-01-01"}).json()["result"]["protocolVersion"] == "2025-06-18"
    assert _rpc(c, ro, "notifications/initialized", rid=None).status_code == 202

    ro_tools = {t["name"] for t in _rpc(c, ro, "tools/list").json()["result"]["tools"]}
    rw_tools = {t["name"]: t for t in _rpc(c, rw, "tools/list").json()["result"]["tools"]}
    assert "search_threads" in ro_tools and not ro_tools & mcp_http.WRITE_TOOLS
    assert mcp_http.WRITE_TOOLS <= set(rw_tools)
    assert "auto_reply" not in rw_tools["send_agent_message"]["inputSchema"]["properties"]

    denied = _call(c, ro, "save_memory", title="t", content="c")
    assert denied["isError"] and "write token" in denied["content"][0]["text"]
    saved = _call(c, rw, "save_memory", title="Remote fact", content="from the laptop")
    assert not saved["isError"] and '"saved": true' in saved["content"][0]["text"]
    assert not _call(c, ro, "search_threads", query="")["isError"]

    batch = c.post(
        "/mcp",
        json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"jsonrpc": "2.0", "method": "notifications/x"}],
        headers={"Authorization": f"Bearer {ro}"},
    ).json()
    assert batch == [{"jsonrpc": "2.0", "id": 1, "result": {}}]


def test_remote_agent_message_is_labelled_and_private(c, tmp_path):
    rw, other = _token(c, "mac-agent", "write"), _token(c, "other-box", "write")
    target = chat_store.create_thread("claude", title="Target", workspace_path=str(tmp_path), accept_agent_messages=True)
    closed = chat_store.create_thread("claude", title="Closed", workspace_path=str(tmp_path), accept_agent_messages=False)

    listed = _call(c, rw, "list_agents")["content"][0]["text"]
    assert target["id"] in listed and closed["id"] not in listed

    sent = _call(c, rw, "send_agent_message", thread_id=target["id"], message="hello from the mac")
    assert not sent["isError"], sent
    import json

    msg = json.loads(sent["content"][0]["text"])["message"]
    assert msg["from_label"] == "remote · mac-agent" and msg["from_thread_id"] is None
    assert msg["from_harness"] == "remote"

    assert not _call(c, rw, "get_agent_reply", message_id=msg["id"])["isError"]
    foreign = _call(c, other, "get_agent_reply", message_id=msg["id"])
    assert foreign["isError"] and "your own messages" in foreign["content"][0]["text"]

    refused = _call(c, rw, "send_agent_message", thread_id=closed["id"], message="hi")
    assert refused["isError"] and "does not accept agent messages" in refused["content"][0]["text"]


def test_remote_send_rate_limit(c, tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_http, "REMOTE_SEND_LIMIT", (2, 600.0))
    rw = _token(c, "chatty", "write")
    target = chat_store.create_thread("claude", title="T", workspace_path=str(tmp_path), accept_agent_messages=True)
    for _ in range(2):
        assert not _call(c, rw, "send_agent_message", thread_id=target["id"], message="q")["isError"]
    limited = _call(c, rw, "send_agent_message", thread_id=target["id"], message="q")
    assert limited["isError"] and "Rate limit" in limited["content"][0]["text"]
