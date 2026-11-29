from __future__ import annotations

import asyncio
import shutil

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect

from app.services.docker_svc import docker_service
from app.services.ws_origin import reject_foreign_origin


router = APIRouter(tags=["docker"])


@router.get("/api/docker/containers")
async def list_containers(all: bool = True) -> dict:
    return await asyncio.to_thread(docker_service.list_containers, all)


@router.get("/api/docker/images")
async def list_images() -> dict:
    return await asyncio.to_thread(docker_service.list_images)


@router.delete("/api/docker/images/{image_id}")
async def delete_image(image_id: str, force: bool = False) -> dict:
    try:
        return await asyncio.to_thread(docker_service.remove_image, image_id, force)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/api/docker/volumes")
async def list_volumes() -> dict:
    return await asyncio.to_thread(docker_service.list_volumes)


@router.delete("/api/docker/volumes/{volume_name}")
async def delete_volume(volume_name: str, force: bool = False) -> dict:
    try:
        return await asyncio.to_thread(docker_service.remove_volume, volume_name, force)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/api/docker/containers/{container_id}/stats")
async def container_stats(container_id: str) -> dict:
    try:
        return await asyncio.to_thread(docker_service.get_stats, container_id)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/api/docker/containers/{container_id}/{action}")
async def container_action(container_id: str, action: str) -> dict:
    try:
        return await asyncio.to_thread(docker_service.run_action, container_id, action)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.websocket("/ws/docker/{container_id}/logs")
async def docker_logs_ws(websocket: WebSocket, container_id: str, tail: int = 200) -> None:
    if await reject_foreign_origin(websocket):
        return
    await websocket.accept()
    docker_bin = shutil.which("docker")
    if not docker_bin:
        await websocket.send_text("[error] docker CLI not found on host\n")
        await websocket.close()
        return

    safe_tail = max(1, min(tail, 1000))
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            docker_bin,
            "logs",
            "--follow",
            "--timestamps",
            "--tail",
            str(safe_tail),
            container_id,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        assert proc.stdout is not None
        while True:
            chunk = await proc.stdout.read(4096)
            if not chunk:
                break
            await websocket.send_text(chunk.decode("utf-8", errors="replace"))
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    except Exception as exc:
        try:
            await websocket.send_text(f"[error] {exc}\n")
        except Exception:
            pass
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
