"""Session cleanup: protection rules and the end API, with tmux faked out (no real sessions)."""

from __future__ import annotations

import os
import time

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import session_cleanup


def _session(name: str, **kw):
    now = int(time.time())
    base = {
        "name": name,
        "attached": False,
        "created": now - 50_000,
        "activity": now - 40_000,
        "last_attached": 0,
        "last_used": now - 40_000,
        "current_command": "zsh",
        "current_path": "/tmp",
        "pane_pid": None,
        "aod_harness": None,
        "aod_thread": None,
        "harness": None,
        "provider_session_id": None,
        "thread_id": None,
    }
    base.update(kw)
    return base


@pytest.fixture
def fake_tmux(monkeypatch):
    sessions = [
        _session("opencode-1hzz"),
        _session("claude-ab12cd34", attached=True),
        _session("Workhorse", aod_harness="claude"),  # user-named (renamed dashboard session)
        _session("shell-kf2y", pane_pid=os.getpid()),  # holds this process: the "backend"
        _session("aod-tmuxtest-hermes-1"),
    ]
    killed: list[str] = []

    async def describe():
        return [dict(s) for s in sessions if s["name"] not in killed]

    async def kill(name: str):
        killed.append(name)

    monkeypatch.setattr(session_cleanup, "describe_tmux_sessions", describe)
    monkeypatch.setattr(session_cleanup, "kill_tmux_session", kill)
    return killed


def test_inventory_protection(fake_tmux):
    client = TestClient(app)
    rows = {r["name"]: r for r in client.get("/api/terminal/cleanup").json()["sessions"]}
    assert rows["opencode-1hzz"]["protected"] == [] and rows["opencode-1hzz"]["blocked"] is None
    assert rows["claude-ab12cd34"]["protected"] == ["attached"]
    assert rows["Workhorse"]["protected"] == ["not created by the dashboard"]
    assert rows["shell-kf2y"]["blocked"] == "runs the dashboard backend"
    assert rows["shell-kf2y"]["memory_total"] > 0  # measured from this process's tree
    assert rows["aod-tmuxtest-hermes-1"]["created_by_dashboard"]
    assert rows["opencode-1hzz"]["idle_seconds"] >= 39_000


def test_end_respects_protection(fake_tmux):
    client = TestClient(app)
    res = client.post(
        "/api/terminal/cleanup/end",
        json={"names": ["opencode-1hzz", "claude-ab12cd34", "Workhorse", "shell-kf2y", "nope"]},
    ).json()
    assert fake_tmux == ["opencode-1hzz"]
    reasons = {r["name"]: r["reason"] for r in res["refused"]}
    assert reasons["claude-ab12cd34"].startswith("protected")
    assert reasons["Workhorse"].startswith("protected")
    assert reasons["shell-kf2y"] == "runs the dashboard backend"
    assert reasons["nope"] == "no such session"


def test_end_protected_needs_explicit_opt_in_and_blocked_never(fake_tmux):
    client = TestClient(app)
    res = client.post(
        "/api/terminal/cleanup/end",
        json={"names": ["Workhorse", "shell-kf2y"], "include_protected": ["Workhorse", "shell-kf2y"]},
    ).json()
    assert fake_tmux == ["Workhorse"]
    assert [r["name"] for r in res["refused"]] == ["shell-kf2y"]


def test_end_requires_names(fake_tmux):
    assert TestClient(app).post("/api/terminal/cleanup/end", json={"names": []}).status_code == 400
