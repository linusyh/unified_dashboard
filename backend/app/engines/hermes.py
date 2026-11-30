"""Hermes Agent (Nous Research, `hermes`) — read-only helpers over its session store.

Verified against Hermes v0.23.5:

* Sessions and messages live in SQLite `$HERMES_HOME/state.db` (default `~/.hermes`), WAL
  mode. Tables `sessions` (id, source, model, cwd, title, started_at, ended_at, end_reason,
  parent_session_id, input/output tokens, last_activity_at, hidden/archived, ...) and
  `messages` (id autoincrement, session_id, role user|assistant|tool, content, tool_calls JSON,
  tool_name, tool_call_id, reasoning / reasoning_content, finish_reason, display_kind,
  display_metadata JSON, active, timestamp). Older installs (schema v6) lack several columns,
  so every query adapts to the columns that exist.
* Rows are written when a step completes (no token streaming in the DB). An assistant row with
  `finish_reason = 'stop'` and no tool calls ends a turn; an interrupted turn ends with an
  assistant row whose `display_metadata` has `"interrupted": true`.
* Context compression ends a session (`end_reason = 'compression'`) and continues in a child
  session (`parent_session_id`); history follows that chain.
* Session ids look like `local-<64 hex>` (gateway-created) or `YYYYMMDD_HHMMSS_xxxxxx`.

The DB is only ever opened read-only (`file:...?mode=ro` URI); Hermes owns every write.
Credential files (`auth.json`, `.env`) are never touched.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .base import NativeSession

# Interactive surfaces; cron/telegram/oneshot/tool sessions stay out of "Resume" by default.
INTERACTIVE_SOURCES = ("cli", "tui", "desktop", "dashboard")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,200}$")


# Model ids the dashboard offers for a non-default provider are "<provider>:<model>".
KNOWN_PROVIDERS = frozenset({
    "openrouter", "anthropic", "openai", "openai-codex", "nous", "custom", "deepseek", "gemini", "google",
    "xai", "zai", "kimi", "minimax", "qwen", "copilot", "ollama", "groq", "mistral", "together", "fireworks",
})  # fmt: skip


def split_model(model: str | None, providers: frozenset[str] | set[str] = KNOWN_PROVIDERS) -> tuple[str | None, str | None]:
    """"openrouter:google/gemini-flash" -> ("openrouter", "google/gemini-flash"); plain ids
    (including OpenRouter-style "vendor/model:free") pass through with no provider."""
    if not model:
        return None, None
    head, sep, rest = model.partition(":")
    if sep and rest and "/" not in head and head in providers:
        return head, rest
    return None, model


def creation_args(model: str | None, effort: str | None, permission_mode: str | None) -> list[str]:
    """`hermes chat` options that are frozen into a NEW session (resume must not repeat them)."""
    args: list[str] = []
    provider, model_id = split_model(model)
    if provider:
        args += ["--provider", provider]
    if model_id:
        args += ["-m", model_id]
    if effort in ("low", "medium", "high", "xhigh", "max"):
        args += ["--reasoning", str(effort)]
    if permission_mode == "bypass":
        args.append("--yolo")
    return args


def hermes_home() -> Path:
    raw = os.environ.get("HERMES_HOME", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".hermes"


def safe_id(sid: str | None) -> bool:
    return bool(sid) and bool(_SAFE_ID_RE.match(str(sid)))


def db_path(home: Path | None = None) -> Path:
    return (home or hermes_home()) / "state.db"


@contextlib.contextmanager
def open_ro(home: Path | None = None) -> Iterator[sqlite3.Connection | None]:
    """Read-only connection (None when there is no store yet). WAL readers never block writers."""
    path = db_path(home)
    if not path.is_file():
        yield None
        return
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0, check_same_thread=False)
    except sqlite3.Error:
        yield None
        return
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = 1")
        yield conn
    finally:
        conn.close()


_COLS: dict[tuple[str, str], set[str]] = {}


def columns(conn: sqlite3.Connection, table: str) -> set[str]:
    key = (str(conn.execute("PRAGMA database_list").fetchone()[2]), table)
    cached = _COLS.get(key)
    if cached is None:
        cached = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}
        if cached:
            _COLS[key] = cached
    return cached


def _sel(cols: set[str], wanted: list[str]) -> str:
    return ", ".join(c if c in cols else f"NULL AS {c}" for c in wanted)


_MSG_COLS = [
    "id", "session_id", "role", "content", "tool_calls", "tool_name", "tool_call_id", "reasoning",
    "reasoning_content", "finish_reason", "display_kind", "display_metadata", "timestamp",
]  # fmt: skip


def _msg_filter(cols: set[str]) -> str:
    out = []
    if "active" in cols:
        out.append("active = 1")
    if "_compressed_summary" in cols:
        out.append("_compressed_summary = 0")
    return (" AND " + " AND ".join(out)) if out else ""


def fetch_rows(
    conn: sqlite3.Connection, session_ids: list[str], after_id: int = 0, limit: int | None = None
) -> list[dict[str, Any]]:
    cols = columns(conn, "messages")
    if not cols or not session_ids:
        return []
    marks = ",".join("?" for _ in session_ids)
    sql = (
        f"SELECT {_sel(cols, _MSG_COLS)} FROM messages WHERE session_id IN ({marks}) AND id > ?"
        f"{_msg_filter(cols)} ORDER BY id"
    )
    if limit:
        sql += f" LIMIT {int(limit)}"
    return [dict(r) for r in conn.execute(sql, (*session_ids, after_id))]


def max_row_id(conn: sqlite3.Connection, session_id: str) -> int:
    row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages WHERE session_id = ?", (session_id,)).fetchone()
    return int(row[0] or 0)


def session_row(conn: sqlite3.Connection, session_id: str) -> dict[str, Any] | None:
    cols = columns(conn, "sessions")
    if not cols:
        return None
    wanted = ["id", "source", "model", "cwd", "title", "started_at", "ended_at", "end_reason", "parent_session_id",
              "input_tokens", "output_tokens", "message_count", "last_activity_at", "estimated_cost_usd",
              "actual_cost_usd"]  # fmt: skip
    row = conn.execute(f"SELECT {_sel(cols, wanted)} FROM sessions WHERE id = ?", (session_id,)).fetchone()
    return dict(row) if row else None


def lineage(conn: sqlite3.Connection, session_id: str) -> list[str]:
    """[oldest ancestor, ..., session_id] following compression continuations only."""
    chain = [session_id]
    cur = session_row(conn, session_id)
    for _ in range(50):
        parent = (cur or {}).get("parent_session_id")
        if not parent or parent in chain:
            break
        prow = session_row(conn, str(parent))
        if prow is None or str(prow.get("end_reason") or "") != "compression":
            break
        chain.insert(0, str(parent))
        cur = prow
    return chain


# ----------------------------------------------------------------------------- row parsing


def _json(raw: Any) -> Any:
    if not raw or not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except ValueError:
        return None


def summarize_args(args: Any) -> str:
    if isinstance(args, str):
        parsed = _json(args)
        args = parsed if isinstance(parsed, dict) else args
    if isinstance(args, dict):
        for key in ("command", "path", "file_path", "query", "url", "pattern", "name", "goal"):
            if args.get(key):
                return f"{key}: {str(args[key])[:240]}"
        return json.dumps(args)[:260]
    return str(args or "")[:260]


def tool_calls_of(row: dict[str, Any]) -> list[dict[str, Any]]:
    calls = _json(row.get("tool_calls"))
    out = []
    for n, call in enumerate(calls if isinstance(calls, list) else []):
        if not isinstance(call, dict):
            continue
        fn = call.get("function") or {}
        out.append(
            {
                "id": str(call.get("id") or call.get("call_id") or f"hermes-{row.get('id')}-{n}"),
                "name": str(fn.get("name") or call.get("name") or "tool"),
                "summary": summarize_args(fn.get("arguments") if fn else call.get("arguments")),
            }
        )
    return out


def reasoning_of(row: dict[str, Any]) -> str:
    return str(row.get("reasoning_content") or row.get("reasoning") or "").strip()


def is_interrupted(row: dict[str, Any]) -> bool:
    meta = _json(row.get("display_metadata"))
    return isinstance(meta, dict) and bool(meta.get("interrupted"))


def is_hidden(row: dict[str, Any]) -> bool:
    return str(row.get("display_kind") or "") == "hidden"


def tool_output(row: dict[str, Any]) -> tuple[str, bool]:
    raw = str(row.get("content") or "")
    parsed = _json(raw)
    is_error = False
    if isinstance(parsed, dict):
        err = parsed.get("error")
        code = parsed.get("exit_code")
        is_error = bool(err) or (isinstance(code, int) and code != 0)
    return raw[:2000], is_error


def _message(role: str, content: str, ts: float, **kw: Any) -> dict[str, Any]:
    return {
        "role": role,
        "content": content,
        "reasoning": kw.get("reasoning", ""),
        "tool_events": kw.get("tool_events", []),
        "status": kw.get("status", "complete"),
        "error": None,
        "created_at": ts,
        **({"native_key": kw["native_key"]} if kw.get("native_key") else {}),
    }



def _row_key(row: dict[str, Any]) -> str | None:
    """Hermes' own message row id: what a resync matches on to keep a message's dashboard id."""
    return f"hermes:{row['id']}" if row.get("id") is not None else None


def rows_to_history(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Dashboard message dicts: one user message per prompt, one assistant message per turn
    (text + reasoning + tool events merged across the turn's steps)."""
    messages: list[dict[str, Any]] = []
    tools: dict[str, dict[str, Any]] = {}
    for row in rows:
        role = row.get("role")
        ts = float(row.get("timestamp") or 0.0)
        if role == "user":
            text = str(row.get("content") or "").strip()
            if text and not is_hidden(row):
                messages.append(_message("user", text, ts, native_key=_row_key(row)))
            continue
        if role == "tool":
            item = tools.get(str(row.get("tool_call_id") or ""))
            if item is not None:
                out, err = tool_output(row)
                item["output"], item["status"] = out, "error" if err else "done"
            continue
        if role != "assistant":
            continue
        text = "" if is_hidden(row) else str(row.get("content") or "").strip()
        reasoning = reasoning_of(row)
        new_tools = []
        for call in tool_calls_of(row):
            item = {**call, "status": "running", "output": ""}
            tools[call["id"]] = item
            new_tools.append(item)
        interrupted = is_interrupted(row)
        if not (text or reasoning or new_tools or interrupted):
            continue
        if messages and messages[-1]["role"] == "assistant":
            last = messages[-1]
            if text:
                last["content"] = f"{last['content']}\n\n{text}" if last["content"] else text
            if reasoning:
                last["reasoning"] = f"{last['reasoning']}\n\n{reasoning}" if last["reasoning"] else reasoning
            last["tool_events"].extend(new_tools)
        else:
            last = _message("assistant", text, ts, reasoning=reasoning, tool_events=new_tools, native_key=_row_key(row))
            messages.append(last)
        if interrupted:
            last["status"] = "cancelled"
    for item in tools.values():
        if item["status"] == "running":
            item["status"] = "done"
    return messages


