from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.config import settings
from app.routers import agents, artifacts, brain, chat, comments, docker_ops, files, harnesses, mcp_http, system, terminal, voice
from app.services.brain_svc import brain_service
from app.services.chat_store import chat_store
from app.services.telemetry import warmup_telemetry


@asynccontextmanager
async def lifespan(_app: FastAPI):
    warmup_telemetry()
    chat_store.recover_stale_runs()
    if settings.seed_home:
        brain_service.ensure_builtin_cli_and_skills()
    agents.start_dispatcher()
    yield
    await agents.stop_dispatcher()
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


_backend_url_written = False


@app.middleware("http")
async def _record_backend_url(request: Request, call_next):
    """Write <data_dir>/run/backend.json once, with the port we are actually serving on
    (dev.sh may fall back from 8420), so `shared-brain send` can find this backend."""
    global _backend_url_written
    if not _backend_url_written:
        server = request.scope.get("server")
        if server and server[1]:
            _backend_url_written = True
            try:
                run_dir = settings.data_dir / "run"
                run_dir.mkdir(parents=True, exist_ok=True)
                (run_dir / "backend.json").write_text(
                    json.dumps({"url": f"http://127.0.0.1:{server[1]}", "pid": os.getpid()}), encoding="utf-8"
                )
            except OSError:
                pass
    return await call_next(request)


@app.get("/api/health")
async def health(request: Request) -> dict:
    return {
        "status": "ok",
        "app": settings.app_name,
        "version": settings.version,
        "phase": 3,
        "tailscale_user": request.headers.get("Tailscale-User-Login"),
        # Lets `shared-brain` find the backend that owns its data dir (live vs a sandbox).
        "data_dir": str(settings.data_dir),
        # Default working directory for new chats (AOD_DEFAULT_CWD; home directory otherwise).
        "default_cwd": settings.default_cwd,
    }


app.include_router(system.router)
app.include_router(agents.router)
app.include_router(docker_ops.router)
app.include_router(harnesses.router)
app.include_router(terminal.router)
app.include_router(chat.router)
app.include_router(comments.router)
app.include_router(brain.router)
app.include_router(mcp_http.router)
app.include_router(files.router)
app.include_router(artifacts.router)
app.include_router(voice.router)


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
