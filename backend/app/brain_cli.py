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


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="shared-brain",
        description="Read and search complete cross-harness conversations, messages, and shared memories.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("search-threads", help="Search threads across all harnesses by title, workspace, or content.")
    sp.add_argument("query", nargs="?", default="", help="Optional search keyword")
    sp.add_argument("--harness", help="Filter by harness: antigravity, claude, codex, opencode")
    sp.add_argument("--limit", type=int, default=20)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_search_threads)

    sp = sub.add_parser("search-messages", help="Search inside full message contents across all threads or one thread.")
    sp.add_argument("query", help="Keyword or regex pattern to search for")
    sp.add_argument("--thread", help="Limit search to a specific thread ID")
    sp.add_argument("--harness", help="Filter by harness")
    sp.add_argument("--role", choices=["user", "assistant"], help="Filter by message role")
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
