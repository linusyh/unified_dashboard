from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.services.harness_svc import harness_registry
from app.services.tmux_pty import ensure_tmux_session


router = APIRouter(tags=["harnesses"])


class LaunchHarnessRequest(BaseModel):
    mode: str = "cli"  # "cli" or "login"
    session_name: str | None = None
    cwd: str | None = None


@router.get("/api/harnesses")
async def list_harnesses() -> dict:
    statuses = await harness_registry.get_all_statuses()
    return {"harnesses": statuses}


@router.post("/api/harnesses/{harness_id}/terminal")
async def launch_harness_terminal(harness_id: str, req: LaunchHarnessRequest) -> dict:
    adapter = harness_registry.get(harness_id)
    if adapter is None:
        raise HTTPException(status_code=404, detail=f"Unknown harness: {harness_id}")
    if not adapter.supports_terminal:
        raise HTTPException(status_code=400, detail=f"{adapter.name} does not use a CLI terminal session.")

    command = adapter.login_command if req.mode == "login" else adapter.launch_command
    if not command:
        raise HTTPException(status_code=400, detail=f"No {req.mode} command configured for {adapter.name}.")

    default_name = f"{harness_id}-auth" if req.mode == "login" else f"{harness_id}-main"
    session_name = req.session_name or default_name

    try:
        session = await ensure_tmux_session(session_name, cwd=req.cwd, command=command)
        return {"session": session, "command": command}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
