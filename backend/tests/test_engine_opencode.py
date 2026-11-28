"""OpenCode engine tests.

Unit tests drive the engine against a scripted fake of the `opencode serve` HTTP API (and a
tiny fake `opencode` binary for the server lifecycle). Tests marked `live` start a real
`opencode serve`, attach a real TUI in a throwaway tmux session, and cost model calls; run them
with AOD_LIVE_TESTS=1. The model defaults to the local `gptoss/gpt-oss-20b` and can be
overridden with AOD_OPENCODE_TEST_MODEL.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from app.engines import get_engine
from app.engines.base import EngineSession
from app.engines.opencode import ENGINE_CLASS, OpencodeEngine

SID = "ses_test1"
WS = "/tmp/aod-engine-opencode/unit"


def run(coro: Any, timeout: float = 10.0) -> Any:
    return asyncio.run(asyncio.wait_for(coro, timeout))


def ev(etype: str, **props: Any) -> dict[str, Any]:
    return {"directory": WS, "payload": {"type": etype, "properties": {"sessionID": SID, **props}}}


def msg(mid: str, role: str, **extra: Any) -> dict[str, Any]:
    return ev("message.updated", info={"id": mid, "role": role, "sessionID": SID, **extra})


def part(mid: str, pid: str, ptype: str, **extra: Any) -> dict[str, Any]:
    return ev("message.part.updated", part={"id": pid, "messageID": mid, "sessionID": SID, "type": ptype, **extra})


def delta(mid: str, pid: str, text: str) -> dict[str, Any]:
    return ev("message.part.delta", messageID=mid, partID=pid, field="text", delta=text)


class FakeEngine(OpencodeEngine):
    """Engine with HTTP replaced by a recorder; `script` events are dispatched after prompt_async."""

    idle_poll_interval = 0.3

    def __init__(self) -> None:
        super().__init__(binary="/nonexistent/opencode")
        self.calls: list[tuple[str, str, dict[str, Any] | None, Any]] = []
        self.script: list[dict[str, Any] | Callable[[], None]] = []
        self.status: dict[str, Any] = {}
        self.messages: list[dict[str, Any]] = []
        self.sessions: list[dict[str, Any]] = []

    async def start(self) -> None:
        self._stream_ready.set()

    def _server_alive(self) -> bool:
        return True

    async def _request(self, method: str, path: str, params: dict[str, Any] | None = None, body: Any = None) -> Any:
        self.calls.append((method, path, params, body))
        if method == "POST" and path == "/session":
            return {"id": SID, "directory": (params or {}).get("directory")}
        if method == "GET" and path == f"/session/{SID}":
            return {"id": SID, "directory": WS}
        if path == "/session/status":
            return self.status
        if path.endswith("/prompt_async"):
            asyncio.get_running_loop().call_soon(self._play)
            return None
        if path == f"/session/{SID}/message":
            return self.messages
        if path == "/experimental/session":
            return self.sessions
        return True

    def _play(self) -> None:
        for item in self.script:
            if callable(item):
                item()
            else:
                self._dispatch(item)


def collect(engine: OpencodeEngine, session: EngineSession, prompt: str = "hi", on_event: Any = None) -> list[dict[str, Any]]:
    async def go() -> list[dict[str, Any]]:
        out = []
        async for e in engine.send_turn(session, prompt):
            out.append(e)
            if on_event:
                await on_event(e)
        return out

    return run(go())


def session(**kw: Any) -> EngineSession:
    return EngineSession(thread_id="t1", workspace=WS, **kw)


# ----- registry ------------------------------------------------------------------------
def test_registry_exposes_engine() -> None:
    assert ENGINE_CLASS is OpencodeEngine
    eng = get_engine("opencode")
    assert isinstance(eng, OpencodeEngine)
    assert eng.capabilities.shared_terminal and eng.capabilities.permission_prompts


# ----- turns ---------------------------------------------------------------------------
def test_new_session_streams_text_reasoning_tools_usage() -> None:
    eng = FakeEngine()
    eng.script = [
        msg("m_user", "user"),
        part("m_user", "p_u", "text", text="hi"),  # the prompt echo must not be emitted
        ev("session.status", status={"type": "busy"}),
        msg("m_a", "assistant"),
        part("m_a", "p_r", "reasoning", text=""),
        delta("m_a", "p_r", "think"),
        delta("m_a", "p_r", "ing"),
        part("m_a", "p_r", "reasoning", text="thinking"),
        part("m_a", "p_t", "tool", callID="c1", tool="read", state={"status": "pending", "input": {}}),
        part("m_a", "p_t", "tool", callID="c1", tool="read", state={"status": "running", "input": {"filePath": "/x"}}),
        part("m_a", "p_t", "tool", callID="c1", tool="read", state={"status": "completed", "input": {"filePath": "/x"}, "output": "data"}),
        part("m_a", "p_x", "text", text=""),
        delta("m_a", "p_x", "Hel"),
        part("m_a", "p_x", "text", text="Hello"),  # final text not fully covered by deltas
        part("m_a", "p_x2", "text", text="Second"),
        part("m_a", "p_f", "step-finish", cost=0.5, tokens={"input": 10, "output": 3}),
        ev("session.idle"),
        part("m_a", "p_late", "text", text="after idle"),  # must not be read
    ]
    evs = collect(eng, session(model="gptoss/gpt-oss-20b", effort="high"))
    assert evs == [
        {"type": "session_bound", "provider_session_id": SID},
        {"type": "reasoning_delta", "text": "think"},
        {"type": "reasoning_delta", "text": "ing"},
        {"type": "tool_use", "id": "c1", "name": "read", "summary": "filePath: /x", "status": "running"},
        {"type": "tool_result", "id": "c1", "is_error": False, "output": "data"},
        {"type": "text_delta", "text": "Hel"},
        {"type": "text_delta", "text": "lo"},
        {"type": "text_delta", "text": "\n\nSecond"},
        {"type": "usage", "cost_usd": 0.5, "input_tokens": 10, "output_tokens": 3},
    ]
    create = [c for c in eng.calls if c[1] == "/session"][0]
    assert create[2] == {"directory": WS}
    prompt = [c for c in eng.calls if c[1].endswith("/prompt_async")][0]
    assert prompt[2] == {"directory": WS}
    assert prompt[3] == {
        "parts": [{"type": "text", "text": "hi"}],
        "model": {"providerID": "gptoss", "modelID": "gpt-oss-20b"},
        "variant": "high",
    }
    assert SID not in eng._turns


def test_resume_uses_sessions_own_directory_and_plan_agent() -> None:
    eng = FakeEngine()
    eng.script = [ev("session.status", status={"type": "idle"})]
    evs = collect(eng, EngineSession(thread_id="t", workspace="/elsewhere", provider_session_id=SID, permission_mode="plan"))
    assert evs == [{"type": "session_bound", "provider_session_id": SID}]
    assert not any(c[1] == "/session" and c[0] == "POST" for c in eng.calls)
    prompt = [c for c in eng.calls if c[1].endswith("/prompt_async")][0]
    assert prompt[2] == {"directory": WS} and prompt[3]["agent"] == "plan"


def test_busy_session_is_refused() -> None:
    eng = FakeEngine()
    eng.status = {SID: {"type": "busy"}}
    evs = collect(eng, session(provider_session_id=SID))
    assert evs[-1]["type"] == "error" and "already running" in evs[-1]["message"]
    assert not any(c[1].endswith("/prompt_async") for c in eng.calls)


def test_permission_surfaced_and_answered() -> None:
    eng = FakeEngine()
    eng.script = [ev("permission.asked", id="per_1", permission="bash", patterns=["rm -rf x"], metadata={}, always=[])]
    sess = session(provider_session_id=SID, permission_mode="default")

    async def on_event(e: dict[str, Any]) -> None:
        if e["type"] == "permission_request":
            await eng.respond_permission(sess, e["request_id"], "allow_always")
            eng._dispatch(ev("permission.replied", requestID="per_1", reply="always"))
            eng._dispatch(ev("session.idle"))

    evs = collect(eng, sess, on_event=on_event)
    assert {"type": "permission_request", "request_id": "per_1", "tool": "bash", "summary": "rm -rf x",
            "options": ["allow_once", "allow_always", "deny"]} in evs
    assert evs[-1] == {"type": "permission_resolved", "request_id": "per_1", "decision": "allow_always"}
    reply = [c for c in eng.calls if c[1] == "/permission/per_1/reply"]
    assert reply == [("POST", "/permission/per_1/reply", {"directory": WS}, {"reply": "always"})]


@pytest.mark.parametrize(
    ("mode", "permission", "auto"),
    [("auto", "bash", True), ("bypass", "external_directory", True), ("acceptEdits", "edit", True),
     ("acceptEdits", "bash", False), ("plan", "edit", False)],
)
def test_permission_mode_auto_approval(mode: str, permission: str, auto: bool) -> None:
    eng = FakeEngine()
    eng.script = [
        ev("permission.asked", id="per_2", permission=permission, patterns=["*"], metadata={}, always=[]),
        ev("session.idle"),
    ]
    evs = collect(eng, session(provider_session_id=SID, permission_mode=mode))
    replied = [c for c in eng.calls if c[1] == "/permission/per_2/reply"]
    assert bool(replied) is auto
    assert any(e["type"] == "permission_request" for e in evs) is (not auto)
    if auto:
        assert replied[0][3] == {"reply": "once"}


def test_interrupt_aborts_and_yields_cancelled() -> None:
    eng = FakeEngine()
    eng.script = [msg("m_a", "assistant"), part("m_a", "p", "text", text="partial")]
    sess = session(provider_session_id=SID)

    async def on_event(e: dict[str, Any]) -> None:
        if e["type"] == "text_delta":
            await eng.interrupt(sess)
            eng._dispatch(ev("session.error", error={"name": "MessageAbortedError", "data": {"message": "Aborted"}}))
            eng._dispatch(ev("session.idle"))

    evs = collect(eng, sess, on_event=on_event)
    assert evs[-1] == {"type": "cancelled"}
    assert not any(e["type"] == "error" for e in evs)
    assert ("POST", f"/session/{SID}/abort", {"directory": WS}, None) in eng.calls


def test_session_error_is_reported() -> None:
    eng = FakeEngine()
    eng.script = [
        ev("session.error", error={"name": "APIError", "data": {"message": "rate limited"}}),
        ev("session.idle"),
    ]
    evs = collect(eng, session(provider_session_id=SID))
    assert {"type": "error", "message": "rate limited"} in evs


def test_poll_fallback_reconciles_when_idle_event_is_missed() -> None:
    eng = FakeEngine()
    now_ms = time.time() * 1000

    def finish_silently() -> None:  # turn completes but the stream drops the idle event
        eng.messages = [
            {"info": {"id": "m_old", "role": "assistant", "time": {"created": now_ms - 60_000}},
             "parts": [{"id": "p_old", "messageID": "m_old", "type": "text", "text": "old"}]},
            {"info": {"id": "m_a", "role": "assistant", "time": {"created": now_ms + 5}},
             "parts": [{"id": "p", "messageID": "m_a", "type": "text", "text": "Hello world"}]},
        ]
        eng.status = {}

    eng.script = [msg("m_a", "assistant"), part("m_a", "p", "text", text="Hello"), finish_silently]
    evs = collect(eng, session(provider_session_id=SID))
    assert "".join(e["text"] for e in evs if e["type"] == "text_delta") == "Hello world"


def test_dispatch_routes_only_registered_sessions() -> None:
    async def go() -> None:
        eng = FakeEngine()
        from app.engines.opencode import _Turn

        turn = _Turn(SID, WS, "auto")
        eng._turns[SID] = turn
        eng._dispatch({"payload": {"type": "session.idle", "properties": {"sessionID": "ses_other"}}})
        eng._dispatch({"payload": {"type": "message.part.updated", "properties": {"part": {"sessionID": SID}}}})
        eng._dispatch({"payload": {"type": "server.connected", "properties": {}}})
        assert eng._stream_ready.is_set()
        types = [turn.queue.get_nowait()["type"] for _ in range(turn.queue.qsize())]
        assert types == ["message.part.updated", "_resync"]

    run(go())


# ----- ground truth --------------------------------------------------------------------
def test_load_history_maps_messages() -> None:
    eng = FakeEngine()
    eng.messages = [
        {"info": {"id": "m1", "role": "user", "time": {"created": 1_700_000_000_000}},
         "parts": [{"type": "text", "text": "hi"}, {"type": "text", "text": "ctx", "synthetic": True}]},
        {"info": {"id": "m2", "role": "assistant", "time": {"created": 1_700_000_001_000, "completed": 1}},
         "parts": [{"type": "step-start"}, {"type": "reasoning", "text": "hmm"},
                   {"type": "tool", "callID": "c1", "tool": "bash",
                    "state": {"status": "error", "input": {"command": "ls"}, "error": "boom"}},
                   {"type": "text", "text": "a"}, {"type": "text", "text": "b"}]},
        {"info": {"id": "m3", "role": "assistant", "time": {"created": 1_700_000_002_000},
                  "error": {"name": "MessageAbortedError", "data": {}}},
         "parts": [{"type": "text", "text": "par"}]},
        {"info": {"id": "m4", "role": "assistant", "time": {"created": 1_700_000_003_000},
                  "error": {"name": "APIError", "data": {"message": "bad key"}}}, "parts": []},
        {"info": {"id": "m5", "role": "assistant", "time": {"created": 1_700_000_004_000}},
         "parts": [{"type": "text", "text": "still going"}]},
    ]
    hist = run(eng.load_history(SID))
    assert hist[0] == {"role": "user", "content": "hi", "reasoning": "", "tool_events": [], "status": "complete",
                       "error": None, "created_at": 1_700_000_000.0}
    assert hist[1]["content"] == "a\n\nb" and hist[1]["reasoning"] == "hmm"
    assert hist[1]["tool_events"] == [{"id": "c1", "name": "bash", "summary": "command: ls", "status": "error", "output": "boom"}]
    assert [m["status"] for m in hist[2:]] == ["cancelled", "error", "streaming"]
    assert hist[3]["error"] == "bad key"
    assert ("GET", f"/session/{SID}/message", {"directory": WS}, None) in eng.calls


def test_list_native_sessions() -> None:
    eng = FakeEngine()
    eng.sessions = [
        {"id": "ses_a", "title": "A", "directory": WS, "time": {"created": 1000, "updated": 5000},
         "model": {"providerID": "p", "id": "m"}, "slug": "x", "projectID": "global"},
        {"id": "ses_b", "title": "B", "directory": WS, "time": {"created": 1000, "updated": 9000}},
        {"id": "ses_child", "parentID": "ses_a", "directory": WS, "time": {"updated": 9999}},
        {"id": "ses_c", "title": "C", "directory": "/other", "time": {"updated": 7000}},
    ]
    out = run(eng.list_native_sessions(WS, limit=10))
    assert [n.provider_session_id for n in out] == ["ses_b", "ses_a"]
    assert out[1].updated_at == 5.0 and out[1].workspace == WS and out[1].extra["model"] == "p/m"
    assert eng.calls[-1] == ("GET", "/experimental/session", {"roots": "true", "limit": 10, "directory": WS}, None)
    everything = run(eng.list_native_sessions(None))
    assert [n.provider_session_id for n in everything] == ["ses_b", "ses_c", "ses_a"]


def test_terminal_command_attaches_to_the_engine_server() -> None:
    eng = OpencodeEngine()
    cmd = eng.terminal_command(session(provider_session_id=SID))
    assert cmd == (f"opencode attach {eng.base_url} --password {eng._password} --dir {WS} --session {SID}")
    assert eng.base_url.startswith("http://127.0.0.1:")
    assert "--session" not in eng.terminal_command(session())


# ----- server lifecycle (fake binary) ---------------------------------------------------
FAKE_SERVER = textwrap.dedent(
    """
    import base64, json, os, sys, time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    PORT = int(sys.argv[sys.argv.index("--port") + 1])
    HOST = sys.argv[sys.argv.index("--hostname") + 1]
    AUTH = "Basic " + base64.b64encode(("opencode:" + os.environ["OPENCODE_SERVER_PASSWORD"]).encode()).decode()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.headers.get("Authorization") != AUTH:
                self.send_response(401); self.end_headers(); return
            if self.path == "/global/health":
                body = json.dumps({"healthy": True}).encode()
                self.send_response(200); self.send_header("content-length", str(len(body))); self.end_headers()
                self.wfile.write(body); return
            if self.path == "/global/event":
                self.send_response(200); self.send_header("content-type", "text/event-stream"); self.end_headers()
                self.wfile.write(b'data: {"payload":{"type":"server.connected","properties":{}}}\\n\\n'); self.wfile.flush()
                while True:
                    time.sleep(0.5)
                    self.wfile.write(b'data: {"payload":{"type":"server.heartbeat","properties":{}}}\\n\\n'); self.wfile.flush()
            self.send_response(404); self.end_headers()

    print(f"opencode server listening on http://{HOST}:{PORT}", flush=True)
    ThreadingHTTPServer((HOST, PORT), H).serve_forever()
    """
)


def test_server_lifecycle_start_restart_shutdown(tmp_path: Path) -> None:
    script = tmp_path / "fake_server.py"
    script.write_text(FAKE_SERVER)
    binary = tmp_path / "opencode"
    binary.write_text(f"#!/bin/sh\nshift\nexec {sys.executable} {script} \"$@\"\n")
    binary.chmod(0o755)

    async def go() -> None:
        eng = OpencodeEngine(binary=str(binary))
        try:
            await eng.start()
            first = eng._proc
            assert first is not None and first.returncode is None
            port = eng._port
            await eng.start()  # idempotent
            assert eng._proc is first
            first.kill()  # server dies -> next start() respawns (same port when free)
            await first.wait()
            await eng.start()
            assert eng._proc is not None and eng._proc is not first and eng._proc.returncode is None
            assert eng._port == port
            second = eng._proc
        finally:
            await eng.shutdown()
        assert eng._proc is None and second.returncode is not None

    run(go(), timeout=30)


# ----- live (real opencode) --------------------------------------------------------------
LIVE_MODEL = os.environ.get("AOD_OPENCODE_TEST_MODEL", "gptoss/gpt-oss-20b")
LIVE_ROOT = Path("/tmp/aod-engine-opencode")


def _live_workspace() -> str:
    ws = LIVE_ROOT / f"live-{uuid.uuid4().hex[:8]}"
    ws.mkdir(parents=True, exist_ok=True)
    return str(ws)


async def _turn(eng: OpencodeEngine, sess: EngineSession, prompt: str, interrupt_after: int = 0) -> list[dict[str, Any]]:
    evs: list[dict[str, Any]] = []

    async def go() -> None:
        async for e in eng.send_turn(sess, prompt):
            evs.append(e)
            if e["type"] == "session_bound":
                sess.provider_session_id = e["provider_session_id"]
            n = sum(1 for x in evs if x["type"] in ("text_delta", "reasoning_delta"))
            if interrupt_after and n == interrupt_after:
                await eng.interrupt(sess)

    await asyncio.wait_for(go(), 180)
    return evs


async def _cleanup(eng: OpencodeEngine, sid: str | None, ws: str) -> None:
    """Delete the throwaway session so live runs don't clutter the user's session list."""
    try:
        if sid:
            await eng._request("DELETE", f"/session/{sid}", params={"directory": ws})
    except Exception:
        pass
    finally:
        await eng.shutdown()


def _text(evs: list[dict[str, Any]]) -> str:
    return "".join(e["text"] for e in evs if e["type"] == "text_delta")


@pytest.mark.live
@pytest.mark.skipif(shutil.which("opencode") is None or shutil.which("tmux") is None, reason="needs opencode + tmux")
def test_live_shared_terminal_roundtrip() -> None:
    """Engine turn with a TUI attached, then a TUI turn seen via history; one session, no fork."""
    ws = _live_workspace()
    tmux_name = f"aod-test-opencode-{uuid.uuid4().hex[:6]}"

    async def go() -> None:
        eng = OpencodeEngine()
        sess = EngineSession(thread_id="live", workspace=ws, model=LIVE_MODEL, permission_mode="auto")
        try:
            await eng.start()
            evs = await _turn(eng, sess, "Reply with exactly: OK")
            assert evs[0]["type"] == "session_bound" and "OK" in _text(evs), evs
            assert not any(e["type"] == "error" for e in evs)

            subprocess.run(["tmux", "new-session", "-d", "-s", tmux_name, "-x", "160", "-y", "45", "-c", ws,
                            eng.terminal_command(sess)], check=True, timeout=10)
            await asyncio.sleep(6)
            pane = subprocess.run(["tmux", "capture-pane", "-p", "-t", tmux_name], capture_output=True, text=True, timeout=10).stdout
            assert "Reply with exactly: OK" in pane, pane

            evs = await _turn(eng, sess, "Reply with exactly: SECOND")
            assert "SECOND" in _text(evs)
            await asyncio.sleep(2)
            pane = subprocess.run(["tmux", "capture-pane", "-p", "-t", tmux_name], capture_output=True, text=True, timeout=10).stdout
            assert "Reply with exactly: SECOND" in pane, pane  # the attached TUI saw the dashboard turn live

            subprocess.run(["tmux", "send-keys", "-t", tmux_name, "-l", "Reply with exactly: FROMTUI"], check=True, timeout=10)
            await asyncio.sleep(0.5)
            subprocess.run(["tmux", "send-keys", "-t", tmux_name, "Enter"], check=True, timeout=10)
            hist: list[dict[str, Any]] = []
            for _ in range(90):
                await asyncio.sleep(1)
                hist = await eng.load_history(sess.provider_session_id)
                if hist and hist[-1]["role"] == "assistant" and hist[-1]["status"] == "complete" and "FROMTUI" in hist[-1]["content"]:
                    break
            assert [m["role"] for m in hist] == ["user", "assistant"] * 3, hist
            assert [m["content"] for m in hist if m["role"] == "user"] == [
                "Reply with exactly: OK", "Reply with exactly: SECOND", "Reply with exactly: FROMTUI"]

            listed = await eng.list_native_sessions(ws)
            assert [n.provider_session_id for n in listed] == [sess.provider_session_id]  # no fork

            evs = await _turn(eng, sess, "Write a 300-word story about a lighthouse.", interrupt_after=3)
            assert evs[-1] == {"type": "cancelled"}, evs[-3:]
        finally:
            subprocess.run(["tmux", "kill-session", "-t", tmux_name], capture_output=True, timeout=10)
            await _cleanup(eng, sess.provider_session_id, ws)

    run(go(), timeout=400)


@pytest.mark.live
@pytest.mark.skipif(shutil.which("opencode") is None, reason="needs opencode")
def test_live_resume_session_created_outside_dashboard() -> None:
    ws = _live_workspace()
    res = subprocess.run(
        ["opencode", "run", "--format", "json", "--dir", ws, "-m", LIVE_MODEL, "Reply with exactly: OUTSIDE"],
        cwd=ws, env={**os.environ, "PWD": ws}, capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL,
    )
    sid = next(json.loads(line)["sessionID"] for line in res.stdout.splitlines() if '"sessionID"' in line)

    async def go() -> None:
        eng = OpencodeEngine()
        try:
            listed = await eng.list_native_sessions(ws)
            assert [n.provider_session_id for n in listed] == [sid]
            assert listed[0].workspace == ws
            hist = await eng.load_history(sid)
            assert [m["role"] for m in hist] == ["user", "assistant"] and "OUTSIDE" in hist[1]["content"]

            sess = EngineSession(thread_id="adopt", workspace=ws, provider_session_id=sid, model=LIVE_MODEL)
            evs = await _turn(eng, sess, "Reply with exactly: RESUMED")
            assert evs[0] == {"type": "session_bound", "provider_session_id": sid}
            assert "RESUMED" in _text(evs)
            hist = await eng.load_history(sid)
            assert len(hist) == 4 and "RESUMED" in hist[-1]["content"]
            assert [n.provider_session_id for n in await eng.list_native_sessions(ws)] == [sid]
        finally:
            await _cleanup(eng, sid, ws)

    run(go(), timeout=300)