def load_history(session_id: str, home: Path | None = None) -> list[dict[str, Any]]:
    if not safe_id(session_id):
        return []
    with open_ro(home) as conn:
        if conn is None:
            return []
        try:
            return rows_to_history(fetch_rows(conn, lineage(conn, session_id)))
        except sqlite3.Error:
            return []


def history_signature(session_id: str, home: Path | None = None) -> tuple[Any, ...] | None:
    if not safe_id(session_id):
        return None
    with open_ro(home) as conn:
        if conn is None:
            return None
        try:
            ids = lineage(conn, session_id)
            marks = ",".join("?" for _ in ids)
            cols = columns(conn, "sessions")
            rev = "COALESCE(SUM(transcript_revision), 0)" if "transcript_revision" in cols else "0"
            row = conn.execute(
                f"SELECT (SELECT COUNT(*) FROM messages WHERE session_id IN ({marks})),"
                f" (SELECT COALESCE(MAX(id), 0) FROM messages WHERE session_id IN ({marks})),"
                f" (SELECT {rev} FROM sessions WHERE id IN ({marks}))",
                (*ids, *ids, *ids),
            ).fetchone()
        except sqlite3.Error:
            return None
    return (tuple(ids), int(row[0]), int(row[1]), int(row[2] or 0))


