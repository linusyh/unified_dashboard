"""Find and end old tmux sessions to free memory.

Each tmux session is listed with its idle time and the memory held by its pane's whole
process tree (PSS + swapped PSS from /proc/<pid>/smaps_rollup, i.e. roughly what ending it
frees; falls back to VmRSS + VmSwap when smaps_rollup is unreadable).

Protection (the UI leaves these unselected and "end idle" skips them; ending one needs the
caller to name it explicitly in `include_protected`):
- attached: someone is looking at it right now
- not created by the dashboard: the user's own named sessions (Workhorse, LLAMA, ...)
- its chat thread is mid-turn

Blocked (never ended through this API):
- the session's processes include this backend (ending it would take the dashboard down)
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from pathlib import Path
from typing import Any

from app.services.chat_store import chat_store
from app.services.tmux_pty import describe_tmux_sessions, kill_tmux_session

# Names the dashboard gives sessions it creates (terminal "New session", agent terminals, Files,
# hosted engines, test sandboxes). A renamed session no longer matches and so is protected.
DASHBOARD_NAME = re.compile(
    r"^(?:(?:claude|codex|opencode|antigravity|hermes|shell)-[a-z0-9]{4,12}"
    r"|sh-[A-Za-z0-9_-]+-[a-z0-9]{4}"  # Files: "Shell here"
    r"|aod-tmuxtest-.+)$"
)


def _proc_table() -> tuple[dict[int, list[int]], dict[int, str]]:
    """children map and comm for every visible process."""
    children: dict[int, list[int]] = {}
    comm: dict[int, str] = {}
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            continue
        lp, rp = stat.find("("), stat.rfind(")")
        if lp < 0 or rp < 0:
            continue
        comm[pid] = stat[lp + 1 : rp]
        try:
            ppid = int(stat[rp + 2 :].split()[1])
        except (ValueError, IndexError):
            continue
        children.setdefault(ppid, []).append(pid)
    return children, comm


def _descendants(root: int, children: dict[int, list[int]]) -> list[int]:
    out, stack, seen = [], [root], set()
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        out.append(pid)
        stack.extend(children.get(pid, ()))
    return out


def _kb_fields(path: str, keys: tuple[str, ...]) -> dict[str, int] | None:
    try:
        text = Path(path).read_text()
    except OSError:
        return None
    found: dict[str, int] = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        if name in keys:
            try:
                found[name] = int(rest.split()[0]) * 1024
            except (ValueError, IndexError):
                pass
    return found


def _process_memory(pid: int) -> tuple[int, int]:
    """(resident, swapped) bytes for one process; PSS-based when available."""
    roll = _kb_fields(f"/proc/{pid}/smaps_rollup", ("Pss", "SwapPss"))
    if roll and "Pss" in roll:
        return roll["Pss"], roll.get("SwapPss", 0)
    status = _kb_fields(f"/proc/{pid}/status", ("VmRSS", "VmSwap")) or {}
    return status.get("VmRSS", 0), status.get("VmSwap", 0)


def _ancestors(pid: int) -> set[int]:
    out: set[int] = set()
    while pid > 1 and pid not in out:
        out.add(pid)
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            pid = int(stat[stat.rfind(")") + 2 :].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return out


def _measure(sessions: list[dict[str, Any]]) -> None:
    children, comm = _proc_table()
    backend = _ancestors(os.getpid())
    for s in sessions:
        pane = s.get("pane_pid")
        pids = _descendants(pane, children) if pane else []
        resident = swapped = 0
        for pid in pids:
            r, w = _process_memory(pid)
            resident += r
            swapped += w
        s["pids"] = len(pids)
        s["memory_resident"] = resident
        s["memory_swap"] = swapped
        s["memory_total"] = resident + swapped
        s["hosts_backend"] = bool(backend.intersection(pids))
        # What runs in the session (the pane's current command is often just the shell).
        s["programs"] = sorted({comm.get(p, "?") for p in pids})[:8]


async def inventory() -> dict[str, Any]:
    sessions = await describe_tmux_sessions()
    await asyncio.to_thread(_measure, sessions)
    now = int(time.time())
    out = []
    for s in sessions:
        thread_id = s.get("thread_id") or s.get("aod_thread")
        if not thread_id and s.get("provider_session_id") and s.get("harness"):
            found = chat_store.find_thread_by_session(s["harness"], s["provider_session_id"])
            thread_id = found["id"] if found else None
        thread = chat_store.get_thread(thread_id) if thread_id else None
        # By name only: a dashboard session the user renamed (XLC, Workhorse) is theirs now.
        by_dashboard = bool(DASHBOARD_NAME.match(s["name"]))
        protected: list[str] = []
        if s.get("attached"):
            protected.append("attached")
        if not by_dashboard:
            protected.append("not created by the dashboard")
        if thread and thread.get("status") == "running":
            protected.append("agent is mid-turn")
        blocked = "runs the dashboard backend" if s.get("hosts_backend") else None
        last_used = s.get("last_used") or s.get("created") or now
        out.append(
            {
                "name": s["name"],
                "harness": s.get("harness") or s.get("aod_harness"),
                "created": s.get("created"),
                "last_activity": s.get("activity") or None,
                "last_attached": s.get("last_attached") or None,
                "idle_seconds": max(0, now - last_used),
                "attached": bool(s.get("attached")),
                "current_command": s.get("current_command"),
                "current_path": s.get("current_path"),
                "programs": s.get("programs", []),
                "process_count": s.get("pids", 0),
                "memory_resident": s.get("memory_resident", 0),
                "memory_swap": s.get("memory_swap", 0),
                "memory_total": s.get("memory_total", 0),
                "created_by_dashboard": by_dashboard,
                "thread_id": thread["id"] if thread else None,
                "thread_title": thread.get("title") if thread else None,
                "thread_status": thread.get("status") if thread else None,
                "protected": protected,
                "blocked": blocked,
            }
        )
    out.sort(key=lambda r: r["memory_total"], reverse=True)
    return {
        "sessions": out,
        "total_memory": sum(r["memory_total"] for r in out),
        "measured_at": now,
    }


async def end_sessions(names: list[str], include_protected: list[str]) -> dict[str, Any]:
    """End the named sessions. Protected ones only if also named in `include_protected`;
    blocked ones never. Re-checks everything against a fresh inventory."""
    current = {r["name"]: r for r in (await inventory())["sessions"]}
    allowed_protected = set(include_protected)
    ended: list[dict[str, Any]] = []
    refused: list[dict[str, str]] = []
    for name in dict.fromkeys(names):
        row = current.get(name)
        if row is None:
            refused.append({"name": name, "reason": "no such session"})
            continue
        if row["blocked"]:
            refused.append({"name": name, "reason": row["blocked"]})
            continue
        if row["protected"] and name not in allowed_protected:
            refused.append({"name": name, "reason": "protected: " + ", ".join(row["protected"])})
            continue
        try:
            await kill_tmux_session(name)
        except Exception as exc:  # noqa: BLE001 - report per session
            refused.append({"name": name, "reason": str(exc)})
            continue
        ended.append({"name": name, "memory_total": row["memory_total"]})
    return {
        "ended": ended,
        "refused": refused,
        "freed_estimate": sum(e["memory_total"] for e in ended),
    }
