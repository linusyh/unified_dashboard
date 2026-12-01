"""Claude Code engine: the interactive `claude` TUI in a detached tmux session is the session.

Verified live against Claude Code 2.1.332:

* `claude --session-id <uuid>` (new) / `--resume <id>` (existing) start the TUI on a known id.
* Live-session registry `~/.claude/sessions/<pid>.json` (written by every interactive TUI,
  even before the first message): `sessionId`, `procStart`, `tmux` ("<name>:@w.%p"),
  `status` = idle | busy | waiting (+ `waitingFor`: "permission prompt", "dialog open") |
  shell (idle with a background shell still running). `.key` files are never read.
* Messages pasted while busy are queued by the TUI ("Queued · ctrl+x ctrl+s to send now");
  the transcript records `queue-operation` enqueue/remove and, when absorbed mid-turn, an
  `attachment` of type `queued_command`.
* A turn ends with a `system/turn_duration` record; an Escape-interrupted turn instead ends
  with a "[Request interrupted by user…]" user record. One Escape interrupts (busy) or
  cancels a permission prompt (waiting); two Escapes open the rewind picker — never sent.
* The TUI exits cleanly on SIGTERM ("Resume this session with: …") and removes its registry
  entry.
* First run in an untrusted folder shows "Is this a project you created or one you trust?"
  (default "No, exit") with no registry entry yet: surfaced as `awaiting_terminal`.
"""

from __future__ import annotations

import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

from app.services import chat_images
from app.services.tmux_pty import _clean_shell_env

from .base import EngineSession, NativeSession
from .claude import (
    _INTERRUPT_MARKERS,
    _NON_PROMPT_PREFIXES,
    ClaudeEngine,
    _claude_home,
    _perm_mode,
    _summarize,
    _tool_output,
    find_session_writers,
    find_transcript,
    load_claude_history,
)
from .tmux_host import (
    Host,
    HostedStatus,
    TmuxHostedEngine,
    TurnTracker,
    above_box,
    footer_text,
    pane_excerpt,
    parse_input_box,
    pid_alive,
    proc_argv,
    proc_stat,
    prompt_matches,
)


