from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app.services.artifact_svc import (
    STANDALONE_ARTIFACT_CSP,
    ArtifactNotFoundError,
    ArtifactValidationError,
    ArtifactVersionConflictError,
    artifact_service,
)

router = APIRouter(prefix="/api/artifacts", tags=["artifacts"])


class CreateArtifactRequest(BaseModel):
    title: str
    kind: str = "html"
    files: dict[str, str]
    description: str = ""
    entrypoint: str | None = None
    summary: str = "Initial version"
    author: str = "user"
    author_harness: str | None = None
    thread_id: str | None = None
    message_id: str | None = None
    tags: list[str] = Field(default_factory=list)


class UpdateArtifactMetadataRequest(BaseModel):
    title: str | None = None
    description: str | None = None
    pinned: bool | None = None
    archived: bool | None = None
    tags: list[str] | None = None


class CreateVersionRequest(BaseModel):
    files: dict[str, str] = Field(default_factory=dict)
    delete_files: list[str] = Field(default_factory=list)
    entrypoint: str | None = None
    summary: str = ""
    author: str = "user"
    thread_id: str | None = None
    message_id: str | None = None
    expected_version: int | None = None
    replace_all: bool = False


class RestoreVersionRequest(BaseModel):
    summary: str | None = None
    author: str = "user"


def _handle_error(exc: Exception) -> HTTPException:
    if isinstance(exc, ArtifactNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, ArtifactVersionConflictError):
        return HTTPException(
            status_code=409,
            detail={
                "message": str(exc),
                "expected_version": exc.expected,
                "actual_version": exc.actual,
            },
        )
    if isinstance(exc, ArtifactValidationError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


@router.get("")
async def list_artifacts(
    q: str | None = Query(default=None),
    kind: str | None = Query(default=None),
    thread_id: str | None = Query(default=None),
    include_archived: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict:
    items = artifact_service.list_artifacts(
        q=q,
        kind=kind,
        thread_id=thread_id,
        include_archived=include_archived,
        limit=limit,
    )
    return {"artifacts": items}


@router.post("", status_code=201)
async def create_artifact(payload: CreateArtifactRequest) -> dict:
    try:
        artifact = artifact_service.create_artifact(
            title=payload.title,
            kind=payload.kind,
            files=payload.files,
            description=payload.description,
            entrypoint=payload.entrypoint,
            summary=payload.summary,
            author=payload.author,
            author_harness=payload.author_harness,
            thread_id=payload.thread_id,
            message_id=payload.message_id,
            tags=payload.tags,
        )
    except Exception as exc:
        raise _handle_error(exc) from exc
    return {"artifact": artifact}


@router.get("/{artifact_id}")
async def get_artifact(artifact_id: str) -> dict:
    try:
        artifact = artifact_service.get_artifact(artifact_id, include_files=True)
    except Exception as exc:
        raise _handle_error(exc) from exc
    return {"artifact": artifact}


@router.patch("/{artifact_id}")
async def update_artifact_metadata(artifact_id: str, payload: UpdateArtifactMetadataRequest) -> dict:
    try:
        artifact = artifact_service.update_metadata(
            artifact_id,
            title=payload.title,
            description=payload.description,
            pinned=payload.pinned,
            archived=payload.archived,
            tags=payload.tags,
        )
    except Exception as exc:
        raise _handle_error(exc) from exc
    return {"artifact": artifact}


@router.delete("/{artifact_id}")
async def delete_artifact(artifact_id: str) -> dict:
    ok = artifact_service.delete_artifact(artifact_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Artifact not found: {artifact_id}")
    return {"ok": True}


@router.post("/{artifact_id}/versions", status_code=201)
async def create_artifact_version(artifact_id: str, payload: CreateVersionRequest) -> dict:
    try:
        res = artifact_service.create_version(
            artifact_id,
            files=payload.files,
            delete_files=payload.delete_files,
            entrypoint=payload.entrypoint,
            summary=payload.summary,
            author=payload.author,
            thread_id=payload.thread_id,
            message_id=payload.message_id,
            expected_version=payload.expected_version,
            replace_all=payload.replace_all,
        )
    except Exception as exc:
        raise _handle_error(exc) from exc
    return res


def _render_response(artifact_id: str, version: int | None = None) -> HTMLResponse:
    try:
        doc = artifact_service.render_artifact(artifact_id, version=version)
    except Exception as exc:
        raise _handle_error(exc) from exc
    return HTMLResponse(
        content=doc,
        media_type="text/html; charset=utf-8",
        headers={
            "Content-Security-Policy": STANDALONE_ARTIFACT_CSP,
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


@router.get("/{artifact_id}/render")
async def render_artifact(
    artifact_id: str,
    version: int | None = Query(default=None, ge=1),
) -> HTMLResponse:
    return _render_response(artifact_id, version=version)


@router.get("/{artifact_id}/versions/{version}/render")
async def render_artifact_version(artifact_id: str, version: int) -> HTMLResponse:
    return _render_response(artifact_id, version=version)


@router.get("/{artifact_id}/versions/{version}")
async def get_artifact_version(artifact_id: str, version: int) -> dict:
    try:
        ver = artifact_service.get_version(artifact_id, version, include_files=True)
    except Exception as exc:
        raise _handle_error(exc) from exc
    return {"version": ver}


@router.post("/{artifact_id}/restore/{version}", status_code=201)
async def restore_artifact_version(
    artifact_id: str,
    version: int,
    payload: RestoreVersionRequest | None = None,
) -> dict:
    body = payload or RestoreVersionRequest()
    try:
        res = artifact_service.restore_version(
            artifact_id,
            version,
            summary=body.summary,
            author=body.author,
        )
    except Exception as exc:
        raise _handle_error(exc) from exc
    return res
