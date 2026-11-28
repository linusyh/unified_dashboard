from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from app.config import settings

VALID_ENGINES = ("legacy", "live")


class ChatStore:
    """SQLite-backed canonical thread & message store (Phase 2 Unified Chat -> Phase 3 Shared Brain)."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._db_path = db_path
        self._initialized = False

    @property
    def db_path(self) -> Path:
        if self._db_path is not None:
            return self._db_path
        return settings.data_dir / "dashboard.db"

    def _connect(self) -> sqlite3.Connection:
        path = self.db_path
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        if not self._initialized:
            self._init_schema(conn)
            self._initialized = True
        return conn

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS threads (
                id TEXT PRIMARY KEY,
                harness_id TEXT NOT NULL,
                title TEXT NOT NULL,
                workspace_path TEXT NOT NULL,
                model TEXT,
                effort TEXT,
                permission_mode TEXT NOT NULL DEFAULT 'auto',
                archived INTEGER NOT NULL DEFAULT 0,
                provider_session_id TEXT,
                forked_from_thread_id TEXT,
                forked_from_message_id TEXT,
                status TEXT NOT NULL DEFAULT 'idle',
                total_cost_usd REAL NOT NULL DEFAULT 0.0,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
                role TEXT NOT NULL,
                content TEXT NOT NULL DEFAULT '',
                reasoning TEXT NOT NULL DEFAULT '',
                tool_events_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'complete',
                error TEXT,
                created_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_messages_thread_created
                ON messages(thread_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_threads_updated
                ON threads(updated_at DESC);
            """
        )
        # Lightweight schema migration for existing DBs
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(threads)").fetchall()}
        if "permission_mode" not in cols:
            conn.execute("ALTER TABLE threads ADD COLUMN permission_mode TEXT NOT NULL DEFAULT 'auto'")
        if "effort" not in cols:
            conn.execute("ALTER TABLE threads ADD COLUMN effort TEXT")
        if "archived" not in cols:
            conn.execute("ALTER TABLE threads ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
        if "forked_from_thread_id" not in cols:
            conn.execute("ALTER TABLE threads ADD COLUMN forked_from_thread_id TEXT")
        if "forked_from_message_id" not in cols:
            conn.execute("ALTER TABLE threads ADD COLUMN forked_from_message_id TEXT")
        if "engine" not in cols:
            # 'legacy' = per-turn headless CLI runs; 'live' = app.engines single-writer engine
            conn.execute("ALTER TABLE threads ADD COLUMN engine TEXT NOT NULL DEFAULT 'legacy'")
        conn.commit()

    def recover_stale_runs(self) -> int:
        """Reset any threads/messages left in 'running'/'streaming' after a server restart."""
        with self._connect() as conn:
            cur = conn.execute("UPDATE threads SET status = 'idle' WHERE status = 'running'")
            conn.execute(
                "UPDATE messages SET status = 'cancelled', error = COALESCE(error, 'Interrupted by server restart — click Sync to pull native transcript.') WHERE status = 'streaming'"
            )
            conn.commit()
            return cur.rowcount

    def _row_to_thread(self, row: sqlite3.Row) -> dict[str, Any]:
        keys = set(row.keys())
        return {
            "id": row["id"],
            "harness_id": row["harness_id"],
            "title": row["title"],
            "workspace_path": row["workspace_path"],
            "model": row["model"],
            "effort": row["effort"] if "effort" in keys else None,
            "permission_mode": row["permission_mode"] if "permission_mode" in keys else "auto",
            "archived": bool(row["archived"]) if "archived" in keys else False,
            "provider_session_id": row["provider_session_id"],
            "forked_from_thread_id": row["forked_from_thread_id"] if "forked_from_thread_id" in keys else None,
            "forked_from_message_id": row["forked_from_message_id"] if "forked_from_message_id" in keys else None,
            "engine": (row["engine"] if "engine" in keys else None) or "legacy",
            "status": row["status"],
            "total_cost_usd": row["total_cost_usd"],
            "input_tokens": row["input_tokens"],
            "output_tokens": row["output_tokens"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _row_to_message(self, row: sqlite3.Row) -> dict[str, Any]:
        try:
            tools = json.loads(row["tool_events_json"] or "[]")
        except json.JSONDecodeError:
            tools = []
        return {
            "id": row["id"],
            "thread_id": row["thread_id"],
            "role": row["role"],
            "content": row["content"],
            "reasoning": row["reasoning"],
            "tool_events": tools,
            "status": row["status"],
            "error": row["error"],
            "created_at": row["created_at"],
        }

    def list_threads(
        self,
        harness_id: str | None = None,
        limit: int = 100,
        include_archived: bool = True,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if harness_id:
            clauses.append("harness_id = ?")
            params.append(harness_id)
        if not include_archived:
            clauses.append("COALESCE(archived, 0) = 0")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM threads {where} ORDER BY updated_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [self._row_to_thread(r) for r in rows]

    def create_thread(
        self,
        harness_id: str,
        title: str | None = None,
        workspace_path: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        permission_mode: str = "auto",
        provider_session_id: str | None = None,
        forked_from_thread_id: str | None = None,
        forked_from_message_id: str | None = None,
        engine: str = "legacy",
    ) -> dict[str, Any]:
        now = time.time()
        thread_id = uuid.uuid4().hex[:12]
        clean_engine = engine if engine in VALID_ENGINES else "legacy"
        cwd = workspace_path or settings.default_cwd
        if not Path(cwd).is_dir():
            cwd = settings.default_cwd
        clean_title = (title or "").strip() or f"New {harness_id.capitalize()} Chat"
        perm = permission_mode if permission_mode in ("auto", "acceptEdits", "plan", "bypass") else "auto"
        clean_effort = (effort or "").strip().lower() or None
        if clean_effort not in (None, "low", "medium", "high", "xhigh", "max"):
            clean_effort = None

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO threads (
                    id, harness_id, title, workspace_path, model, effort, permission_mode,
                    archived, provider_session_id, forked_from_thread_id, forked_from_message_id,
                    engine, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 'idle', ?, ?)
                """,
                (
                    thread_id,
                    harness_id,
                    clean_title,
                    cwd,
                    (model or "").strip() or None,
                    clean_effort,
                    perm,
                    provider_session_id,
                    forked_from_thread_id,
                    forked_from_message_id,
                    clean_engine,
                    now,
                    now,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
            assert row is not None
            return self._row_to_thread(row)

    def fork_thread(
        self,
        source_thread_id: str,
        *,
        up_to_message_id: str | None = None,
        harness_id: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        """Create an independent branch thread copying messages up to `up_to_message_id` (inclusive)."""
        source = self.get_thread(source_thread_id)
        if source is None:
            raise KeyError(f"Source thread not found: {source_thread_id}")

        msgs = source.get("messages") or []
        if up_to_message_id:
            cut_idx = None
            for idx, m in enumerate(msgs):
                if m["id"] == up_to_message_id:
                    cut_idx = idx
                    break
            if cut_idx is None:
                raise KeyError(f"Message '{up_to_message_id}' not found in thread '{source_thread_id}'.")
            sliced = msgs[: cut_idx + 1]
        else:
            sliced = list(msgs)

        target_harness = harness_id or source["harness_id"]
        base_title = source["title"]
        if base_title.startswith("Fork: "):
            base_title = base_title[6:]
        fork_title = (title or "").strip() or f"Fork: {base_title}"
        last_src_msg_id = sliced[-1]["id"] if sliced else up_to_message_id

        new_thread = self.create_thread(
            harness_id=target_harness,
            title=fork_title[:80],
            workspace_path=source["workspace_path"],
            model=source["model"] if target_harness == source["harness_id"] else None,
            effort=source.get("effort"),
            permission_mode=source.get("permission_mode") or "auto",
            provider_session_id=None,
            forked_from_thread_id=source_thread_id,
            forked_from_message_id=last_src_msg_id,
            engine=source.get("engine") or "legacy",
        )
        copied = self.replace_messages(new_thread["id"], sliced) if sliced else []
        new_thread["messages"] = copied
        return new_thread

    def get_thread(self, thread_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
            if row is None:
                return None
            msgs = conn.execute(
                "SELECT * FROM messages WHERE thread_id = ? ORDER BY created_at ASC",
                (thread_id,),
            ).fetchall()
            thread = self._row_to_thread(row)
            thread["messages"] = [self._row_to_message(m) for m in msgs]
            return thread

    def update_thread(
        self,
        thread_id: str,
        *,
        title: str | None = None,
        model: str | None = ...,  # type: ignore[assignment]
        effort: str | None = ...,  # type: ignore[assignment]
        permission_mode: str | None = None,
        archived: bool | None = None,
        provider_session_id: str | None = None,
        status: str | None = None,
        engine: str | None = None,
        add_cost_usd: float = 0.0,
        add_input_tokens: int = 0,
        add_output_tokens: int = 0,
    ) -> dict[str, Any] | None:
        now = time.time()
        with self._connect() as conn:
            existing = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
            if existing is None:
                return None

            new_title = title if title is not None else existing["title"]
            if model is ...:
                new_model = existing["model"]
            else:
                new_model = (model or "").strip() or None

            if effort is ...:
                new_effort = existing["effort"] if "effort" in existing.keys() else None
            else:
                ce = (effort or "").strip().lower() or None
                new_effort = ce if ce in (None, "low", "medium", "high", "xhigh", "max") else None

            new_perm = (
                permission_mode
                if permission_mode in ("auto", "acceptEdits", "plan", "bypass")
                else existing["permission_mode"]
            )
            new_archived = int(archived) if archived is not None else int(existing["archived"] or 0)
            new_sid = provider_session_id if provider_session_id is not None else existing["provider_session_id"]
            new_status = status if status is not None else existing["status"]
            new_engine = engine if engine in VALID_ENGINES else existing["engine"]
            new_cost = (existing["total_cost_usd"] or 0.0) + add_cost_usd
            new_in = (existing["input_tokens"] or 0) + add_input_tokens
            new_out = (existing["output_tokens"] or 0) + add_output_tokens

            conn.execute(
                """
                UPDATE threads
                SET title = ?, model = ?, effort = ?, permission_mode = ?, archived = ?,
                    provider_session_id = ?, status = ?, engine = ?,
                    total_cost_usd = ?, input_tokens = ?, output_tokens = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    new_title,
                    new_model,
                    new_effort,
                    new_perm,
                    new_archived,
                    new_sid,
                    new_status,
                    new_engine,
                    new_cost,
                    new_in,
                    new_out,
                    now,
                    thread_id,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
            return self._row_to_thread(row) if row else None

    def delete_thread(self, thread_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM threads WHERE id = ?", (thread_id,))
            conn.commit()
            return cur.rowcount > 0

    def add_message(
        self,
        thread_id: str,
        role: str,
        content: str = "",
        reasoning: str = "",
        tool_events: list[dict[str, Any]] | None = None,
        status: str = "complete",
        error: str | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        msg_id = uuid.uuid4().hex[:12]
        tools_json = json.dumps(tool_events or [])
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO messages (
                    id, thread_id, role, content, reasoning,
                    tool_events_json, status, error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (msg_id, thread_id, role, content, reasoning, tools_json, status, error, now),
            )
            conn.execute("UPDATE threads SET updated_at = ? WHERE id = ?", (now, thread_id))
            conn.commit()
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
            assert row is not None
            return self._row_to_message(row)

    def update_message(
        self,
        msg_id: str,
        *,
        content: str | None = None,
        reasoning: str | None = None,
        tool_events: list[dict[str, Any]] | None = None,
        status: str | None = None,
        error: str | None = None,
    ) -> None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
            if row is None:
                return
            conn.execute(
                """
                UPDATE messages
                SET content = ?, reasoning = ?, tool_events_json = ?, status = ?, error = ?
                WHERE id = ?
                """,
                (
                    content if content is not None else row["content"],
                    reasoning if reasoning is not None else row["reasoning"],
                    json.dumps(tool_events) if tool_events is not None else row["tool_events_json"],
                    status if status is not None else row["status"],
                    error if error is not None else row["error"],
                    msg_id,
                ),
            )
            conn.commit()

    def find_thread_by_session(self, harness_id: str, provider_session_id: str) -> dict[str, Any] | None:
        """The (non-forked) thread already bound to a harness session, if any."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id FROM threads WHERE harness_id = ? AND provider_session_id = ? "
                "ORDER BY forked_from_thread_id IS NOT NULL, created_at ASC LIMIT 1",
                (harness_id, provider_session_id),
            ).fetchone()
        return self.get_thread(row["id"]) if row else None

    def replace_messages(self, thread_id: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Replace stored messages with authoritative synced transcript messages."""
        with self._connect() as conn:
            conn.execute("DELETE FROM messages WHERE thread_id = ?", (thread_id,))
            now = time.time()
            for idx, m in enumerate(messages):
                msg_id = uuid.uuid4().hex[:12]
                created_at = float(m.get("created_at") or (now + idx * 0.001))
                conn.execute(
                    """
                    INSERT INTO messages (
                        id, thread_id, role, content, reasoning,
                        tool_events_json, status, error, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        msg_id,
                        thread_id,
                        m["role"],
                        m.get("content") or "",
                        m.get("reasoning") or "",
                        json.dumps(m.get("tool_events") or []),
                        m.get("status") or "complete",
                        m.get("error"),
                        created_at,
                    ),
                )
            conn.execute("UPDATE threads SET updated_at = ? WHERE id = ?", (now, thread_id))
            conn.commit()
            rows = conn.execute(
                "SELECT * FROM messages WHERE thread_id = ? ORDER BY created_at ASC",
                (thread_id,),
            ).fetchall()
            return [self._row_to_message(r) for r in rows]


chat_store = ChatStore()
