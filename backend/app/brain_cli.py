from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from app.services.brain_svc import brain_service


def _print_json(data: Any) -> None:
    sys.stdout.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _cmd_search_threads(args: argparse.Namespace) -> int:
    hits = brain_service.search_threads(
        query=args.query or "",
        harness_id=args.harness,
        limit=args.limit,
    )
    if args.json:
        _print_json(hits)
        return 0
    if not hits:
        print("No matching threads found.")
        return 0
    for h in hits:
        print(
            f"- [{h['harness_id']}] {h['id']} | {h['title']} "
            f"({h['message_count']} msgs, cwd={h['workspace_path']})"
        )
        if h.get("snippet"):
            print(f"    preview: {h['snippet']}")
    return 0


def _cmd_search_messages(args: argparse.Namespace) -> int:
    hits = brain_service.search_messages(
        query=args.query,
        thread_id=args.thread,
        harness_id=args.harness,
        role=args.role,
        limit=args.limit,
    )
    if args.json:
        _print_json(hits)
        return 0
    if not hits:
        print(f"No messages matched query: {args.query!r}")
        return 0
    for h in hits:
        print(
            f"## [{h['harness_id']}] thread={h['thread_id']} msg={h['message_id']} "
            f"turn=#{h['turn_index'] + 1} role={h['role']} ({h['match_count']} line matches)"
        )
        print(f"Title: {h['thread_title']}")
        for m in h["matches"]:
            print(f"  L{m['line']}: {m['text']}")
        print()
    return 0


def _cmd_thread_outline(args: argparse.Namespace) -> int:
    outline = brain_service.get_thread_outline(args.thread_id)
    if args.json:
        _print_json(outline)
        return 0
    print(
        f"# Thread Outline: {outline['title']} "
        f"({outline['harness_id']} · {outline['thread_id']} · {outline['total_messages']} turns)"
    )
    print(f"Workspace: {outline['workspace_path']}\n")
    for t in outline["turns"]:
        tools_note = f" · {t['tool_count']} tools" if t["tool_count"] else ""
        print(
            f"#{t['index'] + 1} (idx={t['index']}) | msg={t['id']} | {t['role']} | "
            f"{t['chars']} chars / {t['lines']} lines{tools_note}"
        )
        if t["preview"]:
            print(f"    {t['preview']}")
    return 0


def _cmd_read_message(args: argparse.Namespace) -> int:
    data = brain_service.read_message_full(
        args.thread_id,
        args.message_id,
        offset=args.offset,
        limit=args.limit,
        line_start=args.line_start,
        line_end=args.line_end,
    )
    if args.json:
        _print_json(data)
        return 0
    if not args.raw:
        header = (
            f"# Message {data['message_id']} "
            f"(thread={data['thread_id']} · {data['harness_id']} · "
            f"turn #{data['turn_index'] + 1}/{data['total_messages']} · role={data['role']} · "
            f"{data['total_chars']} chars / {data['total_lines']} lines)"
        )
        print(header)
        if (data.get("meta") or {}).get("kind") == "compaction":
            from app.services.transcript_sync import compaction_label

            print(f"# Kind: {compaction_label(data['meta'])}, written by the harness, not by the user")
        if data.get("sliced"):
            print(f"# Slice: {data['slice_info']}")
        print("---")
    sys.stdout.write(data["content"])
    if data["content"] and not data["content"].endswith("\n"):
        sys.stdout.write("\n")
    return 0


def _cmd_read_turns(args: argparse.Namespace) -> int:
    data = brain_service.read_thread_turns(
        args.thread_id,
        start=args.start,
        limit=args.limit,
        max_chars=args.max_chars,
    )
    if args.json:
        _print_json(data)
        return 0
    print(
        f"# Turns {data['start']}..{data['start'] + len(data['messages']) - 1} of {data['total_messages']} "
        f"| {data['title']} ({data['harness_id']} · {data['thread_id']})\n"
    )
    for m in data["messages"]:
        print(
            f"## Turn #{m['index'] + 1} (idx={m['index']}) | msg={m['id']} | role={m['role']} "
            f"| {m['total_chars']} chars"
        )
        if m.get("tools"):
            print("Tools: " + " ; ".join(m["tools"]))
        print()
        print(m["content"])
        if m.get("truncated"):
            print(
                f"\n[Truncated at {len(m['content'])}/{m['total_chars']} chars. "
                f"Run `shared-brain read-message {data['thread_id']} {m['id']}` for complete content.]"
            )
        print("\n---\n")
    return 0


