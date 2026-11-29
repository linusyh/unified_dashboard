"""Antigravity (`agy`) engine: the interactive `agy` TUI in a detached tmux session is the session.

Verified live against agy 1.5.19:

* `agy --resume=<id>` re-opens a conversation; a brand-new conversation gets its id only when
  the first message is submitted. The id is then discovered from the TUI's own open files:
  it holds `~/.gemini/antigravity-cli/presence/<id>.lock` (flock) and `conversations/<id>.db`.
* Transcript: `brain/<id>/.system_generated/logs/transcript_full.jsonl` (USER_INPUT,
  PLANNER_RESPONSE, tool steps). There is no end-of-turn record, so turn completion comes
  from the pane going idle.
* Pane markers: input box = full-width `─` rules around a line starting with `>`; the mode
  hint inside it ("Auto mode: …") is SGR 90 grey. Busy = footer "esc to cancel", a braille
  spinner line (U+2800..U+28FF) above the box, or a queued line "▸ … (alt+m to send
  immediately)" / footer "Press up to edit queued messages". Idle footer: "? for shortcuts".
* Messages pasted while busy are queued and run as the next turn. One Escape interrupts
  ("Interrupted · What should Antigravity CLI do instead?") or cancels a permission prompt.
* Permission prompts / the trust prompt ("Do you trust the contents of this project?") hide
  the input box -> `waiting` / `awaiting_terminal`.
* SIGTERM exits cleanly (conversation intact).
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

from app.services.transcript_sync import _unwrap_agy_user_content

from .antigravity import _EFFORT_MAP, _TERMINAL_MODE_FLAG, AntigravityEngine, _safe_id
from .base import EngineSession, NativeSession
from .tmux_host import (
    Host,
    HostedStatus,
    TmuxHostedEngine,
    TurnTracker,
    above_box,
    footer_text,
    pane_excerpt,
    parse_input_box,
    proc_argv,
    prompt_matches,
)

_SPINNER_RE = re.compile(r"^\s*[⠀-⣿]")


class AgyTurnTracker(TurnTracker):
    def __init__(self, prompt: str, queued: bool) -> None:
        super().__init__(prompt, queued)
        self.seen: set[Any] = set()
        self.emitted_text = False
        self.open_tools: list[str] = []

    def feed(self, rec: dict[str, Any]) -> list[dict[str, Any]]:
        if self.superseded:
            return []
        key = (rec.get("step_index"), rec.get("type"), rec.get("status"))
        if rec.get("step_index") is not None:
            if key in self.seen:
                return []
            self.seen.add(key)
        rtype = rec.get("type")
        out: list[dict[str, Any]] = []
        if rtype == "USER_INPUT":
            text = _unwrap_agy_user_content(str(rec.get("content") or ""))
            if self.check_superseded(text):
                return out
            if not self.landed and (prompt_matches(self.prompt, text) or not self.queued):
                self.landed = True
            return out
        if not self.landed:
            return out
        if rtype == "PLANNER_RESPONSE":
            thinking = str(rec.get("thinking") or "").strip()
            if thinking:
                out.append({"type": "reasoning_delta", "text": thinking})
            content = str(rec.get("content") or "").strip()
            if content:
                out.append({"type": "text_delta", "text": ("\n\n" + content) if self.emitted_text else content})
                self.emitted_text = True
            for n, call in enumerate(rec.get("tool_calls") or []):
                if not isinstance(call, dict):
                    continue
                args = call.get("args") or {}
                summary = ""
                if isinstance(args, dict):
                    summary = str(args.get("toolSummary") or args.get("CommandLine") or args.get("AbsolutePath") or "")
                tid = f"agy-step-{rec.get('step_index')}-{n}"
                self.open_tools.append(tid)
                out.append(
                    {"type": "tool_use", "id": tid, "name": str(call.get("name") or "tool"),
                     "summary": summary[:160], "status": "running"}
                )  # fmt: skip
            self.input_tokens += int(rec.get("input_tokens") or 0)
            self.output_tokens += int(rec.get("output_tokens") or 0)
        elif rtype in ("SYSTEM_MESSAGE", "CHECKPOINT", "EPHEMERAL_MESSAGE"):
            pass
        elif rtype and self.open_tools:
            out.append(
                {
                    "type": "tool_result",
                    "id": self.open_tools.pop(0),
                    "is_error": rec.get("status") == "ERROR",
                    "output": str(rec.get("content") or "")[:2000],
                }
            )
        return out


class AntigravityTmuxEngine(TmuxHostedEngine):
    harness_id = "antigravity"
    tui_names = ("agy", "antigravity", "antigravity-cli")
    prompt_chars = (">",)
    idle_grace = 1.5

    def __init__(self, data_dir: Path | None = None, binary: list[str] | None = None) -> None:
        super().__init__()
        self._parsers = AntigravityEngine()  # transcript/listing/writer helpers only; never spawns
        if data_dir is not None:
            self._parsers.data_dir = data_dir
            self._parsers.ide_data_dir = data_dir / "_ide"
            self.extra_env["AOD_FAKE_AGY_DIR"] = str(data_dir)
        self.binary = binary

    @property
    def data_dir(self) -> Path:
        return self._parsers.data_dir

    # ----- launch ------------------------------------------------------------------------
    def build_launch(self, session: EngineSession) -> tuple[list[str], str | None]:
        argv = list(self.binary) if self.binary else [shutil.which("agy") or "agy"]
        if session.model:
            argv.append(f"--model={session.model}")
        effort = _EFFORT_MAP.get(session.effort or "")
        if effort:
            argv.append(f"--effort={effort}")
        if session.permission_mode == "bypass":
            argv.append("--dangerously-skip-permissions")
        elif session.permission_mode in _TERMINAL_MODE_FLAG:
            argv.append(f"--mode={_TERMINAL_MODE_FLAG[session.permission_mode]}")
        sid = session.provider_session_id
        if sid:
            argv.append(f"--resume={sid}")
        return argv, sid

    # ----- discovery ---------------------------------------------------------------------
    def session_id_of_pid(self, pid: int) -> str | None:
        presence = str(self.data_dir / "presence") + os.sep
        convs = str(self.data_dir / "conversations") + os.sep
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            return None
        for fd in fds:
            try:
                target = os.readlink(f"/proc/{pid}/fd/{fd}")
            except OSError:
                continue
            for root, suffix in ((presence, ".lock"), (convs, ".db")):
                if target.startswith(root) and target.endswith(suffix):
                    cid = target[len(root) : -len(suffix)]
                    if _safe_id(cid):
                        return cid
        return None

    def find_session_tui(self, provider_session_id: str) -> tuple[int | None, str | None]:
        for pid in self._parsers._find_writers(provider_session_id):
            argv = proc_argv(pid)
            if "acp" in argv[1:3] or "-p" in argv or "--print" in argv:
                return None, (
                    f"Antigravity conversation {provider_session_id} is held by a non-interactive agy "
                    f"process (pid {pid}). Let it finish before continuing here."
                )
            return pid, None
        return None, None

    # ----- status ------------------------------------------------------------------------
    async def compute_status(self, host: Host, ansi: str | None) -> HostedStatus:
        ansi = ansi or ""
        box = parse_input_box(ansi, self.prompt_chars)
        young = time.monotonic() - host.started_at < self.startup_grace
        summary = ""
        if box is None:
            state = "starting" if young and "trust" not in ansi else "waiting"
            if state == "waiting":
                summary = pane_excerpt(ansi)
        else:
            footer = footer_text(ansi, box)
            above = above_box(ansi, box, 6)
            busy = (
                "esc to cancel" in footer
                or "Press up to edit queued messages" in footer
                or "alt+m to send immediately" in above
                or any(_SPINNER_RE.match(l) for l in above.splitlines()[-4:])
            )
            state = "busy" if busy else "idle"
        sid = await asyncio.to_thread(self.session_id_of_pid, host.pid) if host.pid else None
        return HostedStatus(
            state=state,
            provider_session_id=sid,
            summary=summary,
            preview=above_box(ansi, box) if state == "busy" else "",
            can_paste=box is not None and not box.has_draft,
            draft=box.text if box is not None and box.has_draft else "",
        )

    # ----- transcript ----------------------------------------------------------------------
    def transcript_path(self, provider_session_id: str) -> Path | None:
        if not _safe_id(provider_session_id):
            return None
        return self._parsers._transcript_path(provider_session_id)

    def make_tracker(self, prompt: str, queued: bool) -> TurnTracker:
        return AgyTurnTracker(prompt, queued)

    async def load_history(self, provider_session_id: str) -> list[dict[str, Any]]:
        return await self._parsers.load_history(provider_session_id)

    async def list_native_sessions(self, workspace: str | None = None, limit: int = 50) -> list[NativeSession]:
        return await self._parsers.list_native_sessions(workspace=workspace, limit=limit)


ENGINE_CLASS = AntigravityTmuxEngine
