"""Agent-to-agent messaging through the real HTTP surface, the dispatcher (lifespan) and the
single-writer turn path, with the scripted FakeEngine standing in for a harness."""

from __future__ import annotations

import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.routers import agents as agents_router
from app.routers import chat as chat_router
from tests.test_engine_integration import _until, fake_engine  # noqa: F401  (fixture)


@pytest.fixture()
def c(fake_engine):  # noqa: F811
    with TestClient(app) as client:  # runs the lifespan, so the dispatcher is live
        yield client


def _thread(c, tmp_path, accept: bool = True, title: str = "t") -> dict[str, Any]:
    res = c.post(
        "/api/chat/threads",
        json={"harness_id": "claude", "workspace_path": str(tmp_path), "engine": "live", "title": title},
    )
    tid = res.json()["thread"]["id"]
    if not accept:  # the inbox is on by default
        assert c.patch(f"/api/chat/threads/{tid}", json={"accept_agent_messages": False}).json()["thread"][
            "accept_agent_messages"
        ] is False
    return c.get(f"/api/chat/threads/{tid}").json()["thread"]


def _send(c, to: str, body: str, **kw) -> Any:
    return c.post("/api/agents/messages", json={"to_thread_id": to, "body": body, **kw})


def _wait(c, mid: str, secs: float = 10) -> dict[str, Any]:
    return c.get(f"/api/agents/messages/{mid}?wait={secs}").json()["message"]


def test_new_threads_have_inbox_on_by_default(c, tmp_path):
    assert _thread(c, tmp_path)["accept_agent_messages"] is True
    res = c.post(
        "/api/chat/threads",
        json={"harness_id": "claude", "workspace_path": str(tmp_path), "accept_agent_messages": False},
    )
    assert res.json()["thread"]["accept_agent_messages"] is False


def test_target_must_opt_in(c, tmp_path):
    closed = _thread(c, tmp_path, accept=False)
    res = _send(c, closed["id"], "hello")
    assert res.status_code == 403 and "Accept agent messages" in res.json()["detail"]
    assert _send(c, "nope", "hi").status_code == 404


def test_message_is_delivered_as_turn_and_answer_captured(c, fake_engine, tmp_path):
    sender = _thread(c, tmp_path, title="Sender")
    target = _thread(c, tmp_path, title="Target")
    res = _send(c, target["id"], "What is 2+2?", from_thread_id=sender["id"])
    assert res.status_code == 200, res.text
    mid = res.json()["message"]["id"]

    msg = _wait(c, mid)
    assert msg["status"] == "answered", msg
    assert msg["reply_text"] == "Hello from the live engine"
    prompt = fake_engine.prompts[-1][1]
    assert prompt.startswith(f'<agent_message id="{mid}" from="claude · Sender" from_thread="{sender["id"]}"')
    assert "What is 2+2?" in prompt and "not from your user" in prompt
    stored = c.get(f"/api/chat/threads/{target['id']}").json()["thread"]
    assert stored["messages"][-2]["content"].startswith("<agent_message")  # visible in the UI thread
    assert "reclaim_from_terminal" in fake_engine.calls  # same single-writer check as the web UI


def test_busy_target_is_never_interrupted(c, fake_engine, tmp_path):
    target = _thread(c, tmp_path)
    with c.websocket_connect(f"/ws/chat/{target['id']}") as ws:
        ws.receive_json()
        ws.send_json({"type": "send", "prompt": "SLOW job"})
        _until(ws, "text_delta")
        res = _send(c, target["id"], "ping")
        assert res.json()["queued_behind_running_turn"] is True
        mid = res.json()["message"]["id"]
        time.sleep(2.5)  # several dispatcher passes
        assert c.get(f"/api/agents/messages/{mid}").json()["message"]["status"] == "queued"
        assert sum("ping" in p for _, p in fake_engine.prompts) == 0
        fake_engine.histories.setdefault("fake-sess-1", [])  # a cancelled fake turn records nothing
        ws.send_json({"type": "cancel"})  # the user's own turn ends ...
        _until(ws, "turn_completed")
    final = _wait(c, mid)
    assert final["status"] == "answered", (final["error"], final["reply_text"])  # ... then the message goes in


