"""Remote access to the shared-brain MCP server over HTTP (MCP "Streamable HTTP" transport).

Local harnesses keep launching `python -m app.mcp_server` over stdio. Agents on other machines
in the tailnet reach the same tools at `POST /mcp` (published privately by `tailscale serve`,
like the rest of the dashboard) with `Authorization: Bearer <token>`:

* Tokens are created and revoked in the Shared Brain view; see `app.services.mcp_tokens`.
* A `read` token sees only the read tools; a `write` token also gets `save_memory` and agent
  messaging. A remote sender is labelled "remote · <token name>": it is never matched to a
  local thread, so it can't use auto_reply, and it can only follow its own messages.
* Stateless: every POST carries one JSON-RPC message (or a batch) and gets a JSON response;
  there is no server-initiated stream (GET returns 405).
* Browser requests from another origin are refused (DNS-rebinding guard).
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from app import mcp_server
from app.routers import agents as agents_router
from app.services.chat_store import chat_store
from app.services.mcp_tokens import mcp_token_store

router = APIRouter(tags=["mcp"])

SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
WRITE_TOOLS = frozenset({"save_memory", "send_agent_message", "get_agent_reply", "create_artifact", "update_artifact"})
REMOTE_SEND_LIMIT = (12, 600.0)  # messages per token per window (seconds), like a local sender
_sent: dict[str, list[float]] = {}


def _tools_for(scope: str) -> list[dict[str, Any]]:
    tools = [
        t
        for t in mcp_server.TOOLS
        if t["name"] != "spawn_agent" and (scope == "write" or t["name"] not in WRITE_TOOLS)
    ]
    out = []
    for t in tools:
        if t["name"] == "send_agent_message":
            # Remote senders have no local thread: drop the options that need one.
            schema = json.loads(json.dumps(t["inputSchema"]))
            for key in ("auto_reply", "from_thread_id"):
                schema["properties"].pop(key, None)
            t = {**t, "inputSchema": schema}
        out.append(t)
    return out


def _result(req_id: Any, text: str, is_error: bool = False) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": text}], "isError": is_error}}


def _remote_label(token: dict[str, Any]) -> str:
    return f"remote · {token['name']}"


async def _remote_tool(token: dict[str, Any], name: str, args: dict[str, Any]) -> str:
    """Agent-messaging tools, run in-process for a remote caller (never via local sender detection)."""
    if name == "spawn_agent":
        raise PermissionError("Remote MCP tokens are not permitted to spawn local agents.")
    if name == "send_agent_message":
        now = time.time()
        limit, window = REMOTE_SEND_LIMIT
        recent = [t for t in _sent.get(token["id"], []) if now - t < window]
        if len(recent) >= limit:
            raise ValueError(f"Rate limit: at most {limit} messages per {int(window / 60)} min from one token.")
        req = agents_router.SendAgentMessageRequest(to_thread_id=str(args["thread_id"]), body=str(args["message"]))
        try:
            data = await agents_router.create_agent_message(req, remote_label=_remote_label(token))
        except HTTPException as exc:
            raise ValueError(str(exc.detail)) from exc
        _sent[token["id"]] = [*recent, now]
        wait = max(0, min(int(args.get("wait_seconds") or 0), 600))
        if wait:
            data["message"] = (await agents_router.get_agent_message(data["message"]["id"], wait=wait))["message"]
        return json.dumps(data, indent=2)
    if name == "get_agent_reply":
        msg = chat_store.get_agent_message(str(args["message_id"]))
        if msg is None or msg.get("from_harness") != "remote" or msg.get("from_label") != _remote_label(token):
            raise ValueError(f"Unknown agent message {args['message_id']!r} (you can only follow your own messages).")
        wait = max(0, min(int(args.get("wait_seconds") or 0), 600))
        return json.dumps((await agents_router.get_agent_message(msg["id"], wait=wait))["message"], indent=2)
    if name == "list_agents":
        rows = (await agents_router.list_agents())["agents"]
        if not args.get("include_closed"):
            rows = [a for a in rows if a["accept_agent_messages"]]
        return json.dumps(rows, indent=2)
    # Everything else is a plain read/write of the brain store: same code as the stdio server.
    return await asyncio.to_thread(mcp_server._execute_tool, name, args)


async def _handle(token: dict[str, Any], msg: Any) -> dict[str, Any] | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    req_id, method = msg.get("id"), msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        asked = str(params.get("protocolVersion") or "")
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": asked if asked in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "shared-brain", "version": mcp_server.SERVER_VERSION},
                "instructions": (
                    f"Shared Brain of a personal Agent Ops Dashboard (token '{token['name']}', {token['scope']} access): "
                    "search and read AI agent conversations from every harness on that machine, shared memories"
                    + (", and message its local agents." if token["scope"] == "write" else ".")
                ),
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _tools_for(token["scope"])}}
    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        if name not in {t["name"] for t in mcp_server.TOOLS}:
            return _result(req_id, f"Error: unknown tool {name!r}", True)
        if name in WRITE_TOOLS and token["scope"] != "write":
            return _result(req_id, f"Error: {name} needs a write token; this token is read-only.", True)
        try:
            return _result(req_id, await _remote_tool(token, name, args))
        except Exception as exc:  # tool errors are results, not protocol errors
            return _result(req_id, f"Error: {exc}", True)
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if req_id is None:
        return None  # notifications (initialized, cancelled, ...) need no answer
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def _check_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host", ""):
        raise HTTPException(status_code=403, detail="Cross-origin requests are not allowed.")


def _authenticate(request: Request) -> dict[str, Any]:
    auth = request.headers.get("authorization", "")
    scheme, _, token = auth.partition(" ")
    record = mcp_token_store.verify(token.strip()) if scheme.lower() == "bearer" else None
    if record is None:
        raise HTTPException(
            status_code=401,
            detail="A valid shared-brain token is required (Shared Brain > Remote access).",
            headers={"WWW-Authenticate": 'Bearer realm="shared-brain"'},
        )
    return record


@router.post("/mcp")
async def mcp_post(request: Request) -> Response:
    _check_origin(request)
    token = _authenticate(request)
    try:
        payload = await request.json()
    except ValueError:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, 400)
    if isinstance(payload, list):
        answers = [a for a in [await _handle(token, m) for m in payload] if a is not None]
        return JSONResponse(answers) if answers else Response(status_code=202)
    answer = await _handle(token, payload)
    return JSONResponse(answer) if answer is not None else Response(status_code=202)


@router.get("/mcp")
async def mcp_get() -> Response:
    # No server-initiated stream: every answer comes back on its POST.
    return Response(status_code=405, headers={"Allow": "POST"})


@router.delete("/mcp")
async def mcp_delete() -> Response:
    return Response(status_code=405, headers={"Allow": "POST"})


# --------------------------------------------------------------------------- token admin


class CreateTokenRequest(BaseModel):
    name: str
    scope: str = "read"


@router.get("/api/mcp/tokens")
async def list_tokens() -> dict:
    return {"tokens": mcp_token_store.list()}


@router.post("/api/mcp/tokens")
async def create_token(req: CreateTokenRequest) -> dict:
    try:
        record, token = mcp_token_store.create(req.name, req.scope)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # The token is returned once and never stored in clear text.
    return {"token": token, "record": record}


@router.delete("/api/mcp/tokens/{token_id}")
async def revoke_token(token_id: str) -> dict:
    if not mcp_token_store.revoke(token_id):
        raise HTTPException(status_code=404, detail="Unknown token")
    return {"ok": True}
