from __future__ import annotations

import asyncio
import shlex
import fcntl
import json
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


TMUX_SESSION_FORMAT = (
    "#{session_name}\t#{session_windows}\t#{session_attached}\t#{session_created}"
    "\t#{pane_current_command}\t#{pane_current_path}\t#{session_activity}\t#{session_last_attached}"
    "\t#{session_id}\t#{@aod_harness}\t#{@aod_thread}\t#{pane_pid}"
)

# tmux user options the dashboard sets on sessions it creates, so their identity survives a
# rename. Only ever set on sessions created by `ensure_tmux_session`, never on existing ones.
AOD_HARNESS_OPTION = "@aod_harness"
AOD_THREAD_OPTION = "@aod_thread"
SESSION_HARNESSES = ("claude", "codex", "opencode", "antigravity", "hermes", "shell")


def _int_field(value: str) -> int:
    return int(value) if value.isdigit() else 0


def parse_tmux_sessions(out: str) -> list[dict[str, Any]]:
    """Parse `tmux list-sessions -F TMUX_SESSION_FORMAT` output, newest-created first.

    `activity` / `last_attached` are unix seconds (0 when tmux has none, e.g. never attached);
    `last_used` is the newer of the two, i.e. the latest output or attach.
    """
    sessions: list[dict[str, Any]] = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 6:
            continue
        activity = _int_field(parts[6]) if len(parts) > 6 else 0
        last_attached = _int_field(parts[7]) if len(parts) > 7 else 0
        extra = (parts[8:12] + ["", "", "", ""])[:4]
        sessions.append(
            {
                "name": parts[0],
                "windows": int(parts[1]) if parts[1].isdigit() else 1,
                "attached": int(parts[2]) > 0 if parts[2].isdigit() else False,
                "created": _int_field(parts[3]),
                "current_command": parts[4],
                "current_path": parts[5],
                "activity": activity,
                "last_attached": last_attached,
                "last_used": max(activity, last_attached),
                "session_id": extra[0] or None,
                "aod_harness": extra[1] if extra[1] in SESSION_HARNESSES else None,
                "aod_thread": extra[2] or None,
                "pane_pid": _int_field(extra[3]) or None,
            }
        )
    sessions.sort(key=lambda s: s["created"], reverse=True)
    return sessions


async def list_tmux_sessions() -> list[dict[str, Any]]:
    code, out, _ = await _run_tmux(["list-sessions", "-F", TMUX_SESSION_FORMAT])
    if code != 0 or not out:
        return []
    return parse_tmux_sessions(out)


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


async def release_interactive_cli_in_tmux(
    session_name: str, harness_id: str, thread_id: str | None = None
) -> bool:
    """
    Make sure no interactive agent CLI is still attached to this thread's provider session in
    its managed tmux pane. Two live processes on one session is what causes forks: Claude
    Code branches the transcript, and Codex refuses the second writer outright ("thread
    already has an active writer") while its TUI keeps showing stale in-memory history.

    The CLI gets SIGTERM (then SIGKILL if it hangs) on the pane's foreground process group. The shell survives, so the
    pane and its scrollback stay usable. Returns True if a CLI was running and was released.
    """
    if thread_id:
        # Follow the thread's tagged session even if it was renamed.
        session_name = await resolve_thread_tmux_name(thread_id, session_name)
    if not await _pane_busy(session_name):
        return False

    # No typed `/exit`: keystrokes are appended to any half-typed text in the TUI's composer
    # and would be sent as a prompt. Every harness TUI exits cleanly on SIGTERM.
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


# ----- rename-proof session identity ---------------------------------------------------------

_CMD_TO_HARNESS = {
    "claude": "claude",
    "claude-code": "claude",
    "codex": "codex",
    "opencode": "opencode",
    "agy": "antigravity",
    "antigravity": "antigravity",
    "antigravity-cli": "antigravity",
    "hermes": "hermes",
}
_NAME_PREFIX_TO_HARNESS = {
    "shell": "shell",
    "claude": "claude",
    "codex": "codex",
    "opencode": "opencode",
    "antigravity": "antigravity",
    "agy": "antigravity",
    "hermes": "hermes",
}
# Interpreters that run node/bun/python-wrapped CLIs (`node .../claude-code/cli.js`).
_INTERPRETERS = {"node", "nodejs", "bun", "deno", "python", "python3"}
_SESSION_FLAGS = {
    "claude": ("--resume", "-r", "--session-id"),
    "codex": (),  # `codex [...] resume <id>`
    "opencode": ("--session", "-s"),
    "antigravity": ("--resume",),
    "hermes": ("--resume", "-r"),
}


