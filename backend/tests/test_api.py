from __future__ import annotations

import json

from fastapi.testclient import TestClient

from app.main import app
from app import mcp_server
from app.routers import brain as brain_router
from app.routers import chat as chat_router
from app.routers import comments as comments_router
from app.services.brain_svc import BrainService
from app.services.chat_store import ChatStore
from app.services.comments_svc import CommentsService


client = TestClient(app)


def test_health_endpoint():
    resp = client.get("/api/health", headers={"Tailscale-User-Login": "user@tailnet.ts.net"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["phase"] == 3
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
    assert {"antigravity", "claude", "codex", "opencode", "hermes"} <= ids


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

    captured = client.get(f"/api/terminal/sessions/{session_name}/capture", params={"lines": 100})
    assert captured.status_code == 200
    assert captured.json()["session"] == session_name
    assert isinstance(captured.json()["text"], str)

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

    async def fake_stream(
        harness_id,
        prompt,
        workspace,
        provider_session_id,
        model,
        handle,
        permission_mode="auto",
        effort=None,
    ):
        yield {"type": "session_bound", "provider_session_id": "sess-xyz-123"}
        yield {"type": "reasoning_delta", "text": "Checking files..."}
        yield {"type": "tool_use", "id": "t1", "name": "Shell", "summary": "ls -la", "status": "running"}
        yield {"type": "tool_result", "id": "t1", "is_error": False, "output": "README.md"}
        yield {"type": "text_delta", "text": f"Echo from {harness_id}: {prompt}"}
        yield {"type": "usage", "cost_usd": 0.01, "input_tokens": 120, "output_tokens": 45}

    monkeypatch.setattr(chat_router, "stream_harness_turn", fake_stream)

    # New threads can't use the deprecated legacy engine...
    refused = client.post(
        "/api/chat/threads",
        json={"harness_id": "claude", "workspace_path": str(tmp_path), "engine": "legacy"},
    )
    assert refused.status_code == 400 and "deprecated" in refused.json()["detail"]
    # ...but existing legacy threads keep working (and can't be switched back to legacy once live).
    thread_id = test_store.create_thread("claude", workspace_path=str(tmp_path), engine="legacy")["id"]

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

    # Verify rename, archive/unarchive, and model/effort/permission patching + /api/chat/models
    patched = client.patch(
        f"/api/chat/threads/{thread_id}",
        json={"title": "Renamed Project Chat", "model": "opus", "effort": "high", "archived": True},
    )
    assert patched.status_code == 200
    pt = patched.json()["thread"]
    assert pt["title"] == "Renamed Project Chat"
    assert pt["model"] == "opus"
    assert pt["effort"] == "high"
    assert pt["archived"] is True

    active_only = client.get("/api/chat/threads", params={"include_archived": "false"}).json()["threads"]
    assert all(t["id"] != thread_id for t in active_only)
    all_threads = client.get("/api/chat/threads", params={"include_archived": "true"}).json()["threads"]
    assert any(t["id"] == thread_id and t["archived"] is True for t in all_threads)

    models_resp = client.get("/api/chat/models")
    assert models_resp.status_code == 200
    assert "models" in models_resp.json() and "efforts" in models_resp.json()

    # Verify 1-click terminal fallback command builds resume session with consistent permission, model & effort
    term = client.post(f"/api/chat/threads/{thread_id}/terminal")
    assert term.status_code == 200
    term_body = term.json()
    assert term_body["command"] == "claude --permission-mode auto --model opus --effort high --resume sess-xyz-123"
    client.delete(f"/api/terminal/sessions/{term_body['session']['name']}")

    # Verify Fork from specific message (both same-harness and cross-harness) + first-turn history seeding
    first_user_msg_id = thread["messages"][0]["id"]
    fork_resp = client.post(
        f"/api/chat/threads/{thread_id}/fork",
        json={"message_id": first_user_msg_id, "harness_id": "opencode"},
    )
    assert fork_resp.status_code == 200
    forked = fork_resp.json()["thread"]
    assert forked["harness_id"] == "opencode"
    assert forked["forked_from_thread_id"] == thread_id
    assert forked["forked_from_message_id"] == first_user_msg_id
    assert forked["provider_session_id"] is None
    assert forked["engine"] == "live"  # a fork never starts on the deprecated legacy engine
    test_store.update_thread(forked["id"], engine="legacy")  # exercise seeding through the fake runner
    assert len(forked["messages"]) == 1
    assert forked["messages"][0]["content"] == "List project files"

    # First live turn on forked thread seeds <forked_conversation_history> into the new branch session
    with client.websocket_connect(f"/ws/chat/{forked['id']}") as fws:
        fws.send_text(json.dumps({"type": "send", "prompt": "Now filter only Python files"}))
        while True:
            fevt = fws.receive_json()
            if fevt["type"] == "turn_completed":
                break
    forked_after = client.get(f"/api/chat/threads/{forked['id']}").json()["thread"]
    assert len(forked_after["messages"]) == 3
    assert "<forked_conversation_history>" in forked_after["messages"][2]["content"]
    assert "List project files" in forked_after["messages"][2]["content"]
    client.delete(f"/api/chat/threads/{forked['id']}")

    # Delete thread
    deleted = client.delete(f"/api/chat/threads/{thread_id}")
    assert deleted.status_code == 200
    assert client.get(f"/api/chat/threads/{thread_id}").status_code == 404

    # Verify Antigravity also supports CLI terminal resume fallback (`agy --resume`)
    agy_thread = test_store.create_thread("antigravity", workspace_path=str(tmp_path), engine="legacy")
    test_store.update_thread(agy_thread["id"], provider_session_id="conv-abc-123")
    agy_term = client.post(f"/api/chat/threads/{agy_thread['id']}/terminal")
    assert agy_term.status_code == 200
    assert agy_term.json()["command"] == "agy --resume conv-abc-123"
    client.delete(f"/api/terminal/sessions/{agy_term.json()['session']['name']}")
    client.delete(f"/api/chat/threads/{agy_thread['id']}")

    # Verify OpenCode also supports CLI terminal resume fallback (`opencode -s`)
    oc_thread = test_store.create_thread("opencode", workspace_path=str(tmp_path), engine="legacy")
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


def test_shared_brain_memory_skills_context_and_mcp(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    test_store = ChatStore(db_path=tmp_path / "chat.db")
    test_brain = BrainService(brain_dir=tmp_path / "brain", store=test_store, home_dir=fake_home)

    monkeypatch.setattr(brain_router, "brain_service", test_brain)
    monkeypatch.setattr(chat_router, "brain_service", test_brain)
    monkeypatch.setattr(chat_router, "chat_store", test_store)
    monkeypatch.setattr(mcp_server, "brain_service", test_brain)
    # Hermes: skills/MCP under <fake home>/.hermes, written without spawning the real CLI.
    from app.services import brain_svc as brain_svc_mod

    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.setattr(brain_svc_mod, "_hermes_cli", lambda: None)

    # 1. Common Memory Pool (Markdown + FTS5 + review approval)
    mem_resp = client.post(
        "/api/brain/memories",
        json={
            "title": "CachyOS Tailscale Rule",
            "content": "Always bind personal web apps to 127.0.0.1 and expose via tailscale serve.",
            "scope": "machine",
            "tags": ["tailscale", "security"],
            "author": "Claude Code",
            "status": "pending_review",
        },
    )
    assert mem_resp.status_code == 200
    mem_id = mem_resp.json()["memory"]["id"]

    # Approve memory and search via FTS5
    assert client.patch(f"/api/brain/memories/{mem_id}", json={"status": "approved"}).status_code == 200
    found = client.get("/api/brain/memories", params={"q": "tailscale"}).json()["memories"]
    assert len(found) == 1 and found[0]["id"] == mem_id

    # 2. Common Skills Registry + native symlink sync across all 4 harnesses
    sk_resp = client.post(
        "/api/brain/skills",
        json={
            "slug": "git-conventions",
            "name": "Git Branching Conventions",
            "description": "Use trunk/, tmp/, merge/, and release tags.",
            "body": "Always branch off master using trunk/<feature> or tmp/<fix>.",
            "enabled": True,
            "targets": ["antigravity", "claude", "codex", "opencode", "hermes"],
        },
    )
    assert sk_resp.status_code == 200
    sync_map = sk_resp.json()["skill"]["sync_status"]
    assert all(v == "synced" for v in sync_map.values())
    assert (fake_home / ".claude" / "skills" / "git-conventions").is_symlink()
    assert (fake_home / ".codex" / "skills" / "git-conventions").is_symlink()
    assert (fake_home / ".config" / "opencode" / "skills" / "git-conventions").is_symlink()
    assert (fake_home / ".gemini" / "config" / "skills" / "git-conventions").is_symlink()
    assert (fake_home / ".hermes" / "skills" / "git-conventions").is_symlink()

    # Delete skill cleans up symlinks
    assert client.delete("/api/brain/skills/git-conventions").status_code == 200
    assert not (fake_home / ".claude" / "skills" / "git-conventions").exists()

    # 3. Cross-Harness Handoff Brief + Chat Context Injection + Pasted @ref(thread=..., msg=...)
    src = test_store.create_thread("antigravity", title="Maxwell Equations", workspace_path=str(tmp_path), engine="legacy")
    test_store.add_message(src["id"], "user", "Write Maxwell equations in LaTeX")
    src_asst = test_store.add_message(src["id"], "assistant", "Gauss law and Faraday law written in SI units.")
    # Also add a large 30-row table message to verify compact inline preview + untruncated deep inspection
    big_rows = "\n".join(f"| {i} | Metal-{i} | Country-{i} | Detail-{i:02d} {'x' * 90} |" for i in range(1, 31))
    big_msg = test_store.add_message(src["id"], "assistant", "| Rank | Metal | Country | Notes |\n|---|---|---|---|\n" + big_rows)

    brief = client.get(f"/api/brain/context/brief/{src['id']}")
    assert brief.status_code == 200
    assert "Maxwell Equations" in brief.json()["brief_markdown"]
    assert "shared-brain read-message" in brief.json()["brief_markdown"]
    assert "read_thread_turns" in brief.json()["brief_markdown"]

    # Outline, full-text message search, and untruncated message reading
    outline = client.get(f"/api/brain/context/outline/{src['id']}").json()
    assert outline["total_messages"] == 3
    assert outline["turns"][2]["id"] == big_msg["id"]

    msg_hits = client.get("/api/brain/context/messages/search", params={"q": "Metal-29", "thread_id": src["id"]}).json()["results"]
    assert len(msg_hits) == 1
    assert msg_hits[0]["message_id"] == big_msg["id"]
    assert any("Metal-29" in m["text"] for m in msg_hits[0]["matches"])

    full_msg = client.get(f"/api/brain/context/message/{src['id']}/{big_msg['id']}").json()
    assert "Metal-1 |" in full_msg["content"] and "Metal-30 |" in full_msg["content"]
    assert full_msg["sliced"] is False

    sliced_msg = client.get(
        f"/api/brain/context/message/{src['id']}/{big_msg['id']}",
        params={"line_start": 3, "line_end": 5},
    ).json()
    assert sliced_msg["sliced"] is True
    assert "Metal-1 |" in sliced_msg["content"] and "Metal-3 |" in sliced_msg["content"]
    assert "Metal-4 |" not in sliced_msg["content"]

    captured_prompts = []

    async def fake_stream(
        harness_id,
        prompt,
        workspace,
        provider_session_id,
        model,
        handle,
        permission_mode="auto",
        effort=None,
    ):
        captured_prompts.append(prompt)
        yield {"type": "text_delta", "text": "Received shared context!"}

    monkeypatch.setattr(chat_router, "stream_harness_turn", fake_stream)
    dst = test_store.create_thread("opencode", title="Continue Physics", workspace_path=str(tmp_path), engine="legacy")
    with client.websocket_connect(f"/ws/chat/{dst['id']}") as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "send",
                    "prompt": "Now derive the wave equation from those equations.",
                    "context_thread_ids": [src["id"]],
                }
            )
        )
        while True:
            evt = ws.receive_json()
            if evt["type"] == "turn_completed":
                break

        # Test pasted @ref(thread=..., msg=..., mode=message) on short + large messages
        ws.send_text(
            json.dumps(
                {
                    "type": "send",
                    "prompt": f"Verify units in @ref(thread={src['id']}, msg={src_asst['id']}, mode=message)",
                }
            )
        )
        while True:
            evt = ws.receive_json()
            if evt["type"] == "turn_completed":
                break

        ws.send_text(
            json.dumps(
                {
                    "type": "send",
                    "prompt": f"Analyze all 30 rows in @ref(thread={src['id']}, msg={big_msg['id']}, mode=message)",
                }
            )
        )
        while True:
            evt = ws.receive_json()
            if evt["type"] == "turn_completed":
                break

    assert len(captured_prompts) == 3
    assert "<shared_context_handoff>" in captured_prompts[0]
    assert "shared-brain thread-outline" in captured_prompts[0]
    assert "Referenced Message" in captured_prompts[1]
    assert "Gauss law and Faraday law written in SI units." in captured_prompts[1]
    # Large inline ref stays compact and points the agent to the skill/CLI for full untruncated content
    assert "Inline Preview Truncated" in captured_prompts[2]
    assert f"shared-brain read-message {src['id']} {big_msg['id']}" in captured_prompts[2]

    # 3b. Built-in CLI wrapper + canonical `shared-brain-context` skill synced across all 4 harnesses
    seeded = test_brain.ensure_builtin_cli_and_skills()
    assert (fake_home / ".local" / "bin" / "shared-brain").is_file()
    assert all(v == "synced" for v in seeded["sync_status"].values())
    for skill_link in (
        fake_home / ".gemini" / "config" / "skills" / "shared-brain-context",
        fake_home / ".claude" / "skills" / "shared-brain-context",
        fake_home / ".codex" / "skills" / "shared-brain-context",
        fake_home / ".config" / "opencode" / "skills" / "shared-brain-context",
        fake_home / ".hermes" / "skills" / "shared-brain-context",
    ):
        assert skill_link.is_symlink()

    # 4. Local MCP JSON-RPC 2.0 Server + Safe Registration across all 4 harnesses
    init_res = mcp_server.handle_rpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_res and init_res["result"]["serverInfo"]["name"] == "shared-brain"

    tools_res = mcp_server.handle_rpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tool_names = {t["name"] for t in tools_res["result"]["tools"]}
    assert tool_names == {
        "search_threads",
        "get_thread_brief",
        "get_thread_outline",
        "search_messages",
        "read_thread_turns",
        "get_message",
        "search_memory",
        "save_memory",
        "list_agents",
        "send_agent_message",
        "get_agent_reply",
        "spawn_agent",
        "list_artifacts",
        "get_artifact",
        "create_artifact",
        "update_artifact",
    }

    # MCP get_message returns the complete, untruncated 30-row message
    mcp_msg_res = mcp_server.handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "id": 22,
            "method": "tools/call",
            "params": {
                "name": "get_message",
                "arguments": {"thread_id": src["id"], "message_id": big_msg["id"]},
            },
        }
    )
    assert mcp_msg_res["result"]["isError"] is False
    assert "Metal-30 |" in mcp_msg_res["result"]["content"][0]["text"]

    # MCP search_messages locates Metal-28 inside the thread
    mcp_search_res = mcp_server.handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "id": 23,
            "method": "tools/call",
            "params": {
                "name": "search_messages",
                "arguments": {"query": "Metal-28", "thread_id": src["id"]},
            },
        }
    )
    assert mcp_search_res["result"]["isError"] is False
    assert "Metal-28" in mcp_search_res["result"]["content"][0]["text"]

    save_res = mcp_server.handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "save_memory",
                "arguments": {"title": "From MCP", "content": "Agents share one brain", "author": "OpenCode"},
            },
        }
    )
    assert save_res["result"]["isError"] is False
    assert "pending_review" in save_res["result"]["content"][0]["text"]

    for hid in ("antigravity", "claude", "codex", "opencode", "hermes"):
        reg = client.post(f"/api/brain/mcp/register/{hid}")
        assert reg.status_code == 200
    status = client.get("/api/brain/mcp/status").json()
    assert all(h["registered"] for h in status["harnesses"])




