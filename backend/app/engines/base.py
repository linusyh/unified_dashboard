"""Live session engines: the harness CLI is the ground truth.

Design rules (see docs in trunk/cli-engines history):

1. **Single writer.** For any provider session, exactly one live writer exists at a time —
   the harness's own server/daemon (shared engines) or one persistent process owned by the
   dashboard (owned engines). The dashboard never spawns a second writer on a session.
2. **CLI is the source of truth.** Message history comes from the harness (its server API
   or native transcript), never from a dashboard-side copy. SQLite keeps thread metadata only.
3. **Structured I/O only.** No TUI scraping and no keystroke injection: each engine speaks
   the harness's programmatic interface (HTTP+SSE, JSON-RPC, stream-json, ACP).
4. **Terminal is a client or a handoff.** Shared engines let the terminal TUI attach to the
   same live server (`terminal_command`). Owned engines hand the session over: release the
   owned process, then let the TUI resume; reclaim before the next dashboard turn.

Event stream contract — `send_turn` yields dicts, identical to the legacy runners so the chat
router and frontend need no translation layer:

    {"type": "session_bound", "provider_session_id": str}            # once, when known/changed
    {"type": "text_delta", "text": str}
    {"type": "reasoning_delta", "text": str}
    {"type": "tool_use", "id": str, "name": str, "summary": str, "status": "running"}
    {"type": "tool_result", "id": str, "is_error": bool, "output": str}   # output <= 2000 chars
    {"type": "permission_request", "request_id": str, "tool": str, "summary": str,
        "options": list[str]}                                         # subset of PermissionDecision
    {"type": "permission_resolved", "request_id": str, "decision": str}
    {"type": "usage", "cost_usd": float, "input_tokens": int, "output_tokens": int}
    {"type": "error", "message": str}
    {"type": "cancelled"}
    {"type": "queued", "message": str}      # hosted TUIs: the harness queued it behind a running turn
    {"type": "dequeued"}                    # ... and has now picked it up
    {"type": "superseded"}                  # a later queued message landed; output from here is its reply

The iterator MUST return promptly when the harness reports the turn complete (its own
completion event), regardless of whether any process or pipe is still open.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Literal

PermissionDecision = Literal["allow_once", "allow_always", "deny"]


@dataclass
class EngineSession:
    """What an engine needs to know about a dashboard thread."""

    thread_id: str
    workspace: str
    provider_session_id: str | None = None
    model: str | None = None
    effort: str | None = None  # low | medium | high | xhigh | max (engine maps to harness values)
    permission_mode: str = "auto"  # auto | acceptEdits | plan | bypass


@dataclass
class NativeSession:
    """A session as the harness itself records it — used to list and resume past sessions."""

    harness_id: str
    provider_session_id: str
    title: str
    workspace: str | None
    updated_at: float  # unix seconds
    message_count: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class EngineCapabilities:
    shared_terminal: bool  # terminal TUI can attach to the same live writer concurrently
    permission_prompts: bool  # emits permission_request and accepts respond_permission
    token_streaming: bool
    list_sessions: bool


class SessionEngine(ABC):
    harness_id: str
    capabilities: EngineCapabilities

    # ----- lifecycle -------------------------------------------------------------------
    async def start(self) -> None:
        """Ensure the harness server/daemon is reachable (idempotent). Bind loopback only."""

    async def shutdown(self) -> None:
        """Release everything this engine started. Never touch processes it did not start."""

    # ----- turns -----------------------------------------------------------------------
    @abstractmethod
    def send_turn(self, session: EngineSession, prompt: str) -> AsyncIterator[dict[str, Any]]:
        """Run one user turn on the session (creating it if provider_session_id is None)."""

    @abstractmethod
    async def interrupt(self, session: EngineSession) -> None:
        """Stop the in-flight turn; the send_turn iterator then yields {"type": "cancelled"}."""

    async def respond_permission(
        self, session: EngineSession, request_id: str, decision: PermissionDecision
    ) -> None:
        raise NotImplementedError(f"{self.harness_id} engine has no permission prompts")

    # ----- ground truth ----------------------------------------------------------------
    @abstractmethod
    async def load_history(self, provider_session_id: str) -> list[dict[str, Any]]:
        """Full history from the harness, as message dicts:
        {"role", "content", "reasoning", "tool_events", "status", "error", "created_at"}."""

    @abstractmethod
    async def list_native_sessions(
        self, workspace: str | None = None, limit: int = 50
    ) -> list[NativeSession]:
        """Sessions the harness knows about (including ones never touched by the dashboard),
        newest first, so Unified Chat can adopt and resume them."""

    # ----- terminal --------------------------------------------------------------------
    @abstractmethod
    def terminal_command(self, session: EngineSession) -> str:
        """Shell command that opens the harness TUI on this session (attach or resume)."""

    async def release_for_terminal(self, session: EngineSession) -> None:
        """Owned engines: stop the owned writer so the TUI can resume. Shared: no-op."""

    async def reclaim_from_terminal(self, session: EngineSession) -> None:
        """Owned engines: make sure no TUI writer is left before the next dashboard turn."""
