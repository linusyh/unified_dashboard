from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from app.engines import EngineSession, SessionEngine, get_engine
from app.services import chat_images
from app.services.brain_svc import brain_service
from app.services.chat_runner import (
    ChatRunHandle,
    build_resume_terminal_command,
    discover_harness_models,
    stream_harness_turn,
)
from app.services.chat_store import chat_store
from app.services.harness_svc import harness_registry
from app.services.tmux_pty import (
    ensure_tmux_session,
    find_thread_tmux_session,
    list_tmux_sessions,
    release_interactive_cli_in_tmux,
)
from app.services.transcript_sync import load_native_transcript
from app.services.ws_origin import reject_foreign_origin


router = APIRouter(tags=["chat"])


@dataclass
class ActiveThreadRun:
    thread_id: str
    assistant_msg_id: str
    handle: ChatRunHandle
    task: asyncio.Task | None = None
    content_parts: list[str] = field(default_factory=list)
    reasoning_parts: list[str] = field(default_factory=list)
    tool_events: list[dict[str, Any]] = field(default_factory=list)
    tool_index: dict[str, int] = field(default_factory=dict)
    # Live-engine turns: interrupt/permission answers go to the engine, not a process handle.
    engine: SessionEngine | None = None
    engine_session: EngineSession | None = None
    pending_permissions: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Sent while another turn was running: shown as queued until the harness picks it up.
    queued: bool = False
    # Set when this run becomes the thread's current run (follow-ups that the harness can't
    # queue itself wait for it before sending).
    promoted: asyncio.Event = field(default_factory=asyncio.Event)

    def broadcast(self, event: dict[str, Any]) -> None:
        _broadcast_to_thread(self.thread_id, event)


# The thread's current turn. Messages sent while it runs become follow-up runs, oldest first:
# hosted TUIs get them straight away and queue them natively; other engines get each one
# when it becomes the current run.
_active_runs: dict[str, ActiveThreadRun] = {}
_queued_runs: dict[str, list[ActiveThreadRun]] = {}


def _thread_runs(thread_id: str) -> list[ActiveThreadRun]:
    head = _active_runs.get(thread_id)
    return ([head] if head else []) + list(_queued_runs.get(thread_id, ()))


def _retire_run(run: ActiveThreadRun) -> None:
    """Drop a finished run; if it was the current one, the oldest follow-up takes over."""
    tid = run.thread_id
    queued = _queued_runs.get(tid, [])
    if _active_runs.get(tid) is run:
        _active_runs.pop(tid, None)
        if queued:
            nxt = queued.pop(0)
            _active_runs[tid] = nxt
            nxt.promoted.set()
    elif run in queued:
        queued.remove(run)
    if not queued:
        _queued_runs.pop(tid, None)

# WebSocket subscribers are tracked per thread (not per run) so every open client of a
# thread — other tabs/devices included — sees turns started elsewhere. Queues are unbounded:
# a bounded queue would have to drop deltas when a client lags, leaving holes in its text.
_thread_subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}


def _broadcast_to_thread(thread_id: str, event: dict[str, Any]) -> None:
    for q in list(_thread_subscribers.get(thread_id, ())):
        q.put_nowait(event)


# Hosted-TUI engines (Claude/agy in tmux): the latest "waiting for you in the terminal" state
# per thread (included in snapshots), and one history watcher task per subscribed thread.
_awaiting: dict[str, dict[str, Any]] = {}
_watchers: dict[str, asyncio.Task] = {}
WATCH_INTERVAL_S = 1.5
WATCH_PREVIEW_S = 2.0


def _hosted(engine: SessionEngine | None) -> bool:
    return bool(engine is not None and getattr(engine, "hosted_tmux", False))


def _set_awaiting(thread_id: str, evt: dict[str, Any]) -> bool:
    """Record an awaiting_terminal event; returns True if the state changed."""
    if evt.get("active", True):
        new = {"type": "awaiting_terminal", "active": True, "summary": str(evt.get("summary") or "")}
        if _awaiting.get(thread_id) == new:
            return False
        _awaiting[thread_id] = new
        return True
    return _awaiting.pop(thread_id, None) is not None


def _live_engine(thread: dict[str, Any]) -> SessionEngine | None:
    """The single-writer engine for a thread opted into engine='live' (None → legacy runner)."""
    if (thread.get("engine") or "legacy") != "live":
        return None
    return get_engine(thread["harness_id"])


def _engine_session(thread: dict[str, Any]) -> EngineSession:
    return EngineSession(
        thread_id=thread["id"],
        workspace=thread["workspace_path"],
        provider_session_id=thread.get("provider_session_id"),
        model=thread.get("model"),
        effort=thread.get("effort"),
        permission_mode=thread.get("permission_mode") or "auto",
    )


async def _cancel_run(run: ActiveThreadRun) -> None:
    if run.engine is not None and run.engine_session is not None:
        await run.engine.interrupt(run.engine_session)
    else:
        await run.handle.cancel()


class CreateThreadRequest(BaseModel):
    harness_id: str
    title: str | None = None
    workspace_path: str | None = None
    model: str | None = None
    effort: str | None = None
    permission_mode: str = "auto"
    engine: str = "live"  # 'legacy' (per-turn CLI runs) is deprecated: existing threads only
    accept_agent_messages: bool = True  # inbox on by default


class AdoptSessionRequest(BaseModel):
    harness_id: str
    provider_session_id: str
    workspace_path: str | None = None
    title: str | None = None


class UpdateThreadRequest(BaseModel):
    title: str | None = None
    model: str | None = None
    effort: str | None = None
    permission_mode: str | None = None
    archived: bool | None = None
    engine: str | None = None
    accept_agent_messages: bool | None = None
    can_spawn_agents: bool | None = None


class ForkThreadRequest(BaseModel):
    message_id: str | None = None
    harness_id: str | None = None
    title: str | None = None