def _src(cols: set[str]) -> str:
    """The surface that created a session: gateway-owned sessions are re-labelled `source =
    'local'`; `created_source` (v0.23+) keeps `cli` / `tui` / `cron` / `telegram` ..."""
    return "COALESCE(created_source, source)" if "created_source" in cols else "source"


def list_sessions(
    workspace: str | None = None,
    limit: int = 50,
    home: Path | None = None,
    sources: tuple[str, ...] | None = INTERACTIVE_SOURCES,
) -> list[NativeSession]:
    """Hermes sessions newest first (interactive ones only by default); compression
    continuations are listed as their live tip only."""
    with open_ro(home) as conn:
        if conn is None:
            return []
        cols = columns(conn, "sessions")
        if not cols:
            return []
        wanted = ["id", "source", "created_source", "cwd", "title", "started_at", "message_count",
                  "last_activity_at", "parent_session_id", "end_reason", "model"]  # fmt: skip
        where = ["COALESCE(message_count, 0) > 0"]
        params: list[Any] = []
        if sources:
            where.append(f"{_src(cols)} IN ({','.join('?' for _ in sources)})")
            params += list(sources)
        for flag in ("hidden", "archived"):
            if flag in cols:
                where.append(f"COALESCE({flag}, 0) = 0")
        where.append("COALESCE(end_reason, '') != 'compression'")
        if workspace and "cwd" in cols:
            ws = os.path.realpath(workspace)
            where.append("(cwd = ? OR cwd LIKE ?)")
            params += [ws, ws.rstrip("/") + "/%"]
        order = "COALESCE(last_activity_at, started_at)" if "last_activity_at" in cols else "started_at"
        try:
            rows = conn.execute(
                f"SELECT {_sel(cols, wanted)} FROM sessions WHERE {' AND '.join(where)} ORDER BY {order} DESC LIMIT ?",
                (*params, max(1, int(limit))),
            ).fetchall()
        except sqlite3.Error:
            return []
        out: list[NativeSession] = []
        for r in rows:
            sid = str(r["id"])
            title = str(r["title"] or "").strip()
            last_ts = r["last_activity_at"]
            if not title or last_ts is None:
                first = conn.execute(
                    "SELECT content FROM messages WHERE session_id = ? AND role = 'user' ORDER BY id LIMIT 1", (sid,)
                ).fetchone()
                if not title and first and first[0]:
                    title = str(first[0]).strip().splitlines()[0][:80]
                if last_ts is None:
                    mx = conn.execute("SELECT MAX(timestamp) FROM messages WHERE session_id = ?", (sid,)).fetchone()
                    last_ts = mx[0] if mx and mx[0] else r["started_at"]
            out.append(
                NativeSession(
                    harness_id="hermes",
                    provider_session_id=sid,
                    title=title or sid,
                    workspace=r["cwd"],
                    updated_at=float(last_ts or r["started_at"] or 0.0),
                    message_count=int(r["message_count"] or 0),
                    extra={"source": r["created_source"] or r["source"], "model": r["model"]},
                )
            )
        return out