def test_chat_ws_sync_snapshot_and_multi_client_fanout(tmp_path, monkeypatch):
    """A client that connects (or reconnects) mid-turn must not lose any streamed text."""
    import asyncio
    import threading

    test_store = ChatStore(db_path=tmp_path / "test_chat_sync.db")
    monkeypatch.setattr(chat_router, "chat_store", test_store)

    first_chunk_out = threading.Event()
    release = threading.Event()

    async def fake_stream(harness_id, prompt, workspace, provider_session_id, model, handle, permission_mode="auto", effort=None):
        for _ in range(3):
            # Runners repeat the session id on every event; it must be broadcast only once.
            yield {"type": "session_bound", "provider_session_id": "sess-sync-1"}
        yield {"type": "text_delta", "text": "first half, "}
        first_chunk_out.set()
        while not release.is_set():
            await asyncio.sleep(0.01)
        yield {"type": "text_delta", "text": "second half"}

    monkeypatch.setattr(chat_router, "stream_harness_turn", fake_stream)
    thread = test_store.create_thread("claude", title="Sync Test", workspace_path=str(tmp_path), engine="legacy")
    url = f"/ws/chat/{thread['id']}"

    def drain(ws):
        events = []
        while True:
            evt = ws.receive_json()
            events.append(evt)
            if evt["type"] == "turn_completed":
                return events

    # Entering the client shares ONE event loop across all sockets, like uvicorn. Without it,
    # TestClient gives each websocket its own loop and cross-loop asyncio.Queue wakeups hang.
    with TestClient(app) as shared, shared.websocket_connect(url) as sender, shared.websocket_connect(url) as observer:
        # Every connection opens with an authoritative snapshot
        assert sender.receive_json()["type"] == "sync"
        idle_sync = observer.receive_json()
        assert idle_sync["type"] == "sync" and idle_sync["thread"]["messages"] == []

        sender.send_text(json.dumps({"type": "send", "prompt": "stream please"}))
        assert first_chunk_out.wait(timeout=5)

        # A late joiner gets the partial text in its snapshot, then only the remaining deltas
        with shared.websocket_connect(url) as late:
            late_sync = late.receive_json()
            assert late_sync["type"] == "sync"
            assert late_sync["thread"]["status"] == "running"
            late_msgs = late_sync["thread"]["messages"]
            assert [m["role"] for m in late_msgs] == ["user", "assistant"]
            assert late_msgs[1]["content"] == "first half, "
            assert late_msgs[1]["status"] == "streaming"

            release.set()
            late_events = drain(late)
            assert [e["text"] for e in late_events if e["type"] == "text_delta"] == ["second half"]

        # The socket that sent the prompt and a passive second client both see the whole turn
        for ws in (sender, observer):
            events = drain(ws)
            types = [e["type"] for e in events]
            assert types[0] == "turn_started"
            assert types.count("session_bound") == 1
            assert "".join(e["text"] for e in events if e["type"] == "text_delta") == "first half, second half"

    assert thread["id"] not in chat_router._thread_subscribers
    final = test_store.get_thread(thread["id"])
    assert final["messages"][1]["content"] == "first half, second half"
    assert final["messages"][1]["status"] == "complete"


