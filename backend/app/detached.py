"""Detached hosting without systemd (macOS): run a long-lived server in its own session,
reparented to launchd, so backend reloads, crashes and restarts never touch it.

Each unit is recorded in <data_dir>/run/units/<unit>.json with its pid and start value, so a
reused pid is never mistaken for (or signalled as) the server."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from app import procinfo
from app.config import settings

# Double fork: this helper starts the server as a new session leader, prints its pid and exits.
_SPAWN = """
import subprocess, sys
with open(sys.argv[1], "ab") as log:
    p = subprocess.Popen(sys.argv[2:], stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
print(p.pid, flush=True)
"""


def _path(unit: str) -> Path:
    return settings.data_dir / "run" / "units" / f"{unit}.json"


def main_pid(unit: str) -> int | None:
    try:
        data = json.loads(_path(unit).read_text())
        pid, start = int(data["pid"]), int(data["start"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    st = procinfo.stat(pid)
    return pid if st is not None and st[0] != "Z" and st[2] == start else None


def start(unit: str, argv: list[str], env: dict[str, str], cwd: str, log_path: Path) -> None:
    if main_pid(unit) is not None:
        raise RuntimeError(f"{unit} is already running")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        res = subprocess.run(
            [sys.executable, "-I", "-c", _SPAWN, str(log_path), *argv],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, cwd=cwd, timeout=20,
        )  # fmt: skip
        pid = int(res.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"could not start {unit}: {exc}") from exc
    st = procinfo.stat(pid)
    if st is None:
        raise RuntimeError(f"{unit} exited immediately (see {log_path})")
    path = _path(unit)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"pid": pid, "start": st[2]}))
    os.replace(tmp, path)


async def stop(unit: str, timeout: float = 10.0) -> None:
    for sig, wait in ((signal.SIGTERM, timeout), (signal.SIGKILL, 2.0)):
        pid = main_pid(unit)
        if pid is None:
            break
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, sig)  # session leader: its pid is its process group
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline and main_pid(unit) is not None:
            await asyncio.sleep(0.05)
    if main_pid(unit) is None:
        _path(unit).unlink(missing_ok=True)
