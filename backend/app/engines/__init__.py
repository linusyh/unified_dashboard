"""Registry of live session engines (one module per harness: opencode, codex, claude, antigravity,
hermes)."""

from __future__ import annotations

import importlib

from .base import EngineCapabilities, EngineSession, NativeSession, PermissionDecision, SessionEngine

_MODULES = {
    "opencode": "app.engines.opencode",
    "codex": "app.engines.codex",
    "claude": "app.engines.claude_tmux",  # TUI-in-tmux (claude.py keeps parsing helpers)
    "antigravity": "app.engines.antigravity_tmux",  # TUI-in-tmux
    "hermes": "app.engines.hermes_tmux",  # TUI-in-tmux (hermes.py reads state.db)
}
_instances: dict[str, SessionEngine] = {}


def get_engine(harness_id: str) -> SessionEngine | None:
    """Return the singleton engine for a harness, or None if it isn't implemented yet.
    Each engine module must expose `ENGINE_CLASS`."""
    if harness_id in _instances:
        return _instances[harness_id]
    mod_name = _MODULES.get(harness_id)
    if mod_name is None:
        return None
    try:
        mod = importlib.import_module(mod_name)
    except ModuleNotFoundError as exc:
        if exc.name == mod_name:
            return None
        raise
    engine = mod.ENGINE_CLASS()
    _instances[harness_id] = engine
    return engine


async def shutdown_all() -> None:
    for engine in list(_instances.values()):
        await engine.shutdown()
    _instances.clear()


__all__ = [
    "EngineCapabilities",
    "EngineSession",
    "NativeSession",
    "PermissionDecision",
    "SessionEngine",
    "get_engine",
    "shutdown_all",
]
