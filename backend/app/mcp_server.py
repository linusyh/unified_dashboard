from __future__ import annotations

import json
import sys
from typing import Any

from app.services.brain_svc import brain_service


PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "search_threads",
        "description": "Search cross-harness AI conversations (Antigravity, Claude, Codex, OpenCode) by keyword or harness.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword or phrase to search for"},
                "harness": {"type": "string", "description": "Optional harness filter: antigravity, claude, codex, opencode"},
                "limit": {"type": "integer", "description": "Max results (default 10)"},
            },
        },
    },
    {
        "name": "get_thread_brief",
        "description": "Get a compact Handoff Brief (goal, decisions, tools used, latest conclusions) for any thread ID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string", "description": "Dashboard thread ID"},
            },
            "required": ["thread_id"],
        },
    },
    {
        "name": "read_thread_turns",
        "description": "Read specific full historical message turns from a thread on demand.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string", "description": "Dashboard thread ID"},
                "start": {"type": "integer", "description": "0-based starting message index (default 0)"},
                "limit": {"type": "integer", "description": "Number of messages to return (default 10, max 40)"},
            },
            "required": ["thread_id"],
        },
    },
    {
        "name": "get_message",
        "description": "Resolve a specific copied message reference @ref(thread=..., msg=...) with or without surrounding thread context.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string", "description": "Dashboard thread ID"},
                "message_id": {"type": "string", "description": "Message ID inside that thread"},
                "include_context": {"type": "boolean", "description": "Include thread Handoff Brief alongside the message (default false)"},
            },
            "required": ["thread_id", "message_id"],
        },
    },
    {
        "name": "search_memory",
        "description": "Search shared approved memories across global, machine, and per-project scopes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search terms (optional; omit to list recent)"},
                "scope": {"type": "string", "enum": ["global", "machine", "project"], "description": "Optional scope filter"},
                "project": {"type": "string", "description": "Optional project slug when scope='project'"},
                "limit": {"type": "integer", "description": "Max memories to return (default 10)"},
            },
        },
    },
    {
        "name": "save_memory",
        "description": "Save a new reusable fact, preference, or architectural decision into the shared memory pool (queued for user review).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Short descriptive title"},
                "content": {"type": "string", "description": "Harness-agnostic Markdown note"},
                "scope": {"type": "string", "enum": ["global", "machine", "project"], "description": "Memory scope (default global)"},
                "project": {"type": "string", "description": "Project slug if scope='project'"},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "Optional tags"},
                "author": {"type": "string", "description": "Harness or agent name writing this memory"},
            },
            "required": ["title", "content"],
        },
    },
]


def _execute_tool(name: str, args: dict[str, Any]) -> str:
    if name == "search_threads":
        items = brain_service.search_threads(
            query=str(args.get("query") or ""),
            harness_id=args.get("harness"),
            limit=int(args.get("limit") or 10),
        )
        return json.dumps(items, indent=2)

    if name == "get_thread_brief":
        brief = brain_service.compile_handoff_brief(str(args["thread_id"]))
        return brief["brief_markdown"]

    if name == "read_thread_turns":
        data = brain_service.read_thread_turns(
            str(args["thread_id"]),
            start=int(args.get("start") or 0),
            limit=int(args.get("limit") or 10),
        )
        return json.dumps(data, indent=2)

    if name == "get_message":
        res = brain_service.resolve_message_reference(
            str(args["thread_id"]),
            str(args["message_id"]),
            include_context=bool(args.get("include_context", False)),
        )
        return res["markdown"]

    if name == "search_memory":
        items = brain_service.list_memories(
            query=args.get("query"),
            scope=args.get("scope"),
            project=args.get("project"),
            status="approved",
            limit=int(args.get("limit") or 10),
        )
        return json.dumps(
            [
                {
                    "id": m["id"],
                    "title": m["title"],
                    "scope": m["scope"],
                    "project": m["project"],
                    "tags": m["tags"],
                    "content": m["content"],
                }
                for m in items
            ],
            indent=2,
        )

    if name == "save_memory":
        created = brain_service.create_memory(
            title=str(args["title"]),
            content=str(args["content"]),
            scope=str(args.get("scope") or "global"),
            project=args.get("project"),
            tags=list(args.get("tags") or []),
            author=str(args.get("author") or "Agent (MCP)"),
            status="pending_review",
        )
        return json.dumps({"saved": True, "id": created["id"], "status": created["status"], "file_path": created["file_path"]})

    raise ValueError(f"Unknown tool: {name}")


def handle_rpc_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    req_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}

    if method == "notifications/initialized":
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "shared-brain", "version": "0.3.0"},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        try:
            text = _execute_tool(tool_name, arguments)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": text}], "isError": False},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True},
            }

    if req_id is None:
        return None

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> None:
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            continue
        response = handle_rpc_message(msg)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
