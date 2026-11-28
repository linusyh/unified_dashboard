from __future__ import annotations

import json

from fastapi.testclient import TestClient

from app.main import app
from app.routers import chat as chat_router
from app.routers import comments as comments_router
from app.services.chat_store import ChatStore
from app.services.comments_svc import CommentsService


client = TestClient(app)


def test_health_endpoint():
    resp = client.get("/api/health", headers={"Tailscale-User-Login": "user@tailnet.ts.net"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["phase"] == 2
    assert data["tailscale_user"] == "user@tailnet.ts.net"


def test_system_snapshot_and_tailscale():
    snap = client.get("/api/system/snapshot")
    assert snap.status_code == 200
    body = snap.json()
    assert "host" in body and "cpu" in body and "memory" in body
    assert body["cpu"]["logical_cores"] >= 1
    assert body["memory"]["total_bytes"] > 0

    ts = client.get("/api/system/tailscale")
    assert ts.status_code == 200
    assert "installed" in ts.json()


def test_docker_graceful_response():
    resp = client.get("/api/docker/containers")
    assert resp.status_code == 200
    body = resp.json()
    assert "available" in body
    assert isinstance(body["containers"], list)

    imgs = client.get("/api/docker/images")
    assert imgs.status_code == 200
    assert isinstance(imgs.json()["images"], list)

    vols = client.get("/api/docker/volumes")
    assert vols.status_code == 200
    assert isinstance(vols.json()["volumes"], list)


def test_harnesses_registry():
    resp = client.get("/api/harnesses")
    assert resp.status_code == 200
    harnesses = resp.json()["harnesses"]
    ids = {h["id"] for h in harnesses}
    assert {"antigravity", "claude", "codex", "opencode"} <= ids


def test_terminal_session_validation_and_lifecycle():
    bad = client.post("/api/terminal/sessions", json={"name": "bad;rm -rf /"})
    assert bad.status_code == 400

    session_name = "aod-pytest-smoke"
    created = client.post("/api/terminal/sessions", json={"name": session_name})
    assert created.status_code == 200
    assert created.json()["session"]["name"] == session_name

    listed = client.get("/api/terminal/sessions")
    assert listed.status_code == 200
    assert any(s["name"] == session_name for s in listed.json()["sessions"])

    renamed_name = "aod-pytest-renamed"
    renamed = client.patch(f"/api/terminal/sessions/{session_name}", json={"new_name": renamed_name})
    assert renamed.status_code == 200
    assert renamed.json()["session"]["name"] == renamed_name

    deleted = client.delete(f"/api/terminal/sessions/{renamed_name}")
    assert deleted.status_code == 200
    assert deleted.json()["ok"] is True


def test_spa_and_websocket_telemetry():
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Agent Ops Dashboard" in resp.text

    with client.websocket_connect("/ws/system") as ws:
        frame = ws.receive_json()
        assert "cpu" in frame and "memory" in frame


def test_unified_chat_crud_streaming_and_terminal_handoff(tmp_path, monkeypatch):
    test_store = ChatStore(db_path=tmp_path / "test_chat.db")
    monkeypatch.setattr(chat_router, "chat_store", test_store)

    async def fake_stream(harness_id, prompt, workspace, provider_session_id, model, handle):
        yield {"type": "session_bound", "provider_session_id": "sess-xyz-123"}
        yield {"type": "reasoning_delta", "text": "Checking files..."}
        yield {"type": "tool_use", "id": "t1", "name": "Shell", "summary": "ls -la", "status": "running"}
        yield {"type": "tool_result", "id": "t1", "is_error": False, "output": "README.md"}
        yield {"type": "text_delta", "text": f"Echo from {harness_id}: {prompt}"}
        yield {"type": "usage", "cost_usd": 0.01, "input_tokens": 120, "output_tokens": 45}

    monkeypatch.setattr(chat_router, "stream_harness_turn", fake_stream)

    # Create thread
    create = client.post(
        "/api/chat/threads",
        json={"harness_id": "claude", "workspace_path": str(tmp_path)},
    )
    assert create.status_code == 200
    thread_id = create.json()["thread"]["id"]

    # Stream turn over WebSocket
    events = []
    with client.websocket_connect(f"/ws/chat/{thread_id}") as ws:
        ws.send_text(json.dumps({"type": "send", "prompt": "List project files"}))
        while True:
            evt = ws.receive_json()
            events.append(evt)
            if evt["type"] == "turn_completed":
                break

    types = [e["type"] for e in events]
    assert "turn_started" in types
    assert "session_bound" in types
    assert "tool_use" in types
    assert "tool_result" in types
    assert "text_delta" in types
    assert "turn_completed" in types

    # Verify persistence, auto-title, bound session, and token/cost accounting
    fetched = client.get(f"/api/chat/threads/{thread_id}")
    assert fetched.status_code == 200
    thread = fetched.json()["thread"]
    assert thread["title"] == "List project files"
    assert thread["provider_session_id"] == "sess-xyz-123"
    assert thread["input_tokens"] == 120
    assert thread["output_tokens"] == 45
    assert len(thread["messages"]) == 2
    assert thread["messages"][1]["content"] == "Echo from claude: List project files"
    assert thread["messages"][1]["tool_events"][0]["status"] == "done"

    # Verify 1-click terminal fallback command builds resume session
    term = client.post(f"/api/chat/threads/{thread_id}/terminal")
    assert term.status_code == 200
    term_body = term.json()
    assert term_body["command"] == "claude --resume sess-xyz-123"
    client.delete(f"/api/terminal/sessions/{term_body['session']['name']}")

    # Delete thread
    deleted = client.delete(f"/api/chat/threads/{thread_id}")
    assert deleted.status_code == 200
    assert client.get(f"/api/chat/threads/{thread_id}").status_code == 404

    # Verify Antigravity also supports CLI terminal resume fallback (`agy --resume`)
    agy_thread = client.post(
        "/api/chat/threads",
        json={"harness_id": "antigravity", "workspace_path": str(tmp_path)},
    ).json()["thread"]
    test_store.update_thread(agy_thread["id"], provider_session_id="conv-abc-123")
    agy_term = client.post(f"/api/chat/threads/{agy_thread['id']}/terminal")
    assert agy_term.status_code == 200
    assert agy_term.json()["command"] == "agy --resume conv-abc-123"
    client.delete(f"/api/terminal/sessions/{agy_term.json()['session']['name']}")
    client.delete(f"/api/chat/threads/{agy_thread['id']}")

    # Verify OpenCode also supports CLI terminal resume fallback (`opencode -s`)
    oc_thread = client.post(
        "/api/chat/threads",
        json={"harness_id": "opencode", "workspace_path": str(tmp_path)},
    ).json()["thread"]
    test_store.update_thread(oc_thread["id"], provider_session_id="ses_test123")
    oc_term = client.post(f"/api/chat/threads/{oc_thread['id']}/terminal")
    assert oc_term.status_code == 200
    assert oc_term.json()["command"] == "opencode -s ses_test123"
    client.delete(f"/api/terminal/sessions/{oc_term.json()['session']['name']}")
    client.delete(f"/api/chat/threads/{oc_thread['id']}")


def test_ui_comments_file_sets_and_threaded_replies(tmp_path, monkeypatch):
    svc = CommentsService(base_dir=tmp_path / ".comments")
    monkeypatch.setattr(comments_router, "comments_service", svc)

    # Default set auto-created
    listed = client.get("/api/comments/sets")
    assert listed.status_code == 200
    assert listed.json()["active_set"] == "default"

    # Reject unsafe set names
    assert client.post("/api/comments/sets", json={"name": "../evil"}).status_code == 400

    # Create and activate a second comment set file
    created_set = client.post(
        "/api/comments/sets",
        json={"name": "phase2-review", "description": "Chat UI polish", "activate": True},
    )
    assert created_set.status_code == 200
    assert (tmp_path / ".comments" / "phase2-review.json").is_file()

    # Add a DOM-anchored comment
    added = client.post(
        "/api/comments/sets/phase2-review/items",
        json={
            "tab": "chat",
            "selector": "main > div > button",
            "element_tag": "button",
            "element_label": "Drop to Terminal",
            "element_text": "Drop to Terminal",
            "rect": {"x": 100, "y": 50, "width": 120, "height": 32},
            "body": "Make this button more visible on mobile.",
            "author": "You",
        },
    )
    assert added.status_code == 200
    cid = added.json()["comment"]["id"]

    # Agent replies as Gemini 4 Neon Agent <Name>
    reply = client.post(
        f"/api/comments/sets/phase2-review/items/{cid}/replies",
        json={
            "body": "Agreed — I'll expose the label on compact viewports.",
            "author": "Gemini 4 Neon Agent (Antigravity)",
            "author_type": "agent",
        },
    )
    assert reply.status_code == 200
    assert reply.json()["reply"]["author"] == "Gemini 4 Neon Agent (Antigravity)"
    assert reply.json()["reply"]["author_type"] == "agent"

    # Resolve comment & verify active set file reflects it
    patched = client.patch(
        f"/api/comments/sets/phase2-review/items/{cid}",
        json={"status": "resolved"},
    )
    assert patched.status_code == 200
    active = client.get("/api/comments/active").json()
    assert active["name"] == "phase2-review"
    assert active["comments"][0]["status"] == "resolved"
    assert len(active["comments"][0]["replies"]) == 1

    # Switch back to default set
    sw = client.post("/api/comments/sets/default/activate")
    assert sw.status_code == 200
    assert sw.json()["active_set"] == "default"

