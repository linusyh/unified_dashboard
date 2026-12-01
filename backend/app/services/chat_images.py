"""Images attached to chat messages.

An upload is stored in the dashboard's data dir and named in the prompt as a line
`[Attached image: /abs/path.png]`. The line is part of the text the harness records, so the chat
can show the image again after a transcript re-read, for every harness. Terminal-hosted agents
open the path with their own file tool; engines with structured input also get the image itself.
(The brackets matter: Claude Code's TUI rewrites a paste that is a bare image path.)
"""

from __future__ import annotations

import os
import re
import time
import uuid
from pathlib import Path

from app.config import settings

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGES = 10

_TOKEN_RE = re.compile(r"\[Attached image: (/[^\]\n]+)\]")
# Text the dashboard injects: an image named in there belongs to another conversation.
_INJECTED_RE = re.compile(r"<(shared_context_handoff|forked_conversation_history)>.*?</\1>", re.S)
_NAME_RE = re.compile(r"[0-9a-f]{16}\.(?:png|jpg|gif|webp)")
_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}


def uploads_dir() -> Path:
    return settings.data_dir.expanduser().resolve() / "uploads"


def sniff(data: bytes) -> str | None:
    """File extension from the leading bytes (the client's name and type are not trusted)."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def mime(path: Path) -> str:
    return _MIME[path.suffix]


def save(data: bytes) -> Path:
    ext = sniff(data)
    if ext is None:
        raise ValueError("Not a supported image: use PNG, JPEG, GIF or WebP.")
    folder = uploads_dir() / time.strftime("%Y-%m")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / f"{uuid.uuid4().hex[:16]}{ext}"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return path


def resolve(raw: str) -> Path | None:
    """`raw` as an existing upload, or None (anything outside the uploads folder)."""
    try:
        path = Path(raw).resolve()
        ok = path.is_relative_to(uploads_dir()) and _NAME_RE.fullmatch(path.name) and path.is_file()
    except (OSError, ValueError):
        return None
    return path if ok else None


def with_images(prompt: str, raw_paths: list[str]) -> str:
    """The prompt with one line per attached image. Raises ValueError on an unknown image."""
    if len(raw_paths) > MAX_IMAGES:
        raise ValueError(f"At most {MAX_IMAGES} images per message.")
    tokens = []
    for raw in raw_paths:
        path = resolve(raw)
        if path is None:
            raise ValueError("An attached image is no longer on the server. Remove it and attach it again.")
        tokens.append(f"[Attached image: {path}]")
    return "\n\n".join(p for p in (prompt, "\n".join(tokens)) if p)


def attached(prompt: str) -> list[Path]:
    """Uploads named in the user's own part of a prompt, for engines that take images natively."""
    found: list[Path] = []
    for raw in _TOKEN_RE.findall(_INJECTED_RE.sub("", prompt)):
        path = resolve(raw)
        if path is not None and path not in found:
            found.append(path)
    return found[:MAX_IMAGES]


def title_text(prompt: str) -> str:
    """Prompt text to name a thread after: without the image lines."""
    return _TOKEN_RE.sub("", prompt).strip() or ("Image" if _TOKEN_RE.search(prompt) else "")
