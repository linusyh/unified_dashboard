"""Files' shell panel: cd only an idle shell, never into blocked folders (tmux faked)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import file_policy, tmux_pty


@pytest.fixture
def fake(monkeypatch, tmp_path: Path):
    home = tmp_path / "home"
    (home / "proj").mkdir(parents=True)
    (home / ".ssh").mkdir()
    monkeypatch.setattr(file_policy, "home", lambda: home)
    state = {"cmd": "zsh", "cwd": str(home), "typed": []}

    async def sessions():
        return [{"name": "shell-files", "current_command": state["cmd"], "current_path": state["cwd"]}]

    async def run(args, **_kw):
        state["typed"].append(args)
        return 0, "", ""

    monkeypatch.setattr(tmux_pty, "list_tmux_sessions", sessions)
    monkeypatch.setattr(tmux_pty, "_run_tmux", run)
    return home, state


def _cd(path: str):
    return TestClient(app).post("/api/terminal/sessions/shell-files/cd", json={"path": path})


def test_cd_idle_shell(fake):
    home, state = fake
    res = _cd(str(home / "proj")).json()
    assert res["changed"] is True
    assert state["typed"][0][-1] == f" cd -- {home / 'proj'}"
    assert state["typed"][1][-1] == "Enter"


def test_cd_skips_busy_or_same_folder(fake):
    home, state = fake
    state["cmd"] = "vim"
    assert _cd(str(home / "proj")).json()["changed"] is False
    state["cmd"], state["cwd"] = "zsh", str(home / "proj")
    assert _cd(str(home / "proj")).json()["changed"] is False
    assert state["typed"] == []


def test_cd_refuses_blocked_and_missing(fake):
    home, state = fake
    assert _cd(str(home / ".ssh")).status_code == 403
    assert _cd(str(home / "nope")).status_code == 404
    assert state["typed"] == []