class ClaudeTurnTracker(TurnTracker):
    def __init__(self, prompt: str, queued: bool) -> None:
        super().__init__(prompt, queued)
        self.seen: set[str] = set()
        self.emitted_text = False
        self.usage: dict[str, tuple[int, int]] = {}

    def feed(self, rec: dict[str, Any]) -> list[dict[str, Any]]:
        if self.superseded:
            return []
        uid = rec.get("uuid")
        if uid:
            if uid in self.seen:
                return []
            self.seen.add(uid)
        if rec.get("isSidechain"):
            return []
        rtype = rec.get("type")
        if rtype == "attachment":
            att = rec.get("attachment") or {}
            if att.get("type") == "queued_command":
                queued_text = str(att.get("prompt") or "")
                if self.check_superseded(queued_text):
                    return []  # absorbed mid-turn: the rest of this turn answers the later message
                if prompt_matches(self.prompt, queued_text):
                    self.landed = True
            return []
        if rtype == "system":
            if rec.get("subtype") == "turn_duration" and self.landed:
                self.ended = True
            return []
        msg = rec.get("message") or {}
        content = msg.get("content")
        out: list[dict[str, Any]] = []
        if rtype == "user" and rec.get("isCompactSummary"):
            return out  # context compaction mid-turn: not a prompt; the turn carries on after it
        if rtype == "user" and not rec.get("isMeta"):
            texts: list[str] = []
            if isinstance(content, str):
                texts.append(content)
            elif isinstance(content, list):
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    if blk.get("type") == "tool_result" and self.landed:
                        out.append(
                            {
                                "type": "tool_result",
                                "id": str(blk.get("tool_use_id") or ""),
                                "is_error": bool(blk.get("is_error")),
                                "output": _tool_output(blk.get("content"))[:2000],
                            }
                        )
                    elif blk.get("type") == "text" and blk.get("text"):
                        texts.append(str(blk["text"]))
            text = "\n".join(texts).strip()
            if not text:
                return out
            if text in _INTERRUPT_MARKERS:
                if self.landed:
                    self.interrupted_marker = self.ended = True
                return out
            if text.startswith(_NON_PROMPT_PREFIXES):
                return out
            if self.check_superseded(text):
                return out
            if prompt_matches(self.prompt, text) or (not self.queued and not self.landed):
                self.landed = True
            return out
        if rtype == "assistant" and self.landed and isinstance(content, list):
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "text" and blk.get("text"):
                    text = str(blk["text"])
                    out.append({"type": "text_delta", "text": ("\n\n" + text) if self.emitted_text else text})
                    self.emitted_text = True
                elif btype == "thinking" and blk.get("thinking"):
                    out.append({"type": "reasoning_delta", "text": str(blk["thinking"])})
                elif btype == "tool_use":
                    out.append(
                        {
                            "type": "tool_use",
                            "id": str(blk.get("id") or ""),
                            "name": str(blk.get("name") or "tool"),
                            "summary": _summarize(blk.get("input")),
                            "status": "running",
                        }
                    )
            usage = msg.get("usage") or {}
            mid = str(msg.get("id") or uid or "")
            if usage and mid:
                inp = int(usage.get("input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
                self.usage[mid] = (inp, int(usage.get("output_tokens") or 0))
                self.input_tokens = sum(u[0] for u in self.usage.values())
                self.output_tokens = sum(u[1] for u in self.usage.values())
        return out


class ClaudeTmuxEngine(TmuxHostedEngine):
    harness_id = "claude"
    tui_names = ("claude",)
    prompt_chars = ("❯",)

    def __init__(self, claude_home: Path | None = None, binary: list[str] | None = None) -> None:
        super().__init__()
        self._claude_home = claude_home
        self.binary = binary  # tests: a fake TUI
        if claude_home is not None:
            self.extra_env["CLAUDE_CONFIG_DIR"] = str(claude_home)
        elif os.environ.get("CLAUDE_CONFIG_DIR"):
            self.extra_env["CLAUDE_CONFIG_DIR"] = os.environ["CLAUDE_CONFIG_DIR"]
        self._parsers = ClaudeEngine(claude_home=claude_home)  # listing helpers only; never spawns

    @property
    def claude_home(self) -> Path:
        return self._claude_home or _claude_home()

    # ----- launch ------------------------------------------------------------------------
    def build_launch(self, session: EngineSession) -> tuple[list[str], str | None]:
        if self.binary:
            argv = list(self.binary)
        else:
            exe = shutil.which("claude", path=_clean_shell_env().get("PATH"))
            argv = [exe or "claude"]
        perm = _perm_mode(session.permission_mode)
        argv += ["--permission-mode", perm]
        if perm == "bypassPermissions":
            argv.append("--allow-dangerously-skip-permissions")
        # Images attached in chat are readable without a permission prompt. Not --add-dir: that
        # opens a "trust this directory?" dialog first.
        argv += ["--allowedTools", f"Read(/{chat_images.uploads_dir()}/**)"]
        if session.model:
            argv += ["--model", session.model]
        if session.effort:
            argv += ["--effort", session.effort]
        sid = session.provider_session_id
        if sid and find_transcript(sid, self.claude_home) is not None:
            argv += ["--resume", sid]
        else:
            sid = sid or str(uuid.uuid4())
            argv += ["--session-id", sid]
        return argv, sid

    # ----- registry ----------------------------------------------------------------------
    def _registry(self, pid: int | None) -> dict[str, Any] | None:
        if not pid:
            return None
        path = self.claude_home / "sessions" / f"{pid}.json"
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        st = proc_stat(pid)
        start = str(data.get("procStart") or "")
        if st is None or (start.isdigit() and int(start) != st[2]):
            return None  # stale entry, pid reused
        return data

    def session_id_of_pid(self, pid: int) -> str | None:
        reg = self._registry(pid)
        return str(reg["sessionId"]) if reg and reg.get("sessionId") else None

    def find_session_tui(self, provider_session_id: str) -> tuple[int | None, str | None]:
        for w in find_session_writers(provider_session_id, self.claude_home):
            argv = proc_argv(w.pid)
            if w.source == "registry" or w.status is not None:
                return w.pid, None
            if "-p" in argv or "--print" in argv:
                return None, (
                    f"Claude session {provider_session_id} is being written by a headless process "
                    f"(pid {w.pid}: {w.cmdline[:120]}). Let it finish before continuing here."
                )
            if pid_alive(w.pid):
                return w.pid, None  # interactive TUI that has not written its registry yet
        return None, None

    # ----- status ------------------------------------------------------------------------
    async def compute_status(self, host: Host, ansi: str | None) -> HostedStatus:
        import time

        ansi = ansi or ""
        reg = self._registry(host.pid)
        box = parse_input_box(ansi, self.prompt_chars)
        young = time.monotonic() - host.started_at < self.startup_grace
        state = "idle"
        summary = ""
        if reg is not None:
            status = str(reg.get("status") or "idle")
            if status == "waiting":
                state = "waiting"
                why = str(reg.get("waitingFor") or "").strip()
                summary = (f"[{why}]\n" if why else "") + pane_excerpt(ansi)
            elif status == "busy":
                state = "busy"
        elif box is not None and "esc to interrupt" in footer_text(ansi, box):
            state = "busy"
        if state != "waiting" and box is None:
            if young:
                state = "starting"
            else:
                state = "waiting"
                summary = pane_excerpt(ansi)
        draft = box.text if box is not None and box.has_draft else ""
        return HostedStatus(
            state=state,
            provider_session_id=(str(reg.get("sessionId")) if reg and reg.get("sessionId") else None),
            summary=summary,
            preview=above_box(ansi, box) if state == "busy" else "",
            can_paste=box is not None and not box.has_draft and state in ("idle", "busy"),
            draft=draft,
        )

    # ----- transcript ----------------------------------------------------------------------
    def transcript_path(self, provider_session_id: str) -> Path | None:
        return find_transcript(provider_session_id, self.claude_home)

    def make_tracker(self, prompt: str, queued: bool) -> TurnTracker:
        return ClaudeTurnTracker(prompt, queued)

    async def load_history(self, provider_session_id: str) -> list[dict[str, Any]]:
        import asyncio

        return await asyncio.to_thread(load_claude_history, provider_session_id, self.claude_home)

    async def list_native_sessions(self, workspace: str | None = None, limit: int = 50) -> list[NativeSession]:
        return await self._parsers.list_native_sessions(workspace=workspace, limit=limit)


ENGINE_CLASS = ClaudeTmuxEngine
