from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.services.brain_svc import brain_service


router = APIRouter(tags=["brain"])


class CreateMemoryRequest(BaseModel):
    title: str
    content: str
    scope: str = "global"
    project: str | None = None
    tags: list[str] = []
    author: str = "You"
    status: str = "approved"


class UpdateMemoryRequest(BaseModel):
    title: str | None = None
    content: str | None = None
    scope: str | None = None
    project: str | None = None
    tags: list[str] | None = None
    status: str | None = None


class UpsertSkillRequest(BaseModel):
    slug: str
    name: str
    description: str
    body: str
    enabled: bool = True
    targets: list[str] = ["antigravity", "claude", "codex", "opencode", "hermes"]


class ImportSessionRequest(BaseModel):
    harness_id: str
    provider_session_id: str
    title: str | None = None
    workspace_path: str | None = None


# ---- Memory Pool ---- #


@router.get("/api/brain/memories")
async def list_memories(
    q: str | None = None,
    scope: str | None = None,
    project: str | None = None,
    status: str | None = None,
) -> dict:
    return {
        "memories": brain_service.list_memories(query=q, scope=scope, project=project, status=status),
        "memory_dir": str(brain_service.memory_dir),
    }


@router.post("/api/brain/memories")
async def create_memory(req: CreateMemoryRequest) -> dict:
    try:
        item = brain_service.create_memory(
            title=req.title,
            content=req.content,
            scope=req.scope,
            project=req.project,
            tags=req.tags,
            author=req.author,
            status=req.status,
        )
        return {"memory": item}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.patch("/api/brain/memories/{memory_id}")
async def update_memory(memory_id: str, req: UpdateMemoryRequest) -> dict:
    try:
        item = brain_service.update_memory(
            memory_id,
            title=req.title,
            content=req.content,
            scope=req.scope,
            project=req.project,
            tags=req.tags,
            status=req.status,
        )
        return {"memory": item}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/api/brain/memories/{memory_id}")
async def delete_memory(memory_id: str) -> dict:
    try:
        brain_service.delete_memory(memory_id)
        return {"ok": True, "id": memory_id}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# ---- Skills Registry ---- #


@router.get("/api/brain/skills")
async def list_skills() -> dict:
    return {"skills": brain_service.list_skills(), "skills_dir": str(brain_service.skills_dir)}


@router.post("/api/brain/skills")
async def upsert_skill(req: UpsertSkillRequest) -> dict:
    try:
        sk = brain_service.upsert_skill(
            slug=req.slug,
            name=req.name,
            description=req.description,
            body=req.body,
            enabled=req.enabled,
            targets=req.targets,
        )
        return {"skill": sk}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/brain/skills/sync")
async def sync_skills() -> dict:
    return {"skills": brain_service.sync_all_skills()}


@router.delete("/api/brain/skills/{slug}")
async def delete_skill(slug: str) -> dict:
    try:
        brain_service.delete_skill(slug)
        return {"ok": True, "slug": slug}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# ---- Cross-Harness Context, Briefs & Discovery ---- #


@router.get("/api/brain/context/search")
async def search_context(q: str = "", harness_id: str | None = None, limit: int = 20) -> dict:
    return {"results": brain_service.search_threads(query=q, harness_id=harness_id, limit=limit)}


@router.get("/api/brain/context/brief/{thread_id}")
async def get_handoff_brief(thread_id: str) -> dict:
    try:
        return brain_service.compile_handoff_brief(thread_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/api/brain/context/outline/{thread_id}")
async def get_thread_outline(thread_id: str) -> dict:
    try:
        return brain_service.get_thread_outline(thread_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/api/brain/context/messages/search")
async def search_context_messages(
    q: str = "",
    thread_id: str | None = None,
    harness_id: str | None = None,
    role: str | None = None,
    limit: int = 25,
) -> dict:
    return {
        "results": brain_service.search_messages(
            query=q,
            thread_id=thread_id,
            harness_id=harness_id,
            role=role,
            limit=limit,
        )
    }


@router.get("/api/brain/context/message/{thread_id}/{message_id}")
async def get_full_message(
    thread_id: str,
    message_id: str,
    offset: int = 0,
    limit: int = 0,
    line_start: int | None = None,
    line_end: int | None = None,
) -> dict:
    try:
        return brain_service.read_message_full(
            thread_id,
            message_id,
            offset=offset,
            limit=limit,
            line_start=line_start,
            line_end=line_end,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/api/brain/context/discover")
async def discover_sessions() -> dict:
    return {"sessions": brain_service.discover_external_sessions()}


@router.post("/api/brain/context/import")
async def import_session(req: ImportSessionRequest) -> dict:
    try:
        thread = brain_service.import_external_session(
            harness_id=req.harness_id,
            provider_session_id=req.provider_session_id,
            title=req.title,
            workspace_path=req.workspace_path,
        )
        return {"thread": thread}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---- Local Shared-Brain MCP Server ---- #


@router.get("/api/brain/mcp/status")
async def mcp_status() -> dict:
    return brain_service.get_mcp_status()


@router.post("/api/brain/mcp/register/{harness_id}")
async def register_mcp(harness_id: str) -> dict:
    try:
        res = brain_service.register_mcp(harness_id)
        return {**res, "status": brain_service.get_mcp_status()}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