def _cmd_brief(args: argparse.Namespace) -> int:
    brief = brain_service.compile_handoff_brief(args.thread_id)
    if args.json:
        _print_json(brief)
        return 0
    print(brief["brief_markdown"])
    return 0


def _cmd_search_memory(args: argparse.Namespace) -> int:
    items = brain_service.list_memories(
        query=args.query,
        scope=args.scope,
        project=args.project,
        status="approved",
        limit=args.limit,
    )
    if args.json:
        _print_json(items)
        return 0
    if not items:
        print("No approved memories matched.")
        return 0
    for m in items:
        proj = f"/{m['project']}" if m.get("project") else ""
        tags = " ".join(f"#{t}" for t in (m.get("tags") or []))
        print(f"## [{m['scope']}{proj}] {m['title']} ({m['id']}) {tags}".strip())
        print(m["content"])
        print()
    return 0


def _cmd_save_memory(args: argparse.Namespace) -> int:
    tags = [t.strip() for t in (args.tags or "").split(",") if t.strip()]
    created = brain_service.create_memory(
        title=args.title,
        content=args.content,
        scope=args.scope,
        project=args.project,
        tags=tags,
        author=args.author,
        status="pending_review",
    )
    _print_json({"saved": True, "id": created["id"], "status": created["status"], "file_path": created["file_path"]})
    return 0


# ----------------------------------------------------------------------------- agent messaging


def _print_agent_msg(m: dict[str, Any]) -> None:
    print(f"{m['id']}  status={m['status']}  to={m['to_thread_id']}  from={m.get('from_thread_id') or '?'}  hop={m['hop']}")
    if m.get("error"):
        print(f"  note: {m['error']}")
    if m.get("reply_text"):
        print("--- reply ---")
        print(m["reply_text"])


def _cmd_agents(args: argparse.Namespace) -> int:
    from app.agent_client import request

    data = request("GET", "/api/agents")
    closed = [a for a in data["agents"] if not a["accept_agent_messages"]]
    if not args.all:
        data = {**data, "agents": [a for a in data["agents"] if a["accept_agent_messages"]]}
    if args.json:
        _print_json(data)
        return 0
    rows = data["agents"]
    if not rows:
        print("No threads accept agent messages yet." if not args.all else "No threads.")
        print("(The user enables 'Accept agent messages' per thread in Unified Chat. Use --all to list every thread.)")
        return 0
    for a in rows:
        flags = [a["harness_id"], "busy" if a["busy"] else "idle"]
        if args.all:
            flags.append("accepts" if a["accept_agent_messages"] else "closed")
        print(f"- {a['thread_id']}  [{', '.join(flags)}]  {a['title']}  (cwd={a['workspace_path']})")
    if closed and not args.all:
        by_harness: dict[str, int] = {}
        for a in closed:
            by_harness[a["harness_id"]] = by_harness.get(a["harness_id"], 0) + 1
        summary = ", ".join(f"{n} {h}" for h, n in sorted(by_harness.items()))
        print(f"({len(closed)} more threads have their inbox off and can't be messaged: {summary}. Use --all to list them.)")
    return 0


def _cmd_whoami(args: argparse.Namespace) -> int:
    from app.agent_client import request, sender_hints

    hints = sender_hints(args.from_thread)
    data = request("POST", "/api/agents/whoami", {"to_thread_id": "", "body": "", **hints})
    if args.json:
        _print_json({"hints": hints, **data})
        return 0
    t = data.get("thread")
    if t:
        print(f"You are thread {t['thread_id']} ({t['harness_id']} · {t['title']}).")
    else:
        print(f"Thread not identified (harness guess: {data.get('harness_id') or 'unknown'}). Pass --from <thread_id> when sending.")
    return 0


