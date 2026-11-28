from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.services.comments_svc import comments_service


router = APIRouter(tags=["comments"])


class CreateSetRequest(BaseModel):
    name: str
    description: str = ""
    activate: bool = True


class CreateCommentRequest(BaseModel):
    tab: str
    selector: str
    element_tag: str
    element_label: str = ""
    element_text: str = ""
    rect: dict[str, float] | None = None
    body: str
    author: str = "You"


class UpdateCommentRequest(BaseModel):
    status: str | None = None
    body: str | None = None


class CreateReplyRequest(BaseModel):
    body: str
    author: str = "You"
    author_type: str = "user"  # "user" | "agent"


@router.get("/api/comments/sets")
async def list_comment_sets() -> dict:
    return comments_service.list_sets()


@router.get("/api/comments/active")
async def get_active_comment_set() -> dict:
    return comments_service.get_active_set()


@router.post("/api/comments/sets")
async def create_comment_set(req: CreateSetRequest) -> dict:
    try:
        return {"set": comments_service.create_set(req.name, req.description, req.activate)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/api/comments/sets/{set_name}/activate")
async def activate_comment_set(set_name: str) -> dict:
    try:
        active = comments_service.set_active_set(set_name)
        return {"active_set": active, "set": comments_service.get_set(active)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/api/comments/sets/{set_name}")
async def get_comment_set(set_name: str) -> dict:
    try:
        return comments_service.get_set(set_name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/api/comments/sets/{set_name}")
async def delete_comment_set(set_name: str) -> dict:
    try:
        return comments_service.delete_set(set_name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/api/comments/sets/{set_name}/items")
async def create_comment(set_name: str, req: CreateCommentRequest) -> dict:
    try:
        comment = comments_service.add_comment(
            set_name,
            tab=req.tab,
            selector=req.selector,
            element_tag=req.element_tag,
            element_label=req.element_label,
            element_text=req.element_text,
            rect=req.rect,
            body=req.body,
            author=req.author,
        )
        return {"comment": comment}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.patch("/api/comments/sets/{set_name}/items/{comment_id}")
async def patch_comment(set_name: str, comment_id: str, req: UpdateCommentRequest) -> dict:
    try:
        comment = comments_service.update_comment(
            set_name,
            comment_id,
            status=req.status,
            body=req.body,
        )
        return {"comment": comment}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/api/comments/sets/{set_name}/items/{comment_id}")
async def remove_comment(set_name: str, comment_id: str) -> dict:
    try:
        comments_service.delete_comment(set_name, comment_id)
        return {"ok": True, "id": comment_id}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/api/comments/sets/{set_name}/items/{comment_id}/replies")
async def create_reply(set_name: str, comment_id: str, req: CreateReplyRequest) -> dict:
    try:
        reply = comments_service.add_reply(
            set_name,
            comment_id,
            body=req.body,
            author=req.author,
            author_type=req.author_type,
        )
        return {"reply": reply}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
