"""Web file manager API (the Files tab): browse anywhere, change only inside $HOME.

All path rules live in `app.services.file_policy`. Deletes go to the freedesktop Trash
(~/.local/share/Trash, the same one GNOME Files uses) unless `permanent` is set. Uploads are a
raw request body per file (no multipart dependency).
"""

from __future__ import annotations

import asyncio
import datetime
import os
import shutil
import stat
import urllib.parse
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.services import file_policy as policy
from app.services.file_policy import PolicyError

router = APIRouter(tags=["files"])

MAX_TEXT_BYTES = 2 * 1024 * 1024  # viewer/editor limit
MAX_UPLOAD_BYTES = 4 * 1024 * 1024 * 1024


def _err(exc: Exception) -> HTTPException:
    if isinstance(exc, PolicyError):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, FileNotFoundError):
        return HTTPException(status_code=404, detail=f"Not found: {exc.filename or exc}")
    if isinstance(exc, FileExistsError):
        return HTTPException(status_code=409, detail=f"Already exists: {exc.filename or exc}")
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail=f"Permission denied: {exc.filename or exc}")
    if isinstance(exc, (NotADirectoryError, IsADirectoryError, ValueError)):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


def _entry(path: Path) -> dict[str, Any]:
    try:
        st = path.lstat()
    except OSError:
        return {"name": path.name, "path": str(path), "type": "other", "size": 0, "mtime": 0, "mode": "", "blocked": None}
    kind = "dir" if stat.S_ISDIR(st.st_mode) else "file" if stat.S_ISREG(st.st_mode) else "other"
    target = None
    if stat.S_ISLNK(st.st_mode):
        kind = "symlink"
        try:
            target = os.readlink(path)
            if path.is_dir():
                kind = "symlink-dir"
        except OSError:
            pass
    try:
        reason = policy.blocked_reason(path.resolve())
    except OSError:
        reason = None
    return {
        "name": path.name,
        "path": str(path),
        "type": kind,
        "size": st.st_size,
        "mtime": st.st_mtime,
        "mode": stat.filemode(st.st_mode),
        "target": target,
        "blocked": reason,
    }


def _list(raw: str) -> dict[str, Any]:
    path = policy.resolve(raw)
    policy.check_listable(path)
    if not path.is_dir():
        raise NotADirectoryError(f"Not a folder: {path}")
    entries = []
    with os.scandir(path) as it:
        for de in it:
            entries.append(_entry(Path(de.path)))
    entries.sort(key=lambda e: (e["type"] not in ("dir", "symlink-dir"), e["name"].lower()))
    return {
        "path": str(path),
        "parent": str(path.parent) if path != path.parent else None,
        "writable": policy.is_writable(path),
        "home": str(policy.home()),
        "entries": entries,
    }


@router.get("/api/files/list")
async def list_dir(path: str = "~") -> dict:
    try:
        return await asyncio.to_thread(_list, path)
    except Exception as exc:
        raise _err(exc) from exc


@router.get("/api/files/read")
async def read_file(path: str) -> dict:
    """Text content for the viewer/editor (2 MB max); binary files are reported, not sent."""

    def go() -> dict[str, Any]:
        p = policy.resolve(path)
        policy.check_read(p)
        if not p.is_file():
            raise IsADirectoryError(f"Not a file: {p}")
        st = p.stat()
        with p.open("rb") as fh:
            data = fh.read(MAX_TEXT_BYTES + 1)
        truncated = len(data) > MAX_TEXT_BYTES
        data = data[:MAX_TEXT_BYTES]
        binary = b"\x00" in data[:8192]
        text = None
        if not binary:
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                binary = True
        return {
            "path": str(p),
            "size": st.st_size,
            "mtime": st.st_mtime,
            "binary": binary,
            "truncated": truncated,
            "content": text,
            "writable": policy.is_writable(p) and not truncated and not binary,
        }

    try:
        return await asyncio.to_thread(go)
    except Exception as exc:
        raise _err(exc) from exc


