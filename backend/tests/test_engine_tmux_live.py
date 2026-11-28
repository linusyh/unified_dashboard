"""Live checks of the TUI-in-tmux engines against the real `claude` / `agy` CLIs.

    AOD_LIVE_TESTS=1 uv run pytest -v tests/test_engine_tmux_live.py [-k claude]

Each harness, through the real app (TestClient):
  1. two dashboard turns on one TUI process;
  2. a turn typed directly in the tmux pane reaches the web via the watcher (`sync`);
  3. the unsent-draft guard against the real TUI;
  4. a web message sent while the TUI is busy (terminal-typed turn) is queued, not refused;
  5. restart independence: the app is restarted mid-turn (TestClient exit/enter); the TUI
     survives, finishes the turn, and history continues with a third dashboard turn.
     Claude also starts a background Bash task that must survive the restart and whose
     follow-up must reach the web through the watcher.

Trust prompt: the scratch dir (/tmp/aod-tmux-live-*) is new, so each TUI first asks whether
to trust it. The test answers "Yes, I trust this folder" for ITS scratch dir only (Claude:
Down+Enter, default is "No, exit"; agy: Enter, default is "Yes"). In production the engine
does not answer it: it shows up as `awaiting_terminal` (no input box -> `waiting`).

Isolation: sessions are named `aod-tmuxlive-…`, tagged with the test's thread id, and
killed by tag afterwards. Transcripts/trust entries are cleaned up by the operator.
"""

from __future__ import annotations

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

from app.engines.tmux_host import TmuxHostedEngine, proc_descendants, proc_argv, pid_alive
from app.engines import get_engine
from app.main import app

pytestmark = pytest.mark.live

CLI = {"claude": "claude", "antigravity": "agy"}
MODELS = {"claude": "haiku", "antigravity": "gemini-3.8-flash-low"}
TURN_EVENTS = 20000


def _tmux(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=10)


@pytest.fixture()
def watchdog():
    def _boom(*_):
        raise TimeoutError("live tmux test exceeded its time budget")

    prev = signal.signal(signal.SIGALRM, _boom)
    signal.alarm(900)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, prev)


def _until(ws, pred, limit: int = TURN_EVENTS) -> list[dict[str, Any]]:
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


def _status(c: TestClient, tid: str) -> dict[str, Any]:
    return c.get(f"/api/chat/hosted-status/{tid}").json()