def newest_session_since(
    since: float, cwd: str | None, home: Path | None = None, sources: tuple[str, ...] = ("cli", "tui")
) -> str | None:
    """Fallback session discovery: the newest interactive session started after `since` in `cwd`."""
    with open_ro(home) as conn:
        if conn is None:
            return None
        cols = columns(conn, "sessions")
        if not cols:
            return None
        sql = f"SELECT id FROM sessions WHERE started_at >= ? AND {_src(cols)} IN ({','.join('?' for _ in sources)})"
        params: list[Any] = [since, *sources]
        if cwd and "cwd" in cols:
            sql += " AND cwd = ?"
            params.append(os.path.realpath(cwd))
        try:
            row = conn.execute(sql + " ORDER BY started_at DESC LIMIT 1", params).fetchone()
        except sqlite3.Error:
            return None
        return str(row[0]) if row else None


# ----------------------------------------------------------------------------- tail


class StateDbTail:
    """Incremental reader of one session's message rows (by row id), shaped like `JsonlTail`:
    `path` stays None until the session is known, `read_new()` returns new rows, plus a
    synthetic `{"role": "_totals", ...}` record whenever the session's token totals move."""

    def __init__(self, home: Path, session_id: str | None, from_end: bool = True) -> None:
        self.home = home
        self.path: str | None = None
        self.session_id: str | None = None
        self.after_id = 0
        self._totals: tuple[int, int] | None = None
        if session_id and safe_id(session_id):
            self.set_path(session_id, None if from_end else 0)

    def set_path(self, session_id: str, offset: int | None = 0) -> None:
        self.session_id = self.path = session_id
        with open_ro(self.home) as conn:
            if conn is None:
                self.after_id = 0
                return
            try:
                self.after_id = max_row_id(conn, session_id) if offset is None else int(offset)
                row = session_row(conn, session_id)
            except sqlite3.Error:
                return
            if row is not None and offset is None:
                self._totals = (int(row.get("input_tokens") or 0), int(row.get("output_tokens") or 0))

    def read_new(self) -> list[dict[str, Any]]:
        if not self.session_id:
            return []
        with open_ro(self.home) as conn:
            if conn is None:
                return []
            try:
                rows = fetch_rows(conn, [self.session_id], self.after_id)
                srow = session_row(conn, self.session_id)
            except sqlite3.Error:
                return []
        if rows:
            self.after_id = int(rows[-1]["id"])
        if srow is not None:
            totals = (int(srow.get("input_tokens") or 0), int(srow.get("output_tokens") or 0))
            if self._totals is None:
                self._totals = (0, 0)
            if totals != self._totals:
                rows.append({"role": "_totals", "input_delta": totals[0] - self._totals[0],
                             "output_delta": totals[1] - self._totals[1]})  # fmt: skip
                self._totals = totals
        return rows