def test_auto_reply_comes_back_once_with_hop(c, fake_engine, tmp_path):
    sender = _thread(c, tmp_path, accept=False, title="Asker")  # replies it asked for get through anyway
    target = _thread(c, tmp_path, title="Helper")
    mid = _send(c, target["id"], "review this", from_thread_id=sender["id"], auto_reply=True).json()["message"]["id"]
    assert _wait(c, mid)["status"] == "answered"
    deadline = time.time() + 10
    reply = None
    while time.time() < deadline:
        msgs = c.get(f"/api/agents/messages?thread_id={sender['id']}").json()["messages"]
        reply = next((m for m in msgs if m.get("in_reply_to") == mid), None)
        if reply and reply["status"] == "answered":
            break
        time.sleep(0.2)
    assert reply and reply["status"] == "answered" and reply["hop"] == 2
    assert reply["to_thread_id"] == sender["id"] and reply["from_thread_id"] == target["id"]
    assert any(p.startswith("<agent_reply") and f'in_reply_to="{mid}"' in p for _, p in fake_engine.prompts)
    time.sleep(1)
    # the reply is not itself auto-replied: no ping-pong
    assert len(c.get(f"/api/agents/messages?thread_id={target['id']}").json()["messages"]) == 2


def test_no_hop_limit_by_default(c, tmp_path):
    a = _thread(c, tmp_path)
    b = _thread(c, tmp_path)
    agents_router._turn_trigger[a["id"]] = {"id": "am-x", "hop": 50}
    try:
        assert _send(c, b["id"], "keep going", from_thread_id=a["id"]).status_code == 200
    finally:
        agents_router._turn_trigger.pop(a["id"], None)


def test_hop_limit_self_message_and_auto_reply_needs_sender(c, tmp_path, monkeypatch):
    monkeypatch.setattr(agents_router, "MAX_HOPS", 4)
    a = _thread(c, tmp_path)
    b = _thread(c, tmp_path)
    assert _send(c, a["id"], "me", from_thread_id=a["id"]).status_code == 400
    assert _send(c, a["id"], "x", auto_reply=True).status_code == 400
    agents_router._turn_trigger[a["id"]] = {"id": "am-x", "hop": agents_router.MAX_HOPS}
    try:
        res = _send(c, b["id"], "keep going", from_thread_id=a["id"])
        assert res.status_code == 429 and "Hop limit" in res.json()["detail"]
    finally:
        agents_router._turn_trigger.pop(a["id"], None)


def test_sender_rate_limit(c, tmp_path, monkeypatch):
    monkeypatch.setattr(agents_router, "SENDER_LIMIT", (2, 600.0))
    a = _thread(c, tmp_path)
    b = _thread(c, tmp_path)
    for _ in range(2):
        assert _send(c, b["id"], "q", from_thread_id=a["id"]).status_code == 200
    assert _send(c, b["id"], "q", from_thread_id=a["id"]).status_code == 429


def test_sender_detected_from_running_turn(c, tmp_path, monkeypatch):
    a = _thread(c, tmp_path)
    b = _thread(c, tmp_path)
    monkeypatch.setitem(chat_router._active_runs, a["id"], object())  # a is mid-turn (running our CLI)
    data = c.post("/api/agents/whoami", json={"to_thread_id": "", "body": "", "from_harness": "claude"}).json()
    assert data["thread"]["thread_id"] == a["id"]
    monkeypatch.setitem(chat_router._active_runs, b["id"], object())  # ambiguous -> not guessed
    data = c.post("/api/agents/whoami", json={"to_thread_id": "", "body": "", "from_harness": "claude"}).json()
    assert data["thread"] is None


def test_list_agents_and_cancel(c, tmp_path):
    a = _thread(c, tmp_path, title="Open")
    _thread(c, tmp_path, accept=False, title="Closed")
    ids = [r["thread_id"] for r in c.get("/api/agents?accepting_only=true").json()["agents"]]
    assert a["id"] in ids and all(r["accept_agent_messages"] for r in c.get("/api/agents?accepting_only=true").json()["agents"])
    with c.websocket_connect(f"/ws/chat/{a['id']}") as ws:
        ws.receive_json()
        ws.send_json({"type": "send", "prompt": "SLOW"})
        _until(ws, "text_delta")
        mid = _send(c, a["id"], "later").json()["message"]["id"]
        assert c.post(f"/api/agents/messages/{mid}/cancel").json()["message"]["status"] == "rejected"
        ws.send_json({"type": "cancel"})
        _until(ws, "turn_completed")


