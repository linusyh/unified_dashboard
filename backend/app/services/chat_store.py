from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from app.config import settings

VALID_ENGINES = ("legacy", "live")



def _row_meta(row: sqlite3.Row) -> dict[str, Any]:
    """`{"meta": {...}}` when the message has extras, else nothing (keeps payloads unchanged)."""
    raw = row["meta_json"] if "meta_json" in row.keys() else None
    if not raw:
        return {}
    try:
        meta = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return {"meta": meta} if isinstance(meta, dict) else {}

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
        msg_cols = {row["name"] for row in conn.execute("PRAGMA table_info(messages)").fetchall()}
        if "meta_json" not in msg_cols:
            # Per-message extras, e.g. {"kind": "compaction", "trigger": "auto", "pre_tokens": …}.
            conn.execute("ALTER TABLE messages ADD COLUMN meta_json TEXT")
        if "native_key" not in msg_cols:
            # The harness's own id for the record a message came from (Claude: the record uuid).
            # Resyncs match on it first, so a message keeps its id even if its text or role changes.
            conn.execute("ALTER TABLE messages ADD COLUMN native_key TEXT")
        if "accept_agent_messages" not in cols:
            # Opt-in: other agents may only message threads that allow it.
            conn.execute("ALTER TABLE threads ADD COLUMN accept_agent_messages INTEGER NOT NULL DEFAULT 0")
        if "can_spawn_agents" not in cols:
            # IAM-like opt-in: only threads explicitly granted this permission may spawn new agents.
            conn.execute("ALTER TABLE threads ADD COLUMN can_spawn_agents INTEGER NOT NULL DEFAULT 0")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS agent_messages (
                id TEXT PRIMARY KEY,
                from_thread_id TEXT,
                from_harness TEXT,
                from_label TEXT NOT NULL DEFAULT '',
                to_thread_id TEXT NOT NULL,
                body TEXT NOT NULL,
                hop INTEGER NOT NULL DEFAULT 1,
                auto_reply INTEGER NOT NULL DEFAULT 0,
                in_reply_to TEXT,
                status TEXT NOT NULL DEFAULT 'queued',
                error TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                reply_message_id TEXT,
                reply_text TEXT,
                created_at REAL NOT NULL,
                delivered_at REAL,
                answered_at REAL
            );
            CREATE INDEX IF NOT EXISTS idx_agent_messages_status ON agent_messages(status, created_at);
            CREATE INDEX IF NOT EXISTS idx_agent_messages_to ON agent_messages(to_thread_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_agent_messages_from ON agent_messages(from_thread_id, created_at);
            """
        )
        conn.commit()

    def recover_stale_runs(self) -> int:
        """Reset any threads/messages left in 'running'/'streaming' after a server restart."""
        with self._connect() as conn:
            cur = conn.execute("UPDATE threads SET status = 'idle' WHERE status = 'running'")
            conn.execute(
                "UPDATE messages SET status = 'cancelled', error = COALESCE(error, 'Interrupted by server restart.') WHERE status = 'streaming'"
            )
            conn.execute(
                "UPDATE messages SET error = 'Interrupted by server restart.' WHERE error = 'Interrupted by server restart — click Sync to pull native transcript.'"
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
            "accept_agent_messages": bool(row["accept_agent_messages"]) if "accept_agent_messages" in keys else False,
            "can_spawn_agents": bool(row["can_spawn_agents"]) if "can_spawn_agents" in keys else False,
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
            **_row_meta(row),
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
        engine: str = "live",
        accept_agent_messages: bool = True,
        can_spawn_agents: bool = False,
    ) -> dict[str, Any]:
        """New threads accept agent messages (inbox on) unless created with it off."""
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
                    engine, accept_agent_messages, can_spawn_agents, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, 'idle', ?, ?)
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
                    int(accept_agent_messages),
                    int(can_spawn_agents),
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
            engine="live",  # a fork starts a new session: never on the deprecated legacy engine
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
        accept_agent_messages: bool | None = None,
        can_spawn_agents: bool | None = None,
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
            new_accept = (
                int(accept_agent_messages)
                if accept_agent_messages is not None
                else int(existing["accept_agent_messages"] or 0)
            )
            new_spawn = (
                int(can_spawn_agents)
                if can_spawn_agents is not None
                else int(existing["can_spawn_agents"] or 0)
                if "can_spawn_agents" in existing.keys()
                else 0
            )
            new_cost = (existing["total_cost_usd"] or 0.0) + add_cost_usd
            new_in = (existing["input_tokens"] or 0) + add_input_tokens
            new_out = (existing["output_tokens"] or 0) + add_output_tokens

            conn.execute(
                """
                UPDATE threads
                SET title = ?, model = ?, effort = ?, permission_mode = ?, archived = ?,
                    provider_session_id = ?, status = ?, engine = ?, accept_agent_messages = ?,
                    can_spawn_agents = ?, total_cost_usd = ?, input_tokens = ?, output_tokens = ?,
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
                    new_accept,
                    new_spawn,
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

    def delete_message(self, msg_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM messages WHERE id = ?", (msg_id,))
            conn.commit()
            return cur.rowcount > 0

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

    # ------------------------------------------------------------------ #
    # Agent-to-agent messages (inbox / delivery queue)
    # ------------------------------------------------------------------ #

    def _row_to_agent_message(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["auto_reply"] = bool(d["auto_reply"])
        return d

    def add_agent_message(
        self,
        *,
        to_thread_id: str,
        body: str,
        from_thread_id: str | None,
        from_harness: str | None,
        from_label: str = "",
        hop: int = 1,
        auto_reply: bool = False,
        in_reply_to: str | None = None,
    ) -> dict[str, Any]:
        mid = f"am-{uuid.uuid4().hex[:12]}"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO agent_messages
                    (id, from_thread_id, from_harness, from_label, to_thread_id, body, hop,
                     auto_reply, in_reply_to, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?)
                """,
                (mid, from_thread_id, from_harness, from_label, to_thread_id, body, hop,
                 int(auto_reply), in_reply_to, time.time()),
            )  # fmt: skip
            conn.commit()
            row = conn.execute("SELECT * FROM agent_messages WHERE id = ?", (mid,)).fetchone()
            return self._row_to_agent_message(row)

    def get_agent_message(self, message_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM agent_messages WHERE id = ?", (message_id,)).fetchone()
            return self._row_to_agent_message(row) if row else None

    def update_agent_message(self, message_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {"status", "error", "attempts", "reply_message_id", "reply_text", "delivered_at", "answered_at"}
        sets = {k: v for k, v in fields.items() if k in allowed}
        with self._connect() as conn:
            if sets:
                cols = ", ".join(f"{k} = ?" for k in sets)
                conn.execute(f"UPDATE agent_messages SET {cols} WHERE id = ?", (*sets.values(), message_id))
                conn.commit()
            row = conn.execute("SELECT * FROM agent_messages WHERE id = ?", (message_id,)).fetchone()
            return self._row_to_agent_message(row) if row else None

    def list_agent_messages(
        self,
        *,
        thread_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        q = "SELECT * FROM agent_messages WHERE 1=1"
        args: list[Any] = []
        if thread_id:
            q += " AND (to_thread_id = ? OR from_thread_id = ?)"
            args += [thread_id, thread_id]
        if status:
            q += " AND status = ?"
            args.append(status)
        q += " ORDER BY created_at ASC" if status == "queued" else " ORDER BY created_at DESC"
        q += " LIMIT ?"
        args.append(limit)
        with self._connect() as conn:
            return [self._row_to_agent_message(r) for r in conn.execute(q, args).fetchall()]

    def count_agent_messages_since(self, *, since: float, from_thread_id: str | None = None,
                                   to_thread_id: str | None = None) -> int:
        q = "SELECT COUNT(*) FROM agent_messages WHERE created_at >= ?"
        args: list[Any] = [since]
        if from_thread_id:
            q += " AND from_thread_id = ?"
            args.append(from_thread_id)
        if to_thread_id:
            q += " AND to_thread_id = ?"
            args.append(to_thread_id)
        with self._connect() as conn:
            return int(conn.execute(q, args).fetchone()[0])

    def recover_agent_messages(self) -> int:
        """A message mid-delivery when the server stopped: its turn may or may not have reached
        the agent, so mark it rather than risk delivering it twice."""
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE agent_messages SET status = 'failed', "
                "error = 'Interrupted by server restart during delivery; reply not captured.' "
                "WHERE status = 'delivering'"
            )
            conn.commit()
            return cur.rowcount

    def replace_messages(self, thread_id: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Replace stored messages with authoritative synced transcript messages.

        Message ids are kept wherever the new history still has the message, so references
        (`@ref(thread=…, msg=…)`, the UI's per-message state) survive a resync and the chat does
        not re-render every message. Matching, per incoming message:
        1. the stored message with the same `native_key` (the harness's own record id), which
           holds however the message's text or role is parsed;
        2. for messages without one, or rows stored before keys were recorded: an unused stored
           message with the same role and content, else the stored message at the same position
           with the same role (e.g. a reply that grew);
        3. else a new id.
        """
        with self._connect() as conn:
            old = conn.execute(
                "SELECT id, role, content, native_key FROM messages WHERE thread_id = ? ORDER BY created_at ASC",
                (thread_id,),
            ).fetchall()
            by_content: dict[tuple[str, str], list[str]] = {}
            by_native: dict[str, str] = {}
            for r in old:
                by_content.setdefault((r["role"], r["content"] or ""), []).append(r["id"])
                if r["native_key"]:
                    by_native.setdefault(r["native_key"], r["id"])
            # Stored rows another incoming message will claim by key are off-limits to the fallbacks.
            claimed = {by_native[m["native_key"]] for m in messages if m.get("native_key") in by_native}
            used: set[str] = set()

            def _keep_id(idx: int, m: dict[str, Any]) -> str:
                nk = m.get("native_key")
                if nk and nk in by_native and by_native[nk] not in used:
                    return by_native[nk]
                keys = [(m["role"], m.get("content") or "")]
                if m["role"] == "system":
                    keys.append(("user", m.get("content") or ""))  # compaction summaries were stored as user before
                for key in keys:
                    for cand in by_content.get(key, []):
                        if cand not in used and cand not in claimed:
                            return cand
                if (
                    idx < len(old)
                    and old[idx]["role"] == m["role"]
                    and old[idx]["id"] not in used
                    and old[idx]["id"] not in claimed
                ):
                    # Not if a later incoming message is an exact match for it (that one keeps it).
                    key = (old[idx]["role"], old[idx]["content"] or "")
                    if not any((x["role"], x.get("content") or "") == key for x in messages[idx + 1 :]):
                        return old[idx]["id"]
                return uuid.uuid4().hex[:12]

            conn.execute("DELETE FROM messages WHERE thread_id = ?", (thread_id,))
            now = time.time()
            for idx, m in enumerate(messages):
                msg_id = _keep_id(idx, m)
                used.add(msg_id)
                created_at = float(m.get("created_at") or (now + idx * 0.001))
                conn.execute(
                    """
                    INSERT INTO messages (
                        id, thread_id, role, content, reasoning,
                        tool_events_json, status, error, created_at, meta_json, native_key
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        json.dumps(m["meta"]) if m.get("meta") else None,
                        m.get("native_key") or None,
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
