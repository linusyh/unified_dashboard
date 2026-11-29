"""Integration of live SessionEngines with the chat router, driven through the real HTTP and
WebSocket surface with a scripted fake engine. Per-harness engines have their own tests;
these pin down the router contract every engine relies on."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import engines as engines_mod
from app.engines import EngineCapabilities, EngineSession, NativeSession, SessionEngine
from app.main import app
from app.routers import chat as chat_router
from app.services.chat_store import chat_store

client = TestClient(app)

OUTSIDE_SID = "outside-session-1"


class FakeEngine(SessionEngine):
    harness_id = "claude"

    def __init__(self, shared_terminal: bool = False) -> None:
        self.capabilities = EngineCapabilities(
            shared_terminal=shared_terminal, permission_prompts=True, token_streaming=True, list_sessions=True
        )
        self.histories: dict[str, list[dict[str, Any]]] = {
            OUTSIDE_SID: [
                _msg("user", "Started this in a terminal last week"),
                _msg("assistant", "Sure, here is the plan."),
            ]
        }
        self.prompts: list[tuple[str | None, str]] = []
        self.calls: list[str] = []
        self.reclaim_error: str | None = None
        self._answers: dict[str, asyncio.Future] = {}
        self._interrupt: asyncio.Event | None = None

    async def send_turn(self, session: EngineSession, prompt: str) -> AsyncIterator[dict[str, Any]]:
        self.calls.append("send_turn")
        self.prompts.append((session.provider_session_id, prompt))
        sid = session.provider_session_id or "fake-sess-1"
        if session.provider_session_id is None:
            yield {"type": "session_bound", "provider_session_id": sid}
        self._interrupt = asyncio.Event()
        if "PERMISSION" in prompt:
            fut: asyncio.Future = asyncio.get_running_loop().create_future()
            self._answers["perm-1"] = fut
            yield {
                "type": "permission_request",
                "request_id": "perm-1",
                "tool": "Bash",
                "summary": "rm -rf build/",
                "options": ["allow_once", "allow_always", "deny"],
            }
            decision = await asyncio.wait_for(fut, timeout=10)
            yield {"type": "permission_resolved", "request_id": "perm-1", "decision": decision}
            yield {"type": "text_delta", "text": f"decision={decision}"}
        elif "SLOW" in prompt:
            yield {"type": "text_delta", "text": "working..."}
            await asyncio.wait_for(self._interrupt.wait(), timeout=10)
            yield {"type": "cancelled"}
            return
        else:
            yield {"type": "text_delta", "text": "Hello "}
            yield {"type": "text_delta", "text": "from the live engine"}
        yield {"type": "usage", "cost_usd": 0.0, "input_tokens": 3, "output_tokens": 4}
        hist = self.histories.setdefault(sid, [])
        hist.append(_msg("user", prompt))
        hist.append(_msg("assistant", "(engine-recorded reply)"))

    async def interrupt(self, session: EngineSession) -> None:
        self.calls.append("interrupt")
        if self._interrupt is not None:
            self._interrupt.set()

    async def respond_permission(self, session: EngineSession, request_id: str, decision: str) -> None:
        self.calls.append(f"permission:{request_id}:{decision}")
        self._answers[request_id].set_result(decision)

    async def load_history(self, provider_session_id: str) -> list[dict[str, Any]]:
        self.calls.append("load_history")
        if provider_session_id not in self.histories:
            raise KeyError(provider_session_id)
        return [dict(m) for m in self.histories[provider_session_id]]

    async def list_native_sessions(self, workspace: str | None = None, limit: int = 50) -> list[NativeSession]:
        return [
            NativeSession(
                harness_id="claude",
                provider_session_id=sid,
                title=f"session {sid}",
                workspace="/tmp",
                updated_at=time.time(),
                message_count=len(h),
            )
            for sid, h in self.histories.items()
        ][:limit]

    def terminal_command(self, session: EngineSession) -> str:
        return f"fake-cli attach {session.provider_session_id}"

    async def release_for_terminal(self, session: EngineSession) -> None:
        self.calls.append("release_for_terminal")

    async def reclaim_from_terminal(self, session: EngineSession) -> None:
        self.calls.append("reclaim_from_terminal")
        if self.reclaim_error:
            raise RuntimeError(self.reclaim_error)


def _msg(role: str, content: str) -> dict[str, Any]:
    return {
        "role": role,
        "content": content,
        "reasoning": "",
        "tool_events": [],
        "status": "complete",
        "error": None,
        "created_at": time.time(),
    }


@pytest.fixture()
def fake_engine(monkeypatch, tmp_path):
    engine = FakeEngine()
    monkeypatch.setitem(engines_mod._instances, "claude", engine)

    async def fake_tmux(name, cwd=None, command=None, send_if_idle_shell=False, harness=None, thread_id=None):
        engine.calls.append(f"tmux:{name}:{command}")
        assert harness == "claude" and thread_id  # new sessions get the rename-proof tags
        return {"name": name, "current_command": "zsh"}

    async def no_session(_thread):
        return None

    monkeypatch.setattr(chat_router, "ensure_tmux_session", fake_tmux)
    monkeypatch.setattr(chat_router, "_terminal_session_exists", _async_false)
    monkeypatch.setattr(chat_router, "_thread_tmux_session_name", no_session)
    yield engine


async def _async_false(_thread) -> bool:
    return False


def _live_thread(tmp_path, **kw) -> dict[str, Any]:
    res = client.post(
        "/api/chat/threads",
        json={"harness_id": "claude", "workspace_path": str(tmp_path), "engine": "live", **kw},
    )
    assert res.status_code == 200, res.text
    thread = res.json()["thread"]
    assert thread["engine"] == "live"
    return thread


def _until(ws, etype: str, limit: int = 50) -> list[dict[str, Any]]:
    seen = []
    for _ in range(limit):
        evt = ws.receive_json()
        seen.append(evt)
        if evt["type"] == etype:
            return seen
    raise AssertionError(f"never saw {etype}: {[e['type'] for e in seen]}")


def test_live_turn_streams_through_engine_and_persists(fake_engine, tmp_path):
    thread = _live_thread(tmp_path)
    with client.websocket_connect(f"/ws/chat/{thread['id']}") as ws:
        assert ws.receive_json()["type"] == "sync"
        ws.send_json({"type": "send", "prompt": "hi"})
        events = _until(ws, "turn_completed")
    types = [e["type"] for e in events]
    assert types[0] == "turn_started" and "session_bound" in types
    assert events[-1]["status"] == "complete"
    assert "reclaim_from_terminal" in fake_engine.calls  # single-writer check before every turn
    stored = client.get(f"/api/chat/threads/{thread['id']}").json()["thread"]
    assert stored["provider_session_id"] == "fake-sess-1"
    assert stored["messages"][-1]["content"] == "Hello from the live engine"
    assert stored["output_tokens"] == 4

    # Second turn resumes the bound session rather than starting a new one.
    with client.websocket_connect(f"/ws/chat/{thread['id']}") as ws:
        ws.receive_json()
        ws.send_json({"type": "send", "prompt": "again"})
        _until(ws, "turn_completed")
    assert fake_engine.prompts[-1][0] == "fake-sess-1"


def test_permission_prompt_round_trip_and_reconnect_snapshot(fake_engine, tmp_path):
    thread = _live_thread(tmp_path)
    url = f"/ws/chat/{thread['id']}"
    with client.websocket_connect(url) as ws:
        ws.receive_json()
        ws.send_json({"type": "send", "prompt": "PERMISSION please"})
        req = _until(ws, "permission_request")[-1]
        assert req["request_id"] == "perm-1" and req["tool"] == "Bash"

        # A client that (re)connects mid-prompt sees the pending request in its snapshot.
        with client.websocket_connect(url) as late:
            snap = late.receive_json()
            assert snap["type"] == "sync"
            assert [p["request_id"] for p in snap["thread"]["pending_permissions"]] == ["perm-1"]

        ws.send_json({"type": "permission", "request_id": "nope", "decision": "allow_once"})
        assert "Unknown" in _until(ws, "error")[-1]["message"]
        ws.send_json({"type": "permission", "request_id": "perm-1", "decision": "allow_always"})
        events = _until(ws, "turn_completed")
    assert any(e["type"] == "permission_resolved" and e["decision"] == "allow_always" for e in events)
    assert "permission:perm-1:allow_always" in fake_engine.calls
    stored = client.get(f"/api/chat/threads/{thread['id']}").json()["thread"]
    assert stored["messages"][-1]["content"] == "decision=allow_always"
    record = next(t for t in stored["messages"][-1]["tool_events"] if t["id"] == "permission-perm-1")
    assert record["output"] == "allow_always" and record["summary"] == "rm -rf build/"
    assert "pending_permissions" not in stored  # nothing pending once idle


def test_cancel_goes_to_engine_interrupt(fake_engine, tmp_path):
    thread = _live_thread(tmp_path)
    with client.websocket_connect(f"/ws/chat/{thread['id']}") as ws:
        ws.receive_json()
        ws.send_json({"type": "send", "prompt": "SLOW job"})
        _until(ws, "text_delta")
        ws.send_json({"type": "cancel"})
        done = _until(ws, "turn_completed")[-1]
    assert done["status"] == "cancelled"
    assert "interrupt" in fake_engine.calls


def test_owned_engine_terminal_handoff(fake_engine, tmp_path):
    thread = _live_thread(tmp_path)
    url = f"/ws/chat/{thread['id']}"
    with client.websocket_connect(url) as ws:
        ws.receive_json()
        ws.send_json({"type": "send", "prompt": "SLOW job"})
        _until(ws, "text_delta")
        # Owned writer: no terminal while the dashboard still writes.
        busy = client.post(f"/api/chat/threads/{thread['id']}/terminal")
        assert busy.status_code == 409
        ws.send_json({"type": "cancel"})
        _until(ws, "turn_completed")

    res = client.post(f"/api/chat/threads/{thread['id']}/terminal")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["shared_terminal"] is False
    assert body["command"] == "fake-cli attach fake-sess-1"
    assert fake_engine.calls.index("release_for_terminal") < next(
        i for i, c in enumerate(fake_engine.calls) if c.startswith("tmux:claude-")
    )


def test_shared_engine_terminal_attach_allowed_mid_turn(fake_engine, tmp_path):
    fake_engine.capabilities.shared_terminal = True
    thread = _live_thread(tmp_path)
    with client.websocket_connect(f"/ws/chat/{thread['id']}") as ws:
        ws.receive_json()
        ws.send_json({"type": "send", "prompt": "SLOW job"})
        _until(ws, "text_delta")
        res = client.post(f"/api/chat/threads/{thread['id']}/terminal")
        assert res.status_code == 200 and res.json()["shared_terminal"] is True
        ws.send_json({"type": "cancel"})
        _until(ws, "turn_completed")


def test_reclaim_refusal_blocks_the_turn(fake_engine, tmp_path):
    thread = _live_thread(tmp_path)
    fake_engine.reclaim_error = "claude --resume is still open in pid 4242 (not managed); close it first"
    with client.websocket_connect(f"/ws/chat/{thread['id']}") as ws:
        ws.receive_json()
        ws.send_json({"type": "send", "prompt": "hi"})
        err = _until(ws, "error")[-1]
    assert "pid 4242" in err["message"]
    assert "send_turn" not in fake_engine.calls  # never became a second writer
    stored = client.get(f"/api/chat/threads/{thread['id']}").json()["thread"]
    assert stored["status"] == "idle" and stored["messages"] == []


def test_list_and_adopt_outside_session(fake_engine, tmp_path):
    listed = client.get("/api/chat/native-sessions", params={"harness_id": "claude"}).json()
    outside = next(s for s in listed["sessions"] if s["provider_session_id"] == OUTSIDE_SID)
    assert outside["thread_id"] is None

    res = client.post(
        "/api/chat/threads/adopt",
        json={"harness_id": "claude", "provider_session_id": OUTSIDE_SID, "workspace_path": str(tmp_path)},
    )
    assert res.status_code == 200, res.text
    adopted = res.json()
    assert adopted["adopted"] is True
    thread = adopted["thread"]
    assert thread["engine"] == "live" and thread["provider_session_id"] == OUTSIDE_SID
    assert [m["content"] for m in thread["messages"]] == [
        "Started this in a terminal last week",
        "Sure, here is the plan.",
    ]
    assert thread["title"] == "Started this in a terminal last week"

    again = client.post("/api/chat/threads/adopt", json={"harness_id": "claude", "provider_session_id": OUTSIDE_SID})
    assert again.json()["adopted"] is False and again.json()["thread"]["id"] == thread["id"]
    relisted = client.get("/api/chat/native-sessions", params={"harness_id": "claude"}).json()
    assert next(s for s in relisted["sessions"] if s["provider_session_id"] == OUTSIDE_SID)["thread_id"] == thread["id"]

    # Continuing the adopted session resumes it (no new session id).
    with client.websocket_connect(f"/ws/chat/{thread['id']}") as ws:
        ws.receive_json()
        ws.send_json({"type": "send", "prompt": "continue"})
        _until(ws, "turn_completed")
    assert fake_engine.prompts[-1] == (OUTSIDE_SID, "continue")

    missing = client.post("/api/chat/threads/adopt", json={"harness_id": "claude", "provider_session_id": "nope"})
    assert missing.status_code == 404


def test_engine_switch_rules(fake_engine, tmp_path):
    # Legacy is deprecated: no new legacy threads; existing ones can move to live, not back.
    assert client.post(
        "/api/chat/threads", json={"harness_id": "claude", "workspace_path": str(tmp_path), "engine": "legacy"}
    ).status_code == 400
    new = client.post("/api/chat/threads", json={"harness_id": "claude", "workspace_path": str(tmp_path)}).json()
    assert new["thread"]["engine"] == "live"
    legacy = chat_store.create_thread("claude", workspace_path=str(tmp_path), engine="legacy")
    assert client.patch(f"/api/chat/threads/{legacy['id']}", json={"engine": "bogus"}).status_code == 400
    switched = client.patch(f"/api/chat/threads/{legacy['id']}", json={"engine": "live"}).json()["thread"]
    assert switched["engine"] == "live"
    assert client.patch(f"/api/chat/threads/{legacy['id']}", json={"engine": "legacy"}).status_code == 400
    fork = client.post(f"/api/chat/threads/{legacy['id']}/fork", json={}).json()["thread"]
    assert fork["engine"] == "live"
    assert chat_store.get_thread(fork["id"])["engine"] == "live"


def test_engines_endpoint_reports_capabilities(fake_engine):
    engines = client.get("/api/chat/engines").json()["engines"]
    assert engines["claude"] == {
        "shared_terminal": False,
        "permission_prompts": True,
        "token_streaming": True,
        "list_sessions": True,
        "hosted_tmux": False,
    }
