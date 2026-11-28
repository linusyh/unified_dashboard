from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

from app.config import settings


SET_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
STATE_FILENAME = "_state.json"


def validate_set_name(name: str) -> str:
    clean = name.strip()
    if not SET_NAME_RE.match(clean) or clean.startswith("_"):
        raise ValueError("Comment set name must be 1-64 chars (letters, digits, '-', '_'), not starting with '_'.")
    return clean


class CommentsService:
    """File-backed UI review comment sets stored as readable JSON files in `.comments/`."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self._base_dir = base_dir

    @property
    def base_dir(self) -> Path:
        root = self._base_dir if self._base_dir is not None else settings.comments_dir
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _state_file(self) -> Path:
        return self.base_dir / STATE_FILENAME

    def _set_file(self, set_name: str) -> Path:
        safe = validate_set_name(set_name)
        return self.base_dir / f"{safe}.json"

    def _read_json(self, path: Path) -> dict[str, Any]:
        return json.loads(path.read_text(encoding="utf-8"))

    def _write_json(self, path: Path, payload: dict[str, Any]) -> None:
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(path)

    def _ensure_default_set(self) -> None:
        existing = [p for p in self.base_dir.glob("*.json") if p.name != STATE_FILENAME]
        if not existing:
            now = time.time()
            self._write_json(
                self._set_file("default"),
                {
                    "name": "default",
                    "description": "Default UI review comments",
                    "created_at": now,
                    "updated_at": now,
                    "comments": [],
                },
            )
            self._write_json(self._state_file(), {"active_set": "default"})

    def get_active_set_name(self) -> str:
        self._ensure_default_set()
        sf = self._state_file()
        if sf.is_file():
            try:
                active = self._read_json(sf).get("active_set")
                if isinstance(active, str) and self._set_file(active).is_file():
                    return active
            except Exception:
                pass
        first = sorted(p.stem for p in self.base_dir.glob("*.json") if p.name != STATE_FILENAME)
        active = first[0] if first else "default"
        self._write_json(sf, {"active_set": active})
        return active

    def set_active_set(self, set_name: str) -> str:
        safe = validate_set_name(set_name)
        if not self._set_file(safe).is_file():
            raise KeyError(f"Comment set not found: {safe}")
        self._write_json(self._state_file(), {"active_set": safe})
        return safe

    def list_sets(self) -> dict[str, Any]:
        self._ensure_default_set()
        active = self.get_active_set_name()
        sets: list[dict[str, Any]] = []
        for path in sorted(self.base_dir.glob("*.json")):
            if path.name == STATE_FILENAME:
                continue
            try:
                data = self._read_json(path)
                comments = data.get("comments") or []
                open_count = sum(1 for c in comments if c.get("status", "open") == "open")
                sets.append(
                    {
                        "name": data.get("name") or path.stem,
                        "description": data.get("description") or "",
                        "file_path": str(path),
                        "total_count": len(comments),
                        "open_count": open_count,
                        "updated_at": data.get("updated_at") or path.stat().st_mtime,
                    }
                )
            except Exception:
                continue
        sets.sort(key=lambda s: s["updated_at"], reverse=True)
        return {"active_set": active, "comments_dir": str(self.base_dir), "sets": sets}

    def create_set(self, name: str, description: str = "", activate: bool = True) -> dict[str, Any]:
        safe = validate_set_name(name)
        path = self._set_file(safe)
        if path.is_file():
            raise FileExistsError(f"Comment set '{safe}' already exists.")
        now = time.time()
        payload = {
            "name": safe,
            "description": description.strip(),
            "created_at": now,
            "updated_at": now,
            "comments": [],
        }
        self._write_json(path, payload)
        if activate:
            self.set_active_set(safe)
        return {**payload, "file_path": str(path)}

    def delete_set(self, name: str) -> dict[str, Any]:
        safe = validate_set_name(name)
        path = self._set_file(safe)
        if not path.is_file():
            raise KeyError(f"Comment set not found: {safe}")
        path.unlink()
        self._ensure_default_set()
        new_active = self.get_active_set_name()
        return {"ok": True, "deleted": safe, "active_set": new_active}

    def get_set(self, set_name: str) -> dict[str, Any]:
        safe = validate_set_name(set_name)
        path = self._set_file(safe)
        if not path.is_file():
            raise KeyError(f"Comment set not found: {safe}")
        data = self._read_json(path)
        data["name"] = data.get("name") or safe
        data["file_path"] = str(path)
        data["comments"] = data.get("comments") or []
        return data

    def get_active_set(self) -> dict[str, Any]:
        return self.get_set(self.get_active_set_name())

    def add_comment(
        self,
        set_name: str,
        *,
        tab: str,
        selector: str,
        element_tag: str,
        element_label: str,
        element_text: str,
        rect: dict[str, float] | None,
        body: str,
        author: str = "You",
    ) -> dict[str, Any]:
        clean_body = body.strip()
        if not clean_body:
            raise ValueError("Comment body cannot be empty.")

        data = self.get_set(set_name)
        now = time.time()
        comment = {
            "id": f"c-{uuid.uuid4().hex[:8]}",
            "tab": tab,
            "selector": selector,
            "element_tag": element_tag,
            "element_label": element_label[:120],
            "element_text": element_text[:240],
            "rect": rect or {},
            "author": author.strip() or "You",
            "body": clean_body,
            "status": "open",
            "created_at": now,
            "updated_at": now,
            "replies": [],
        }
        data["comments"].append(comment)
        data["updated_at"] = now
        self._save_set_dict(set_name, data)
        return comment

    def update_comment(
        self,
        set_name: str,
        comment_id: str,
        *,
        status: str | None = None,
        body: str | None = None,
    ) -> dict[str, Any]:
        data = self.get_set(set_name)
        now = time.time()
        for item in data["comments"]:
            if item["id"] == comment_id:
                if status is not None:
                    if status not in ("open", "resolved"):
                        raise ValueError("Status must be 'open' or 'resolved'.")
                    item["status"] = status
                if body is not None:
                    clean = body.strip()
                    if not clean:
                        raise ValueError("Comment body cannot be empty.")
                    item["body"] = clean
                item["updated_at"] = now
                data["updated_at"] = now
                self._save_set_dict(set_name, data)
                return item
        raise KeyError(f"Comment not found: {comment_id}")

    def delete_comment(self, set_name: str, comment_id: str) -> bool:
        data = self.get_set(set_name)
        before = len(data["comments"])
        data["comments"] = [c for c in data["comments"] if c["id"] != comment_id]
        if len(data["comments"]) == before:
            raise KeyError(f"Comment not found: {comment_id}")
        data["updated_at"] = time.time()
        self._save_set_dict(set_name, data)
        return True

    def add_reply(
        self,
        set_name: str,
        comment_id: str,
        *,
        body: str,
        author: str = "You",
        author_type: str = "user",
    ) -> dict[str, Any]:
        clean_body = body.strip()
        if not clean_body:
            raise ValueError("Reply body cannot be empty.")
        if author_type not in ("user", "agent"):
            raise ValueError("author_type must be 'user' or 'agent'.")

        data = self.get_set(set_name)
        now = time.time()
        for item in data["comments"]:
            if item["id"] == comment_id:
                reply = {
                    "id": f"r-{uuid.uuid4().hex[:8]}",
                    "author": author.strip() or ("Gemini 4 Neon Agent" if author_type == "agent" else "You"),
                    "author_type": author_type,
                    "body": clean_body,
                    "created_at": now,
                }
                item.setdefault("replies", []).append(reply)
                item["updated_at"] = now
                data["updated_at"] = now
                self._save_set_dict(set_name, data)
                return reply
        raise KeyError(f"Comment not found: {comment_id}")

    def _save_set_dict(self, set_name: str, data: dict[str, Any]) -> None:
        to_write = {k: v for k, v in data.items() if k != "file_path"}
        self._write_json(self._set_file(set_name), to_write)


comments_service = CommentsService()
