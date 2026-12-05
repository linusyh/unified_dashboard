from __future__ import annotations

import json
import sys
from typing import Any

from app.config import settings
from app.services.artifact_svc import artifact_service
from app.services.brain_svc import brain_service


PROTOCOL_VERSION = "2024-11-05"
SERVER_VERSION = settings.version

TOOLS = [
    {
        "name": "search_threads",
        "description": "Search cross-harness AI conversations (Antigravity, Claude, Codex, OpenCode) by keyword or harness.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword or phrase to search for"},
                "harness": {"type": "string", "description": "Optional harness filter: antigravity, claude, codex, opencode, hermes"},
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
                "harness": {"type": "string", "description": "Optional harness filter: antigravity, claude, codex, opencode, hermes"},
                "role": {"type": "string", "enum": ["user", "assistant", "system"], "description": "Optional role filter (system = harness-written, e.g. context compaction summaries)"},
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
    {
        "name": "list_agents",
        "description": "List other AI agent threads (Claude, Codex, OpenCode, Antigravity) on this machine that accept messages from agents, with their thread IDs and whether they are busy.",
        "inputSchema": {"type": "object", "properties": {"include_closed": {"type": "boolean", "description": "Also list threads that don't accept agent messages"}}},
    },
    {
        "name": "send_agent_message",
        "description": "Send a message to another AI agent's thread. It is delivered as a new turn when that agent is idle; its answer to that turn is the reply. Use wait_seconds to block for the answer, or auto_reply to have the answer delivered back to you as a new turn.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string", "description": "Target thread ID (from list_agents)"},
                "message": {"type": "string", "description": "What to ask or tell the other agent; include all context it needs"},
                "wait_seconds": {"type": "integer", "description": "Block up to this many seconds for the answer (0 = don't wait; max 600)"},
                "auto_reply": {"type": "boolean", "description": "Deliver the answer back to your own thread as a new turn"},
                "from_thread_id": {"type": "string", "description": "Your own thread ID, if known (otherwise detected)"},
            },
            "required": ["thread_id", "message"],
        },
    },
    {
        "name": "get_agent_reply",
        "description": "Get the status and answer of an agent message you sent (optionally waiting for it).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string"},
                "wait_seconds": {"type": "integer", "description": "Block up to this many seconds (max 600)"},
            },
            "required": ["message_id"],
        },
    },
    {
        "name": "spawn_agent",
        "description": (
            "Spawn a new live/tmux agent thread of any harness (requires the caller thread to have "
            "'can_spawn_agents' IAM permission). Returns the new thread_id and tmux_session."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "harness_id": {
                    "type": "string",
                    "enum": ["claude", "antigravity", "codex", "opencode", "hermes"],
                    "description": "Target agent harness to launch",
                },
                "title": {"type": "string", "description": "Optional title for the spawned thread"},
                "workspace_path": {"type": "string", "description": "Working directory (defaults to caller's workspace)"},
                "model": {"type": "string", "description": "Optional model override"},
                "effort": {"type": "string", "enum": ["low", "medium", "high", "xhigh", "max"]},
                "permission_mode": {
                    "type": "string",
                    "enum": ["auto", "acceptEdits", "plan", "bypass"],
                    "description": "Permission mode for the spawned agent (default: auto)",
                },
                "initial_prompt": {"type": "string", "description": "Optional initial message to send once started"},
                "auto_reply": {"type": "boolean", "description": "If initial_prompt is set, send its answer back to you"},
                "from_thread_id": {"type": "string", "description": "Your own thread ID, if known (otherwise detected)"},
            },
            "required": ["harness_id"],
        },
    },
    {
        "name": "list_artifacts",
        "description": "List interactive dashboard artifacts (HTML/SVG pages created by agents or users).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional search term for title/description/tags"},
                "kind": {"type": "string", "enum": ["html", "svg"], "description": "Optional kind filter"},
                "thread_id": {"type": "string", "description": "Optional thread ID filter"},
                "limit": {"type": "integer", "description": "Max results (default 30)"},
            },
        },
    },
    {
        "name": "get_artifact",
        "description": "Read an artifact's metadata, version list, and file contents (latest version or a specific version).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "artifact_id": {"type": "string", "description": "Artifact ID (e.g. art_...)"},
                "version": {"type": "integer", "description": "Optional specific version number (default: latest)"},
            },
            "required": ["artifact_id"],
        },
    },
    {
        "name": "create_artifact",
        "description": "Create a new interactive HTML or SVG artifact in the dashboard (v1). Returns the artifact ID and dashboard URL path.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Short descriptive title"},
                "kind": {"type": "string", "enum": ["html", "svg"], "description": "Artifact kind (default html)"},
                "files": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "Map of relative file paths to contents (e.g. {'index.html': '<!doctype html>...'})",
                },
                "description": {"type": "string", "description": "Optional description"},
                "entrypoint": {"type": "string", "description": "Optional entrypoint filename (default index.html / index.svg)"},
                "summary": {"type": "string", "description": "Short note for v1"},
                "author": {"type": "string", "description": "Agent or harness name"},
                "thread_id": {"type": "string", "description": "Optional originating chat thread ID"},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "Optional tags"},
            },
            "required": ["title", "files"],
        },
    },
    {
        "name": "update_artifact",
        "description": "Publish a new immutable version v(N+1) of an existing artifact. Clones unchanged files from the latest version and overlays provided files.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "artifact_id": {"type": "string", "description": "Artifact ID"},
                "files": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "Files to add or update",
                },
                "delete_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional relative file paths to remove in this version",
                },
                "entrypoint": {"type": "string", "description": "Optional new entrypoint"},
                "summary": {"type": "string", "description": "Short changelog note for this version"},
                "author": {"type": "string", "description": "Agent or harness name"},
                "expected_version": {"type": "integer", "description": "Optional optimistic concurrency check against latest_version"},
                "replace_all": {"type": "boolean", "description": "If true, replace all files instead of overlaying onto latest version"},
                "thread_id": {"type": "string", "description": "Optional originating chat thread ID"},
            },
            "required": ["artifact_id", "files"],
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

    if name == "list_agents":
        from app.agent_client import request

        rows = request("GET", "/api/agents")["agents"]
        if args.get("include_closed"):
            return json.dumps(rows, indent=2)
        open_rows = [a for a in rows if a["accept_agent_messages"]]
        hidden = len(rows) - len(open_rows)
        note = (
            f"{hidden} more threads have their inbox off and can't be messaged (pass include_closed to list them)."
            if hidden
            else ""
        )
        return json.dumps({"agents": open_rows, "note": note} if note else open_rows, indent=2)

    if name == "send_agent_message":
        from app.agent_client import request, sender_hints

        payload = {
            "to_thread_id": str(args["thread_id"]),
            "body": str(args["message"]),
            "auto_reply": bool(args.get("auto_reply")),
            **sender_hints(args.get("from_thread_id")),
        }
        data = request("POST", "/api/agents/messages", payload)
        wait = max(0, min(int(args.get("wait_seconds") or 0), 600))
        if wait:
            data["message"] = request("GET", f"/api/agents/messages/{data['message']['id']}?wait={wait}", timeout=wait + 15)["message"]
        return json.dumps(data, indent=2)

    if name == "get_agent_reply":
        from app.agent_client import request

        wait = max(0, min(int(args.get("wait_seconds") or 0), 600))
        return json.dumps(request("GET", f"/api/agents/messages/{args['message_id']}?wait={wait}", timeout=wait + 15)["message"], indent=2)

    if name == "spawn_agent":
        from app.agent_client import request, sender_hints

        payload: dict[str, Any] = {
            "harness_id": str(args["harness_id"]),
            **sender_hints(args.get("from_thread_id")),
        }
        for key in ("title", "workspace_path", "model", "effort", "permission_mode", "initial_prompt"):
            if args.get(key) is not None:
                payload[key] = str(args[key])
        if "auto_reply" in args:
            payload["auto_reply"] = bool(args["auto_reply"])
        return json.dumps(request("POST", "/api/agents/spawn", payload, timeout=60), indent=2)

    if name == "list_artifacts":
        items = artifact_service.list_artifacts(
            q=args.get("query"),
            kind=args.get("kind"),
            thread_id=args.get("thread_id"),
            limit=int(args.get("limit") or 30),
        )
        return json.dumps(items, indent=2)

    if name == "get_artifact":
        art_id = str(args["artifact_id"])
        if args.get("version") is not None:
            ver = artifact_service.get_version(art_id, int(args["version"]), include_files=True)
            return json.dumps(ver, indent=2)
        art = artifact_service.get_artifact(art_id, include_files=True)
        return json.dumps(art, indent=2)

    if name == "create_artifact":
        art = artifact_service.create_artifact(
            title=str(args["title"]),
            kind=str(args.get("kind") or "html"),
            files=dict(args["files"]),
            description=str(args.get("description") or ""),
            entrypoint=args.get("entrypoint"),
            summary=str(args.get("summary") or "Initial version"),
            author=str(args.get("author") or "Agent (MCP)"),
            author_harness=str(args.get("author") or "mcp"),
            thread_id=args.get("thread_id"),
            tags=list(args.get("tags") or []),
        )
        return json.dumps(
            {
                "id": art["id"],
                "title": art["title"],
                "kind": art["kind"],
                "version": art["latest_version"],
                "path": f"/artifacts/{art['id']}",
            },
            indent=2,
        )

    if name == "update_artifact":
        res = artifact_service.create_version(
            str(args["artifact_id"]),
            files=dict(args.get("files") or {}),
            delete_files=list(args.get("delete_files") or []),
            entrypoint=args.get("entrypoint"),
            summary=str(args.get("summary") or ""),
            author=str(args.get("author") or "Agent (MCP)"),
            expected_version=int(args["expected_version"]) if args.get("expected_version") is not None else None,
            replace_all=bool(args.get("replace_all", False)),
            thread_id=args.get("thread_id"),
        )
        art = res["artifact"]
        return json.dumps(
            {
                "id": art["id"],
                "version": art["latest_version"],
                "created": res["created"],
                "path": f"/artifacts/{art['id']}",
            },
            indent=2,
        )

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
                "serverInfo": {"name": "shared-brain", "version": SERVER_VERSION},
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