def harness_from_name(name: str) -> str | None:
    m = re.match(r"^([a-z]+)-.", name, re.IGNORECASE)
    return _NAME_PREFIX_TO_HARNESS.get(m.group(1).lower()) if m else None


def _is_hermes_client_argv(argv: list[str]) -> bool:
    """Hermes's launcher runs `python3 -I -c <bootstrap importing ~/.hermes/hermes-agent> chat ...`
    (process renamed `hermes`); the gateway daemon (`... gateway run`) is not an agent TUI."""
    if Path(argv[0]).name.split(".", 1)[0] not in _INTERPRETERS and not Path(argv[0]).name.startswith("python"):
        return False
    head = argv[1:4]
    if not any("hermes-agent" in a or "hermes_cli" in a for a in head):
        return False
    return "gateway" not in argv and "acp" not in argv


def harness_from_argv(argv: list[str]) -> str | None:
    """Which agent CLI a process runs: its executable, or the script of a node/bun wrapper."""
    if not argv:
        return None
    if _is_hermes_client_argv(argv):
        return "hermes"
    candidates = [argv[0]]
    if Path(argv[0]).name in _INTERPRETERS and len(argv) > 1:
        candidates.append(argv[1])
    for token in candidates:
        path = Path(token)
        base = path.name.split(".", 1)[0]
        if base in _CMD_TO_HARNESS:
            return _CMD_TO_HARNESS[base]
        if token is not argv[0]:  # wrapper script: package dir, e.g. .../@openai/codex/bin/codex.js
            for part in path.parts:
                if part in _CMD_TO_HARNESS:
                    return _CMD_TO_HARNESS[part]
    return None


def session_id_from_argv(harness: str, argv: list[str]) -> str | None:
    """The provider session id an agent CLI was started on, from its command line."""
    if harness == "codex":
        for i, a in enumerate(argv[:-1]):
            if a == "resume" and not argv[i + 1].startswith("-"):
                return argv[i + 1]
        return None
    flags = _SESSION_FLAGS.get(harness, ())
    for i, a in enumerate(argv):
        for flag in flags:
            if a == flag and i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                return argv[i + 1]
            if flag.startswith("--") and a.startswith(flag + "="):
                return a.split("=", 1)[1] or None
    return None


def _read_cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [p.decode("utf-8", errors="replace") for p in raw.split(b"\0") if p]


def pane_foreground_processes(pane_pid: int, limit: int = 32) -> list[tuple[int, list[str]]]:
    """(pid, argv) of the pane's foreground job and its descendants (read-only /proc scan)."""
    pgid = _foreground_pgid(pane_pid)
    if pgid is None:
        return []
    pids = [pgid]
    try:
        import psutil

        pids += [c.pid for c in psutil.Process(pgid).children(recursive=True)][: limit - 1]
    except Exception:
        pass
    return [(pid, argv) for pid in pids if (argv := _read_cmdline(pid))]


def claude_session_registry() -> dict[int, str]:
    """pid -> sessionId of live Claude processes, from `~/.claude/sessions/<pid>.json` only."""
    from app.engines.claude import _claude_home, _proc_stat

    out: dict[int, str] = {}
    reg_dir = _claude_home() / "sessions"
    if not reg_dir.is_dir():
        return out
    for path in reg_dir.glob("*.json"):
        try:
            data = json.loads(path.read_text())
            pid = int(data.get("pid"))
            sid = str(data.get("sessionId") or "")
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        st = _proc_stat(pid)
        proc_start = str(data.get("procStart") or "")
        if not sid or st is None or (proc_start.isdigit() and int(proc_start) != st[1]):
            continue  # dead process, or a stale entry whose pid was reused
        out[pid] = sid
    return out


