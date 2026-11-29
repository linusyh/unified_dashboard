"""Live check of the Hermes engine against the real `hermes` CLI and gateway.

    AOD_LIVE_TESTS=1 [AOD_HERMES_LIVE_MODEL=<model>] [HERMES_HOME=<home>] \
        uv run pytest -v tests/test_engine_hermes_live.py

Hermes v0.23 runs every chat on the profile's gateway, so the gateway must be usable
(`hermes chat -q hi --oneshot` works). Pick a cheap model with AOD_HERMES_LIVE_MODEL (default:
the profile's configured model); each run sends four short turns. Pointing HERMES_HOME at a
scratch home whose config.yaml names a local OpenAI-compatible stub makes the run free.

Through the real app (TestClient), on one live thread:
  1. two dashboard turns stream from one hosted `hermes chat --cli` process;
  2. history comes back from state.db and the thread binds the Hermes session id;
  3. Drop to Terminal shows the same hosted tmux session (nothing typed, no second client);
  4. restart independence: the app is restarted (TestClient exit/enter) — the CLI keeps its pid
     and a third turn continues the same session;
  5. a native-session listing includes the session; stop-session ends the CLI.

Isolation: sessions are tagged with the test's thread id and killed by tag afterwards.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.engines import get_engine
from app.engines.tmux_host import list_panes, pid_alive
from app.main import app

pytestmark = [pytest.mark.live, pytest.mark.skipif(shutil.which("hermes") is None, reason="hermes not installed")]

MODEL = os.environ.get("AOD_HERMES_LIVE_MODEL") or None


def _tmux(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=10)


@pytest.fixture()
def watchdog():
    def _boom(*_):
        raise TimeoutError("live Hermes test exceeded its time budget")

    prev = signal.signal(signal.SIGALRM, _boom)
    signal.alarm(600)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, prev)


def _until(ws, pred, limit: int = 20000) -> list[dict[str, Any]]:
    seen = []
    for _ in range(limit):
        evt = ws.receive_json()
        seen.append(evt)
        if pred(evt):
            return seen
    raise AssertionError("event never arrived")


def _turn(ws, prompt: str) -> tuple[str, list[dict[str, Any]]]:
    ws.send_json({"type": "send", "prompt": prompt})
    events = _until(ws, lambda e: e["type"] == "turn_completed")
    errors = [e for e in events if e["type"] == "error"]
    assert events[-1]["status"] == "complete", errors
    return "".join(e["text"] for e in events if e["type"] == "text_delta"), events


def test_hermes_hosted_live(tmp_path, watchdog) -> None:
    import asyncio

    engine = get_engine("hermes")
    assert engine is not None
    work = tmp_path / "work"
    work.mkdir()
    thread_ids: list[str] = []
    try:
        with TestClient(app) as c:
            body: dict[str, Any] = {"harness_id": "hermes", "workspace_path": str(work), "engine": "live"}
            if MODEL:
                body["model"] = MODEL
            thread = c.post("/api/chat/threads", json=body).json()["thread"]
            tid = thread["id"]
            thread_ids.append(tid)
            with c.websocket_connect(f"/ws/chat/{tid}") as ws:
                assert ws.receive_json()["type"] == "sync"
                t1, _ = _turn(ws, "Reply with exactly the word ALPHA and nothing else.")
                assert "ALPHA" in t1.upper()
                st1 = asyncio.run(engine.hosted_status(engine_session(c, tid)))
                assert st1.state in ("idle", "busy") and st1.pid
                t2, _ = _turn(ws, "Reply with exactly the word BRAVO and nothing else.")
                assert "BRAVO" in t2.upper()
            snap = c.get(f"/api/chat/threads/{tid}").json()["thread"]
            sid = snap["provider_session_id"]
            assert sid, snap
            users = [m["content"] for m in snap["messages"] if m["role"] == "user"]
            assert any("ALPHA" in u for u in users) and any("BRAVO" in u for u in users)
            st2 = asyncio.run(engine.hosted_status(engine_session(c, tid)))
            assert st2.pid == st1.pid  # one process for both turns
            term = c.post(f"/api/chat/threads/{tid}/terminal").json()
            assert term["hosted"] and term["command"] is None
            assert term["tmux_session_id"] == st1.tmux_session_id
        # "backend restart"
        assert pid_alive(st1.pid)
        with TestClient(app) as c:
            with c.websocket_connect(f"/ws/chat/{tid}") as ws:
                assert ws.receive_json()["type"] == "sync"
                t3, _ = _turn(ws, "Reply with exactly the word CHARLIE and nothing else.")
                assert "CHARLIE" in t3.upper()
            st3 = asyncio.run(engine.hosted_status(engine_session(c, tid)))
            assert st3.pid == st1.pid and st3.provider_session_id == sid
            native = c.get("/api/chat/native-sessions", params={"harness_id": "hermes"}).json()["sessions"]
            assert any(s["provider_session_id"] == sid and s["thread_id"] == tid for s in native)
            stopped = c.post(f"/api/chat/threads/{tid}/stop-session").json()
            assert stopped == {"ok": True, "stopped": True}
            assert not pid_alive(st1.pid)
            assert c.delete(f"/api/chat/threads/{tid}").status_code == 200
    finally:
        for pane in asyncio.run(list_panes()):
            if pane.thread_tag in thread_ids:
                _tmux("kill-session", "-t", pane.session_id)
        time.sleep(0.5)


def engine_session(c: TestClient, tid: str):
    from app.engines.base import EngineSession

    t = c.get(f"/api/chat/threads/{tid}").json()["thread"]
    return EngineSession(thread_id=tid, workspace=t["workspace_path"], provider_session_id=t.get("provider_session_id"))
