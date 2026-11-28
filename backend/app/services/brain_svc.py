from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import yaml

from app.config import settings
from app.services.chat_store import ChatStore, chat_store as default_chat_store
from app.services.transcript_sync import load_native_transcript


SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
VALID_SCOPES = {"global", "machine", "project"}
VALID_MEMORY_STATUS = {"approved", "pending_review"}
ALL_SKILL_TARGETS = ["antigravity", "claude", "codex", "opencode"]


def _slugify(raw: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", raw.strip().lower()).strip("-_")
    return s[:64] or "untitled"


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            raw_fm = text[4:end]
            body = text[end + 5 :]
            try:
                parsed = yaml.safe_load(raw_fm)
                if isinstance(parsed, dict):
                    return parsed, body.lstrip("\n")
            except Exception:
                pass
    return {}, text


def _dump_frontmatter(meta: dict[str, Any], body: str) -> str:
    fm = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True).strip()
    return f"---\n{fm}\n---\n\n{body.rstrip()}\n"


class BrainService:
    """
    Phase 3 Shared Brain:
    - Common Memory Pool (Markdown files + SQLite FTS5 index + provenance/review queue)
    - Common Skills Registry (Canonical SKILL.md + native symlink sync across all harnesses)
    - Cross-Harness Context Search, Handoff Brief Compiler & External Session Discovery
    - Local Shared-Brain MCP Server status & one-click harness registration
    """

    def __init__(
        self,
        brain_dir: Path | None = None,
        store: ChatStore | None = None,
        home_dir: Path | None = None,
    ) -> None:
        self._brain_dir = brain_dir
        self._store = store
        self._home_dir = home_dir

    @property
    def brain_dir(self) -> Path:
        root = self._brain_dir if self._brain_dir is not None else settings.brain_dir
        root.mkdir(parents=True, exist_ok=True)
        return root

    @property
    def memory_dir(self) -> Path:
        d = self.brain_dir / "memory"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def skills_dir(self) -> Path:
        d = self.brain_dir / "skills"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def store(self) -> ChatStore:
        return self._store if self._store is not None else default_chat_store

    @property
    def home(self) -> Path:
        return self._home_dir if self._home_dir is not None else Path.home()

    def _index_conn(self) -> sqlite3.Connection:
        db = self.brain_dir / "index.db"
        conn = sqlite3.connect(str(db), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                id UNINDEXED,
                title,
                content,
                tags,
                scope UNINDEXED,
                project UNINDEXED
            );
            """
        )
        return conn

    # ------------------------------------------------------------------ #
    # 1. COMMON MEMORY POOL (Markdown + SQLite FTS5)
    # ------------------------------------------------------------------ #

    def _memory_path(self, mem_id: str, scope: str, project: str | None) -> Path:
        if scope == "project":
            proj_slug = _slugify(project or "general")
            folder = self.memory_dir / "projects" / proj_slug
        elif scope == "machine":
            folder = self.memory_dir / "machine"
        else:
            folder = self.memory_dir / "global"
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"{mem_id}.md"

    def _iter_memory_files(self) -> list[Path]:
        return sorted(self.memory_dir.rglob("*.md"))

    def _read_memory_file(self, path: Path) -> dict[str, Any] | None:
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
            meta, body = _parse_frontmatter(raw)
            rel = path.relative_to(self.memory_dir)
            inferred_scope = "global"
            inferred_project = None
            if rel.parts[0] == "machine":
                inferred_scope = "machine"
            elif rel.parts[0] == "projects" and len(rel.parts) >= 3:
                inferred_scope = "project"
                inferred_project = rel.parts[1]

            return {
                "id": str(meta.get("id") or path.stem),
                "title": str(meta.get("title") or path.stem.replace("-", " ").title()),
                "scope": str(meta.get("scope") or inferred_scope),
                "project": meta.get("project") if meta.get("project") is not None else inferred_project,
                "author": str(meta.get("author") or "You"),
                "status": str(meta.get("status") or "approved"),
                "tags": list(meta.get("tags") or []),
                "content": body.strip(),
                "file_path": str(path),
                "created_at": float(meta.get("created_at") or path.stat().st_mtime),
                "updated_at": float(meta.get("updated_at") or path.stat().st_mtime),
            }
        except Exception:
            return None

    def reindex_memories(self) -> int:
        items = [m for p in self._iter_memory_files() if (m := self._read_memory_file(p)) is not None]
        with self._index_conn() as conn:
            conn.execute("DELETE FROM memory_fts")
            for m in items:
                conn.execute(
                    "INSERT INTO memory_fts (id, title, content, tags, scope, project) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        m["id"],
                        m["title"],
                        m["content"],
                        " ".join(m["tags"]),
                        m["scope"],
                        m["project"] or "",
                    ),
                )
            conn.commit()
        return len(items)

    def list_memories(
        self,
        *,
        query: str | None = None,
        scope: str | None = None,
        project: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        all_items = [m for p in self._iter_memory_files() if (m := self._read_memory_file(p)) is not None]
        by_id = {m["id"]: m for m in all_items}

        matched_ids: list[str] | None = None
        clean_q = (query or "").strip()
        if clean_q:
            self.reindex_memories()
            # Build safe FTS5 prefix query
            tokens = [re.sub(r"[^a-zA-Z0-9_-]", "", tok) for tok in clean_q.split()]
            fts_terms = [f'"{t}"*' for t in tokens if t]
            if fts_terms:
                fts_q = " AND ".join(fts_terms)
                try:
                    with self._index_conn() as conn:
                        rows = conn.execute(
                            "SELECT id FROM memory_fts WHERE memory_fts MATCH ? ORDER BY bm25(memory_fts) LIMIT ?",
                            (fts_q, limit),
                        ).fetchall()
                    matched_ids = [r["id"] for r in rows]
                except sqlite3.OperationalError:
                    matched_ids = None

            if matched_ids is None:
                ql = clean_q.lower()
                matched_ids = [
                    m["id"]
                    for m in all_items
                    if ql in m["title"].lower()
                    or ql in m["content"].lower()
                    or any(ql in t.lower() for t in m["tags"])
                ]

        ordered = [by_id[mid] for mid in matched_ids if mid in by_id] if matched_ids is not None else sorted(
            all_items, key=lambda x: x["updated_at"], reverse=True
        )

        results: list[dict[str, Any]] = []
        for m in ordered:
            if scope and scope != "all" and m["scope"] != scope:
                continue
            if project and (m["project"] or "").lower() != project.lower():
                continue
            if status and status != "all" and m["status"] != status:
                continue
            results.append(m)
            if len(results) >= limit:
                break
        return results

    def create_memory(
        self,
        *,
        title: str,
        content: str,
        scope: str = "global",
        project: str | None = None,
        tags: list[str] | None = None,
        author: str = "You",
        status: str = "approved",
    ) -> dict[str, Any]:
        if scope not in VALID_SCOPES:
            raise ValueError(f"Scope must be one of: {', '.join(sorted(VALID_SCOPES))}")
        if status not in VALID_MEMORY_STATUS:
            raise ValueError(f"Status must be one of: {', '.join(sorted(VALID_MEMORY_STATUS))}")
        clean_title = title.strip()
        clean_content = content.strip()
        if not clean_title or not clean_content:
            raise ValueError("Memory title and content are required.")

        now = time.time()
        mem_id = f"mem-{uuid.uuid4().hex[:8]}"
        proj = _slugify(project) if scope == "project" and project else (None if scope != "project" else "general")
        clean_tags = [t.strip() for t in (tags or []) if t.strip()]

        meta = {
            "id": mem_id,
            "title": clean_title,
            "scope": scope,
            "project": proj,
            "author": author.strip() or "You",
            "status": status,
            "tags": clean_tags,
            "created_at": now,
            "updated_at": now,
        }
        path = self._memory_path(mem_id, scope, proj)
        path.write_text(_dump_frontmatter(meta, clean_content), encoding="utf-8")
        self.reindex_memories()
        item = self._read_memory_file(path)
        assert item is not None
        return item

    def _find_memory_path(self, mem_id: str) -> Path | None:
        for p in self._iter_memory_files():
            if p.stem == mem_id:
                return p
            m = self._read_memory_file(p)
            if m and m["id"] == mem_id:
                return p
        return None

    def update_memory(
        self,
        mem_id: str,
        *,
        title: str | None = None,
        content: str | None = None,
        scope: str | None = None,
        project: str | None = None,
        tags: list[str] | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        old_path = self._find_memory_path(mem_id)
        if old_path is None:
            raise KeyError(f"Memory not found: {mem_id}")
        existing = self._read_memory_file(old_path)
        if existing is None:
            raise KeyError(f"Memory unreadable: {mem_id}")

        new_scope = scope if scope is not None else existing["scope"]
        if new_scope not in VALID_SCOPES:
            raise ValueError(f"Invalid scope: {new_scope}")
        new_status = status if status is not None else existing["status"]
        if new_status not in VALID_MEMORY_STATUS:
            raise ValueError(f"Invalid status: {new_status}")

        new_project = (
            _slugify(project)
            if (new_scope == "project" and project is not None)
            else (existing["project"] if new_scope == "project" else None)
        )
        if new_scope == "project" and not new_project:
            new_project = "general"

        meta = {
            "id": existing["id"],
            "title": (title.strip() if title is not None else existing["title"]) or existing["title"],
            "scope": new_scope,
            "project": new_project,
            "author": existing["author"],
            "status": new_status,
            "tags": [t.strip() for t in tags if t.strip()] if tags is not None else existing["tags"],
            "created_at": existing["created_at"],
            "updated_at": time.time(),
        }
        new_body = content.strip() if content is not None else existing["content"]
        new_path = self._memory_path(existing["id"], new_scope, new_project)
        new_path.write_text(_dump_frontmatter(meta, new_body), encoding="utf-8")
        if old_path != new_path and old_path.exists():
            old_path.unlink()
        self.reindex_memories()
        item = self._read_memory_file(new_path)
        assert item is not None
        return item

    def delete_memory(self, mem_id: str) -> bool:
        path = self._find_memory_path(mem_id)
        if path is None:
            raise KeyError(f"Memory not found: {mem_id}")
        path.unlink()
        self.reindex_memories()
        return True

    # ------------------------------------------------------------------ #
    # 2. COMMON SKILLS REGISTRY (Canonical SKILL.md + Harness Symlinks)
    # ------------------------------------------------------------------ #

    def _harness_skill_dirs(self) -> dict[str, Path]:
        return {
            "antigravity": self.home / ".gemini" / "config" / "skills",
            "claude": self.home / ".claude" / "skills",
            "codex": self.home / ".codex" / "skills",
            "opencode": self.home / ".config" / "opencode" / "skills",
        }

    def _skill_dir(self, slug: str) -> Path:
        clean = _slugify(slug)
        if not SLUG_RE.match(clean):
            raise ValueError("Invalid skill slug.")
        return self.skills_dir / clean

    def _skill_sync_status(self, slug: str, canonical_dir: Path, enabled: bool, targets: list[str]) -> dict[str, str]:
        statuses: dict[str, str] = {}
        for hid, root in self._harness_skill_dirs().items():
            link = root / slug
            want = enabled and hid in targets
            if link.is_symlink():
                try:
                    points_to_us = link.resolve() == canonical_dir.resolve()
                except Exception:
                    points_to_us = False
                if points_to_us:
                    statuses[hid] = "synced" if want else "stale"
                else:
                    statuses[hid] = "conflict"
            elif link.exists():
                statuses[hid] = "conflict"
            else:
                statuses[hid] = "pending" if want else "disabled"
        return statuses

    def _read_skill(self, skill_folder: Path) -> dict[str, Any] | None:
        md = skill_folder / "SKILL.md"
        if not md.is_file():
            return None
        try:
            meta, body = _parse_frontmatter(md.read_text(encoding="utf-8", errors="replace"))
            slug = skill_folder.name
            enabled = bool(meta.get("enabled", True))
            targets = list(meta.get("targets") or ALL_SKILL_TARGETS)
            return {
                "slug": slug,
                "name": str(meta.get("name") or slug),
                "description": str(meta.get("description") or ""),
                "body": body.strip(),
                "enabled": enabled,
                "targets": targets,
                "file_path": str(md),
                "updated_at": md.stat().st_mtime,
                "sync_status": self._skill_sync_status(slug, skill_folder, enabled, targets),
            }
        except Exception:
            return None

    def list_skills(self) -> list[dict[str, Any]]:
        skills: list[dict[str, Any]] = []
        for entry in sorted(self.skills_dir.iterdir()):
            if entry.is_dir():
                sk = self._read_skill(entry)
                if sk:
                    skills.append(sk)
        skills.sort(key=lambda s: s["updated_at"], reverse=True)
        return skills

    def sync_skill(self, slug: str) -> dict[str, str]:
        folder = self._skill_dir(slug)
        sk = self._read_skill(folder)
        if sk is None:
            raise KeyError(f"Skill not found: {slug}")
        enabled = sk["enabled"]
        targets = sk["targets"]

        for hid, root in self._harness_skill_dirs().items():
            link = root / folder.name
            want = enabled and hid in targets
            if want:
                root.mkdir(parents=True, exist_ok=True)
                if link.is_symlink():
                    try:
                        if link.resolve() == folder.resolve():
                            continue
                    except Exception:
                        pass
                    # Do not overwrite someone else's symlink
                    continue
                if link.exists():
                    # Do not clobber non-managed directory
                    continue
                os.symlink(folder, link)
            else:
                if link.is_symlink():
                    try:
                        if link.resolve() == folder.resolve():
                            link.unlink()
                    except Exception:
                        pass

        return self._skill_sync_status(folder.name, folder, enabled, targets)

    def sync_all_skills(self) -> list[dict[str, Any]]:
        for sk in self.list_skills():
            self.sync_skill(sk["slug"])
        return self.list_skills()

    def upsert_skill(
        self,
        *,
        slug: str,
        name: str,
        description: str,
        body: str,
        enabled: bool = True,
        targets: list[str] | None = None,
    ) -> dict[str, Any]:
        clean_slug = _slugify(slug or name)
        folder = self._skill_dir(clean_slug)
        folder.mkdir(parents=True, exist_ok=True)

        clean_targets = [t for t in (targets or ALL_SKILL_TARGETS) if t in ALL_SKILL_TARGETS]
        meta = {
            "name": name.strip() or clean_slug,
            "description": description.strip() or f"Shared skill: {clean_slug}",
            "enabled": bool(enabled),
            "targets": clean_targets,
        }
        (folder / "SKILL.md").write_text(_dump_frontmatter(meta, body.strip()), encoding="utf-8")
        self.sync_skill(clean_slug)
        sk = self._read_skill(folder)
        assert sk is not None
        return sk

    def delete_skill(self, slug: str) -> bool:
        folder = self._skill_dir(slug)
        if not folder.is_dir():
            raise KeyError(f"Skill not found: {slug}")
        # Clean up managed symlinks first
        for _, root in self._harness_skill_dirs().items():
            link = root / folder.name
            if link.is_symlink():
                try:
                    if link.resolve() == folder.resolve():
                        link.unlink()
                except Exception:
                    pass
        shutil.rmtree(folder)
        return True

    # ------------------------------------------------------------------ #
    # 3. CROSS-HARNESS CONTEXT SEARCH, HANDOFF BRIEFS & SESSION DISCOVERY
    # ------------------------------------------------------------------ #

    def search_threads(
        self,
        *,
        query: str = "",
        harness_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        threads = self.store.list_threads(harness_id=harness_id if harness_id and harness_id != "all" else None, limit=200)
        q = query.strip().lower()
        results: list[dict[str, Any]] = []

        for t in threads:
            full = self.store.get_thread(t["id"])
            if not full:
                continue
            msgs = full.get("messages") or []
            snippet = ""
            score = 0

            if not q:
                score = 1
                last_asst = next((m["content"] for m in reversed(msgs) if m["role"] == "assistant" and m["content"]), "")
                snippet = last_asst[:220]
            else:
                if q in t["title"].lower():
                    score += 5
                if q in t["workspace_path"].lower():
                    score += 2
                for m in reversed(msgs):
                    txt = m.get("content") or ""
                    if q in txt.lower():
                        score += 3
                        idx = txt.lower().find(q)
                        start = max(0, idx - 60)
                        snippet = txt[start : start + 220].replace("\n", " ")
                        break

            if score > 0:
                results.append(
                    {
                        "id": t["id"],
                        "harness_id": t["harness_id"],
                        "title": t["title"],
                        "workspace_path": t["workspace_path"],
                        "provider_session_id": t["provider_session_id"],
                        "message_count": len(msgs),
                        "updated_at": t["updated_at"],
                        "snippet": snippet,
                        "score": score,
                    }
                )

        results.sort(key=lambda r: (r["score"], r["updated_at"]), reverse=True)
        return results[:limit]

    def compile_handoff_brief(self, thread_id: str, max_chars: int = 12000) -> dict[str, Any]:
        thread = self.store.get_thread(thread_id)
        if thread is None:
            raise KeyError(f"Thread not found: {thread_id}")

        msgs = thread.get("messages") or []
        user_msgs = [m for m in msgs if m["role"] == "user" and (m.get("content") or "").strip()]
        asst_msgs = [m for m in msgs if m["role"] == "assistant" and (m.get("content") or "").strip()]

        goal = user_msgs[0]["content"].strip()[:600] if user_msgs else thread["title"]
        latest_ask = user_msgs[-1]["content"].strip()[:600] if len(user_msgs) > 1 else ""
        latest_answer = asst_msgs[-1]["content"].strip()[:8000] if asst_msgs else ""
        prev_answer = asst_msgs[-2]["content"].strip()[:1200] if len(asst_msgs) > 1 else ""

        tools_seen: list[str] = []
        for m in msgs:
            for te in m.get("tool_events") or []:
                label = f"{te.get('name', 'tool')}: {te.get('summary', '')}".strip(": ")
                if label and label not in tools_seen:
                    tools_seen.append(label[:140])

        lines = [
            f"### Cross-Harness Context Brief (`{thread['harness_id']}` · `{thread['id']}`)",
            f"- **Title**: {thread['title']}",
            f"- **Workspace**: `{thread['workspace_path']}`",
            f"- **Turns**: {len(msgs)} messages ({len(user_msgs)} user, {len(asst_msgs)} assistant)",
            f"- **Initial Goal**: {goal}",
        ]
        if latest_ask:
            lines.append(f"- **Latest User Ask**: {latest_ask}")
        if tools_seen:
            lines.append("- **Recent Tools / Commands**:")
            for item in tools_seen[-6:]:
                lines.append(f"  - `{item}`")
        if prev_answer:
            lines.append("\n#### Earlier Assistant Summary\n")
            lines.append(prev_answer)
        if latest_answer:
            lines.append("\n#### Latest Assistant Response\n")
            lines.append(latest_answer)
        lines.append(
            f"\n*(Deep Pull: Use MCP tool `read_thread_turns(thread_id=\"{thread['id']}\")` if you need earlier full turns.)*"
        )

        markdown = "\n".join(lines)
        if len(markdown) > max_chars:
            markdown = markdown[: max_chars - 24].rstrip() + "\n...(truncated)"

        return {
            "thread_id": thread["id"],
            "harness_id": thread["harness_id"],
            "title": thread["title"],
            "workspace_path": thread["workspace_path"],
            "message_count": len(msgs),
            "brief_markdown": markdown,
        }

    def read_thread_turns(self, thread_id: str, start: int = 0, limit: int = 10) -> dict[str, Any]:
        thread = self.store.get_thread(thread_id)
        if thread is None:
            raise KeyError(f"Thread not found: {thread_id}")
        msgs = thread.get("messages") or []
        safe_start = max(0, start)
        safe_limit = max(1, min(limit, 40))
        sliced = msgs[safe_start : safe_start + safe_limit]
        return {
            "thread_id": thread["id"],
            "harness_id": thread["harness_id"],
            "title": thread["title"],
            "total_messages": len(msgs),
            "start": safe_start,
            "messages": [
                {
                    "index": safe_start + i,
                    "id": m["id"],
                    "role": m["role"],
                    "content": m["content"][:12000],
                    "tools": [f"{t.get('name')}: {t.get('summary')}" for t in (m.get("tool_events") or [])],
                }
                for i, m in enumerate(sliced)
            ],
        }

    def resolve_message_reference(
        self,
        thread_id: str,
        message_id: str,
        include_context: bool = False,
        max_chars: int = 16000,
    ) -> dict[str, Any]:
        thread = self.store.get_thread(thread_id)
        if thread is None:
            raise KeyError(f"Thread not found: {thread_id}")
        msgs = thread.get("messages") or []
        target_idx = None
        target_msg = None
        for idx, m in enumerate(msgs):
            if m["id"] == message_id:
                target_idx = idx
                target_msg = m
                break
        if target_msg is None or target_idx is None:
            raise KeyError(f"Message '{message_id}' not found in thread '{thread_id}'.")

        sections: list[str] = []
        if include_context:
            brief = self.compile_handoff_brief(thread_id, max_chars=2000)
            sections.append(brief["brief_markdown"])

        body = (target_msg.get("content") or "").strip()
        if len(body) > max_chars:
            body = body[:max_chars].rstrip() + "\n...(truncated)"

        header = (
            f"### Referenced Message (`{thread['harness_id']}` · thread `{thread['id']}` · "
            f"msg `{message_id}` · turn #{target_idx + 1}/{len(msgs)} · role `{target_msg['role']}`)\n"
            f"- **Thread**: {thread['title']}\n"
            f"- **Workspace**: `{thread['workspace_path']}`\n\n"
            f"{body}"
        )
        if not include_context:
            header += (
                f"\n\n*(If you need surrounding conversation context, call MCP tool "
                f"`get_thread_brief(thread_id=\"{thread['id']}\")` or "
                f"`read_thread_turns(thread_id=\"{thread['id']}\", start={max(0, target_idx - 2)}, limit=6)`.)*"
            )
        sections.append(header)

        return {
            "thread_id": thread["id"],
            "message_id": message_id,
            "harness_id": thread["harness_id"],
            "title": thread["title"],
            "include_context": include_context,
            "index": target_idx,
            "markdown": "\n\n---\n\n".join(sections),
        }

    def discover_external_sessions(self, limit_per_harness: int = 8) -> list[dict[str, Any]]:
        existing_sids = {
            t["provider_session_id"] for t in self.store.list_threads(limit=500) if t.get("provider_session_id")
        }
        discovered: list[dict[str, Any]] = []

        # 1. Antigravity brain sessions
        brain_root = self.home / ".gemini" / "antigravity" / "brain"
        if brain_root.is_dir():
            candidates = []
            for d in brain_root.iterdir():
                tf = d / ".system_generated" / "logs" / "transcript.jsonl"
                if d.is_dir() and tf.is_file():
                    candidates.append((tf.stat().st_mtime, d.name, tf))
            for mtime, sid, _ in sorted(candidates, reverse=True)[:limit_per_harness]:
                msgs = load_native_transcript("antigravity", sid)
                if not msgs:
                    continue
                first_u = next((m["content"] for m in msgs if m["role"] == "user" and m["content"]), sid)
                discovered.append(
                    {
                        "harness_id": "antigravity",
                        "provider_session_id": sid,
                        "title": first_u.splitlines()[0][:72],
                        "workspace_path": str(self.home),
                        "message_count": len(msgs),
                        "updated_at": mtime,
                        "already_imported": sid in existing_sids,
                    }
                )

        # 2. Claude Code sessions
        claude_root = self.home / ".claude" / "projects"
        if claude_root.is_dir():
            cands = sorted(claude_root.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
            added = 0
            for p in cands:
                if added >= limit_per_harness:
                    break
                sid = p.stem
                if len(sid) < 16 or "agent-" in sid:
                    continue
                msgs = load_native_transcript("claude", sid)
                if not msgs:
                    continue
                first_u = next((m["content"] for m in msgs if m["role"] == "user" and m["content"]), sid)
                discovered.append(
                    {
                        "harness_id": "claude",
                        "provider_session_id": sid,
                        "title": first_u.splitlines()[0][:72],
                        "workspace_path": str(self.home),
                        "message_count": len(msgs),
                        "updated_at": p.stat().st_mtime,
                        "already_imported": sid in existing_sids,
                    }
                )
                added += 1

        # 3. Codex CLI sessions
        codex_root = self.home / ".codex" / "sessions"
        if codex_root.is_dir():
            cands = sorted(codex_root.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
            added = 0
            uuid_re = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
            for p in cands:
                if added >= limit_per_harness:
                    break
                m_uuid = uuid_re.search(p.name)
                if not m_uuid:
                    continue
                sid = m_uuid.group(1)
                msgs = load_native_transcript("codex", sid)
                if not msgs:
                    continue
                first_u = next((m["content"] for m in msgs if m["role"] == "user" and m["content"]), sid)
                discovered.append(
                    {
                        "harness_id": "codex",
                        "provider_session_id": sid,
                        "title": first_u.splitlines()[0][:72],
                        "workspace_path": str(self.home),
                        "message_count": len(msgs),
                        "updated_at": p.stat().st_mtime,
                        "already_imported": sid in existing_sids,
                    }
                )
                added += 1

        discovered.sort(key=lambda x: x["updated_at"], reverse=True)
        return discovered

    def import_external_session(
        self,
        *,
        harness_id: str,
        provider_session_id: str,
        title: str | None = None,
        workspace_path: str | None = None,
    ) -> dict[str, Any]:
        # Avoid duplicate import
        for existing in self.store.list_threads(harness_id=harness_id, limit=500):
            if existing.get("provider_session_id") == provider_session_id:
                full = self.store.get_thread(existing["id"])
                assert full is not None
                return full

        msgs = load_native_transcript(harness_id, provider_session_id)
        if not msgs:
            raise ValueError(f"No readable transcript found for {harness_id} session {provider_session_id}.")

        first_u = next((m["content"] for m in msgs if m["role"] == "user" and m["content"]), provider_session_id)
        thread = self.store.create_thread(
            harness_id=harness_id,
            title=(title or first_u.splitlines()[0][:64]),
            workspace_path=workspace_path or str(self.home),
            provider_session_id=provider_session_id,
        )
        synced = self.store.replace_messages(thread["id"], msgs)
        thread["messages"] = synced
        return thread

    # ------------------------------------------------------------------ #
    # 4. LOCAL SHARED-BRAIN MCP SERVER STATUS & HARNESS REGISTRATION
    # ------------------------------------------------------------------ #

    def mcp_command_spec(self) -> dict[str, Any]:
        backend_root = Path(__file__).resolve().parents[2]
        venv_python = backend_root / ".venv" / "bin" / "python"
        py_bin = str(venv_python if venv_python.is_file() else Path(sys.executable))
        return {
            "server_name": "shared-brain",
            "command": py_bin,
            "args": ["-m", "app.mcp_server"],
            "cwd": str(backend_root),
            "env": {
                "PYTHONPATH": str(backend_root),
                "AOD_DATA_DIR": str(settings.data_dir),
                "AOD_BRAIN_DIR": str(self.brain_dir),
            },
        }

    def get_mcp_status(self) -> dict[str, Any]:
        spec = self.mcp_command_spec()
        harnesses: list[dict[str, Any]] = []

        # 1. Antigravity (~/.gemini/config/mcp_config.json)
        agy_cfg = self.home / ".gemini" / "config" / "mcp_config.json"
        agy_reg = False
        if agy_cfg.is_file():
            try:
                raw = agy_cfg.read_text(encoding="utf-8").strip()
                if raw:
                    agy_reg = "shared-brain" in (json.loads(raw).get("mcpServers") or {})
            except Exception:
                pass
        harnesses.append({"id": "antigravity", "name": "Antigravity", "config_path": str(agy_cfg), "registered": agy_reg})

        # 2. Claude Code (~/.claude.json)
        claude_cfg = self.home / ".claude.json"
        claude_reg = False
        if claude_cfg.is_file():
            try:
                data = json.loads(claude_cfg.read_text(encoding="utf-8"))
                claude_reg = "shared-brain" in (data.get("mcpServers") or {})
            except Exception:
                pass
        harnesses.append({"id": "claude", "name": "Claude Code", "config_path": str(claude_cfg), "registered": claude_reg})

        # 3. Codex CLI (~/.codex/config.toml)
        codex_cfg = self.home / ".codex" / "config.toml"
        codex_reg = False
        if codex_cfg.is_file():
            try:
                codex_reg = "[mcp_servers.shared-brain]" in codex_cfg.read_text(encoding="utf-8")
            except Exception:
                pass
        harnesses.append({"id": "codex", "name": "Codex CLI", "config_path": str(codex_cfg), "registered": codex_reg})

        # 4. OpenCode (~/.config/opencode/opencode.json)
        oc_cfg = self.home / ".config" / "opencode" / "opencode.json"
        oc_reg = False
        if oc_cfg.is_file():
            try:
                data = json.loads(oc_cfg.read_text(encoding="utf-8"))
                oc_reg = "shared-brain" in (data.get("mcp") or {})
            except Exception:
                pass
        harnesses.append({"id": "opencode", "name": "OpenCode", "config_path": str(oc_cfg), "registered": oc_reg})

        return {
            "spec": spec,
            "tools": [
                {"name": "search_threads", "description": "Search cross-harness conversations by keyword or harness"},
                {"name": "get_thread_brief", "description": "Fetch a compact Handoff Brief for any thread"},
                {"name": "read_thread_turns", "description": "Pull specific full message turns on demand"},
                {"name": "get_message", "description": "Resolve a copied @ref(thread=..., msg=...) message reference with optional context"},
                {"name": "search_memory", "description": "Search approved shared memories across global, machine, and project scopes"},
                {"name": "save_memory", "description": "Save a new shared fact/decision into the dashboard review queue"},
            ],
            "harnesses": harnesses,
        }

    def register_mcp(self, harness_id: str) -> dict[str, Any]:
        spec = self.mcp_command_spec()
        entry_std = {
            "command": spec["command"],
            "args": spec["args"],
            "env": spec["env"],
        }

        if harness_id == "antigravity":
            cfg_path = self.home / ".gemini" / "config" / "mcp_config.json"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            data: dict[str, Any] = {}
            if cfg_path.is_file() and cfg_path.read_text(encoding="utf-8").strip():
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
            data.setdefault("mcpServers", {})["shared-brain"] = entry_std
            cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            return {"ok": True, "harness_id": harness_id, "config_path": str(cfg_path)}

        if harness_id == "claude":
            cfg_path = self.home / ".claude.json"
            data = {}
            if cfg_path.is_file() and cfg_path.read_text(encoding="utf-8").strip():
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
            data.setdefault("mcpServers", {})["shared-brain"] = {**entry_std, "type": "stdio"}
            cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            return {"ok": True, "harness_id": harness_id, "config_path": str(cfg_path)}

        if harness_id == "codex":
            cfg_path = self.home / ".codex" / "config.toml"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            existing = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
            if "[mcp_servers.shared-brain]" not in existing:
                args_toml = ", ".join(json.dumps(a) for a in spec["args"])
                env_lines = "\n".join(f'{k} = {json.dumps(v)}' for k, v in spec["env"].items())
                block = (
                    "\n[mcp_servers.shared-brain]\n"
                    f"command = {json.dumps(spec['command'])}\n"
                    f"args = [{args_toml}]\n"
                    "\n[mcp_servers.shared-brain.env]\n"
                    f"{env_lines}\n"
                )
                cfg_path.write_text(existing.rstrip() + "\n" + block, encoding="utf-8")
            return {"ok": True, "harness_id": harness_id, "config_path": str(cfg_path)}

        if harness_id == "opencode":
            cfg_path = self.home / ".config" / "opencode" / "opencode.json"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            data = {}
            if cfg_path.is_file() and cfg_path.read_text(encoding="utf-8").strip():
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
            data.setdefault("$schema", "https://opencode.ai/config.json")
            data.setdefault("mcp", {})["shared-brain"] = {
                "type": "local",
                "command": [spec["command"], *spec["args"]],
                "environment": spec["env"],
                "enabled": True,
            }
            cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            return {"ok": True, "harness_id": harness_id, "config_path": str(cfg_path)}

        raise ValueError(f"Unsupported harness for MCP registration: {harness_id}")


brain_service = BrainService()
