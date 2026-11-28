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
        "name": "get_thread_outline",
        "description": "Get a compact index of every turn in a thread (turn index, message ID, role, char/line count, and first-line preview).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string", "description": "Dashboard thread ID"},
            },
            "required": ["thread_id"],
        },
    },
    {
        "name": "search_messages",
        "description": "Full-text/regex search across complete message bodies (either inside one specific thread_id or across all harnesses), returning matching message IDs and line numbers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword or regex pattern to match inside messages"},
                "thread_id": {"type": "string", "description": "Optional dashboard thread ID to restrict search to"},
                "harness": {"type": "string", "description": "Optional harness filter: antigravity, claude, codex, opencode"},
                "role": {"type": "string", "enum": ["user", "assistant"], "description": "Optional role filter"},
                "limit": {"type": "integer", "description": "Max matching messages to return (default 25)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "read_thread_turns",
        "description": "Read complete, untruncated historical message turns from a thread on demand.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string", "description": "Dashboard thread ID"},
                "start": {"type": "integer", "description": "0-based starting message index (default 0)"},
                "limit": {"type": "integer", "description": "Number of messages to return (default 10, max 40)"},
                "max_chars": {"type": "integer", "description": "Optional per-message char cap (0 = untruncated, default 0)"},
            },
            "required": ["thread_id"],
        },
    },
    {
        "name": "get_message",
        "description": "Read a complete, untruncated message by thread_id + message_id (or slice by line_start/line_end/offset/limit), optionally with its thread Handoff Brief.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string", "description": "Dashboard thread ID"},
                "message_id": {"type": "string", "description": "Message ID inside that thread"},
                "include_context": {"type": "boolean", "description": "Include thread Handoff Brief alongside the message (default false)"},
                "line_start": {"type": "integer", "description": "Optional 1-based start line (inclusive)"},
                "line_end": {"type": "integer", "description": "Optional 1-based end line (inclusive)"},
                "offset": {"type": "integer", "description": "Optional 0-based char offset"},
                "limit": {"type": "integer", "description": "Optional max chars (0 = complete, untruncated)"},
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

    if name == "get_thread_outline":
        outline = brain_service.get_thread_outline(str(args["thread_id"]))
        return json.dumps(outline, indent=2)

    if name == "search_messages":
        hits = brain_service.search_messages(
            query=str(args["query"]),
            thread_id=args.get("thread_id"),
            harness_id=args.get("harness"),
            role=args.get("role"),
            limit=int(args.get("limit") or 25),
        )
        return json.dumps(hits, indent=2)

    if name == "read_thread_turns":
        data = brain_service.read_thread_turns(
            str(args["thread_id"]),
            start=int(args.get("start") or 0),
            limit=int(args.get("limit") or 10),
            max_chars=int(args.get("max_chars") or 0),
        )
        return json.dumps(data, indent=2)

    if name == "get_message":
        has_slice = any(args.get(k) is not None for k in ("line_start", "line_end", "offset", "limit"))
        if has_slice and not args.get("include_context"):
            sliced = brain_service.read_message_full(
                str(args["thread_id"]),
                str(args["message_id"]),
                offset=int(args.get("offset") or 0),
                limit=int(args.get("limit") or 0),
                line_start=int(args["line_start"]) if args.get("line_start") is not None else None,
                line_end=int(args["line_end"]) if args.get("line_end") is not None else None,
            )
            return json.dumps(sliced, indent=2)
        res = brain_service.resolve_message_reference(
            str(args["thread_id"]),
            str(args["message_id"]),
            include_context=bool(args.get("include_context", False)),
            full=True,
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
