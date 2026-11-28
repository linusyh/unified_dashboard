from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


client = TestClient(app)


def test_health_endpoint():
    resp = client.get("/api/health", headers={"Tailscale-User-Login": "user@tailnet.ts.net"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["phase"] == 1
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


def test_harnesses_registry():
    resp = client.get("/api/harnesses")
    assert resp.status_code == 200
    harnesses = resp.json()["harnesses"]
    ids = {h["id"] for h in harnesses}
    assert {"antigravity", "claude", "codex"} <= ids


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

    deleted = client.delete(f"/api/terminal/sessions/{session_name}")
    assert deleted.status_code == 200
    assert deleted.json()["ok"] is True


def test_spa_and_websocket_telemetry():
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Agent Ops Dashboard" in resp.text

    with client.websocket_connect("/ws/system") as ws:
        frame = ws.receive_json()
        assert "cpu" in frame and "memory" in frame

