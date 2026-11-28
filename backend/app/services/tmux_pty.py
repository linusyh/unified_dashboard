from __future__ import annotations

import asyncio
import fcntl
import os
import pty
import re
import shutil
import signal
import struct
import subprocess
import termios
from pathlib import Path
from typing import Any, Awaitable, Callable

from app.config import settings


SESSION_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,48}$")


def validate_session_name(name: str) -> str:
    if not SESSION_NAME_RE.match(name):
        raise ValueError("Session name must be 1-48 chars using letters, digits, '-' or '_'.")
    return name


def _clean_shell_env() -> dict[str, str]:
    """Return a clean user environment without the dashboard backend's virtualenv leaking into terminals."""
    env = os.environ.copy()
    venv = env.pop("VIRTUAL_ENV", None)
    env.pop("VIRTUAL_ENV_PROMPT", None)
    if venv and "PATH" in env:
        venv_bin = str(Path(venv) / "bin")
        parts = [p for p in env["PATH"].split(os.pathsep) if p != venv_bin]
        env["PATH"] = os.pathsep.join(parts)
    env["TERM"] = "xterm-256color"
    env["COLORTERM"] = "truecolor"
    return env


async def _run_tmux(
    args: list[str],
    timeout: float = 5.0,
    capture_output: bool = True,
) -> tuple[int, str, str]:
    tmux_bin = shutil.which("tmux")
    if not tmux_bin:
        return 127, "", "tmux is not installed"

    # Use stdlib subprocess.run in a worker thread with close_fds=True so CPython's
    # _posixsubprocess explicitly closes inherited uvicorn/uvloop listening sockets (>2).
    def _exec() -> tuple[int, str, str]:
        if capture_output:
            res = subprocess.run(
                [tmux_bin, *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=_clean_shell_env(),
                close_fds=True,
                timeout=timeout,
            )
            return (
                res.returncode,
                res.stdout.decode("utf-8", errors="replace").strip(),
                res.stderr.decode("utf-8", errors="replace").strip(),
            )
        res = subprocess.run(
            [tmux_bin, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=_clean_shell_env(),
            start_new_session=True,
            close_fds=True,
            timeout=timeout,
        )
        return res.returncode, "", ""

    return await asyncio.to_thread(_exec)


async def list_tmux_sessions() -> list[dict[str, Any]]:
    fmt = "#{session_name}\t#{session_windows}\t#{session_attached}\t#{session_created}\t#{pane_current_command}\t#{pane_current_path}"
    code, out, _ = await _run_tmux(["list-sessions", "-F", fmt])
    if code != 0 or not out:
        return []

    sessions: list[dict[str, Any]] = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 6:
            continue
        sessions.append(
            {
                "name": parts[0],
                "windows": int(parts[1]) if parts[1].isdigit() else 1,
                "attached": int(parts[2]) > 0 if parts[2].isdigit() else False,
                "created": int(parts[3]) if parts[3].isdigit() else 0,
                "current_command": parts[4],
                "current_path": parts[5],
            }
        )
    sessions.sort(key=lambda s: s["created"], reverse=True)
    return sessions


_IDLE_SHELLS = {"bash", "zsh", "fish", "sh", "dash"}


def _foreground_pgid(pane_pid: int) -> int | None:
    """Foreground process group of the pane's tty (field 8 `tpgid` of /proc/<pid>/stat)."""
    try:
        stat = Path(f"/proc/{pane_pid}/stat").read_text()
        fields = stat[stat.rindex(")") + 2 :].split()
        tpgid = int(fields[5])
    except (OSError, ValueError, IndexError):
        return None
    if tpgid <= 0 or tpgid == pane_pid:
        return None  # the shell itself is in the foreground: nothing to release
    return tpgid


async def _pane_busy(session_name: str) -> bool:
    cur = next((s for s in await list_tmux_sessions() if s["name"] == session_name), None)
    if not cur:
        return False
    return (cur.get("current_command") or "").lower() not in _IDLE_SHELLS


async def _wait_until_idle(session_name: str, timeout: float) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if not await _pane_busy(session_name):
            return True
        await asyncio.sleep(0.15)
    return not await _pane_busy(session_name)


async def release_interactive_cli_in_tmux(session_name: str, harness_id: str) -> bool:
    """
    Make sure no interactive agent CLI is still attached to this thread's provider session in
    its managed tmux pane. Two live processes on one session is what causes forks: Claude
    Code branches the transcript, and Codex refuses the second writer outright ("thread
    already has an active writer") while its TUI keeps showing stale in-memory history.

    Claude gets a graceful `/exit`; anything still running afterwards (any harness) gets
    SIGTERM, then SIGKILL, on the pane's foreground process group. The shell survives, so the
    pane and its scrollback stay usable. Returns True if a CLI was running and was released.
    """
    if not await _pane_busy(session_name):
        return False

    if harness_id == "claude":
        await _run_tmux(["send-keys", "-t", session_name, "Escape", "/exit", "C-m"], capture_output=False)
        if await _wait_until_idle(session_name, 1.8):
            return True

    code, out, _ = await _run_tmux(["display-message", "-p", "-t", session_name, "#{pane_pid}"])
    pgid = _foreground_pgid(int(out)) if code == 0 and out.strip().isdigit() else None
    if pgid is None:
        return not await _pane_busy(session_name)
    for sig, wait in ((signal.SIGTERM, 3.0), (signal.SIGKILL, 1.0)):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        if await _wait_until_idle(session_name, wait):
            return True
    return False


async def ensure_tmux_session(
    name: str,
    cwd: str | None = None,
    command: str | None = None,
    send_if_idle_shell: bool = False,
) -> dict[str, Any]:
    validate_session_name(name)
    work_dir = cwd or settings.default_cwd
    if not Path(work_dir).is_dir():
        work_dir = settings.default_cwd

    has_code, _, _ = await _run_tmux(["has-session", "-t", name])
    created = False
    if has_code != 0:
        code, _, _ = await _run_tmux(
            ["new-session", "-d", "-s", name, "-c", work_dir],
            timeout=10.0,
            capture_output=False,
        )
        if code != 0:
            raise RuntimeError(f"Failed to create tmux session '{name}' (exit {code}).")
        await _run_tmux(["set-option", "-t", name, "mouse", "on"], capture_output=False)
        await _run_tmux(["set-option", "-t", name, "history-limit", "50000"], capture_output=False)
        await _run_tmux(["set-option", "-s", "set-clipboard", "on"], capture_output=False)
        await _run_tmux(["set-option", "-t", name, "allow-passthrough", "on"], capture_output=False)
        created = True

    if command and created:
        await asyncio.sleep(0.25)
        await _run_tmux(["send-keys", "-t", name, command, "C-m"], capture_output=False)
    elif command and send_if_idle_shell:
        cur = next((s for s in await list_tmux_sessions() if s["name"] == name), None)
        cur_cmd = (cur.get("current_command") or "").lower() if cur else ""
        if cur_cmd in ("bash", "zsh", "fish", "sh"):
            await _run_tmux(["send-keys", "-t", name, command, "C-m"], capture_output=False)

    sessions = await list_tmux_sessions()
    match = next((s for s in sessions if s["name"] == name), None)
    return match or {
        "name": name,
        "windows": 1,
        "attached": False,
        "created": 0,
        "current_command": command or "shell",
        "current_path": work_dir,
    }


async def capture_tmux_pane(
    name: str,
    *,
    lines: int = 1000,
    join_wrapped: bool = True,
) -> dict[str, Any]:
    """Capture plain-text pane content + scrollback from tmux (with wrapped lines joined cleanly)."""
    validate_session_name(name)
    safe_lines = max(50, min(lines, 10000))
    args = ["capture-pane", "-p", "-t", name, "-S", f"-{safe_lines}"]
    if join_wrapped:
        args.insert(2, "-J")
    code, out, err = await _run_tmux(args, timeout=5.0, capture_output=True)
    if code != 0:
        if "can't find" in err.lower() or "no server" in err.lower():
            raise KeyError(f"Session not found: {name}")
        raise RuntimeError(f"Failed to capture pane for '{name}': {err}")
    # Preserve internal whitespace/blank lines, trim only trailing blank lines at bottom
    cleaned = out.rstrip("\n")
    return {
        "session": name,
        "lines": safe_lines,
        "joined_wrapped": join_wrapped,
        "text": cleaned,
        "line_count": len(cleaned.splitlines()) if cleaned else 0,
    }


async def kill_tmux_session(name: str) -> None:
    validate_session_name(name)
    code, _, err = await _run_tmux(["kill-session", "-t", name])
    if code != 0 and "can't find session" not in err.lower() and "no server running" not in err.lower():
        raise RuntimeError(f"Failed to kill tmux session '{name}': {err}")


async def rename_tmux_session(old_name: str, new_name: str) -> dict[str, Any]:
    validate_session_name(old_name)
    validate_session_name(new_name)
    if old_name == new_name:
        sessions = await list_tmux_sessions()
        match = next((s for s in sessions if s["name"] == old_name), None)
        if not match:
            raise KeyError(f"Session not found: {old_name}")
        return match

    has_old, _, _ = await _run_tmux(["has-session", "-t", old_name])
    if has_old != 0:
        raise KeyError(f"Session not found: {old_name}")

    has_new, _, _ = await _run_tmux(["has-session", "-t", new_name])
    if has_new == 0:
        raise FileExistsError(f"Session '{new_name}' already exists.")

    code, _, err = await _run_tmux(["rename-session", "-t", old_name, new_name])
    if code != 0:
        raise RuntimeError(f"Failed to rename tmux session '{old_name}' -> '{new_name}': {err}")

    sessions = await list_tmux_sessions()
    match = next((s for s in sessions if s["name"] == new_name), None)
    return match or {
        "name": new_name,
        "windows": 1,
        "attached": False,
        "created": 0,
        "current_command": "shell",
        "current_path": settings.default_cwd,
    }


class TmuxPtyBridge:
    """Attaches a live Linux PTY to a persistent tmux session for WebSocket streaming."""

    def __init__(self, session_name: str, rows: int = 30, cols: int = 120) -> None:
        self.session_name = validate_session_name(session_name)
        self.rows = rows
        self.cols = cols
        self.master_fd: int | None = None
        self.proc: asyncio.subprocess.Process | None = None
        self._closed = False

    async def start(self, on_output: Callable[[bytes], Awaitable[None]]) -> None:
        tmux_bin = shutil.which("tmux")
        if not tmux_bin:
            raise RuntimeError("tmux is not installed on this host")

        await ensure_tmux_session(self.session_name)

        master_fd, slave_fd = pty.openpty()
        self.master_fd = master_fd
        self._set_winsize(slave_fd, self.rows, self.cols)

        try:
            self.proc = await asyncio.create_subprocess_exec(
                tmux_bin,
                "attach-session",
                "-t",
                self.session_name,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                env=_clean_shell_env(),
                start_new_session=True,
                close_fds=True,
            )
        finally:
            os.close(slave_fd)

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[bytes | None] = asyncio.Queue()

        def _on_readable() -> None:
            if self.master_fd is None:
                return
            try:
                data = os.read(self.master_fd, 4096)
                if not data:
                    queue.put_nowait(None)
                else:
                    queue.put_nowait(data)
            except OSError:
                queue.put_nowait(None)

        loop.add_reader(master_fd, _on_readable)

        async def _pump() -> None:
            try:
                while not self._closed:
                    chunk = await queue.get()
                    if chunk is None:
                        break
                    await on_output(chunk)
            finally:
                try:
                    loop.remove_reader(master_fd)
                except Exception:
                    pass

        self._pump_task = asyncio.create_task(_pump())

    def write(self, data: bytes) -> None:
        if self.master_fd is not None and not self._closed:
            os.write(self.master_fd, data)

    def resize(self, rows: int, cols: int) -> None:
        rows = max(4, min(rows, 500))
        cols = max(10, min(cols, 500))
        self.rows = rows
        self.cols = cols
        if self.master_fd is not None and not self._closed:
            self._set_winsize(self.master_fd, rows, cols)
            if self.proc and self.proc.returncode is None:
                try:
                    os.killpg(self.proc.pid, signal.SIGWINCH)
                except ProcessLookupError:
                    pass

    @staticmethod
    def _set_winsize(fd: int, rows: int, cols: int) -> None:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.master_fd is not None:
            try:
                asyncio.get_running_loop().remove_reader(self.master_fd)
            except Exception:
                pass
            try:
                os.close(self.master_fd)
            except OSError:
                pass
            self.master_fd = None

        if self.proc is not None and self.proc.returncode is None:
            try:
                self.proc.terminate()
                await asyncio.wait_for(self.proc.wait(), timeout=1.5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass

        pump_task = getattr(self, "_pump_task", None)
        if pump_task and not pump_task.done():
            pump_task.cancel()
