from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.config import settings
from app.routers import brain, chat, comments, docker_ops, harnesses, system, terminal
from app.services.brain_svc import brain_service
from app.services.chat_store import chat_store
from app.services.telemetry import warmup_telemetry


@asynccontextmanager
async def lifespan(_app: FastAPI):
    warmup_telemetry()
    chat_store.recover_stale_runs()
    brain_service.ensure_builtin_cli_and_skills()
    yield
    # Stop servers/processes the live engines started (never ones they didn't).
    from app.engines import shutdown_all

    await shutdown_all()


app = FastAPI(
    title=settings.app_name,
    version=settings.version,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://127.0.0.1:5173",
        "http://localhost:5173",
        "http://127.0.0.1:8420",
        "http://localhost:8420",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/health")
async def health(request: Request) -> dict:
    return {
        "status": "ok",
        "app": settings.app_name,
        "version": settings.version,
        "phase": 3,
        "tailscale_user": request.headers.get("Tailscale-User-Login"),
    }


app.include_router(system.router)
app.include_router(docker_ops.router)
app.include_router(harnesses.router)
app.include_router(terminal.router)
app.include_router(chat.router)
app.include_router(comments.router)
app.include_router(brain.router)


if settings.frontend_dist.is_dir():
    assets_dir = settings.frontend_dist / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    index_file = settings.frontend_dist / "index.html"

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str):
        candidate = (settings.frontend_dist / full_path).resolve()
        if full_path and candidate.is_file() and settings.frontend_dist.resolve() in candidate.parents:
            return FileResponse(candidate)
        return FileResponse(index_file)