def resolve_session_identity(
    session: dict[str, Any],
    claude_registry: dict[int, str] | None = None,
    processes: list[tuple[int, list[str]]] | None = None,
) -> dict[str, Any]:
    """Add `harness` and `provider_session_id` to a parsed session dict (in place).

    harness: the `@aod_harness` tag -> the agent CLI running in the pane (also node-wrapped)
    -> the session-name prefix -> None. provider_session_id: the Claude session registry
    (pid -> sessionId) or the session id on the running CLI's command line.
    `thread_id` is set from `@aod_thread`; the API fills it from provider_session_id otherwise.
    """
    cmd = (session.get("current_command") or "").lower()
    pane_pid = session.get("pane_pid")
    busy = cmd not in _IDLE_SHELLS and bool(pane_pid)
    procs = processes
    running: str | None = None
    if busy:
        running = _CMD_TO_HARNESS.get(cmd)
        if running is None or running == "claude":
            procs = procs if procs is not None else pane_foreground_processes(int(pane_pid))
            running = running or next((h for _, argv in procs if (h := harness_from_argv(argv))), None)

    harness = session.get("aod_harness") or running or harness_from_name(session["name"])
    provider_sid: str | None = None
    if busy and harness in ("claude", "codex", "opencode", "antigravity", "hermes") and running == harness:
        procs = procs if procs is not None else pane_foreground_processes(int(pane_pid))
        for pid, argv in procs:
            if harness == "claude" and claude_registry and pid in claude_registry:
                provider_sid = claude_registry[pid]
                break
            if harness_from_argv(argv) == harness and (sid := session_id_from_argv(harness, argv)):
                provider_sid = sid
                break
    session["harness"] = harness
    session["provider_session_id"] = provider_sid
    session["thread_id"] = session.get("aod_thread")
    return session


async def describe_tmux_sessions() -> list[dict[str, Any]]:
    """`list_tmux_sessions` plus resolved `harness` / `provider_session_id` / `thread_id` (tag only)."""
    sessions = await list_tmux_sessions()
    if not sessions:
        return sessions

    def _resolve() -> list[dict[str, Any]]:
        needs_registry = any(
            (s.get("current_command") or "").lower() not in _IDLE_SHELLS for s in sessions
        )
        registry = claude_session_registry() if needs_registry else {}
        return [resolve_session_identity(s, registry) for s in sessions]

    return await asyncio.to_thread(_resolve)


async def find_thread_tmux_session(thread_id: str, fallback_name: str | None = None) -> dict[str, Any] | None:
    """A chat thread's tmux session: the one tagged `@aod_thread=<thread_id>` (survives renames),
    else the one named `fallback_name` (sessions created before tagging)."""
    sessions = await list_tmux_sessions()
    tagged = next((s for s in sessions if s.get("aod_thread") == thread_id), None)
    if tagged is not None:
        return tagged
    if fallback_name:
        return next((s for s in sessions if s["name"] == fallback_name), None)
    return None


async def resolve_thread_tmux_name(thread_id: str, fallback_name: str) -> str:
    """Current name of a thread's tmux session (follows renames); `fallback_name` if none exists."""
    found = await find_thread_tmux_session(thread_id, fallback_name)
    return found["name"] if found else fallback_name


async def ensure_tmux_session(
    name: str,
    cwd: str | None = None,
    command: str | None = None,
    send_if_idle_shell: bool = False,
    harness: str | None = None,
    thread_id: str | None = None,
) -> dict[str, Any]:
    """Create the session if missing. A newly created session is tagged with `@aod_harness` /
    `@aod_thread` so its identity survives renames; existing sessions are never re-tagged."""
    validate_session_name(name)
    if harness is not None and harness not in SESSION_HARNESSES:
        raise ValueError(f"Unknown harness: {harness}")
    if thread_id is not None and not SESSION_NAME_RE.match(thread_id):
        raise ValueError("Invalid thread id.")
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
        if harness:
            await _run_tmux(["set-option", "-t", name, AOD_HARNESS_OPTION, harness], capture_output=False)
        if thread_id:
            await _run_tmux(["set-option", "-t", name, AOD_THREAD_OPTION, thread_id], capture_output=False)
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


async def cd_idle_shell(name: str, path: str) -> bool:
    """`cd` the session's shell to `path`, but only while the shell itself is in the foreground
    (idle at its prompt): never type into a running program. True if the command was sent."""
    validate_session_name(name)
    cur = next((s for s in await list_tmux_sessions() if s["name"] == name), None)
    if cur is None:
        raise KeyError(f"Session not found: {name}")
    if (cur.get("current_command") or "").lower() not in _IDLE_SHELLS:
        return False  # a program is running: never type into it
    if os.path.realpath(cur.get("current_path") or "") == os.path.realpath(path):
        return False  # already there
    # Leading space: kept out of history by zsh's HIST_IGNORE_SPACE / bash's ignorespace.
    code, _, err = await _run_tmux(["send-keys", "-t", name, "-l", f" cd -- {shlex.quote(path)}"])
    if code != 0:
        raise RuntimeError(f"Failed to type into '{name}': {err}")
    await _run_tmux(["send-keys", "-t", name, "Enter"])
    return True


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
