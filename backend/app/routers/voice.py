from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
from typing import Any

import httpx
import websockets
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.config import settings
from app.services import voice_svc
from app.services.ws_origin import reject_foreign_origin

router = APIRouter(tags=["voice"])


class Glossary(BaseModel):
    terms: list[str]


class NewClip(BaseModel):
    pcm_b64: str
    context: str = ""
    terms: list[str] = []
    summary: str = ""
    partial: str = ""
    final: str = ""
    reference: str = ""
    language: str | None = None


class ClipUpdate(BaseModel):
    reference: str


@router.get("/api/voice/status")
async def status() -> dict[str, Any]:
    return await voice_svc.server_status()


@router.post("/api/voice/start")
async def start() -> dict[str, Any]:
    return await voice_svc.ensure_server()


@router.get("/api/voice/context")
def context(thread_id: str | None = None) -> dict[str, Any]:
    return voice_svc.build_context(thread_id)


@router.get("/api/voice/glossary")
def get_glossary() -> dict[str, Any]:
    return {"terms": voice_svc.read_glossary()}


@router.put("/api/voice/glossary")
def put_glossary(body: Glossary) -> dict[str, Any]:
    return {"terms": voice_svc.write_glossary(body.terms)}


@router.get("/api/voice/clips")
def clips() -> dict[str, Any]:
    return {"clips": voice_svc.list_clips()}


@router.post("/api/voice/clips")
def create_clip(body: NewClip) -> dict[str, Any]:
    try:
        pcm = base64.b64decode(body.pcm_b64, validate=True)
    except binascii.Error as exc:
        raise HTTPException(400, "pcm_b64 is not base64") from exc
    if not pcm or len(pcm) % 2 or len(pcm) > voice_svc.MAX_CLIP_BYTES:
        raise HTTPException(400, "empty, malformed or too long recording")
    return {"clip": voice_svc.save_clip(pcm, body.model_dump(exclude={"pcm_b64"}))}


@router.patch("/api/voice/clips/{clip_id}")
def patch_clip(clip_id: str, body: ClipUpdate) -> dict[str, Any]:
    try:
        return {"clip": voice_svc.update_clip(clip_id, body.model_dump())}
    except KeyError as exc:
        raise HTTPException(404, "Clip not found") from exc


@router.delete("/api/voice/clips/{clip_id}")
def remove_clip(clip_id: str) -> dict[str, Any]:
    try:
        voice_svc.delete_clip(clip_id)
    except KeyError as exc:
        raise HTTPException(404, "Clip not found") from exc
    return {"deleted": clip_id}


@router.get("/api/voice/clips/{clip_id}/audio")
def clip_audio(clip_id: str) -> FileResponse:
    try:
        path = voice_svc.clip_path(clip_id, ".wav")
    except KeyError as exc:
        raise HTTPException(404, "Clip not found") from exc
    if not path.is_file():
        raise HTTPException(404, "Clip not found")
    return FileResponse(path, media_type="audio/wav")


@router.post("/api/voice/clips/{clip_id}/compare")
async def compare(clip_id: str) -> dict[str, Any]:
    """Re-transcribe one clip with each kind of context, scored against the corrected text."""
    try:
        clip, pcm = voice_svc.read_clip(clip_id)
    except KeyError as exc:
        raise HTTPException(404, "Clip not found") from exc
    terms, summary = clip.get("terms") or [], clip.get("summary") or ""
    vocabulary = f"Vocabulary: {', '.join(terms)}." if terms else ""
    variants = {"none": "", "terms": vocabulary, "summary": summary, "both": clip.get("context") or ""}
    try:
        texts = await voice_svc.transcribe(
            base64.b64encode(pcm).decode(), list(variants.values()), clip.get("language")
        )
    except httpx.HTTPError as exc:
        raise HTTPException(503, "The speech server is not ready; start it and try again") from exc
    ref = clip.get("reference") or ""
    results = []
    for name, text in zip(variants, texts):
        hits, spoken = voice_svc.term_hits(ref, text, terms)
        results.append({
            "variant": name, "text": text,
            "wer": voice_svc.word_errors(ref, text) if ref else None,
            "term_hits": hits, "terms_spoken": spoken,
        })
    return {"clip": voice_svc.update_clip(clip_id, {"results": results})}


@router.websocket("/ws/voice")
async def voice_ws(websocket: WebSocket) -> None:
    """Relay one dictation to the speech server. First client message (JSON):
    {"thread_id"?, "context"?, "language"?}; an explicit context replaces the thread's."""
    if await reject_foreign_origin(websocket):
        return
    await websocket.accept()
    try:
        start = json.loads(await websocket.receive_text())
        text = start.get("context")
        if text is None:
            text = (await asyncio.to_thread(voice_svc.build_context, start.get("thread_id")))["text"]
        state = await voice_svc.ensure_server()
        if state["status"] in ("not_installed", "error"):
            await websocket.send_json({"type": "error", "message": state["error"] or "Speech model failed to load"})
            return
        await websocket.send_json({"type": "context", "text": text})
        upstream = await _connect()
        if upstream is None:
            await websocket.send_json({"type": "error", "message": "The speech server did not start (see voice/server.log)"})
            return
        async with upstream:
            await upstream.send(json.dumps({
                "type": "start", "context": text[: voice_svc.MAX_CONTEXT_CHARS], "language": start.get("language"),
            }))
            await _relay(websocket, upstream)
    except (WebSocketDisconnect, websockets.ConnectionClosed, ValueError):
        pass
    finally:
        with contextlib.suppress(Exception):
            await websocket.close()


async def _connect():
    for _ in range(60):  # the server binds its port within seconds, before loading the model
        try:
            return await websockets.connect(f"ws://127.0.0.1:{settings.voice_port}/stream", max_size=1 << 20)
        except OSError:
            await asyncio.sleep(0.5)
    return None


async def _relay(client: WebSocket, upstream) -> None:
    async def up() -> None:
        while True:
            msg = await client.receive()
            if msg["type"] == "websocket.disconnect":
                return
            if msg.get("bytes") is not None:
                await upstream.send(msg["bytes"])
            elif msg.get("text") is not None:
                await upstream.send(msg["text"])

    async def down() -> None:
        async for msg in upstream:
            await client.send_text(msg if isinstance(msg, str) else msg.decode())

    tasks = [asyncio.create_task(up()), asyncio.create_task(down())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
