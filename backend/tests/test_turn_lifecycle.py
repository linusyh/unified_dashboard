"""Turn lifecycle: completion must not depend on the CLI's pipes closing, and a thread's
provider session must only ever have one live writer (chat turn XOR terminal CLI)."""

from __future__ import annotations

import asyncio
import os
import stat
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.routers import chat as chat_router
from app.services import chat_runner
from app.services import tmux_pty
from app.services.chat_runner import ChatRunHandle, stream_claude_turn, stream_codex_turn
from app.services.chat_store import ChatStore

client = TestClient(app)


def _fake_cli(tmp_path, monkeypatch, name: str, body: str) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / name
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def _collect(agen) -> tuple[list[dict], float]:
    async def _run():
        return [evt async for evt in agen]

    start = time.monotonic()
    events = asyncio.run(asyncio.wait_for(_run(), timeout=20))
    return events, time.monotonic() - start


@pytest.fixture(autouse=True)
def _short_graces(monkeypatch):
    monkeypatch.setattr(chat_runner, "PIPE_EOF_GRACE_S", 0.2)
    monkeypatch.setattr(chat_runner, "FINAL_EVENT_EXIT_GRACE_S", 0.5)


def test_claude_turn_completes_on_result_even_if_cli_lingers(tmp_path, monkeypatch):
    # Emits its final `result`, then keeps running with a background child holding stdout open.
    _fake_cli(
        tmp_path,
        monkeypatch,
        "claude",
        """echo '{"type":"system","session_id":"s-1"}'
echo '{"type":"assistant","message":{"content":[{"type":"text","text":"All done."}]}}'
echo '{"type":"result","result":"All done.","usage":{"input_tokens":3,"output_tokens":2}}'
sleep 30 &
sleep 30
""",
    )
    events, elapsed = _collect(
        stream_claude_turn("hi", str(tmp_path), None, None, None, "auto", ChatRunHandle())
    )
    types = [e["type"] for e in events]
    assert elapsed < 5, f"turn hung for {elapsed:.1f}s after result"
    assert "usage" in types
    assert "error" not in types, events  # terminating a finished CLI is not a turn error
    assert "".join(e["text"] for e in events if e["type"] == "text_delta") == "All done."


def test_turn_ends_when_cli_exits_but_background_job_holds_pipes(tmp_path, monkeypatch):
    # No final event at all; the CLI exits but leaves a grandchild with stdout+stderr open.
    _fake_cli(
        tmp_path,
        monkeypatch,
        "claude",
        """echo '{"type":"assistant","message":{"content":[{"type":"text","text":"partial"}]}}'
sleep 30 &
exit 0
""",
    )
    events, elapsed = _collect(
        stream_claude_turn("hi", str(tmp_path), None, None, None, "auto", ChatRunHandle())
    )
    assert elapsed < 5, f"turn hung for {elapsed:.1f}s after the CLI exited"
    assert [e["text"] for e in events if e["type"] == "text_delta"] == ["partial"]


def test_codex_turn_completes_on_turn_completed(tmp_path, monkeypatch):
    _fake_cli(
        tmp_path,
        monkeypatch,
        "codex",
        """echo '{"type":"thread.started","thread_id":"t-1"}'
echo '{"type":"item.completed","item":{"id":"i1","type":"agent_message","text":"Done."}}'
echo '{"type":"turn.completed","usage":{"input_tokens":5,"output_tokens":1}}'
sleep 30
""",
    )
    events, elapsed = _collect(
        stream_codex_turn("hi", str(tmp_path), "t-1", None, None, "auto", ChatRunHandle())
    )
    types = [e["type"] for e in events]
    assert elapsed < 5
    assert "usage" in types and "error" not in types, events


def test_drop_to_terminal_refused_while_turn_running(tmp_path, monkeypatch):
    store = ChatStore(db_path=tmp_path / "drop.db")
    monkeypatch.setattr(chat_router, "chat_store", store)
    thread = store.create_thread("codex", title="Busy", workspace_path=str(tmp_path), engine="legacy")
    monkeypatch.setitem(
        chat_router._active_runs,
        thread["id"],
        chat_router.ActiveThreadRun(thread_id=thread["id"], assistant_msg_id="m", handle=ChatRunHandle()),
    )
    resp = client.post(f"/api/chat/threads/{thread['id']}/terminal")
    assert resp.status_code == 409
    assert "still running" in resp.json()["detail"]


@pytest.mark.skipif(not tmux_pty.shutil.which("tmux"), reason="tmux not installed")
@pytest.mark.parametrize("harness_id", ["codex", "opencode"])
def test_release_stops_non_claude_cli_in_tmux_pane(harness_id):
    """Codex/OpenCode used to be left running in the pane, so the next chat turn hit Codex's
    single-writer lock (or the stale TUI diverged from chat history)."""
    name = f"aod-pytest-release-{uuid.uuid4().hex[:6]}"

    async def _scenario() -> tuple[bool, bool, bool]:
        await tmux_pty.ensure_tmux_session(name, command="sleep 300")
        for _ in range(40):  # wait for the stand-in CLI to take the foreground
            if await tmux_pty._pane_busy(name):
                break
            await asyncio.sleep(0.1)
        busy_before = await tmux_pty._pane_busy(name)
        released = await tmux_pty.release_interactive_cli_in_tmux(name, harness_id)
        busy_after = await tmux_pty._pane_busy(name)
        return busy_before, released, busy_after

    try:
        busy_before, released, busy_after = asyncio.run(_scenario())
        assert busy_before
        assert released
        assert not busy_after  # shell survives, CLI is gone
        assert any(s["name"] == name for s in asyncio.run(tmux_pty.list_tmux_sessions()))
    finally:
        asyncio.run(tmux_pty._run_tmux(["kill-session", "-t", name], capture_output=False))