def test_sender_detected_from_native_session_id(c, tmp_path):
    a = _thread(c, tmp_path)
    from app.services.chat_store import chat_store

    chat_store.update_thread(a["id"], provider_session_id="native-abc")
    data = c.post(
        "/api/agents/whoami",
        json={"to_thread_id": "", "body": "", "from_harness": "claude", "from_session_id": "native-abc"},
    ).json()
    assert data["thread"]["thread_id"] == a["id"]


def test_message_sent_mid_turn_waits_for_engines_that_cannot_queue(c, fake_engine, tmp_path):
    """No taking turns, and no refusal: a message sent while a turn runs is accepted at once
    and, for an engine without its own queue, sent when the current turn ends. Stop ends only
    the current turn."""
    t = _thread(c, tmp_path, accept=False)
    with c.websocket_connect(f"/ws/chat/{t['id']}") as ws:
        ws.receive_json()
        ws.send_json({"type": "send", "prompt": "SLOW job"})
        first = _until(ws, "turn_started")[-1]["assistant_message"]["id"]
        _until(ws, "text_delta")[-1]
        ws.send_json({"type": "send", "prompt": "follow-up question"})
        second = _until(ws, "turn_started")[-1]["assistant_message"]["id"]
        queued = _until(ws, "queued")[-1]
        assert queued["message_id"] == second
        assert sum("follow-up" in p for _, p in fake_engine.prompts) == 0  # held, not sent mid-turn
        snap = c.get(f"/api/chat/threads/{t['id']}").json()["thread"]
        assert snap["status"] == "running"
        assert [m.get("queued") for m in snap["messages"] if m["id"] in (first, second)] == [False, True]
        fake_engine.histories.setdefault("fake-sess-1", [])
        ws.send_json({"type": "cancel"})  # Stop: only the current turn
        done = _until(ws, "turn_completed")[-1]
        assert done["message_id"] == first and done["status"] == "cancelled"
        assert done["thread"]["status"] == "running"  # the follow-up is still to come
        assert _until(ws, "dequeued")[-1]["message_id"] == second
        done2 = _until(ws, "turn_completed")[-1]
        assert done2["message_id"] == second and done2["status"] == "complete"
        assert done2["thread"]["status"] == "idle"
    msgs = c.get(f"/api/chat/threads/{t['id']}").json()["thread"]["messages"]
    assert [m["role"] for m in msgs][-4:] == ["user", "assistant", "user", "assistant"]
    assert msgs[-1]["content"] == "Hello from the live engine"
    assert fake_engine.prompts[-1][1] == "follow-up question"


def test_spawn_agent_requires_iam_permission_and_never_escalates(c, fake_engine, tmp_path):
    # 1. Default thread has can_spawn_agents=False -> 403
    caller = _thread(c, tmp_path)
    assert caller.get("can_spawn_agents") is False
    denied = c.post(
        "/api/agents/spawn",
        json={"harness_id": "claude", "from_thread_id": caller["id"]},
    )
    assert denied.status_code == 403
    assert "can_spawn_agents" in denied.json()["detail"]

    # 2. Unidentified caller -> 403
    anon = c.post("/api/agents/spawn", json={"harness_id": "claude"})
    assert anon.status_code == 403

    # 3. Grant IAM permission via PATCH -> spawn succeeds, child stays unprivileged
    patched = c.patch(f"/api/chat/threads/{caller['id']}", json={"can_spawn_agents": True}).json()["thread"]
    assert patched["can_spawn_agents"] is True

    res = c.post(
        "/api/agents/spawn",
        json={
            "harness_id": "claude",
            "title": "Worker",
            "from_thread_id": caller["id"],
            "initial_prompt": "run check",
        },
    )
    assert res.status_code == 200, res.text
    data = res.json()
    child = data["thread"]
    assert child["harness_id"] == "claude"
    assert child["title"] == "Worker"
    assert child["accept_agent_messages"] is True
    assert child["can_spawn_agents"] is False  # no privilege escalation
    assert data["message"]["to_thread_id"] == child["thread_id"]

    # 4. Child cannot spawn another agent
    child_denied = c.post(
        "/api/agents/spawn",
        json={"harness_id": "claude", "from_thread_id": child["thread_id"]},
    )
    assert child_denied.status_code == 403