@router.get("/api/files/download")
async def download(path: str, inline: bool = False) -> FileResponse:
    try:
        p = policy.resolve(path)
        policy.check_read(p)
        if not p.is_file():
            raise IsADirectoryError(f"Not a file: {p}")
    except Exception as exc:
        raise _err(exc) from exc
    disposition = "inline" if inline else "attachment"
    return FileResponse(
        p,
        filename=p.name,
        content_disposition_type=disposition,
        headers={"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox"},
    )


class PathBody(BaseModel):
    path: str


class RenameBody(BaseModel):
    path: str
    new_name: str


class TransferBody(BaseModel):
    sources: list[str]
    dest_dir: str
    overwrite: bool = False


class DeleteBody(BaseModel):
    paths: list[str]
    permanent: bool = False


class WriteBody(BaseModel):
    path: str
    content: str
    expected_mtime: float | None = None  # refuse if the file changed since it was opened
    create: bool = False


def _valid_name(name: str) -> str:
    name = name.strip()
    if not name or name in (".", "..") or "/" in name or "\x00" in name:
        raise ValueError("Invalid name.")
    return name


@router.post("/api/files/mkdir")
async def mkdir(body: PathBody) -> dict:
    try:
        p = Path(os.path.expanduser(body.path))
        parent = policy.resolve(str(p.parent))
        target = parent / _valid_name(p.name)
        policy.check_write(target)
        target.mkdir()
        return {"entry": _entry(target)}
    except Exception as exc:
        raise _err(exc) from exc


@router.post("/api/files/rename")
async def rename(body: RenameBody) -> dict:
    try:
        src = Path(os.path.expanduser(body.path))
        if not src.is_absolute():
            raise PolicyError("Paths must be absolute.")
        policy.check_write(src.parent.resolve() / src.name)  # the entry itself (a link, not its target)
        dest = src.parent.resolve() / _valid_name(body.new_name)
        policy.check_write(dest)
        if dest.exists() or dest.is_symlink():
            raise FileExistsError(str(dest))
        os.rename(src.parent.resolve() / src.name, dest)
        return {"entry": _entry(dest)}
    except Exception as exc:
        raise _err(exc) from exc


def _transfer(body: TransferBody, move: bool) -> dict[str, Any]:
    dest_dir = policy.resolve(body.dest_dir)
    policy.check_write(dest_dir / "_")  # the destination folder must accept new entries
    if not dest_dir.is_dir():
        raise NotADirectoryError(f"Not a folder: {dest_dir}")
    plan: list[tuple[Path, Path]] = []
    conflicts: list[str] = []
    for raw in body.sources:
        src_link = Path(os.path.expanduser(raw))
        if not src_link.is_absolute():
            raise PolicyError("Paths must be absolute.")
        src = src_link.parent.resolve() / src_link.name  # keep a symlink itself, not its target
        policy.check_tree(src, write=move)
        if not src.exists() and not src.is_symlink():
            raise FileNotFoundError(str(src))
        dest = dest_dir / src.name
        if src == dest:
            raise ValueError(f"{src.name}: source and destination are the same.")
        if src.is_dir() and not src.is_symlink() and policy._under(dest_dir, src.resolve()):
            raise ValueError(f"Can't put {src.name} inside itself.")
        policy.check_write(dest)
        if dest.exists() or dest.is_symlink():
            conflicts.append(src.name)
        plan.append((src, dest))
    if conflicts and not body.overwrite:
        raise FileExistsError(", ".join(conflicts))
    done = []
    for src, dest in plan:
        if dest.exists() or dest.is_symlink():
            _remove(dest)
        if move:
            shutil.move(str(src), str(dest))
        elif src.is_dir() and not src.is_symlink():
            shutil.copytree(src, dest, symlinks=True)
        else:
            shutil.copy2(src, dest, follow_symlinks=False)
        done.append(str(dest))
    return {"done": done}