def _overlay_active_run(thread: dict[str, Any]) -> dict[str, Any]:
    """Overlay live in-memory streaming state without any disk/subprocess I/O."""
    thread_id = thread["id"]
    runs = _thread_runs(thread_id)
    if runs:
        by_id = {r.assistant_msg_id: r for r in runs}
        for m in thread.get("messages") or []:
            r = by_id.get(m["id"])
            if r is not None:
                m["content"] = "".join(r.content_parts)
                m["reasoning"] = "".join(r.reasoning_parts)
                m["tool_events"] = list(r.tool_events)
                m["status"] = "streaming"
                m["queued"] = r.queued
        thread["status"] = "running"
        thread["pending_permissions"] = [p for r in runs for p in r.pending_permissions.values()]
    thread["awaiting_terminal"] = _awaiting.get(thread_id)
    return thread


def _sync_thread_from_native(thread: dict[str, Any]) -> dict[str, Any]:
    """Hydrate missing or terminal-originated turns from the harness's native transcript file."""
    thread_id = thread["id"]
    if thread_id in _active_runs:
        return _overlay_active_run(thread)

    native = load_native_transcript(thread["harness_id"], thread.get("provider_session_id"))
    return _apply_native_history(thread, _with_fork_prefix(thread, native))


_FORK_OPEN = "<forked_conversation_history>"
_FORK_CLOSE = "</forked_conversation_history>"
_PASTE_TAG_RE = re.compile(r"</?pasted_content[^>]*>")


