"""Bearer tokens for remote access to the shared-brain MCP server (`/mcp`).

Only a SHA-256 hash of each token is stored (in a mode-600 JSON file in the data dir); the
token itself is shown once, when it is created. Each token has a scope:

* ``read``  - search and read threads, messages and memories, list agents.
* ``write`` - also save memories and send / follow agent messages.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from app.config import settings

SCOPES = ("read", "write")
TOKEN_PREFIX = "sbmcp_"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class McpTokenStore:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path or (settings.data_dir / "mcp_tokens.json")

    def _load(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return []
        return data if isinstance(data, list) else []

    def _save(self, rows: list[dict[str, Any]]) -> None:
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(rows, fh, indent=2)
        os.replace(tmp, path)

    @staticmethod
    def _public(row: dict[str, Any]) -> dict[str, Any]:
        return {k: row.get(k) for k in ("id", "name", "scope", "created_at", "last_used_at", "hint")}

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._public(r) for r in self._load()]

    def create(self, name: str, scope: str) -> tuple[dict[str, Any], str]:
        name = " ".join(name.split())[:60]
        if not name:
            raise ValueError("Give the token a name (e.g. the machine or agent it is for).")
        if scope not in SCOPES:
            raise ValueError(f"scope must be one of {', '.join(SCOPES)}")
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        row = {
            "id": secrets.token_hex(6),
            "name": name,
            "scope": scope,
            "hash": _hash(token),
            "hint": token[-4:],
            "created_at": time.time(),
            "last_used_at": None,
        }
        with self._lock:
            rows = self._load()
            if any(r.get("name") == name for r in rows):
                raise ValueError(f"A token named {name!r} already exists.")
            rows.append(row)
            self._save(rows)
        return self._public(row), token

    def revoke(self, token_id: str) -> bool:
        with self._lock:
            rows = self._load()
            kept = [r for r in rows if r.get("id") != token_id]
            if len(kept) == len(rows):
                return False
            self._save(kept)
            return True

    def verify(self, token: str) -> dict[str, Any] | None:
        """The token's record if it is valid (and records its use), else None."""
        if not token.startswith(TOKEN_PREFIX):
            return None
        digest = _hash(token)
        with self._lock:
            rows = self._load()
            for row in rows:
                if hmac.compare_digest(str(row.get("hash") or ""), digest):
                    now = time.time()
                    if not row.get("last_used_at") or now - float(row["last_used_at"]) > 60:
                        row["last_used_at"] = now
                        self._save(rows)
                    return self._public(row)
        return None


mcp_token_store = McpTokenStore()