@router.post("/api/files/copy")
async def copy(body: TransferBody) -> dict:
    try:
        return await asyncio.to_thread(_transfer, body, False)
    except Exception as exc:
        raise _err(exc) from exc


@router.post("/api/files/move")
async def move(body: TransferBody) -> dict:
    try:
        return await asyncio.to_thread(_transfer, body, True)
    except Exception as exc:
        raise _err(exc) from exc


def _remove(p: Path) -> None:
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p)
    else:
        p.unlink()


def _trash(p: Path) -> Path:
    """Move to the freedesktop Trash (files/ + info/<name>.trashinfo)."""
    trash = policy.home() / ".local" / "share" / "Trash"
    files, info = trash / "files", trash / "info"
    files.mkdir(parents=True, exist_ok=True)
    info.mkdir(parents=True, exist_ok=True)
    name, n = p.name, 1
    while (files / name).exists() or (files / name).is_symlink() or (info / f"{name}.trashinfo").exists():
        n += 1
        name = f"{p.name}.{n}"
    stamp = datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    (info / f"{name}.trashinfo").write_text(
        f"[Trash Info]\nPath={urllib.parse.quote(str(p))}\nDeletionDate={stamp}\n"
    )
    shutil.move(str(p), str(files / name))
    return files / name


@router.post("/api/files/delete")
async def delete(body: DeleteBody) -> dict:
    def go() -> dict[str, Any]:
        targets = []
        for raw in body.paths:
            link = Path(os.path.expanduser(raw))
            if not link.is_absolute():
                raise PolicyError("Paths must be absolute.")
            p = link.parent.resolve() / link.name
            policy.check_tree(p, write=True)
            if not p.exists() and not p.is_symlink():
                raise FileNotFoundError(str(p))
            targets.append(p)
        for p in targets:
            _remove(p) if body.permanent else _trash(p)
        return {"deleted": [str(p) for p in targets], "permanent": body.permanent}

    try:
        return await asyncio.to_thread(go)
    except Exception as exc:
        raise _err(exc) from exc


@router.put("/api/files/write")
async def write(body: WriteBody) -> dict:
    def go() -> dict[str, Any]:
        link = Path(os.path.expanduser(body.path))
        if not link.is_absolute():
            raise PolicyError("Paths must be absolute.")
        p = link.resolve()
        policy.check_write(p)
        if p.exists():
            if body.create:
                raise FileExistsError(str(p))
            if body.expected_mtime is not None and abs(p.stat().st_mtime - body.expected_mtime) > 1e-6:
                raise FileExistsError(f"{p} changed on disk since you opened it")
        elif not body.create:
            raise FileNotFoundError(str(p))
        tmp = p.with_name(f".{p.name}.aod-tmp")
        tmp.write_text(body.content, encoding="utf-8")
        if p.exists():
            shutil.copymode(p, tmp)
        os.replace(tmp, p)
        return {"entry": _entry(p), "mtime": p.stat().st_mtime}

    try:
        return await asyncio.to_thread(go)
    except Exception as exc:
        raise _err(exc) from exc


@router.put("/api/files/upload")
async def upload(request: Request, dir: str, name: str, overwrite: bool = False) -> dict:
    """Raw request body -> <dir>/<name> (streamed to a temp file, then renamed)."""
    try:
        folder = policy.resolve(dir)
        target = folder / _valid_name(name)
        policy.check_write(target)
        if not folder.is_dir():
            raise NotADirectoryError(f"Not a folder: {folder}")
        if (target.exists() or target.is_symlink()) and not overwrite:
            raise FileExistsError(str(target))
    except Exception as exc:
        raise _err(exc) from exc
    tmp = folder / f".{target.name}.aod-upload"
    written = 0
    try:
        with tmp.open("wb") as fh:
            async for chunk in request.stream():
                written += len(chunk)
                if written > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="Upload too large.")
                fh.write(chunk)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return {"entry": _entry(target)}
