"""Live end-to-end checks of each harness's SessionEngine through the real app.

Opt-in (costs a handful of tiny model turns per harness):

    AOD_LIVE_TESTS=1 uv run pytest -v tests/test_live_e2e.py [-k claude]

Every harness is held to the same single-writer contract:
  1. a live thread runs two turns on ONE provider session;
  2. Drop to Terminal hands the session over (owned engines) or attaches to the same live
     writer (shared engines), and the next dashboard turn reclaims it cleanly;
  3. the harness's own history (ground truth) is one linear conversation — no fork;
  4. a session created outside the dashboard can be listed, adopted and continued.

Isolation: dashboard data lives in the conftest sandbox; each test works in its own scratch
dir and only creates and kills tmux sessions named after its own random thread ids.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.engines import get_engine
from app.engines.tmux_host import argv_matches, proc_argv, proc_descendants
from app.main import app
from app.services.chat_runner import ChatRunHandle, stream_harness_turn

pytestmark = pytest.mark.live

HARNESSES = ["opencode", "codex", "claude", "antigravity"]
CLI = {"opencode": "opencode", "codex": "codex", "claude": "claude", "antigravity": "agy"}
TURN_TIMEOUT = 240
# Per-harness model override (AOD_E2E_MODEL_<HARNESS>); OpenCode defaults to the local model.
DEFAULT_MODELS = {"opencode": "gptoss/gpt-oss-20b", "antigravity": "gemini-3.8-flash-low", "claude": "haiku"}


def _model(harness: str) -> str | None:
    return os.environ.get(f"AOD_E2E_MODEL_{harness.upper()}") or DEFAULT_MODELS.get(harness)


@pytest.fixture()
def watchdog():
    """TestClient WebSocket reads have no timeout; never let a live test hang the suite."""

    def _boom(*_):
        raise TimeoutError("live e2e step exceeded its time budget")

    previous = signal.signal(signal.SIGALRM, _boom)
    signal.alarm(900)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, previous)


@pytest.fixture()
def live_app():
    with TestClient(app) as c:  # runs lifespan → engines are shut down afterwards
        yield c


def _require(harness: str):
    if shutil.which(CLI[harness]) is None:
        pytest.skip(f"{CLI[harness]} not installed")
    engine = get_engine(harness)
    if engine is None:
        pytest.skip(f"no live engine for {harness} on this branch yet")
    return engine


def _scratch(harness: str) -> Path:
    d = Path("/tmp") / f"aod-e2e-{harness}-{uuid.uuid4().hex[:6]}"
    d.mkdir(parents=True)
    return d


def _accept_trust(tmux_name: str, ws_dir: Path) -> None:
    """TUI engines (Claude, agy) open on a first-run "trust this folder" prompt for a new dir. The
    engine leaves it to the user (`awaiting_terminal`); the test answers it, for ITS scratch dir only."""
    pane = subprocess.run(["tmux", "capture-pane", "-p", "-t", tmux_name], capture_output=True, check=False, text=True).stdout
    if "trust" not in pane.lower() or str(ws_dir) not in pane.replace("\n", ""):
        return
    if "Yes, I trust this folder" in pane and "❯ No, exit" in pane:  # Claude: default is "No, exit"
        subprocess.run(["tmux", "send-keys", "-t", tmux_name, "Down"], capture_output=True, check=False)
        time.sleep(0.4)
    subprocess.run(["tmux", "send-keys", "-t", tmux_name, "Enter"], capture_output=True, check=False)


def _until(ws, etype: str, limit: int = 20000, on_waiting=None) -> list[dict[str, Any]]:
    seen = []
    for _ in range(limit):
        evt = ws.receive_json()
        seen.append(evt)
        if evt["type"] == etype:
            return seen
        if evt["type"] == "awaiting_terminal" and evt.get("active") and on_waiting:
            on_waiting()
    raise AssertionError(f"never saw {etype}")


def _turn(c: TestClient, thread_id: str, prompt: str, on_waiting=None) -> dict[str, Any]:
    with c.websocket_connect(f"/ws/chat/{thread_id}") as ws:
        assert ws.receive_json()["type"] == "sync"
        ws.send_json({"type": "send", "prompt": prompt})
        events = _until(ws, "turn_completed", on_waiting=on_waiting)
    errors = [e["message"] for e in events if e["type"] == "error"]
    done = events[-1]
    assert done["status"] == "complete", f"turn ended {done['status']}: {errors}"
    text = "".join(e["text"] for e in events if e["type"] == "text_delta")
    return {"events": events, "text": text, "thread": done["thread"]}


def _tui_running(session: str, harness: str) -> bool:
    """Whether the harness TUI runs in the session's pane. Walks the pane's process tree like the
    engine does: `pane_current_command` reports the shell while a TUI started by `sh -c` runs."""
    res = subprocess.run(
        ["tmux", "display-message", "-p", "-t", session, "#{pane_pid}"], capture_output=True, check=False, text=True
    )
    if res.returncode != 0 or not res.stdout.strip().isdigit():
        return False
    root = int(res.stdout.strip())
    names = (CLI[harness], "antigravity", "antigravity-cli") if harness == "antigravity" else (CLI[harness],)
    return any(argv_matches(proc_argv(pid), names) for pid in [root, *proc_descendants(root)])


def _wait_for(pred, timeout: float, what: str) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {what}")


def _assert_linear(history: list[dict[str, Any]], prompts: list[str]) -> None:
    users = [m["content"] for m in history if m["role"] == "user"]
    # Every dashboard prompt appears exactly once, in order: a fork would drop or duplicate turns.
    positions = []
    for p in prompts:
        hits = [i for i, u in enumerate(users) if p in u]
        assert len(hits) == 1, f"prompt {p!r} appears {len(hits)}x in harness history: {users}"
        positions.append(hits[0])
    assert positions == sorted(positions), f"prompts out of order in history: {users}"
    assert any(m["role"] == "assistant" and (m.get("content") or "").strip() for m in history)


@pytest.mark.parametrize("harness", HARNESSES)
def test_live_engine_single_writer_lifecycle(harness, live_app, watchdog):
    engine = _require(harness)
    c = live_app
    ws_dir = _scratch(harness)
    tag = uuid.uuid4().hex[:6]
    prompts = [f"Reply with exactly: ALPHA-{tag}", f"Reply with exactly: BRAVO-{tag}", f"Reply with exactly: CHARLIE-{tag}"]

    thread = c.post(
        "/api/chat/threads",
        json={
            "harness_id": harness,
            "workspace_path": str(ws_dir),
            "engine": "live",
            "permission_mode": "auto",
            "model": _model(harness),
        },
    ).json()["thread"]
    tmux_name = f"{harness}-{thread['id'][:8]}"
    try:
        # 1. two turns, one provider session
        first = _turn(c, thread["id"], prompts[0], on_waiting=lambda: _accept_trust(tmux_name, ws_dir))
        assert f"ALPHA-{tag}" in first["text"]
        sid = first["thread"]["provider_session_id"]
        assert sid, "engine never bound a provider session"
        second = _turn(c, thread["id"], prompts[1])
        assert f"BRAVO-{tag}" in second["text"]
        assert second["thread"]["provider_session_id"] == sid, "second turn started a new session"

        # 2. terminal handoff / attach
        res = c.post(f"/api/chat/threads/{thread['id']}/terminal")
        assert res.status_code == 200, res.text
        shared = res.json()["shared_terminal"]
        assert shared == engine.capabilities.shared_terminal
        tmux_name = res.json()["session"]["name"]
        _wait_for(lambda: _tui_running(tmux_name, harness), 30, f"{harness} TUI to start in tmux")
        time.sleep(3)  # let the TUI finish loading the session

        third = _turn(c, thread["id"], prompts[2])  # reclaim happens here for owned engines
        assert f"CHARLIE-{tag}" in third["text"]
        assert third["thread"]["provider_session_id"] == sid
        if not shared:
            _wait_for(lambda: not _tui_running(tmux_name, harness), 20, "owned engine to release the TUI")
        else:
            assert _tui_running(tmux_name, harness), "shared TUI should stay attached"

        # 3. ground truth is linear
        history = c.portal.call(engine.load_history, sid)
        _assert_linear(history, prompts)
        synced = c.get(f"/api/chat/threads/{thread['id']}", params={"sync": "true"}).json()["thread"]
        assert sum(1 for m in synced["messages"] if m["role"] == "user") >= 3
    finally:
        subprocess.run(["tmux", "kill-session", "-t", tmux_name], capture_output=True, check=False)
        shutil.rmtree(ws_dir, ignore_errors=True)


@pytest.mark.parametrize("harness", HARNESSES)
def test_live_adopt_outside_session(harness, live_app, watchdog):
    engine = _require(harness)
    c = live_app
    ws_dir = _scratch(harness)
    tag = uuid.uuid4().hex[:6]
    tmux_name = None
    try:
        # A session made outside the dashboard (the legacy one-shot CLI path, like a user would).
        async def _outside() -> str | None:
            sid = None
            async for evt in stream_harness_turn(
                harness_id=harness,
                prompt=f"Reply with exactly: OUTSIDE-{tag}",
                workspace=str(ws_dir),
                provider_session_id=None,
                model=_model(harness),
                handle=ChatRunHandle(),
            ):
                if evt["type"] == "session_bound":
                    sid = evt["provider_session_id"]
            return sid

        outside_sid = asyncio.run(asyncio.wait_for(_outside(), TURN_TIMEOUT))
        assert outside_sid, "could not create an outside session"

        listed = c.get("/api/chat/native-sessions", params={"harness_id": harness, "limit": 200}).json()
        assert harness not in listed["errors"], listed["errors"]
        row = next((s for s in listed["sessions"] if s["provider_session_id"] == outside_sid), None)
        assert row is not None, "outside session missing from native session list"
        assert row["thread_id"] is None

        adopted = c.post(
            "/api/chat/threads/adopt",
            json={"harness_id": harness, "provider_session_id": outside_sid, "workspace_path": str(ws_dir)},
        )
        assert adopted.status_code == 200, adopted.text
        thread = adopted.json()["thread"]
        if _model(harness):
            thread = c.patch(f"/api/chat/threads/{thread['id']}", json={"model": _model(harness)}).json()["thread"]
            thread["messages"] = adopted.json()["thread"]["messages"]
        assert any(f"OUTSIDE-{tag}" in (m["content"] or "") for m in thread["messages"])

        tmux_name = f"{harness}-{thread['id'][:8]}"
        cont = _turn(
            c, thread["id"], f"Reply with exactly: RESUMED-{tag}", on_waiting=lambda: _accept_trust(tmux_name, ws_dir)
        )
        assert f"RESUMED-{tag}" in cont["text"]
        assert cont["thread"]["provider_session_id"] == outside_sid, "adopted session was not resumed"
        history = c.portal.call(engine.load_history, outside_sid)
        _assert_linear(history, [f"OUTSIDE-{tag}", f"RESUMED-{tag}"])
    finally:
        if tmux_name:
            subprocess.run(["tmux", "kill-session", "-t", tmux_name], capture_output=True, check=False)
        shutil.rmtree(ws_dir, ignore_errors=True)