def _with_fork_prefix(thread: dict[str, Any], native: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A fork's provider session holds only the turns since the fork; its full history is the
    copied ancestor turns (stored before the fork thread was created) followed by those.

    The session's first user message is the fork preamble the dashboard sent; it is shown as
    the message the user actually typed."""
    if not thread.get("forked_from_thread_id") or not native:
        return native
    forked_at = float(thread.get("created_at") or 0)
    existing = thread.get("messages") or []
    prefix = [m for m in existing if float(m.get("created_at") or 0) < forked_at]
    after = [m for m in existing if float(m.get("created_at") or 0) >= forked_at]
    tail = [dict(m) for m in native]
    first = tail[0]
    content = first.get("content") or ""
    if first.get("role") == "user" and _FORK_OPEN in content:
        typed = next((m for m in after if m.get("role") == "user"), None)
        if typed is not None:
            first["content"] = typed.get("content") or ""
        else:
            rest = content.split(_FORK_CLOSE, 1)[1] if _FORK_CLOSE in content else ""
            first["content"] = _PASTE_TAG_RE.sub("", rest).strip()
    # Keep the copied turns first (messages are ordered by created_at).
    floor = max((float(m.get("created_at") or 0) for m in prefix), default=0.0)
    for idx, m in enumerate(tail):
        if float(m.get("created_at") or 0) <= floor:
            m["created_at"] = floor + (idx + 1) * 0.001
    return prefix + tail


def _apply_native_history(thread: dict[str, Any], native: list[dict[str, Any]]) -> dict[str, Any]:
    """Native transcript is the source of truth whenever available."""
    if not native:
        return thread
    thread["messages"] = chat_store.replace_messages(thread["id"], native)
    return thread


async def _sync_thread_history(thread: dict[str, Any]) -> dict[str, Any]:
    """Pull history from the harness (ground truth): the live engine's own history for
    engine='live' threads, otherwise the native transcript files."""
    engine = _live_engine(thread)
    if engine is None:
        return await asyncio.to_thread(_sync_thread_from_native, thread)
    if thread["id"] in _active_runs:
        return _overlay_active_run(thread)
    if not thread.get("provider_session_id"):
        return thread
    native = await engine.load_history(thread["provider_session_id"])
    return _apply_native_history(thread, _with_fork_prefix(thread, native))


# Threads between "send" and the run being registered (terminal hand-back in progress).
_preparing_turns: set[str] = set()


def _terminal_session_name(thread: dict[str, Any]) -> str:
    """Default name of a thread's managed tmux session (it may have been renamed since)."""
    return f"{thread['harness_id']}-{thread['id'][:8]}"


async def _thread_tmux_session_name(thread: dict[str, Any]) -> str | None:
    """Current name of the thread's tmux session: tagged `@aod_thread` first, then the default name."""
    found = await find_thread_tmux_session(thread["id"], _terminal_session_name(thread))
    return found["name"] if found else None


async def _terminal_session_exists(thread: dict[str, Any]) -> bool:
    return await _thread_tmux_session_name(thread) is not None


async def _reclaim_from_terminal(thread_id: str) -> bool:
    """Hand a thread's provider session back from Drop to Terminal before a chat turn.

    Exits any CLI still open on the session in the thread's tmux pane (any harness), so the
    headless turn is the session's only writer, then imports turns typed in the terminal.
    Returns True if the stored messages changed.
    """
    thread = chat_store.get_thread(thread_id)
    if thread is None:
        return False
    engine = _live_engine(thread)
    if engine is not None:
        # The engine knows its own writer model: shared engines no-op, owned engines make
        # sure no terminal writer is left (and raise if an unmanaged one can't be released).
        await engine.reclaim_from_terminal(_engine_session(thread))
    elif (tmux_name := await _thread_tmux_session_name(thread)) is not None:
        await release_interactive_cli_in_tmux(tmux_name, thread["harness_id"], thread_id=thread["id"])
    else:
        return False
    if not thread.get("provider_session_id"):
        return False
    before = len(thread.get("messages") or [])
    synced = await _sync_thread_history(thread)
    return len(synced.get("messages") or []) != before


_MSG_REF_RE = re.compile(
    r"@ref\(\s*thread=([a-zA-Z0-9_-]+)\s*,\s*msg=([a-zA-Z0-9_-]+)(?:\s*,\s*mode=(message|context))?\s*\)"
)


def _start_background_turn(
    thread_id: str,
    prompt: str,
    context_thread_ids: list[str] | None = None,
) -> ActiveThreadRun:
    current = chat_store.get_thread(thread_id)
    if current is None:
        raise KeyError("Thread not found")

    if current["title"].startswith("New ") and not current.get("messages"):
        short_title = (chat_images.title_text(prompt).splitlines() or [""])[0][:56]
        if short_title:
            chat_store.update_thread(thread_id, title=short_title)

    # Compile compact Cross-Harness Handoff Briefs (dragged threads) + pasted @ref(thread=..., msg=...) references
    brief_blocks: list[str] = []
    ref_tags: list[str] = []
    for cid in context_thread_ids or []:
        if cid == thread_id:
            continue
        try:
            brief = brain_service.compile_handoff_brief(cid)
            brief_blocks.append(brief["brief_markdown"])
            ref_tags.append(f"@{brief['harness_id']}:{brief['title'][:32]}")
        except KeyError:
            continue

    seen_msg_refs: set[tuple[str, str, str]] = set()
    for match in _MSG_REF_RE.finditer(prompt):
        ref_tid, ref_mid, ref_mode = match.group(1), match.group(2), match.group(3) or "message"
        key = (ref_tid, ref_mid, ref_mode)
        if key in seen_msg_refs:
            continue
        seen_msg_refs.add(key)
        try:
            resolved = brain_service.resolve_message_reference(
                ref_tid,
                ref_mid,
                include_context=(ref_mode == "context"),
            )
            brief_blocks.append(resolved["markdown"])
            mode_label = "+ctx" if ref_mode == "context" else "msg"
            ref_tags.append(f"@{resolved['harness_id']}:{ref_mid[:6]}({mode_label})")
        except KeyError:
            continue

    effective_prompt = prompt
    display_prompt = prompt

    # If this is the first live turn on a forked thread (no provider session bound yet,
    # but copied ancestor messages exist), seed the new session with the forked history
    # + `shared-brain` CLI pull pointers for any long turns.
    fork_preamble = ""
    prior_msgs = current.get("messages") or []
    if (
        current.get("forked_from_thread_id")
        and not current.get("provider_session_id")
        and prior_msgs
        and thread_id not in _active_runs  # a follow-up goes to the session the first turn seeded
    ):
        per_msg_cap = 1500
        total_cap = 8000
        used = 0
        hist_lines = [
            "<forked_conversation_history>",
            f"This conversation was forked from thread `{current['forked_from_thread_id']}` "
            f"(new branch thread `{thread_id}`, {len(prior_msgs)} prior turns copied).",
            "Continue seamlessly from this exact point without repeating prior answers unless asked.",
            f"If any prior turn below is truncated, inspect the complete untruncated text via "
            f"`shared-brain read-message {thread_id} <msg_id>` or `shared-brain thread-outline {thread_id}`.\n",
        ]
        # Prefer the most recent turns if total_cap is tight, while keeping chronological order
        rendered_turns: list[str] = []
        for idx, pm in enumerate(prior_msgs):
            raw_c = (pm.get("content") or "").strip()
            if not raw_c:
                continue
            clipped = len(raw_c) > per_msg_cap
            body = raw_c[:per_msg_cap].rstrip() if clipped else raw_c
            note = (
                f"\n[Truncated: {len(body)}/{len(raw_c)} chars — run `shared-brain read-message {thread_id} {pm['id']}`]"
                if clipped
                else ""
            )
            block = f"### Turn #{idx + 1} ({pm['role']} · msg `{pm['id']}`)\n{body}{note}"
            rendered_turns.append(block)
        kept: list[str] = []
        for blk in reversed(rendered_turns):
            if used + len(blk) > total_cap and kept:
                break
            kept.append(blk)
            used += len(blk)
        kept.reverse()
        if len(kept) < len(rendered_turns):
            hist_lines.append(
                f"*(Showing last {len(kept)} of {len(rendered_turns)} prior turns. "
                f"Use `shared-brain read-turns {thread_id}` for earlier turns.)*\n"
            )
        hist_lines.extend(kept)
        hist_lines.append("</forked_conversation_history>")
        fork_preamble = "\n\n".join(hist_lines)

    if brief_blocks:
        joined_briefs = "\n\n---\n\n".join(brief_blocks)
        effective_prompt = (
            "<shared_context_handoff>\n"
            "The user attached or referenced context from another agent conversation:\n\n"
            f"{joined_briefs}\n"
            "</shared_context_handoff>\n\n"
            f"{prompt}"
        )
        if context_thread_ids:
            display_prompt = f"[Attached context: {', '.join(ref_tags)}]\n\n{prompt}"

    if fork_preamble:
        effective_prompt = f"{fork_preamble}\n\n{effective_prompt}"

    user_msg = chat_store.add_message(thread_id, role="user", content=display_prompt, status="complete")
    asst_msg = chat_store.add_message(thread_id, role="assistant", content="", status="streaming")
    chat_store.update_thread(thread_id, status="running")

    run = ActiveThreadRun(
        thread_id=thread_id,
        assistant_msg_id=asst_msg["id"],
        handle=ChatRunHandle(),
    )
    live_engine = _live_engine(current)
    if live_engine is not None:
        run.engine = live_engine
        run.engine_session = _engine_session(current)
    if thread_id in _active_runs:
        run.queued = True
        _queued_runs.setdefault(thread_id, []).append(run)
    else:
        _active_runs[thread_id] = run
        run.promoted.set()

    async def _worker() -> None:
        err_msg: str | None = None
        was_cancelled = False
        superseded = False
        last_flush_len = 0
        bound_sid = current.get("provider_session_id")

        if not run.promoted.is_set() and not _hosted(run.engine):
            # This harness can't queue a message itself: hold it until the current turn ends.
            run.broadcast({"type": "queued", "message_id": asst_msg["id"], "message": "Sends when the current turn ends."})
            await run.promoted.wait()
            run.queued = False
            run.broadcast({"type": "dequeued", "message_id": asst_msg["id"]})
            fresh = chat_store.get_thread(thread_id)
            if fresh is not None:  # the turn before may have bound the session
                current.update({k: v for k, v in fresh.items() if k != "messages"})
                bound_sid = fresh.get("provider_session_id")
                if run.engine_session is not None:
                    run.engine_session.provider_session_id = bound_sid

        def _flush() -> None:
            chat_store.update_message(
                asst_msg["id"],
                content="".join(run.content_parts),
                reasoning="".join(run.reasoning_parts),
                tool_events=run.tool_events,
            )

        if run.engine is not None and run.engine_session is not None:
            events = run.engine.send_turn(run.engine_session, effective_prompt)
        else:
            events = stream_harness_turn(
                harness_id=current["harness_id"],
                prompt=effective_prompt,
                workspace=current["workspace_path"],
                provider_session_id=current.get("provider_session_id"),
                model=current.get("model"),
                permission_mode=current.get("permission_mode") or "auto",
                effort=current.get("effort"),
                handle=run.handle,
            )

        try:
            async for evt in events:
                etype = evt.get("type")
                if etype == "session_bound":
                    # Runners re-announce the session id on every stream event; only act on changes.
                    sid = evt["provider_session_id"]
                    if sid != bound_sid:
                        bound_sid = sid
                        if run.engine_session is not None:
                            run.engine_session.provider_session_id = sid
                        chat_store.update_thread(thread_id, provider_session_id=sid)
                        run.broadcast({"type": "session_bound", "provider_session_id": sid})

                elif etype == "text_delta":
                    chunk = evt["text"]
                    run.content_parts.append(chunk)
                    run.broadcast({"type": "text_delta", "message_id": asst_msg["id"], "text": chunk})
                    total_len = sum(len(p) for p in run.content_parts)
                    if total_len - last_flush_len >= 256:
                        last_flush_len = total_len
                        _flush()

                elif etype == "reasoning_delta":
                    chunk = evt["text"]
                    run.reasoning_parts.append(chunk)
                    run.broadcast({"type": "reasoning_delta", "message_id": asst_msg["id"], "text": chunk})

                elif etype == "tool_use":
                    item = {
                        "id": evt.get("id") or f"tool-{len(run.tool_events)}",
                        "name": evt.get("name") or "tool",
                        "summary": evt.get("summary") or "",
                        "status": "running",
                        "output": "",
                    }
                    run.tool_index[item["id"]] = len(run.tool_events)
                    run.tool_events.append(item)
                    run.broadcast({"type": "tool_use", "message_id": asst_msg["id"], "tool": item})
                    _flush()

                elif etype == "tool_result":
                    tid = evt.get("id") or ""
                    is_err = bool(evt.get("is_error"))
                    output = evt.get("output") or ""
                    idx = run.tool_index.get(tid)
                    if idx is not None:
                        run.tool_events[idx]["status"] = "error" if is_err else "done"
                        run.tool_events[idx]["output"] = output
                    run.broadcast(
                        {
                            "type": "tool_result",
                            "message_id": asst_msg["id"],
                            "id": tid,
                            "is_error": is_err,
                            "output": output,
                        }
                    )
                    _flush()

                elif etype == "usage":
                    chat_store.update_thread(
                        thread_id,
                        add_cost_usd=float(evt.get("cost_usd") or 0.0),
                        add_input_tokens=int(evt.get("input_tokens") or 0),
                        add_output_tokens=int(evt.get("output_tokens") or 0),
                    )

                elif etype == "permission_request":
                    req = {
                        "request_id": str(evt.get("request_id") or ""),
                        "tool": str(evt.get("tool") or "tool"),
                        "summary": str(evt.get("summary") or ""),
                        "options": list(evt.get("options") or ["allow_once", "deny"]),
                    }
                    run.pending_permissions[req["request_id"]] = req
                    run.broadcast({"type": "permission_request", "message_id": asst_msg["id"], **req})

                elif etype == "permission_resolved":
                    rid = str(evt.get("request_id") or "")
                    req = run.pending_permissions.pop(rid, None) or {}
                    decision = str(evt.get("decision") or "")
                    # Keep a durable record of the decision alongside the turn's tool calls.
                    record = {
                        "id": f"permission-{rid}",
                        "name": f"Permission · {req.get('tool') or 'tool'}",
                        "summary": req.get("summary") or "",
                        "status": "error" if decision == "deny" else "done",
                        "output": decision,
                    }
                    run.tool_index[record["id"]] = len(run.tool_events)
                    run.tool_events.append(record)
                    run.broadcast({"type": "tool_use", "message_id": asst_msg["id"], "tool": record})
                    _flush()
                    run.broadcast(
                        {
                            "type": "permission_resolved",
                            "message_id": asst_msg["id"],
                            "request_id": rid,
                            "decision": evt.get("decision"),
                        }
                    )

                elif etype == "dequeued":
                    run.queued = False
                    run.broadcast({"type": "dequeued", "message_id": asst_msg["id"]})

                elif etype == "superseded":
                    superseded = True

                elif etype in ("awaiting_terminal", "pane_preview", "queued"):
                    # Hosted-TUI engines: the agent waits on the terminal, shows live pane
                    # output, or queued the message behind a running turn.
                    if etype == "awaiting_terminal":
                        _set_awaiting(thread_id, evt)
                    run.broadcast({**evt, "message_id": asst_msg["id"]})

                elif etype == "cancelled":
                    was_cancelled = True

                elif etype == "error":
                    raw_err = str(evt.get("message") or "").strip()
                    if raw_err:
                        err_msg = raw_err
                        run.broadcast({"type": "error", "message_id": asst_msg["id"], "message": err_msg})
        except Exception as exc:
            err_msg = str(exc) or "Unexpected error running agent turn."
            run.broadcast({"type": "error", "message_id": asst_msg["id"], "message": err_msg})
        finally:
            final_status = "cancelled" if was_cancelled else ("error" if err_msg else "complete")
            empty = not (run.content_parts or run.reasoning_parts or run.tool_events)
            _retire_run(run)
            if superseded and empty and not err_msg and not was_cancelled:
                # The harness answered this message together with the next one (Claude Code
                # merges queued messages into one turn): no reply bubble of its own.
                chat_store.delete_message(asst_msg["id"])
                run.broadcast({"type": "message_removed", "message_id": asst_msg["id"]})
            else:
                chat_store.update_message(
                    asst_msg["id"],
                    content="".join(run.content_parts),
                    reasoning="".join(run.reasoning_parts),
                    tool_events=run.tool_events,
                    status=final_status,
                    error=err_msg,
                )
            still_running = bool(_thread_runs(thread_id))
            updated_thread = chat_store.update_thread(thread_id, status="running" if still_running else "idle")
            run.broadcast(
                {
                    "type": "turn_completed",
                    "message_id": asst_msg["id"],
                    "status": final_status,
                    "thread": updated_thread,
                }
            )

    # Announce before the worker task gets a chance to run, so every subscriber sees
    # turn_started ahead of the first delta.
    run.broadcast(
        {
            "type": "turn_started",
            "user_message": user_msg,
            "assistant_message": asst_msg,
        }
    )
    run.task = asyncio.create_task(_worker())
    return run


@router.get("/api/chat/models")
async def list_models(refresh: bool = False) -> dict:
    models = await asyncio.to_thread(discover_harness_models, refresh)
    return {
        "models": models,
        "efforts": ["low", "medium", "high", "xhigh", "max"],
    }


@router.get("/api/chat/threads")
async def list_threads(harness_id: str | None = None, include_archived: bool = True) -> dict:
    threads = chat_store.list_threads(harness_id=harness_id, include_archived=include_archived)
    for t in threads:
        if t["id"] in _active_runs:
            t["status"] = "running"
    return {"threads": threads}


@router.post("/api/chat/threads")
async def create_thread(req: CreateThreadRequest) -> dict:
    if harness_registry.get(req.harness_id) is None:
        raise HTTPException(status_code=400, detail=f"Unknown harness: {req.harness_id}")
    if req.engine != "live":
        raise HTTPException(
            status_code=400,
            detail="The legacy engine is deprecated: new threads always use the live engine.",
        )
    if get_engine(req.harness_id) is None:
        raise HTTPException(status_code=400, detail=f"No live engine for harness: {req.harness_id}")
    thread = chat_store.create_thread(
        harness_id=req.harness_id,
        title=req.title,
        workspace_path=req.workspace_path,
        model=req.model,
        effort=req.effort,
        permission_mode=req.permission_mode,
        engine=req.engine,
        accept_agent_messages=req.accept_agent_messages,
    )
    return {"thread": thread}


@router.get("/api/chat/threads/{thread_id}")
async def get_thread(thread_id: str, sync: bool = False) -> dict:
    thread = chat_store.get_thread(thread_id)
    if thread is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    if sync:
        thread = await _sync_thread_history(thread)
    else:
        thread = _overlay_active_run(thread)
    return {"thread": thread}


@router.post("/api/chat/threads/{thread_id}/sync")
async def sync_thread(thread_id: str) -> dict:
    thread = chat_store.get_thread(thread_id)
    if thread is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    thread = await _sync_thread_history(thread)
    return {"thread": thread}


@router.post("/api/chat/threads/{thread_id}/fork")
async def fork_thread(thread_id: str, req: ForkThreadRequest) -> dict:
    if req.harness_id and harness_registry.get(req.harness_id) is None:
        raise HTTPException(status_code=400, detail=f"Unknown harness: {req.harness_id}")
    source = chat_store.get_thread(thread_id)
    if source is not None and get_engine(req.harness_id or source["harness_id"]) is None:
        raise HTTPException(status_code=400, detail="No live engine for the fork's harness.")
    try:
        forked = chat_store.fork_thread(
            thread_id,
            up_to_message_id=req.message_id,
            harness_id=req.harness_id,
            title=req.title,
        )
        return {"thread": forked}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.patch("/api/chat/threads/{thread_id}")
async def patch_thread(thread_id: str, req: UpdateThreadRequest) -> dict:
    kwargs: dict[str, Any] = {}
    if "title" in req.model_fields_set and req.title is not None:
        clean = req.title.strip()
        if clean:
            kwargs["title"] = clean[:120]
    if "model" in req.model_fields_set:
        kwargs["model"] = req.model
    if "effort" in req.model_fields_set:
        kwargs["effort"] = req.effort
    if "permission_mode" in req.model_fields_set and req.permission_mode is not None:
        kwargs["permission_mode"] = req.permission_mode
    if "archived" in req.model_fields_set and req.archived is not None:
        kwargs["archived"] = req.archived
    if "engine" in req.model_fields_set and req.engine is not None:
        if req.engine not in ("legacy", "live"):
            raise HTTPException(status_code=400, detail="engine must be 'legacy' or 'live'")
        current_thread = chat_store.get_thread(thread_id)
        if req.engine == "legacy" and current_thread is not None and current_thread.get("engine") != "legacy":
            # Deprecated: legacy threads may move to live, never the other way.
            raise HTTPException(status_code=400, detail="The legacy engine is deprecated: switch threads to live only.")
        if thread_id in _active_runs:
            raise HTTPException(status_code=409, detail="Can't switch engine while a turn is running.")
        kwargs["engine"] = req.engine
    if "accept_agent_messages" in req.model_fields_set and req.accept_agent_messages is not None:
        kwargs["accept_agent_messages"] = req.accept_agent_messages
    if "can_spawn_agents" in req.model_fields_set and req.can_spawn_agents is not None:
        kwargs["can_spawn_agents"] = req.can_spawn_agents

    updated = chat_store.update_thread(thread_id, **kwargs)
    if updated is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    if (
        thread_id not in _active_runs
        and any(k in kwargs for k in ("model", "effort", "permission_mode"))
        and _hosted(engine := _live_engine(updated))
    ):
        try:
            changed = await engine.sync_settings_if_running(  # type: ignore[union-attr]
                _engine_session(updated),
                allow_waiting_bypass="permission_mode" in kwargs,
            )
            if changed and _set_awaiting(thread_id, {"active": False, "summary": ""}):
                _broadcast_to_thread(thread_id, {"type": "awaiting_terminal", "active": False, "summary": ""})
        except Exception as exc:
            logger.debug("Live settings sync skipped for %s: %s", thread_id, exc)
    return {"thread": updated}


@router.delete("/api/chat/threads/{thread_id}")
async def delete_thread(thread_id: str) -> dict:
    for queued_run in _queued_runs.pop(thread_id, []):
        if queued_run.task is not None:
            queued_run.task.cancel()
    run = _active_runs.pop(thread_id, None)
    if run:
        if _hosted(run.engine):
            # A hosted TUI keeps running (and keeps its turn) when its thread is deleted; only
            # stop-session ends it. Just stop following the turn here.
            if run.task is not None:
                run.task.cancel()
        else:
            await _cancel_run(run)
    _awaiting.pop(thread_id, None)
    ok = chat_store.delete_thread(thread_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Thread not found")
    return {"ok": True, "id": thread_id}


@router.post("/api/chat/threads/{thread_id}/cancel")
async def cancel_turn(thread_id: str) -> dict:
    run = _active_runs.get(thread_id)
    if run:
        await _cancel_run(run)
        return {"ok": True, "cancelled": True}
    chat_store.update_thread(thread_id, status="idle")
    return {"ok": True, "cancelled": False}


@router.post("/api/chat/threads/{thread_id}/terminal")
async def drop_to_terminal(thread_id: str) -> dict:
    thread = chat_store.get_thread(thread_id)
    if thread is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    engine = _live_engine(thread)
    shared = bool(engine is not None and engine.capabilities.shared_terminal)
    if not shared and (thread_id in _active_runs or thread_id in _preparing_turns):
        # Resuming while the headless turn still writes to the session forks it (Claude) or
        # fails on the writer lock (Codex). Shared engines attach to the same live writer instead.
        raise HTTPException(
            status_code=409,
            detail="A chat turn is still running on this thread. Wait for it to finish or press Stop, then Drop to Terminal.",
        )

    session_name = await _thread_tmux_session_name(thread) or _terminal_session_name(thread)
    if _hosted(engine):
        # The TUI in tmux IS the session: start it if needed and show it — nothing is typed.
        sess = _engine_session(thread)
        try:
            st = await engine.ensure_hosted(sess)  # type: ignore[union-attr]
        except Exception as exc:
            raise HTTPException(status_code=409, detail=f"Could not open the agent session: {exc}") from exc
        _bind_session(thread, st.provider_session_id)
        name = st.tmux_session or session_name
        match = next((s for s in await list_tmux_sessions() if s["name"] == name), None)
        return {
            "session": match or {"name": name, "windows": 1, "attached": False, "created": 0,
                                 "current_command": thread["harness_id"], "current_path": thread["workspace_path"]},
            "command": None,
            "shared_terminal": True,
            "hosted": True,
            "tmux_session_id": st.tmux_session_id,
        }  # fmt: skip
    if engine is not None:
        sess = _engine_session(thread)
        try:
            await engine.release_for_terminal(sess)
            cmd = engine.terminal_command(sess)
        except Exception as exc:
            raise HTTPException(status_code=409, detail=f"Could not hand the session to the terminal: {exc}") from exc
    else:
        try:
            cmd = build_resume_terminal_command(
                thread["harness_id"],
                thread.get("provider_session_id"),
                permission_mode=thread.get("permission_mode") or "auto",
                model=thread.get("model"),
                effort=thread.get("effort"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    session = await ensure_tmux_session(
        session_name,
        cwd=thread["workspace_path"],
        command=cmd,
        send_if_idle_shell=True,
        harness=thread["harness_id"],
        thread_id=thread["id"],
    )
    return {"session": session, "command": cmd, "shared_terminal": shared}


@router.post("/api/chat/threads/{thread_id}/stop-session")
async def stop_hosted_session(thread_id: str) -> dict:
    """Explicitly end a hosted agent TUI (SIGTERM to the TUI only). Its tmux session stays."""
    thread = chat_store.get_thread(thread_id)
    if thread is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    engine = _live_engine(thread)
    if not _hosted(engine):
        raise HTTPException(status_code=400, detail="This thread has no hosted agent session.")
    try:
        stopped = await engine.stop_session(_engine_session(thread))  # type: ignore[union-attr]
    except Exception as exc:
        raise HTTPException(status_code=409, detail=f"Could not stop the session: {exc}") from exc
    if _set_awaiting(thread_id, {"active": False}):
        _broadcast_to_thread(thread_id, {"type": "awaiting_terminal", "active": False, "summary": ""})
    return {"ok": True, "stopped": stopped}


@router.get("/api/chat/hosted-status/{thread_id}")
async def hosted_status(thread_id: str) -> dict:
    thread = chat_store.get_thread(thread_id)
    if thread is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    engine = _live_engine(thread)
    if not _hosted(engine):
        return {"hosted": False}
    st = await engine.hosted_status(_engine_session(thread))  # type: ignore[union-attr]
    return {"hosted": True, "state": st.state, "tmux_session": st.tmux_session,
            "tmux_session_id": st.tmux_session_id, "summary": st.summary}  # fmt: skip


def _bind_session(thread: dict[str, Any], sid: str | None) -> None:
    if sid and sid != thread.get("provider_session_id"):
        thread["provider_session_id"] = sid
        chat_store.update_thread(thread["id"], provider_session_id=sid)
        _broadcast_to_thread(thread["id"], {"type": "session_bound", "provider_session_id": sid})


def _history_fingerprint(msgs: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return [(m.get("role"), (m.get("content") or "").strip(), len(m.get("tool_events") or [])) for m in msgs]


async def _watch_hosted_thread(thread_id: str) -> None:
    """While a hosted thread has subscribers and no dashboard turn runs, follow the TUI:
    turns typed in the terminal and background follow-ups land as `sync` frames, dialogs as
    `awaiting_terminal`, busy output as `pane_preview`."""
    last_sig: Any = None
    last_preview = 0.0
    last_preview_text = ""
    me = asyncio.current_task()
    try:
        while _thread_subscribers.get(thread_id):
            await asyncio.sleep(WATCH_INTERVAL_S)
            if thread_id in _active_runs or thread_id in _preparing_turns:
                last_sig = None  # re-check history once the dashboard turn is over
                continue
            thread = chat_store.get_thread(thread_id)
            if thread is None:
                break
            engine = _live_engine(thread)
            if not _hosted(engine):
                continue
            loop_now = asyncio.get_running_loop().time()
            want_preview = loop_now - last_preview >= WATCH_PREVIEW_S
            try:
                st = await engine.hosted_status(_engine_session(thread), with_preview=want_preview)  # type: ignore[union-attr]
            except Exception:
                continue
            if thread_id in _active_runs:
                continue
            _bind_session(thread, st.provider_session_id)
            if st.state == "waiting":
                evt = {"type": "awaiting_terminal", "active": True, "summary": st.summary}
                if _set_awaiting(thread_id, evt):
                    _broadcast_to_thread(thread_id, evt)
            elif _set_awaiting(thread_id, {"active": False}):
                _broadcast_to_thread(thread_id, {"type": "awaiting_terminal", "active": False, "summary": ""})
            if st.state == "busy" and want_preview:
                last_preview = loop_now
                if st.preview and st.preview != last_preview_text:
                    last_preview_text = st.preview
                    _broadcast_to_thread(thread_id, {"type": "pane_preview", "text": st.preview})
            sid = thread.get("provider_session_id")
            if not sid:
                continue
            sig = engine.history_signature(sid)  # type: ignore[union-attr]
            if sig is None or sig == last_sig:
                continue
            last_sig = sig
            try:
                native = await engine.load_history(sid)  # type: ignore[union-attr]
            except Exception:
                continue
            if thread_id in _active_runs or not native:
                continue
            native = _with_fork_prefix(thread, native)
            existing = thread.get("messages") or []
            kept = [m for m in existing if m.get("status") != "error"]
            if _history_fingerprint(native) != _history_fingerprint(existing) and len(native) >= len(kept):
                thread["messages"] = chat_store.replace_messages(thread_id, native)
                _broadcast_to_thread(thread_id, {"type": "sync", "thread": _overlay_active_run(thread)})
    finally:
        if _watchers.get(thread_id) is me:
            _watchers.pop(thread_id, None)


def _ensure_watcher(thread_id: str) -> None:
    task = _watchers.get(thread_id)
    if task is None or task.done():
        _watchers[thread_id] = asyncio.create_task(_watch_hosted_thread(thread_id))


@router.get("/api/chat/engines")
async def list_engines() -> dict:
    """Which harnesses have a live single-writer engine, and what each supports."""
    out: dict[str, Any] = {}
    for hid in ("claude", "codex", "opencode", "antigravity", "hermes"):
        engine = get_engine(hid)
        if engine is not None:
            caps = engine.capabilities
            out[hid] = {
                "shared_terminal": caps.shared_terminal,
                "permission_prompts": caps.permission_prompts,
                "token_streaming": caps.token_streaming,
                "list_sessions": caps.list_sessions,
                "hosted_tmux": _hosted(engine),
            }
    return {"engines": out}


@router.get("/api/chat/native-sessions")
async def list_native_sessions(
    harness_id: str | None = None, workspace: str | None = None, limit: int = 50
) -> dict:
    """Sessions each harness itself knows about — including ones never opened in the
    dashboard — so Unified Chat can adopt and resume them."""
    harness_ids = [harness_id] if harness_id else ["claude", "codex", "opencode", "antigravity", "hermes"]
    sessions: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    for hid in harness_ids:
        engine = get_engine(hid)
        if engine is None:
            continue
        try:
            found = await engine.list_native_sessions(workspace=workspace, limit=limit)
        except Exception as exc:
            errors[hid] = str(exc) or exc.__class__.__name__
            continue
        for ns in found:
            adopted = chat_store.find_thread_by_session(hid, ns.provider_session_id)
            sessions.append(
                {
                    "harness_id": hid,
                    "provider_session_id": ns.provider_session_id,
                    "title": ns.title,
                    "workspace": ns.workspace,
                    "updated_at": ns.updated_at,
                    "message_count": ns.message_count,
                    "thread_id": adopted["id"] if adopted else None,
                }
            )
    sessions.sort(key=lambda x: x["updated_at"] or 0, reverse=True)
    return {"sessions": sessions[: max(1, limit)], "errors": errors}


@router.post("/api/chat/threads/adopt")
async def adopt_native_session(req: AdoptSessionRequest) -> dict:
    """Resume a harness session in Unified Chat: bind (or reuse) a live-engine thread to it
    and load its full history from the harness."""
    engine = get_engine(req.harness_id)
    if engine is None:
        raise HTTPException(status_code=400, detail=f"No live engine for harness: {req.harness_id}")
    existing = chat_store.find_thread_by_session(req.harness_id, req.provider_session_id)
    if existing is not None:
        if existing.get("engine") != "live" and existing["id"] not in _active_runs:
            existing = chat_store.update_thread(existing["id"], engine="live") or existing
        thread = chat_store.get_thread(existing["id"]) or existing
        thread = await _sync_thread_history(thread)
        return {"thread": thread, "adopted": False}

    try:
        history = await engine.load_history(req.provider_session_id)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=f"Could not load that session: {exc}") from exc
    title = (req.title or "").strip()
    if not title:
        first_user = next((m for m in history if m.get("role") == "user" and (m.get("content") or "").strip()), None)
        title = ((chat_images.title_text(first_user["content"]).splitlines() or ["Resumed session"])[0] if first_user else "Resumed session")[:56]
    thread = chat_store.create_thread(
        harness_id=req.harness_id,
        title=title,
        workspace_path=req.workspace_path,
        provider_session_id=req.provider_session_id,
        engine="live",
    )
    if history:
        thread["messages"] = chat_store.replace_messages(thread["id"], history)
    return {"thread": thread, "adopted": True}


@router.post("/api/chat/images")
async def upload_chat_image(request: Request) -> dict[str, Any]:
    """Raw image bytes -> a stored upload to send with a message (`images` on the socket)."""
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > chat_images.MAX_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail="Image too large (20 MB at most).")
    try:
        path = await asyncio.to_thread(chat_images.save, bytes(data))
    except ValueError as exc:
        raise HTTPException(status_code=415, detail=str(exc)) from exc
    return {"path": str(path), "size": len(data)}


@router.websocket("/ws/chat/{thread_id}")
async def chat_ws(websocket: WebSocket, thread_id: str) -> None:
    if await reject_foreign_origin(websocket):
        return
    await websocket.accept()
    if chat_store.get_thread(thread_id) is None:
        await websocket.send_json({"type": "error", "message": "Thread not found"})
        await websocket.close(code=1008)
        return

    # Returning from Drop to Terminal: pull turns typed there into the store first (read-only;
    # the terminal CLI is left running). Done before subscribing so the snapshot includes them.
    idle_thread = chat_store.get_thread(thread_id)
    if (
        idle_thread is not None
        and thread_id not in _active_runs
        and idle_thread.get("provider_session_id")
    ):
        try:
            await _sync_thread_history(idle_thread)
        except Exception:
            pass  # history refresh is best-effort; the snapshot below still reflects the store

    # Subscribe and snapshot in the same event-loop tick (no await in between): the snapshot
    # then contains exactly the deltas broadcast so far, and every later delta lands in the
    # queue behind it. Clients replace their state with this frame on connect and reconnect.
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    _thread_subscribers.setdefault(thread_id, set()).add(queue)
    snapshot = chat_store.get_thread(thread_id)
    if snapshot is not None:
        queue.put_nowait({"type": "sync", "thread": _overlay_active_run(snapshot)})

    async def _sender() -> None:
        try:
            while True:
                evt = await queue.get()
                await websocket.send_json(evt)
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass

    sender_task = asyncio.create_task(_sender())
    current = chat_store.get_thread(thread_id)
    if current is not None and _hosted(_live_engine(current)):
        _ensure_watcher(thread_id)

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                continue

            action = payload.get("type")
            if action == "send":
                prompt = str(payload.get("prompt") or "").strip()
                images = payload.get("images")
                if isinstance(images, list) and images:
                    try:
                        prompt = chat_images.with_images(prompt, [str(x) for x in images])
                    except ValueError as exc:
                        queue.put_nowait({"type": "error", "message": str(exc)})
                        continue
                if not prompt:
                    continue
                ctx_ids = payload.get("context_thread_ids")
                clean_ctx = [str(x) for x in ctx_ids] if isinstance(ctx_ids, list) else None
                for _ in range(600):  # another send is handing the session back from the terminal
                    if thread_id not in _preparing_turns:
                        break
                    await asyncio.sleep(0.05)
                if thread_id in _active_runs:
                    # Busy: send it on anyway. A hosted TUI queues it itself; other engines get
                    # it as soon as the current turn ends. Never interrupts the running turn.
                    _start_background_turn(thread_id, prompt, context_thread_ids=clean_ctx)
                    continue
                _preparing_turns.add(thread_id)
                try:
                    try:
                        reclaimed = await _reclaim_from_terminal(thread_id)
                    except Exception as exc:
                        # e.g. an unmanaged terminal still writes to this session: refuse the turn
                        # rather than become a second writer.
                        queue.put_nowait({"type": "error", "message": str(exc) or "Could not reclaim the session."})
                        continue
                    if reclaimed:
                        refreshed = chat_store.get_thread(thread_id)
                        if refreshed is not None:
                            _broadcast_to_thread(thread_id, {"type": "sync", "thread": refreshed})
                    _start_background_turn(thread_id, prompt, context_thread_ids=clean_ctx)
                finally:
                    _preparing_turns.discard(thread_id)
            elif action == "cancel":
                run = _active_runs.get(thread_id)
                if run:
                    try:
                        await _cancel_run(run)
                    except Exception as exc:  # engine refused/failed: tell the client, keep the socket
                        queue.put_nowait({"type": "error", "message": f"Cancel failed: {exc}"})
            elif action == "permission":
                run = _active_runs.get(thread_id)
                rid = str(payload.get("request_id") or "")
                decision = str(payload.get("decision") or "")
                if run is None or run.engine is None or run.engine_session is None:
                    queue.put_nowait({"type": "error", "message": "No live turn is waiting for a permission answer."})
                elif rid not in run.pending_permissions:
                    queue.put_nowait({"type": "error", "message": f"Unknown or already answered permission request {rid!r}."})
                elif decision not in ("allow_once", "allow_always", "deny"):
                    queue.put_nowait({"type": "error", "message": f"Invalid permission decision {decision!r}."})
                else:
                    try:
                        await run.engine.respond_permission(run.engine_session, rid, decision)  # type: ignore[arg-type]
                    except Exception as exc:
                        queue.put_nowait({"type": "error", "message": f"Permission answer failed: {exc}"})
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    finally:
        # IMPORTANT: Unsubscribe this WebSocket ONLY — never cancel the running agent turn!
        subs = _thread_subscribers.get(thread_id)
        if subs is not None:
            subs.discard(queue)
            if not subs:
                _thread_subscribers.pop(thread_id, None)
        sender_task.cancel()