def _cmd_send(args: argparse.Namespace) -> int:
    from app.agent_client import request, sender_hints

    body = sys.stdin.read() if args.message in (None, "-") else args.message
    payload = {"to_thread_id": args.thread_id, "body": body, "auto_reply": args.auto_reply, **sender_hints(args.from_thread)}
    data = request("POST", "/api/agents/messages", payload)
    m = data["message"]
    sender = data.get("sender")
    if not args.json:
        who = f"as {sender['thread_id']} ({sender['harness_id']})" if sender else "as an unidentified sender"
        queued = " - target is busy, delivery waits for its current turn" if data.get("queued_behind_running_turn") else ""
        print(f"Queued {m['id']} to {args.thread_id} {who}{queued}.")
    if args.wait:
        m = request("GET", f"/api/agents/messages/{m['id']}?wait={args.timeout}", timeout=args.timeout + 15)["message"]
    if args.json:
        _print_json(m if args.wait else data)
        return 0
    if args.wait:
        _print_agent_msg(m)
        return 0 if m["status"] == "answered" else 2
    if not args.auto_reply:
        print(f"Get the answer later with: shared-brain wait-reply {m['id']}")
    else:
        print("The answer will be delivered to your thread as a new turn.")
    return 0


def _cmd_spawn(args: argparse.Namespace) -> int:
    from app.agent_client import request, sender_hints

    payload: dict[str, Any] = {
        "harness_id": args.harness_id,
        "permission_mode": args.permission_mode,
        "auto_reply": args.auto_reply,
        **sender_hints(args.from_thread),
    }
    if args.title:
        payload["title"] = args.title
    if args.workspace:
        payload["workspace_path"] = args.workspace
    if args.model:
        payload["model"] = args.model
    if args.effort:
        payload["effort"] = args.effort
    if args.prompt:
        payload["initial_prompt"] = args.prompt
    data = request("POST", "/api/agents/spawn", payload, timeout=60)
    if args.json:
        _print_json(data)
        return 0
    t = data["thread"]
    tmux = f" (tmux: {data['tmux_session']})" if data.get("tmux_session") else ""
    print(f"Spawned {t['thread_id']} ({t['harness_id']} · {t['title']}){tmux}.")
    if data.get("message"):
        print(f"Queued initial message {data['message']['id']}.")
    return 0


def _cmd_wait_reply(args: argparse.Namespace) -> int:
    from app.agent_client import request

    m = request("GET", f"/api/agents/messages/{args.message_id}?wait={args.timeout}", timeout=args.timeout + 15)["message"]
    if args.json:
        _print_json(m)
    else:
        _print_agent_msg(m)
        if m["status"] not in ("answered", "failed", "rejected"):
            print(f"(still {m['status']} after {args.timeout}s; run wait-reply again)")
    return 0 if m["status"] == "answered" else 2