def test_claude_transcript_sync_skips_cli_meta_records(tmp_path, monkeypatch):
    from app.services.transcript_sync import load_native_transcript

    monkeypatch.setenv("HOME", str(tmp_path))
    proj = tmp_path / ".claude" / "projects" / "-tmp-proj"
    proj.mkdir(parents=True)
    records = [
        {"type": "user", "isMeta": True, "message": {"content": "<local-command-caveat>Caveat</local-command-caveat>"}},
        {"type": "user", "message": {"content": "<command-name>/model</command-name>\n<command-message>model</command-message>"}},
        {"type": "user", "message": {"content": "<local-command-stdout>Set model</local-command-stdout>"}},
        {"type": "user", "message": {"content": "Real question"}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Part one"}]}},
        {"type": "user", "message": {"content": "<task-notification>done</task-notification>"}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Part two"}]}},
    ]
    (proj / "sess-meta-1.jsonl").write_text("\n".join(json.dumps(r) for r in records))

    msgs = load_native_transcript("claude", "sess-meta-1")
    assert [(m["role"], m["content"]) for m in msgs] == [
        ("user", "Real question"),
        ("assistant", "Part one\n\nPart two"),
    ]


def test_replace_messages_keeps_ids_by_native_key(tmp_path):
    """With the harness's own record id, a message keeps its id even when its role or text
    is parsed differently (a compaction summary turning from user into system), and a
    message elsewhere with the same text cannot take it."""
    from app.services.chat_store import ChatStore

    store = ChatStore(tmp_path / "t.db")
    t = store.create_thread(harness_id="claude", title="t", workspace_path=str(tmp_path))
    first = store.replace_messages(
        t["id"],
        [
            {"role": "user", "content": "go on", "native_key": "u1"},
            {"role": "user", "content": "Summary of earlier work", "native_key": "c1"},
            {"role": "assistant", "content": "ok", "native_key": "a1"},
        ],
    )
    ids = [m["id"] for m in first]
    again = store.replace_messages(
        t["id"],
        [
            {"role": "user", "content": "go on", "native_key": "u0"},  # new, same text as u1
            {"role": "user", "content": "go on!", "native_key": "u1"},  # text changed
            {"role": "system", "content": "Summary of earlier work, reworded", "native_key": "c1"},
            {"role": "assistant", "content": "ok", "native_key": "a1"},
        ],
    )
    assert [m["id"] for m in again][1:] == ids
    assert again[0]["id"] not in ids


def test_replace_messages_keeps_ids(tmp_path):
    """A resync from the native transcript keeps message ids (refs and the UI depend on them)."""
    from app.services.chat_store import ChatStore

    store = ChatStore(tmp_path / "t.db")
    t = store.create_thread(harness_id="claude", title="t", workspace_path=str(tmp_path))
    first = store.replace_messages(
        t["id"],
        [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hel"}],
    )
    ids = [m["id"] for m in first]
    again = store.replace_messages(
        t["id"],
        [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello there"},  # grew: same position keeps its id
            {"role": "user", "content": "next"},
        ],
    )
    assert [m["id"] for m in again][:2] == ids
    assert again[2]["id"] not in ids
    assert len({m["id"] for m in again}) == 3


def test_recover_stale_runs_and_auto_heal_from_native(tmp_path, monkeypatch):
    store = ChatStore(db_path=tmp_path / "chat.db")
    monkeypatch.setattr(chat_router, "chat_store", store)

    t = store.create_thread("claude", "Restart Recovery", str(tmp_path))
    store.add_message(t["id"], "user", "hello", status="complete")
    m_stream = store.add_message(t["id"], "assistant", "partial", status="streaming")
    m_legacy = store.add_message(
        t["id"],
        "assistant",
        "old",
        status="cancelled",
        error="Interrupted by server restart — click Sync to pull native transcript.",
    )
    store.update_thread(t["id"], status="running")

    assert store.recover_stale_runs() == 1
    after = store.get_thread(t["id"])
    assert after is not None
    assert after["status"] == "idle"
    by_id = {m["id"]: m for m in after["messages"]}
    assert by_id[m_stream["id"]]["status"] == "cancelled"
    assert by_id[m_stream["id"]]["error"] == "Interrupted by server restart."
    assert by_id[m_legacy["id"]]["error"] == "Interrupted by server restart."
    assert "Sync" not in (by_id[m_stream["id"]]["error"] or "")

    # Native transcript of the same message count & non-empty assistant count should heal the interrupted reply.
    native = [
        {"role": "user", "content": "hello", "status": "complete"},
        {"role": "assistant", "content": "full answer", "status": "complete"},
        {"role": "assistant", "content": "old complete", "status": "complete"},
    ]
    healed = chat_router._apply_native_history(after, native)
    assert [m["status"] for m in healed["messages"]] == ["complete", "complete", "complete"]
    assert healed["messages"][1]["content"] == "full answer"
    assert healed["messages"][1]["error"] is None


def test_apply_native_history_recovers_tail_when_db_has_more_earlier_messages():
    from app.routers import chat as chat_router
    from app.services.chat_store import chat_store

    t = chat_store.create_thread("claude", title="tail-sync")
    chat_store.add_message(t["id"], "user", "q1", status="complete")
    chat_store.add_message(t["id"], "assistant", "a1-part1", status="complete")
    chat_store.add_message(t["id"], "assistant", "a1-part2", status="complete")
    chat_store.add_message(t["id"], "user", "q2", status="complete")
    chat_store.add_message(t["id"], "assistant", "", status="cancelled")

    snap = chat_store.get_thread(t["id"])
    # Native grouped a1 into 1 message (4 total, 2 nonempty) vs DB's 5 total, 2 nonempty (or even fewer).
    native = [
        {"role": "user", "content": "q1", "status": "complete"},
        {"role": "assistant", "content": "a1-part1\na1-part2", "status": "complete"},
        {"role": "user", "content": "q2", "status": "complete"},
        {"role": "assistant", "content": "final reply from tmux", "status": "complete"},
    ]
    healed = chat_router._apply_native_history(snap, native)
    assert len(healed["messages"]) == 4
    assert healed["messages"][-1]["status"] == "complete"
    assert healed["messages"][-1]["content"] == "final reply from tmux"