def _wait(pred, timeout: float, what: str, step: float = 0.5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        val = pred()
        if val:
            return val
        time.sleep(step)
    raise AssertionError(f"timed out waiting for {what}")


def _accept_trust(harness: str, tmux_id: str) -> None:
    """Answer the first-run trust prompt for OUR scratch dir only."""
    def pane() -> str:
        return _tmux("capture-pane", "-p", "-t", tmux_id).stdout

    def shown() -> bool:
        p = pane()
        return "trust" in p.lower() or "❯" in p or "? for shortcuts" in p

    _wait(shown, 30, "TUI to draw")
    p = pane()
    if "trust this folder" in p and "/tmp/aod-tmux-live-" in p:
        if harness == "claude":
            _tmux("send-keys", "-t", tmux_id, "Down")
            time.sleep(0.4)
        _tmux("send-keys", "-t", tmux_id, "Enter")


def _type_in_pane(tmux_id: str, text: str) -> None:
    _tmux("send-keys", "-t", tmux_id, "-l", text)
    time.sleep(0.4)
    _tmux("send-keys", "-t", tmux_id, "Enter")


def _messages(c: TestClient, tid: str) -> list[dict[str, Any]]:
    return c.get(f"/api/chat/threads/{tid}", params={"sync": "true"}).json()["thread"]["messages"]


@pytest.mark.parametrize("harness", ["claude", "antigravity"])
def test_live_tmux_engine(harness, watchdog, monkeypatch, tmp_path):
    if shutil.which(CLI[harness]) is None:
        pytest.skip(f"{CLI[harness]} not installed")
    monkeypatch.setattr(TmuxHostedEngine, "session_prefix", "aod-tmuxlive-")
    import app.routers.chat as chat_router

    monkeypatch.setattr(chat_router, "WATCH_INTERVAL_S", 0.7)
    scratch = Path("/tmp") / f"aod-tmux-live-{harness}-{uuid.uuid4().hex[:6]}"
    scratch.mkdir()
    tag = uuid.uuid4().hex[:5].upper()
    report: dict[str, Any] = {"harness": harness, "scratch": str(scratch)}
    tid = None
    try:
        with TestClient(app) as c:
            thread = c.post(
                "/api/chat/threads",
                json={"harness_id": harness, "workspace_path": str(scratch), "engine": "live",
                      "permission_mode": "auto", "model": MODELS[harness]},
            ).json()["thread"]  # fmt: skip
            tid = thread["id"]
            res = c.post(f"/api/chat/threads/{tid}/terminal")
            assert res.status_code == 200, res.text
            tmux_id = res.json()["tmux_session_id"]
            _accept_trust(harness, tmux_id)
            _wait(lambda: _status(c, tid)["state"] == "idle", 60, "TUI idle")
            tui_pid = _status(c, tid)
            with c.websocket_connect(f"/ws/chat/{tid}") as ws:
                assert ws.receive_json()["type"] == "sync"
                # 1. two dashboard turns
                t1, _ = _turn(ws, f"Reply with exactly: ALPHA-{tag}")
                assert f"ALPHA-{tag}" in t1
                t2, _ = _turn(ws, f"Reply with exactly: BRAVO-{tag}")
                assert f"BRAVO-{tag}" in t2
                sid = c.get(f"/api/chat/threads/{tid}").json()["thread"]["provider_session_id"]
                assert sid
                report["sid"] = sid

                # 2. terminal-typed turn reaches the web through the watcher
                _type_in_pane(tmux_id, f"Reply with exactly: TERM-{tag}")
                _until(ws, lambda e: e["type"] == "sync" and any(
                    f"TERM-{tag}" in (m["content"] or "") and m["role"] == "assistant"
                    for m in e["thread"]["messages"]))  # fmt: skip
                report["watcher_sync"] = True

                # 3. draft guard
                _wait(lambda: _status(c, tid)["state"] == "idle", 60, "idle before draft")
                _tmux("send-keys", "-t", tmux_id, "-l", "unsent draft words")
                time.sleep(0.8)
                ws.send_json({"type": "send", "prompt": "SHOULD-NOT-SEND"})
                ev = _until(ws, lambda e: e["type"] == "turn_completed")
                errs = [e["message"] for e in ev if e["type"] == "error"]
                assert ev[-1]["status"] == "error" and any("unsent draft" in m for m in errs), errs
                pane = _tmux("capture-pane", "-p", "-t", tmux_id).stdout
                assert "SHOULD-NOT-SEND" not in pane and "unsent draft words" in pane
                _tmux("send-keys", "-t", tmux_id, "C-u")
                time.sleep(0.5)
                report["draft_guard"] = errs[-1]

                # 4. queued while busy (a terminal-typed turn keeps the TUI busy)
                _type_in_pane(tmux_id, f"Use your shell tool to run exactly: sleep 8 && echo S. Then reply with exactly: SLEPT-{tag}")
                _wait(lambda: _status(c, tid)["state"] == "busy", 30, "TUI busy")
                q_text, q_events = _turn(ws, f"Reply with exactly: QUEUED-{tag}")
                assert any(e["type"] == "queued" for e in q_events)
                assert f"QUEUED-{tag}" in q_text
                report["queued"] = True

                # 5a. mid-turn restart (+ background task for Claude)
                if harness == "claude":
                    prompt = (f"Use the Bash tool with run_in_background set to true to run exactly: "
                              f"sleep 25 && echo BG-{tag}. When it finishes, reply with exactly: BGDONE-{tag}. "
                              f"Right now, first run the foreground Bash command: sleep 6, then reply with exactly: STARTED-{tag}")  # fmt: skip
                else:
                    prompt = f"Use your shell tool to run exactly: sleep 6 && echo X. Then reply with exactly: STARTED-{tag}"
                ws.send_json({"type": "send", "prompt": prompt})
                _until(ws, lambda e: e["type"] == "turn_started")
                # restart only once the message is in the TUI and the turn is running
                _wait(lambda: _status(c, tid)["state"] == "busy", 60, "mid-restart turn running")
            pid_before = _status(c, tid)["state"]
            report["state_at_restart"] = pid_before
        # ---- app is down: lifespan shutdown ran; the TUI must not care ----
        tui = _wait(lambda: _find_tui(harness, tmux_id), 5, "TUI pid")
        assert pid_alive(tui)
        time.sleep(3)
        assert pid_alive(tui)
        report["tui_pid_survived_restart"] = tui
        with TestClient(app) as c2:
            _wait(lambda: _status(c2, tid)["state"] == "idle", 120, "TUI idle after restart")
            assert _find_tui(harness, tmux_id) == tui
            engine = get_engine(harness)

            def _native_has(word: str) -> bool:
                hist = c2.portal.call(engine.load_history, sid)
                return any(m["role"] == "assistant" and f"{word}-{tag}" in (m["content"] or "") for m in hist)

            _wait(lambda: _native_has("STARTED"), 120, "mid-restart turn finished in the TUI transcript")
            report["midturn_turn_landed"] = True
            if harness == "claude":
                bg = [p for p in proc_descendants(tui) if "sleep 25" in " ".join(proc_argv(p))]
                assert bg and all(pid_alive(p) for p in bg), "background Bash task died with the app"
                report["background_task_pids_after_restart"] = bg
            with c2.websocket_connect(f"/ws/chat/{tid}") as ws:
                assert ws.receive_json()["type"] == "sync"
                t3, _ = _turn(ws, f"Reply with exactly: CHARLIE-{tag}")
                assert f"CHARLIE-{tag}" in t3
                assert _find_tui(harness, tmux_id) == tui
                if harness == "claude":
                    def _followup(e: dict[str, Any]) -> bool:
                        if e["type"] != "sync":
                            return False
                        msgs = e["thread"]["messages"]
                        idx = max((i for i, m in enumerate(msgs) if m["role"] == "user" and f"CHARLIE-{tag}" in m["content"]), default=None)
                        return idx is not None and any(
                            m["role"] == "assistant" and f"BGDONE-{tag}" in (m["content"] or "") for m in msgs[idx + 1 :])

                    _until(ws, _followup)  # background task finished -> follow-up turn reached the web
                    report["background_followup_synced"] = True
            users = [m["content"] for m in _messages(c2, tid) if m["role"] == "user"]
            order = [next(i for i, u in enumerate(users) if f"{w}-{tag}" in u) for w in ("ALPHA", "BRAVO", "TERM", "QUEUED", "STARTED", "CHARLIE")]
            assert order == sorted(order), users
            report["history_linear"] = True
            assert c2.post(f"/api/chat/threads/{tid}/stop-session").json()["stopped"] is True
            assert not pid_alive(tui)
            print("LIVE-REPORT", report)
    finally:
        if tid:
            out = _tmux("list-sessions", "-F", "#{session_id} #{@aod_thread}").stdout
            for line in out.splitlines():
                sid_, _, t = line.partition(" ")
                if t == tid:
                    _tmux("kill-session", "-t", sid_)
        shutil.rmtree(scratch, ignore_errors=True)


def _find_tui(harness: str, tmux_id: str) -> int | None:
    out = _tmux("display-message", "-p", "-t", tmux_id, "#{pane_pid}").stdout.strip()
    if not out.isdigit():
        return None
    for p in [int(out), *proc_descendants(int(out))]:
        if any(os.path.basename(a) == CLI[harness] for a in proc_argv(p)[:2]):
            return p
    return None
