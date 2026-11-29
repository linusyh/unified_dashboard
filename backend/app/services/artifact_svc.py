from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from app.config import settings

VALID_KINDS = {"html", "svg"}
MAX_FILE_BYTES = 1_000_000
MAX_VERSION_BYTES = 5_000_000
MAX_FILES_PER_VERSION = 32


class ArtifactError(Exception):
    """Base error for artifact operations."""


class ArtifactNotFoundError(ArtifactError):
    """Raised when an artifact or version does not exist."""


class ArtifactVersionConflictError(ArtifactError):
    """Raised when expected_version does not match the current latest version."""

    def __init__(self, artifact_id: str, expected: int, actual: int) -> None:
        self.artifact_id = artifact_id
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"Version conflict for artifact {artifact_id}: expected v{expected}, current is v{actual}"
        )


class ArtifactValidationError(ArtifactError):
    """Raised when artifact input violates schema, path, or size rules."""


def _slugify(raw: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", raw.strip().lower()).strip("-_")
    return s[:64] or "untitled"


def _safe_relpath(raw: str) -> str:
    if not isinstance(raw, str):
        raise ArtifactValidationError("File path must be a string")
    if "\x00" in raw or "\\" in raw:
        raise ArtifactValidationError(f"Invalid file path: {raw!r}")
    cleaned = raw.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/"):
        raise ArtifactValidationError(f"File path must be relative: {raw!r}")
    parts = [p for p in cleaned.split("/") if p != ""]
    if not parts or any(p in (".", "..") for p in parts):
        raise ArtifactValidationError(f"Unsafe file path: {raw!r}")
    return "/".join(parts)


def _default_entrypoint(kind: str, file_paths: list[str]) -> str:
    if kind == "svg":
        for candidate in ("index.svg", "diagram.svg"):
            if candidate in file_paths:
                return candidate
        for path in file_paths:
            if path.lower().endswith(".svg"):
                return path
    else:
        for candidate in ("index.html", "main.html"):
            if candidate in file_paths:
                return candidate
        for path in file_paths:
            if path.lower().endswith(".html"):
                return path
    return file_paths[0]


def _normalize_files(files: dict[str, str]) -> dict[str, str]:
    if not isinstance(files, dict) or not files:
        raise ArtifactValidationError("Artifact must contain at least one file")
    if len(files) > MAX_FILES_PER_VERSION:
        raise ArtifactValidationError(f"Too many files (max {MAX_FILES_PER_VERSION})")
    normalized: dict[str, str] = {}
    total_bytes = 0
    for raw_path, content in files.items():
        path = _safe_relpath(raw_path)
        if not isinstance(content, str):
            raise ArtifactValidationError(f"File content for {path!r} must be a string")
        size = len(content.encode("utf-8"))
        if size > MAX_FILE_BYTES:
            raise ArtifactValidationError(f"File {path!r} exceeds max size ({MAX_FILE_BYTES} bytes)")
        total_bytes += size
        if total_bytes > MAX_VERSION_BYTES:
            raise ArtifactValidationError(f"Total version size exceeds {MAX_VERSION_BYTES} bytes")
        normalized[path] = content
    return normalized


def _build_manifest_and_hash(files: dict[str, str], entrypoint: str) -> tuple[list[dict[str, Any]], str]:
    manifest: list[dict[str, Any]] = []
    hasher = hashlib.sha256()
    hasher.update(f"entrypoint:{entrypoint}\n".encode("utf-8"))
    for path in sorted(files.keys()):
        data = files[path].encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        manifest.append({"path": path, "sha256": digest, "size": len(data)})
        hasher.update(f"{path}:{digest}\n".encode("utf-8"))
    return manifest, hasher.hexdigest()


class ArtifactService:
    """SQLite metadata + immutable versioned directories on disk for interactive agent artifacts."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self._data_dir = data_dir
        self._initialized = False

    @property
    def root_dir(self) -> Path:
        return self._data_dir if self._data_dir is not None else settings.data_dir

    @property
    def db_path(self) -> Path:
        return self.root_dir / "artifacts.db"

    @property
    def artifacts_dir(self) -> Path:
        d = self.root_dir / "artifacts"
        d.mkdir(parents=True, exist_ok=True)
        return d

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
            CREATE TABLE IF NOT EXISTS artifacts (
                id TEXT PRIMARY KEY,
                slug TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT 'html',
                latest_version INTEGER NOT NULL DEFAULT 1,
                thread_id TEXT,
                author_harness TEXT NOT NULL DEFAULT 'user',
                pinned INTEGER NOT NULL DEFAULT 0,
                archived INTEGER NOT NULL DEFAULT 0,
                tags_json TEXT NOT NULL DEFAULT '[]',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS artifact_versions (
                id TEXT PRIMARY KEY,
                artifact_id TEXT NOT NULL REFERENCES artifacts(id) ON DELETE CASCADE,
                version INTEGER NOT NULL,
                parent_version INTEGER,
                entrypoint TEXT NOT NULL,
                files_json TEXT NOT NULL DEFAULT '[]',
                content_hash TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                author TEXT NOT NULL DEFAULT 'user',
                thread_id TEXT,
                message_id TEXT,
                created_at REAL NOT NULL,
                UNIQUE(artifact_id, version)
            );

            CREATE INDEX IF NOT EXISTS idx_artifacts_updated
                ON artifacts(pinned DESC, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_artifact_versions_lookup
                ON artifact_versions(artifact_id, version DESC);
            """
        )

    def _version_dir(self, artifact_id: str, version: int) -> Path:
        return self.artifacts_dir / artifact_id / f"v{version}"

    def _write_version_files(self, artifact_id: str, version: int, files: dict[str, str]) -> Path:
        artifact_root = self.artifacts_dir / artifact_id
        artifact_root.mkdir(parents=True, exist_ok=True)
        target = artifact_root / f"v{version}"
        staging = artifact_root / f".tmp-v{version}-{uuid.uuid4().hex[:8]}"
        staging.mkdir(parents=True, exist_ok=True)
        try:
            for relpath, content in files.items():
                dest = staging / relpath
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")
            staging.rename(target)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return target

    def _read_version_files(self, artifact_id: str, version: int, manifest: list[dict[str, Any]]) -> dict[str, str]:
        vdir = self._version_dir(artifact_id, version)
        result: dict[str, str] = {}
        for item in manifest:
            relpath = _safe_relpath(str(item["path"]))
            fpath = vdir / relpath
            if fpath.is_file():
                result[relpath] = fpath.read_text(encoding="utf-8")
        return result

    @staticmethod
    def _row_to_artifact(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "slug": row["slug"],
            "title": row["title"],
            "description": row["description"],
            "kind": row["kind"],
            "latest_version": int(row["latest_version"]),
            "thread_id": row["thread_id"],
            "author_harness": row["author_harness"],
            "pinned": bool(row["pinned"]),
            "archived": bool(row["archived"]),
            "tags": json.loads(row["tags_json"] or "[]"),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    @staticmethod
    def _row_to_version(row: sqlite3.Row, files: dict[str, str] | None = None) -> dict[str, Any]:
        manifest = json.loads(row["files_json"] or "[]")
        out: dict[str, Any] = {
            "id": row["id"],
            "artifact_id": row["artifact_id"],
            "version": int(row["version"]),
            "parent_version": int(row["parent_version"]) if row["parent_version"] is not None else None,
            "entrypoint": row["entrypoint"],
            "manifest": manifest,
            "content_hash": row["content_hash"],
            "summary": row["summary"],
            "author": row["author"],
            "thread_id": row["thread_id"],
            "message_id": row["message_id"],
            "created_at": float(row["created_at"]),
        }
        if files is not None:
            out["files"] = files
        return out

    def list_artifacts(
        self,
        *,
        q: str | None = None,
        kind: str | None = None,
        thread_id: str | None = None,
        include_archived: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_archived:
            clauses.append("archived = 0")
        if kind:
            clauses.append("kind = ?")
            params.append(kind.lower())
        if thread_id:
            clauses.append("thread_id = ?")
            params.append(thread_id)
        if q and q.strip():
            like = f"%{q.strip().lower()}%"
            clauses.append("(LOWER(title) LIKE ? OR LOWER(description) LIKE ? OR LOWER(tags_json) LIKE ?)")
            params.extend([like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM artifacts {where} ORDER BY pinned DESC, updated_at DESC LIMIT ?"
        params.append(max(1, min(limit, 500)))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_artifact(r) for r in rows]

    def get_artifact(self, artifact_id: str, *, include_files: bool = True) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM artifacts WHERE id = ?", (artifact_id,)).fetchone()
            if not row:
                raise ArtifactNotFoundError(f"Artifact not found: {artifact_id}")
            ver_rows = conn.execute(
                "SELECT * FROM artifact_versions WHERE artifact_id = ? ORDER BY version DESC",
                (artifact_id,),
            ).fetchall()

        artifact = self._row_to_artifact(row)
        versions = [self._row_to_version(vr) for vr in ver_rows]
        artifact["versions"] = versions
        if ver_rows:
            latest_row = ver_rows[0]
            manifest = json.loads(latest_row["files_json"] or "[]")
            files = self._read_version_files(artifact_id, int(latest_row["version"]), manifest) if include_files else None
            artifact["current_version"] = self._row_to_version(latest_row, files=files)
        else:
            artifact["current_version"] = None
        return artifact

    def get_version(self, artifact_id: str, version: int, *, include_files: bool = True) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM artifact_versions WHERE artifact_id = ? AND version = ?",
                (artifact_id, version),
            ).fetchone()
        if not row:
            raise ArtifactNotFoundError(f"Artifact {artifact_id} v{version} not found")
        manifest = json.loads(row["files_json"] or "[]")
        files = self._read_version_files(artifact_id, version, manifest) if include_files else None
        return self._row_to_version(row, files=files)

    def create_artifact(
        self,
        *,
        title: str,
        kind: str = "html",
        files: dict[str, str],
        description: str = "",
        entrypoint: str | None = None,
        summary: str = "Initial version",
        author: str = "user",
        author_harness: str | None = None,
        thread_id: str | None = None,
        message_id: str | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        clean_title = (title or "").strip()
        if not clean_title:
            raise ArtifactValidationError("Title is required")
        clean_kind = (kind or "html").strip().lower()
        if clean_kind not in VALID_KINDS:
            raise ArtifactValidationError(f"Unsupported kind {clean_kind!r}; expected one of {sorted(VALID_KINDS)}")

        normalized = _normalize_files(files)
        ep = _safe_relpath(entrypoint) if entrypoint else _default_entrypoint(clean_kind, sorted(normalized.keys()))
        if ep not in normalized:
            raise ArtifactValidationError(f"Entrypoint {ep!r} is not present in files")

        manifest, content_hash = _build_manifest_and_hash(normalized, ep)
        now = time.time()
        artifact_id = f"art_{uuid.uuid4().hex[:10]}"
        version_id = f"av_{uuid.uuid4().hex[:12]}"
        slug = _slugify(clean_title)
        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()][:20]
        harness = (author_harness or author or "user").strip()

        self._write_version_files(artifact_id, 1, normalized)

        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO artifacts (
                        id, slug, title, description, kind, latest_version,
                        thread_id, author_harness, pinned, archived, tags_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, 0, 0, ?, ?, ?)
                    """,
                    (
                        artifact_id,
                        slug,
                        clean_title,
                        (description or "").strip(),
                        clean_kind,
                        thread_id,
                        harness,
                        json.dumps(clean_tags),
                        now,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO artifact_versions (
                        id, artifact_id, version, parent_version, entrypoint,
                        files_json, content_hash, summary, author, thread_id, message_id, created_at
                    ) VALUES (?, ?, 1, NULL, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        version_id,
                        artifact_id,
                        ep,
                        json.dumps(manifest),
                        content_hash,
                        (summary or "Initial version").strip(),
                        (author or "user").strip(),
                        thread_id,
                        message_id,
                        now,
                    ),
                )
                conn.commit()
        except Exception:
            shutil.rmtree(self.artifacts_dir / artifact_id, ignore_errors=True)
            raise

        return self.get_artifact(artifact_id, include_files=True)

    def create_version(
        self,
        artifact_id: str,
        *,
        files: dict[str, str],
        delete_files: list[str] | None = None,
        entrypoint: str | None = None,
        summary: str = "",
        author: str = "user",
        thread_id: str | None = None,
        message_id: str | None = None,
        expected_version: int | None = None,
        replace_all: bool = False,
        parent_version: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        with self._connect() as conn:
            art_row = conn.execute("SELECT * FROM artifacts WHERE id = ?", (artifact_id,)).fetchone()
            if not art_row:
                raise ArtifactNotFoundError(f"Artifact not found: {artifact_id}")
            latest_num = int(art_row["latest_version"])
            if expected_version is not None and expected_version != latest_num:
                raise ArtifactVersionConflictError(artifact_id, expected_version, latest_num)
            latest_ver_row = conn.execute(
                "SELECT * FROM artifact_versions WHERE artifact_id = ? AND version = ?",
                (artifact_id, latest_num),
            ).fetchone()

        if latest_ver_row is None:
            raise ArtifactNotFoundError(f"Latest version v{latest_num} missing for {artifact_id}")

        prev_manifest = json.loads(latest_ver_row["files_json"] or "[]")
        merged: dict[str, str] = {}
        if not replace_all:
            merged = self._read_version_files(artifact_id, latest_num, prev_manifest)
            for raw_del in delete_files or []:
                merged.pop(_safe_relpath(raw_del), None)

        for raw_path, content in (files or {}).items():
            merged[_safe_relpath(raw_path)] = content

        normalized = _normalize_files(merged)
        prev_ep = str(latest_ver_row["entrypoint"])
        if entrypoint:
            ep = _safe_relpath(entrypoint)
        elif prev_ep in normalized:
            ep = prev_ep
        else:
            ep = _default_entrypoint(str(art_row["kind"]), sorted(normalized.keys()))

        if ep not in normalized:
            raise ArtifactValidationError(f"Entrypoint {ep!r} is not present in files")

        manifest, content_hash = _build_manifest_and_hash(normalized, ep)
        if not force and content_hash == latest_ver_row["content_hash"]:
            artifact = self.get_artifact(artifact_id, include_files=True)
            return {"artifact": artifact, "version": artifact["current_version"], "created": False}

        next_version = latest_num + 1
        version_id = f"av_{uuid.uuid4().hex[:12]}"
        now = time.time()
        parent_v = parent_version if parent_version is not None else latest_num

        self._write_version_files(artifact_id, next_version, normalized)
        try:
            with self._connect() as conn:
                # Re-check inside transaction in case of concurrent writer
                cur = conn.execute("SELECT latest_version FROM artifacts WHERE id = ?", (artifact_id,)).fetchone()
                if not cur:
                    raise ArtifactNotFoundError(f"Artifact not found: {artifact_id}")
                if int(cur["latest_version"]) != latest_num:
                    raise ArtifactVersionConflictError(artifact_id, latest_num, int(cur["latest_version"]))
                conn.execute(
                    """
                    INSERT INTO artifact_versions (
                        id, artifact_id, version, parent_version, entrypoint,
                        files_json, content_hash, summary, author, thread_id, message_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        version_id,
                        artifact_id,
                        next_version,
                        parent_v,
                        ep,
                        json.dumps(manifest),
                        content_hash,
                        (summary or f"Update v{next_version}").strip(),
                        (author or "user").strip(),
                        thread_id,
                        message_id,
                        now,
                    ),
                )
                conn.execute(
                    "UPDATE artifacts SET latest_version = ?, updated_at = ? WHERE id = ?",
                    (next_version, now, artifact_id),
                )
                conn.commit()
        except Exception:
            shutil.rmtree(self._version_dir(artifact_id, next_version), ignore_errors=True)
            raise

        artifact = self.get_artifact(artifact_id, include_files=True)
        return {"artifact": artifact, "version": artifact["current_version"], "created": True}

    def restore_version(
        self,
        artifact_id: str,
        target_version: int,
        *,
        summary: str | None = None,
        author: str = "user",
    ) -> dict[str, Any]:
        target = self.get_version(artifact_id, target_version, include_files=True)
        return self.create_version(
            artifact_id,
            files=target["files"],
            entrypoint=target["entrypoint"],
            summary=(summary or f"Restored from v{target_version}").strip(),
            author=author,
            replace_all=True,
            parent_version=target_version,
            force=True,
        )

    def update_metadata(
        self,
        artifact_id: str,
        *,
        title: str | None = None,
        description: str | None = None,
        pinned: bool | None = None,
        archived: bool | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        updates: list[str] = []
        params: list[Any] = []
        if title is not None:
            clean = title.strip()
            if not clean:
                raise ArtifactValidationError("Title cannot be empty")
            updates.append("title = ?")
            params.append(clean)
            updates.append("slug = ?")
            params.append(_slugify(clean))
        if description is not None:
            updates.append("description = ?")
            params.append(description.strip())
        if pinned is not None:
            updates.append("pinned = ?")
            params.append(1 if pinned else 0)
        if archived is not None:
            updates.append("archived = ?")
            params.append(1 if archived else 0)
        if tags is not None:
            clean_tags = [str(t).strip() for t in tags if str(t).strip()][:20]
            updates.append("tags_json = ?")
            params.append(json.dumps(clean_tags))

        if updates:
            updates.append("updated_at = ?")
            params.append(time.time())
            params.append(artifact_id)
            with self._connect() as conn:
                cur = conn.execute(f"UPDATE artifacts SET {', '.join(updates)} WHERE id = ?", params)
                if cur.rowcount == 0:
                    raise ArtifactNotFoundError(f"Artifact not found: {artifact_id}")
                conn.commit()
        return self.get_artifact(artifact_id, include_files=True)

    def delete_artifact(self, artifact_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM artifacts WHERE id = ?", (artifact_id,))
            conn.commit()
            deleted = cur.rowcount > 0
        if deleted:
            shutil.rmtree(self.artifacts_dir / artifact_id, ignore_errors=True)
        return deleted


artifact_service = ArtifactService()
