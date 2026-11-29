"""Test isolation: never let the suite touch the live dashboard's data.

`app.config.settings` is instantiated at import time, so the AOD_* overrides must be set
here, before any test module imports `app`. Without this, the TestClient lifespan runs
`chat_store.recover_stale_runs()` against ~/.local/share/agent-ops-dashboard/dashboard.db
and marks the user's *live* streaming turns as "Interrupted by server restart".
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest

_SANDBOX = Path(tempfile.mkdtemp(prefix="aod-tests-"))
os.environ["AOD_DATA_DIR"] = str(_SANDBOX / "data")
os.environ["AOD_BRAIN_DIR"] = str(_SANDBOX / "data" / "brain")
os.environ["AOD_COMMENTS_DIR"] = str(_SANDBOX / "comments")
SANDBOX_HOME = _SANDBOX / "home"
SANDBOX_HOME.mkdir(parents=True, exist_ok=True)

LIVE = os.environ.get("AOD_LIVE_TESTS") == "1"
if not LIVE:
    # Skill sync and MCP registration target $HERMES_HOME when it is set: keep the unit suite in
    # the sandbox home even if the developer's shell exports it.
    os.environ.pop("HERMES_HOME", None)


def pytest_unconfigure(config: pytest.Config) -> None:
    shutil.rmtree(_SANDBOX, ignore_errors=True)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "live: drives a real harness CLI/server (costs subscription usage); run with AOD_LIVE_TESTS=1",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if LIVE:
        return
    skip_live = pytest.mark.skip(reason="live harness test; set AOD_LIVE_TESTS=1 to run")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)


@pytest.fixture(autouse=True, scope="session")
def _isolate_brain_home():
    """Startup seeding installs ~/.local/bin/shared-brain and symlinks skills into every
    harness's home config; point it at a sandbox home instead of the real one."""
    from app.services.brain_svc import brain_service

    previous = brain_service._home_dir
    brain_service._home_dir = SANDBOX_HOME
    yield
    brain_service._home_dir = previous


def test_sandbox_is_not_live_data() -> None:  # pragma: no cover - guard rail
    from app.config import settings
    from app.services.chat_store import chat_store

    live = Path.home() / ".local" / "share" / "agent-ops-dashboard"
    assert settings.data_dir != live
    assert live not in chat_store.db_path.parents


@pytest.fixture(autouse=True)
def _never_start_real_tuis(monkeypatch):
    """Unit tests must never launch a real agent TUI (a thread created without the fake engine
    would otherwise start the user's real Claude Code / agy / Hermes in tmux). Test engines set
    `session_prefix`; live tests opt in with AOD_LIVE_TESTS=1."""
    if LIVE:
        yield
        return
    from app.engines.tmux_host import HostError, TmuxHostedEngine

    real_start = TmuxHostedEngine._start

    async def guarded(self, session):
        if not self.session_prefix:
            raise HostError(f"test tried to start a real {self.harness_id} TUI")
        return await real_start(self, session)

    monkeypatch.setattr(TmuxHostedEngine, "_start", guarded)

    # Same for the server-based engines: test instances always pass their own binary.
    from app.engines.codex import CodexEngine
    from app.engines.opencode import OpencodeEngine

    for cls in (CodexEngine, OpencodeEngine):
        real_ensure = cls._ensure_server

        def make(real):
            async def guarded_ensure(self):
                if not self._binary:
                    raise RuntimeError(f"test tried to start the real {type(self).__name__} server")
                return await real(self)

            return guarded_ensure

        monkeypatch.setattr(cls, "_ensure_server", make(real_ensure))
    yield