def _cmd_messages(args: argparse.Namespace) -> int:
    from app.agent_client import request, sender_hints

    tid = args.thread or sender_hints(None)["from_thread_id"]
    q = f"?limit={args.limit}" + (f"&thread_id={tid}" if tid else "")
    data = request("GET", "/api/agents/messages" + q)
    if args.json:
        _print_json(data)
        return 0
    for m in data["messages"]:
        print(f"- {m['id']} {m['status']:<10} {m.get('from_thread_id') or '?'} -> {m['to_thread_id']}: {m['body'][:100]!r}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="shared-brain",
        description="Read and search complete cross-harness conversations, messages, and shared memories.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("search-threads", help="Search threads across all harnesses by title, workspace, or content.")
    sp.add_argument("query", nargs="?", default="", help="Optional search keyword")
    sp.add_argument("--harness", help="Filter by harness: antigravity, claude, codex, opencode, hermes")
    sp.add_argument("--limit", type=int, default=20)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_search_threads)

    sp = sub.add_parser("search-messages", help="Search inside full message contents across all threads or one thread.")
    sp.add_argument("query", help="Keyword or regex pattern to search for")
    sp.add_argument("--thread", help="Limit search to a specific thread ID")
    sp.add_argument("--harness", help="Filter by harness")
    sp.add_argument("--role", choices=["user", "assistant", "system"], help="Filter by message role")
    sp.add_argument("--limit", type=int, default=25)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_search_messages)

    sp = sub.add_parser("thread-outline", help="Show a compact index of all turns in a thread (IDs, sizes, previews).")
    sp.add_argument("thread_id", help="Dashboard thread ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_thread_outline)

    sp = sub.add_parser("read-message", help="Read a complete, untruncated message (or a specific line/char slice).")
    sp.add_argument("thread_id", help="Dashboard thread ID")
    sp.add_argument("message_id", help="Message ID inside the thread")
    sp.add_argument("--line-start", type=int, default=None, help="1-based start line (inclusive)")
    sp.add_argument("--line-end", type=int, default=None, help="1-based end line (inclusive)")
    sp.add_argument("--offset", type=int, default=0, help="0-based character offset")
    sp.add_argument("--limit", type=int, default=0, help="Max characters (0 = complete, untruncated)")
    sp.add_argument("--raw", action="store_true", help="Print only raw message content without metadata header")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_read_message)

    sp = sub.add_parser("read-turns", help="Read complete historical turns from a thread.")
    sp.add_argument("thread_id", help="Dashboard thread ID")
    sp.add_argument("--start", type=int, default=0, help="0-based starting turn index")
    sp.add_argument("--limit", type=int, default=10, help="Number of turns to return (max 40)")
    sp.add_argument("--max-chars", type=int, default=0, help="Optional per-message char cap (0 = untruncated)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_read_turns)

    sp = sub.add_parser("brief", help="Show a compact structural Handoff Brief for a thread.")
    sp.add_argument("thread_id", help="Dashboard thread ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_brief)

    sp = sub.add_parser("search-memory", help="Search approved shared memories.")
    sp.add_argument("query", nargs="?", default="", help="Optional FTS5 search terms")
    sp.add_argument("--scope", choices=["global", "machine", "project"])
    sp.add_argument("--project")
    sp.add_argument("--limit", type=int, default=10)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_search_memory)

    sp = sub.add_parser("save-memory", help="Propose a new shared memory into the review queue.")
    sp.add_argument("--title", required=True)
    sp.add_argument("--content", required=True)
    sp.add_argument("--scope", choices=["global", "machine", "project"], default="global")
    sp.add_argument("--project")
    sp.add_argument("--tags", default="")
    sp.add_argument("--author", default="Agent (CLI)")
    sp.set_defaults(func=_cmd_save_memory)

    sp = sub.add_parser("agents", help="List agent threads you can message (those that accept agent messages).")
    sp.add_argument("--all", action="store_true", help="Include threads that don't accept messages")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_agents)

    sp = sub.add_parser("send", help="Send a message to another agent's thread (delivered when it is idle).")
    sp.add_argument("thread_id", help="Target thread ID (see `shared-brain agents`)")
    sp.add_argument("message", nargs="?", help="Message text; '-' or omitted reads stdin")
    sp.add_argument("--wait", action="store_true", help="Block until the target answers and print the answer")
    sp.add_argument("--timeout", type=int, default=600, help="Seconds to wait with --wait (max 600)")
    sp.add_argument("--auto-reply", action="store_true", help="Deliver the answer back to your own thread as a new turn")
    sp.add_argument("--from", dest="from_thread", help="Your own thread ID, if it can't be detected")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_send)

    sp = sub.add_parser("wait-reply", help="Wait for (or fetch) the answer to a message you sent.")
    sp.add_argument("message_id")
    sp.add_argument("--timeout", type=int, default=600)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_wait_reply)

    sp = sub.add_parser("messages", help="List agent messages sent to or from a thread (default: your own).")
    sp.add_argument("--thread")
    sp.add_argument("--limit", type=int, default=20)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_messages)

    sp = sub.add_parser("whoami", help="Show which dashboard thread this agent is (used as the sender).")
    sp.add_argument("--from", dest="from_thread")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_whoami)

    sp = sub.add_parser("spawn", help="Spawn a new live/tmux agent thread (requires can_spawn_agents IAM permission).")
    sp.add_argument("harness_id", choices=["claude", "antigravity", "codex", "opencode", "hermes"])
    sp.add_argument("--title")
    sp.add_argument("--workspace")
    sp.add_argument("--model")
    sp.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
    sp.add_argument("--permission-mode", default="auto", choices=["auto", "acceptEdits", "plan", "bypass"])
    sp.add_argument("--prompt")
    sp.add_argument("--auto-reply", action="store_true")
    sp.add_argument("--from", dest="from_thread")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_spawn)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyError as exc:
        sys.stderr.write(f"Not found: {exc}\n")
        return 1
    except Exception as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
