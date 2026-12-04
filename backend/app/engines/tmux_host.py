"""Shared plumbing for TUI-in-tmux engines (Claude Code, Antigravity `agy`, Hermes).

Design: the harness's normal interactive TUI, running in its own detached tmux session, IS
the thread's agent session. The dashboard never owns the process:

* **Independence.** Sessions are created with `tmux new-session -d`; the pane's processes are
  children of the tmux server (a daemon parented by init), never of the dashboard backend, so
  uvicorn reloads/crashes/restarts never touch a running agent. A backend restart only
  re-attaches (sessions are found again by their `@aod_thread` tag). Every tmux client is run
  with `close_fds=True` + `start_new_session=True` so a freshly forked tmux server can never
  inherit the backend's listening socket.
* **One process, no handoff.** Web turns are pasted into the same TUI the user sees in the
  terminal (bracketed paste + Enter); the terminal user and the dashboard drive one process.
* **Ground truth.** Output comes from the harness's own transcript (tailed by byte offset),
  status from the harness registry (Claude) or pane heuristics (agy).
* **Lookup survives renames.** Sessions the engine creates are tagged with the tmux user
  options `@aod_thread` / `@aod_harness`; lookup is: tag -> remembered `$session_id` -> legacy
  name `<harness>-<thread_id[:8]>`. All tmux commands target the stable pane id (`%N`), never
  a session name.

Pane markers (see `parse_input_box`): the input box is the last pair of full-width `─` rule
lines near the bottom of the pane whose first inner line starts with the harness prompt char
(`❯` Claude, `>` agy). Text after the prompt char that is not dim (SGR 2) / grey (SGR 90) is a
user draft; dim/grey text is the TUI's placeholder. No input box near the bottom means a
dialog (permission prompt, trust prompt, picker) owns the screen.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
import uuid
from abc import abstractmethod
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app import procinfo
from app.services.tmux_pty import _clean_shell_env

from .base import EngineCapabilities, EngineSession, SessionEngine

log = logging.getLogger(__name__)

THREAD_OPT = "@aod_thread"
HARNESS_OPT = "@aod_harness"
# The model / effort / permission mode the hosted TUI currently runs with (JSON), so a change
# made in the web UI is applied before the next turn.
SETTINGS_OPT = "@aod_settings"
IDLE_SHELLS = {"bash", "zsh", "fish", "sh", "dash"}


class HostError(RuntimeError):
    """The hosted TUI can't take a message right now (draft, dialog, conflict, not running)."""


# ======================================================================================
# tmux plumbing
# ======================================================================================
def _run_tmux_sync(args: list[str], input_bytes: bytes | None, timeout: float) -> tuple[int, str, str]:
    tmux_bin = shutil.which("tmux")
    if not tmux_bin:
        return 127, "", "tmux is not installed"
    try:
        res = subprocess.run(
            [tmux_bin, *args],
            input=input_bytes,
            stdin=None if input_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_clean_shell_env(),
            close_fds=True,  # never leak the backend's listening socket into a tmux server
            start_new_session=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 124, "", "tmux timed out"
    return (
        res.returncode,
        res.stdout.decode("utf-8", errors="replace"),
        res.stderr.decode("utf-8", errors="replace").strip(),
    )


async def run_tmux(args: list[str], *, input_bytes: bytes | None = None, timeout: float = 5.0) -> tuple[int, str, str]:
    return await asyncio.to_thread(_run_tmux_sync, args, input_bytes, timeout)


@dataclass
class PaneInfo:
    session_id: str  # "$12"
    session_name: str
    pane_id: str  # "%34"
    pane_pid: int
    dead: bool
    current_command: str
    width: int
    thread_tag: str
    harness_tag: str


_PANE_FMT = "\t".join(
    [
        "#{session_id}",
        "#{session_name}",
        "#{pane_id}",
        "#{pane_pid}",
        "#{pane_dead}",
        "#{pane_current_command}",
        "#{pane_width}",
        "#{" + THREAD_OPT + "}",
        "#{" + HARNESS_OPT + "}",
    ]
)


async def list_panes() -> list[PaneInfo]:
    code, out, _ = await run_tmux(["list-panes", "-a", "-F", _PANE_FMT])
    if code != 0:
        return []
    panes: list[PaneInfo] = []
    for line in out.splitlines():
        p = line.split("\t")
        if len(p) < 9 or not p[3].isdigit():
            continue
        panes.append(
            PaneInfo(
                session_id=p[0],
                session_name=p[1],
                pane_id=p[2],
                pane_pid=int(p[3]),
                dead=p[4] == "1",
                current_command=p[5],
                width=int(p[6]) if p[6].isdigit() else 0,
                thread_tag=p[7],
                harness_tag=p[8],
            )
        )
    return panes


async def capture_pane(target: str, ansi: bool = True) -> str | None:
    args = ["capture-pane", "-p", "-t", target]
    if ansi:
        args.insert(2, "-e")
    code, out, _ = await run_tmux(args)
    return out if code == 0 else None


async def paste_text(target: str, text: str) -> None:
    """Bracketed paste through a uniquely named buffer (deleted after pasting), so multi-line
    text arrives as ONE message instead of one submit per line."""
    buf = f"aod-{uuid.uuid4().hex[:12]}"
    code, _, err = await run_tmux(["load-buffer", "-b", buf, "-"], input_bytes=text.encode("utf-8"))
    if code != 0:
        raise HostError(f"tmux load-buffer failed: {err}")
    code, _, err = await run_tmux(["paste-buffer", "-p", "-d", "-b", buf, "-t", target])
    if code != 0:
        await run_tmux(["delete-buffer", "-b", buf])
        raise HostError(f"tmux paste-buffer failed: {err}")


async def bracketed_paste_on(target: str) -> bool:
    """Whether the pane's program has bracketed paste enabled (DECSET 2004). Without it tmux
    pastes each newline as a plain Enter, which submits the first line on its own."""
    code, out, _ = await run_tmux(["display-message", "-p", "-t", target, "#{bracket_paste_flag}"])
    return code != 0 or out.strip() != "0"  # unknown: assume on (the old behaviour)


async def type_text(target: str, text: str, newline_key: str) -> None:
    """Type `text` literally, pressing `newline_key` (a soft newline) between lines."""
    for i, line in enumerate(text.split("\n")):
        if i:
            await send_keys(target, newline_key)
        if line:
            await send_keys(target, "-l", line)


async def send_keys(target: str, *keys: str) -> None:
    code, _, err = await run_tmux(["send-keys", "-t", target, *keys])
    if code != 0:
        raise HostError(f"tmux send-keys failed: {err}")


# ======================================================================================
# process helpers
# ======================================================================================
def proc_argv(pid: int) -> list[str]:
    return procinfo.argv(pid)


def proc_stat(pid: int) -> tuple[str, int, int] | None:
    """(state, ppid, start)."""
    return procinfo.stat(pid)


def pid_alive(pid: int | None) -> bool:
    return procinfo.alive(pid)


def proc_ancestors(pid: int) -> list[int]:
    out: list[int] = []
    cur = pid
    for _ in range(128):
        st = proc_stat(cur)
        if st is None or st[1] <= 0:
            break
        cur = st[1]
        out.append(cur)
        if cur == 1:
            break
    return out


def proc_descendants(root: int) -> list[int]:
    children: dict[int, list[int]] = {}
    for pid in procinfo.all_pids():
        st = proc_stat(pid)
        if st is not None:
            children.setdefault(st[1], []).append(pid)
    out: list[int] = []
    stack = [root]
    while stack:
        for c in children.get(stack.pop(), []):
            out.append(c)
            stack.append(c)
    return sorted(out)


def argv_matches(argv: list[str], names: tuple[str, ...]) -> bool:
    return any(os.path.basename(a) in names for a in argv[:2])


def pane_for_pid(pid: int, panes: list[PaneInfo]) -> PaneInfo | None:
    chain = {pid, *proc_ancestors(pid)}
    return next((p for p in panes if p.pane_pid in chain), None)


# ======================================================================================
# pane parsing
# ======================================================================================
_CSI_RE = re.compile(r"\x1b\[([0-9;:?]*)([@-~])")
_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_OTHER_ESC_RE = re.compile(r"\x1b[()][0-9A-Za-z]|\x1b[=>78]")


def strip_ansi(s: str) -> str:
    return _OTHER_ESC_RE.sub("", _CSI_RE.sub("", _OSC_RE.sub("", s)))


def styled_chars(line: str, italic_placeholder: bool = False) -> list[tuple[str, bool]]:
    """(char, is_placeholder_styled) for each visible char. Placeholder = dim (SGR 2) or the
    "bright black" grey (SGR 90) that TUIs use for hint text; with `italic_placeholder` also
    italic (SGR 3), which Hermes uses for its hints."""
    line = _OSC_RE.sub("", line)
    out: list[tuple[str, bool]] = []
    dim = False
    grey = False
    italic = False
    pos = 0
    for m in _CSI_RE.finditer(line):
        for ch in line[pos : m.start()]:
            if ch != "\x1b":
                out.append((ch, dim or grey or italic))
        pos = m.end()
        if m.group(2) != "m":
            continue
        params = [p for p in m.group(1).replace(":", ";").split(";")]
        i = 0
        while i < len(params):
            p = params[i]
            n = int(p) if p.isdigit() else 0
            if n == 0:
                dim = grey = italic = False
            elif n == 2:
                dim = True
            elif n == 3:
                italic = italic_placeholder
            elif n == 23:
                italic = False
            elif n == 22:
                dim = False
            elif n == 90:
                grey = True
            elif 30 <= n <= 37 or n == 39 or 91 <= n <= 97:
                grey = False
            elif n in (38, 48):
                kind = params[i + 1] if i + 1 < len(params) else ""
                if n == 38:
                    grey = False
                i += 2 if kind == "5" else 4 if kind == "2" else 0
            i += 1
    for ch in line[pos:]:
        if ch != "\x1b":
            out.append((ch, dim or grey or italic))
    return out


@dataclass
class InputBox:
    top: int  # index of the upper rule line
    bottom: int  # index of the lower rule line
    prompt_char: str
    text: str  # plain text inside the box (prompt char removed)
    has_draft: bool


def _is_rule(plain: str, min_len: int) -> bool:
    s = plain.strip()
    return len(s) >= min_len and s.count("─") >= 0.8 * len(s)


MAX_FOOTER_LINES = 5
# Background agent/task listings below the input box in agy and claude can add
# many lines and their own rules/borders below the input box's bottom rule.
MAX_INPUT_FOOTER_LINES = 30
MAX_BOX_LINES = 40
_KNOWN_PROMPT_CHARS = ("❯", ">", "!", "#", "&", "$")


def _extract_input_box(
    lines: list[str],
    plain: list[str],
    top: int,
    bottom: int,
    prompt_chars: tuple[str, ...],
) -> InputBox | None:
    if top + 1 >= bottom:
        return None
    first = plain[top + 1].lstrip()
    if not first or first[0] not in _KNOWN_PROMPT_CHARS:
        return None
    pchar = first[0]
    # Styled scan: everything after the prompt char on the first line, plus continuation lines.
    draft = False
    seen_prompt = False
    for ch, ph in styled_chars(lines[top + 1]):
        if not seen_prompt:
            if ch == pchar:
                seen_prompt = True
            continue
        if not ch.isspace() and ch != "\xa0" and not ph:
            draft = True
    for ln in lines[top + 2 : bottom]:
        if any(not ch.isspace() and ch != "\xa0" and not ph for ch, ph in styled_chars(ln)):
            draft = True
    text_lines = [first[1:].replace("\xa0", " ").strip()] + [plain[i].strip() for i in range(top + 2, bottom)]
    text = "\n".join(t for t in text_lines if t)
    if pchar not in prompt_chars:
        draft = True  # e.g. Claude's `!` bash mode: the box holds something the user set up
    return InputBox(top=top, bottom=bottom, prompt_char=pchar, text=text if draft else "", has_draft=draft)


def parse_input_box(ansi_text: str, prompt_chars: tuple[str, ...]) -> InputBox | None:
    """Locate the TUI's input box near the bottom of a `capture-pane -e` dump."""
    lines = ansi_text.split("\n")
    plain = [strip_ansi(l).rstrip() for l in lines]
    width = max((len(p) for p in plain), default=0)
    min_len = max(10, int(width * 0.9))
    last = max((i for i, p in enumerate(plain) if p.strip()), default=-1)
    if last < 0:
        return None
    footer = 0
    for bottom in range(last, -1, -1):
        if _is_rule(plain[bottom], min_len):
            for top in range(bottom - 1, max(-1, bottom - MAX_BOX_LINES - 1), -1):
                if _is_rule(plain[top], min_len):
                    box = _extract_input_box(lines, plain, top, bottom, prompt_chars)
                    if box is not None:
                        return box
                    break
        if plain[bottom].strip():
            footer += 1
            if footer > MAX_INPUT_FOOTER_LINES:
                return None
    return None


def nonblank(lines: list[str]) -> list[str]:
    return [l for l in lines if l.strip()]


def pane_excerpt(ansi_text: str, n: int = 14, limit: int = 800) -> str:
    plain = [strip_ansi(l).rstrip() for l in ansi_text.split("\n")]
    width = max((len(p) for p in plain), default=0)
    keep = [p for p in nonblank(plain) if not _is_rule(p, max(10, int(width * 0.5)))]
    text = "\n".join(keep[-n:])
    return text[-limit:]


def above_box(ansi_text: str, box: InputBox | None, n: int = 20) -> str:
    plain = [strip_ansi(l).rstrip() for l in ansi_text.split("\n")]
    region = plain[: box.top] if box else plain
    return "\n".join(nonblank(region)[-n:])


def footer_text(ansi_text: str, box: InputBox) -> str:
    plain = [strip_ansi(l).rstrip() for l in ansi_text.split("\n")]
    return "\n".join(plain[box.bottom + 1 :])


# ======================================================================================
# transcript tail
# ======================================================================================
class JsonlTail:
    """Incremental reader of an append-only JSONL file; only complete lines are consumed."""

    def __init__(self, path: Path | None, from_end: bool = True) -> None:
        self.path = path
        self.offset = 0
        if path is not None and from_end:
            with contextlib.suppress(OSError):
                self.offset = path.stat().st_size

    def set_path(self, path: Path, offset: int = 0) -> None:
        self.path, self.offset = path, offset

    def read_new(self) -> list[dict[str, Any]]:
        if self.path is None:
            return []
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if size < self.offset:
            self.offset = 0  # rewritten/truncated: start over (callers dedupe)
        if size == self.offset:
            return []
        with self.path.open("rb") as fh:
            fh.seek(self.offset)
            chunk = fh.read(size - self.offset)
        end = chunk.rfind(b"\n")
        if end < 0:
            return []
        self.offset += end + 1
        out: list[dict[str, Any]] = []
        for raw in chunk[: end + 1].splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
        return out


def norm_text(s: str) -> str:
    return " ".join(str(s).split())


def prompt_matches(prompt: str, text: str) -> bool:
    a, b = norm_text(prompt), norm_text(text)
    return bool(a) and (a == b or a in b)


class TurnTracker:
    """Turns new transcript records into the engine event contract for one dashboard turn.

    Several dashboard turns can be in flight on one session: messages sent while the agent is
    busy are queued by the TUI itself. A turn's reply ends where a *later* dashboard message
    lands in the transcript (`superseded`); what follows belongs to that message's turn.
    """

    def __init__(self, prompt: str, queued: bool) -> None:
        self.prompt = prompt
        self.queued = queued
        self.landed = False
        self.ended = False
        self.superseded = False
        self.interrupted_marker = False
        self.input_tokens = 0
        self.output_tokens = 0
        # Prompts of dashboard turns submitted after this one (set by the engine).
        self.later_prompts: Callable[[], list[str]] = lambda: []

    @abstractmethod
    def feed(self, rec: dict[str, Any]) -> list[dict[str, Any]]: ...

    def check_superseded(self, text: str) -> bool:
        """A user prompt record after ours landed: is it a later dashboard turn's message?"""
        if self.landed and not self.superseded and any(prompt_matches(p, text) for p in self.later_prompts()):
            self.superseded = self.ended = True
        return self.superseded

    def usage_event(self) -> dict[str, Any] | None:
        if not (self.input_tokens or self.output_tokens):
            return None
        return {
            "type": "usage",
            "cost_usd": 0.0,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
        }


# ======================================================================================
# base engine
# ======================================================================================
@dataclass
class Host:
    session_id: str  # tmux "$N"
    session_name: str
    pane_id: str  # tmux "%N" — every command targets this
    pane_pid: int
    pid: int | None = None  # the TUI process
    provider_session_id: str | None = None
    started_at: float = field(default_factory=time.monotonic)


@dataclass
class Submission:
    """One dashboard turn on a hosted session (several can be queued in the TUI at once)."""

    seq: int
    prompt: str
    interrupted: bool = False


@dataclass
class HostedStatus:
    state: str  # stopped | starting | idle | busy | waiting
    tmux_session: str | None = None
    tmux_session_id: str | None = None
    pid: int | None = None
    provider_session_id: str | None = None
    summary: str = ""
    preview: str = ""
    can_paste: bool = False
    draft: str = ""


class TmuxHostedEngine(SessionEngine):
    """Base class: subclasses add harness-specific launch, status and transcript parsing."""

    capabilities = EngineCapabilities(
        shared_terminal=True, permission_prompts=False, token_streaming=False, list_sessions=True
    )
    hosted_tmux = True
    # Export AOD_THREAD_ID into the pane. Off for harnesses whose tools run in a shared daemon
    # that could inherit it from the first pane (Hermes's gateway).
    thread_env = True
    tui_names: tuple[str, ...] = ()
    prompt_chars: tuple[str, ...] = ("❯",)
    # Key that inserts a newline without submitting, used when bracketed paste is off.
    # None = no such key (the engine refuses multi-line messages until paste is back on).
    soft_newline_key: str | None = "C-j"

    # Tunables (tests shrink them).
    session_prefix = ""  # tests use "aod-tmuxtest-"
    poll_interval = 0.3
    startup_grace = 8.0  # no input box this long after launch = a dialog (trust prompt...)
    ready_timeout = 600.0  # how long a turn waits for the user to clear a dialog
    land_timeout = 20.0  # idle seconds allowed for a pasted prompt to reach the transcript
    idle_grace = 3.0  # idle this long without an end marker = turn done
    preview_interval = 1.5
    launch_timeout = 20.0
    stop_timeout = 10.0
    pane_width = 200
    pane_height = 50

    def __init__(self) -> None:
        self._hosts: dict[str, Host] = {}
        self._known_session_ids: dict[str, str] = {}  # thread_id -> tmux "$N"
        # In-flight dashboard turns per thread, oldest first; Stop interrupts the oldest.
        self._subs: dict[str, list[Submission]] = {}
        self._sub_seq = 0
        self._locks: dict[str, asyncio.Lock] = {}
        self._submit_locks: dict[str, asyncio.Lock] = {}
        self.extra_env: dict[str, str] = {}

    # ----- subclass hooks --------------------------------------------------------------
    @abstractmethod
    def build_launch(self, session: EngineSession) -> tuple[list[str], str | None]:
        """argv for the TUI and the provider session id it will use (None = learned later)."""

    @abstractmethod
    def find_session_tui(self, provider_session_id: str) -> tuple[int | None, str | None]:
        """(pid of a live TUI on this session anywhere, error if a non-TUI writer holds it)."""

    @abstractmethod
    def session_id_of_pid(self, pid: int) -> str | None: ...

    @abstractmethod
    async def compute_status(self, host: Host, ansi: str | None) -> HostedStatus: ...

    @abstractmethod
    def transcript_path(self, provider_session_id: str) -> Path | None: ...

    @abstractmethod
    def make_tracker(self, prompt: str, queued: bool) -> TurnTracker: ...

    def parse_box(self, ansi: str) -> InputBox | None:
        """The TUI's input box in a pane capture (subclasses with a different box override)."""
        return parse_input_box(ansi, self.prompt_chars)

    def open_tail(self, provider_session_id: str | None) -> Any:
        """A transcript reader positioned at the current end: `read_new()` returns new records,
        `path` is None until the transcript is known (see `bind_tail`)."""
        return JsonlTail(self.transcript_path(provider_session_id) if provider_session_id else None, from_end=True)

    def bind_tail(self, tail: Any, provider_session_id: str) -> None:
        """The transcript appeared after the paste: point the tail at its start (all ours)."""
        path = self.transcript_path(provider_session_id)
        if path is not None:
            tail.set_path(path, 0)

    def submit_keys(self, ansi: str, box: InputBox) -> list[str]:
        """Keys that send the pasted draft (the capture is taken with the draft in the box)."""
        return ["Enter"]

    def launch_env(self) -> dict[str, str]:
        env = {"PATH": _clean_shell_env().get("PATH", os.defpath)}
        env.update(self.extra_env)
        return env

    # ----- naming / lookup ---------------------------------------------------------------
    def tmux_name(self, session: EngineSession) -> str:
        return f"{self.session_prefix}{self.harness_id}-{session.thread_id[:8]}"

    def _lock(self, thread_id: str) -> asyncio.Lock:
        return self._locks.setdefault(thread_id, asyncio.Lock())

    def _tui_pid_in_pane(self, pane: PaneInfo) -> int | None:
        if pane.dead:
            return None
        for pid in [pane.pane_pid, *proc_descendants(pane.pane_pid)]:
            if argv_matches(proc_argv(pid), self.tui_names) and pid_alive(pid):
                return pid
        return None

    def _managed_pane(self, session: EngineSession, panes: list[PaneInfo]) -> PaneInfo | None:
        tagged = [p for p in panes if p.thread_tag == session.thread_id and p.harness_tag == self.harness_id]
        if tagged:
            return tagged[0]
        sid = self._known_session_ids.get(session.thread_id)
        if sid:
            hit = next((p for p in panes if p.session_id == sid), None)
            if hit:
                return hit
        name = self.tmux_name(session)
        return next((p for p in panes if p.session_name == name), None)

    async def _tag(self, tmux_session_id: str, thread_id: str) -> None:
        await run_tmux(["set-option", "-t", tmux_session_id, THREAD_OPT, thread_id])
        await run_tmux(["set-option", "-t", tmux_session_id, HARNESS_OPT, self.harness_id])

    def _host_from(self, pane: PaneInfo, pid: int | None, sid: str | None) -> Host:
        prev = None
        for h in self._hosts.values():
            if h.pane_id == pane.pane_id and h.pid == pid:
                prev = h
        return Host(
            session_id=pane.session_id,
            session_name=pane.session_name,
            pane_id=pane.pane_id,
            pane_pid=pane.pane_pid,
            pid=pid,
            provider_session_id=sid,
            started_at=prev.started_at if prev else time.monotonic() - self.startup_grace,
        )

    async def _locate(self, session: EngineSession) -> Host | None:
        """Find the live TUI for this thread without starting anything."""
        cached = self._hosts.get(session.thread_id)
        if cached is not None and pid_alive(cached.pid):
            # Cheap path; the session id may still change (e.g. /clear) — refresh it.
            cached.provider_session_id = self.session_id_of_pid(cached.pid) or cached.provider_session_id  # type: ignore[arg-type]
            return cached
        panes = await list_panes()
        if session.provider_session_id:
            pid, err = await asyncio.to_thread(self.find_session_tui, session.provider_session_id)
            if err:
                raise HostError(err)
            if pid is not None:
                pane = pane_for_pid(pid, panes)
                if pane is None:
                    raise HostError(
                        f"This {self.harness_id} session is open in a terminal outside tmux (pid {pid}). "
                        "Exit it there (or run it inside tmux) so the dashboard can drive it."
                    )
                host = self._host_from(pane, pid, session.provider_session_id)
                self._hosts[session.thread_id] = host
                self._known_session_ids[session.thread_id] = pane.session_id
                return host
        pane = self._managed_pane(session, panes)
        if pane is None:
            return None
        pid = await asyncio.to_thread(self._tui_pid_in_pane, pane)
        self._known_session_ids[session.thread_id] = pane.session_id
        if pid is None:
            return None
        sid = self.session_id_of_pid(pid) or session.provider_session_id
        host = self._host_from(pane, pid, sid)
        self._hosts[session.thread_id] = host
        return host

    async def _start(self, session: EngineSession) -> Host:
        argv, launch_sid = self.build_launch(session)
        workspace = session.workspace if Path(session.workspace).is_dir() else str(Path.home())
        # The shell fallback keeps the pane (and any crash output) when the TUI exits.
        command = f'{shlex.join(argv)}; exec "${{SHELL:-/bin/sh}}"'
        env_args: list[str] = []
        # AOD_THREAD_ID lets `shared-brain send`/`whoami` inside the agent identify its thread.
        thread_env = {"AOD_THREAD_ID": session.thread_id} if self.thread_env else {}
        for k, v in {**self.launch_env(), **thread_env}.items():
            env_args += ["-e", f"{k}={v}"]
        panes = await list_panes()
        pane = self._managed_pane(session, panes)
        if pane is not None:
            if not pane.dead and pane.current_command not in IDLE_SHELLS:
                raise HostError(
                    f"tmux session '{pane.session_name}' is busy running {pane.current_command!r}; "
                    "close it before starting the agent there."
                )
            # Idle shell (TUI exited) or dead pane: replace it — no keystrokes typed into a shell.
            code, _, err = await run_tmux(
                ["respawn-pane", "-k", "-t", pane.pane_id, "-c", workspace, *env_args, command], timeout=10
            )
            if code != 0:
                raise HostError(f"Could not restart the agent in tmux: {err}")
            tmux_sid, pane_id, pane_pid = pane.session_id, pane.pane_id, pane.pane_pid
            name = pane.session_name
            code, out, _ = await run_tmux(["display-message", "-p", "-t", pane_id, "#{pane_pid}"])
            if code == 0 and out.strip().isdigit():
                pane_pid = int(out.strip())
        else:
            name = self.tmux_name(session)
            code, out, err = await run_tmux(
                [
                    "new-session", "-d", "-P", "-F", "#{session_id}\t#{pane_id}\t#{pane_pid}",
                    "-s", name, "-c", workspace,
                    "-x", str(self.pane_width), "-y", str(self.pane_height),
                    *env_args, command,
                ],
                timeout=10,
            )  # fmt: skip
            parts = out.strip().split("\t")
            if code != 0 or len(parts) != 3 or not parts[2].isdigit():
                raise HostError(f"Could not create tmux session '{name}': {err or out}")
            tmux_sid, pane_id, pane_pid = parts[0], parts[1], int(parts[2])
            for opt, val in (("mouse", "on"), ("history-limit", "50000"), ("allow-passthrough", "on")):
                await run_tmux(["set-option", "-t", tmux_sid, opt, val])
        await self._tag(tmux_sid, session.thread_id)
        self._known_session_ids[session.thread_id] = tmux_sid
        deadline = time.monotonic() + self.launch_timeout
        info = PaneInfo(tmux_sid, name, pane_id, pane_pid, False, "", 0, session.thread_id, self.harness_id)
        while time.monotonic() < deadline:
            pid = await asyncio.to_thread(self._tui_pid_in_pane, info)
            if pid is not None:
                host = Host(tmux_sid, name, pane_id, pane_pid, pid, launch_sid, time.monotonic())
                self._hosts[session.thread_id] = host
                if self.launch_applies_settings(session):
                    await self._record_settings(host, self.settings_of(session))
                else:
                    await run_tmux(["set-option", "-u", "-t", tmux_sid, SETTINGS_OPT])
                return host
            await asyncio.sleep(0.1)
        tail = await capture_pane(pane_id, ansi=False)
        raise HostError(f"The {self.harness_id} TUI did not start: {pane_excerpt(tail or '', 6)}")

    async def ensure_hosted(self, session: EngineSession) -> HostedStatus:
        """Make sure the thread's TUI runs (start it if needed); returns its status."""
        async with self._lock(session.thread_id):
            host = await self._locate(session)
            if host is None:
                host = await self._start(session)
        return await self._status(host)

    async def hosted_status(self, session: EngineSession, with_preview: bool = False) -> HostedStatus:
        try:
            host = await self._locate(session)
        except HostError as exc:
            return HostedStatus(state="stopped", summary=str(exc))
        if host is None:
            return HostedStatus(state="stopped")
        st = await self._status(host)
        if not with_preview:
            st.preview = ""
        return st

    async def hosted_tmux_session(self, session: EngineSession) -> str:
        return (await self.ensure_hosted(session)).tmux_session or self.tmux_name(session)

    async def _status(self, host: Host) -> HostedStatus:
        if not pid_alive(host.pid):
            return HostedStatus(state="stopped", tmux_session=host.session_name, tmux_session_id=host.session_id)
        ansi = await capture_pane(host.pane_id, ansi=True)
        st = await self.compute_status(host, ansi)
        # tmux session names are user-editable: report the current one.
        code, out, _ = await run_tmux(["display-message", "-p", "-t", host.pane_id, "#{session_name}"])
        if code == 0 and out.strip():
            host.session_name = out.strip()
        st.tmux_session = host.session_name
        st.tmux_session_id = host.session_id
        st.pid = host.pid
        st.provider_session_id = st.provider_session_id or host.provider_session_id
        return st

    def history_signature(self, provider_session_id: str | None) -> tuple[Any, ...] | None:
        if not provider_session_id:
            return None
        path = self.transcript_path(provider_session_id)
        if path is None:
            return None
        try:
            st = path.stat()
        except OSError:
            return None
        return (str(path), st.st_size, st.st_mtime_ns)

    # ----- turns -----------------------------------------------------------------------
    def _mark_interrupted(self, thread_id: str, everything: bool = False) -> None:
        """Stop ends the *current* turn (the oldest in flight); queued ones still run, as in the TUI."""
        subs = self._subs.get(thread_id) or []
        for sub in subs if everything else subs[:1]:
            sub.interrupted = True

    async def send_turn(self, session: EngineSession, prompt: str) -> AsyncIterator[dict[str, Any]]:  # type: ignore[override]
        tid = session.thread_id
        self._sub_seq += 1
        sub = Submission(seq=self._sub_seq, prompt=prompt)
        subs = self._subs.setdefault(tid, [])
        subs.append(sub)
        try:
            async for evt in self._send_turn(session, prompt, sub):
                yield evt
        finally:
            if sub in subs:
                subs.remove(sub)
            if not subs:
                self._subs.pop(tid, None)

    async def _send_turn(  # noqa: C901
        self, session: EngineSession, prompt: str, sub: Submission
    ) -> AsyncIterator[dict[str, Any]]:
        tid = session.thread_id
        try:
            async with self._lock(tid):
                host = await self._locate(session)
                if host is None:
                    host = await self._start(session)
        except HostError as exc:
            yield {"type": "error", "message": str(exc)}
            return
        if host.provider_session_id and host.provider_session_id != session.provider_session_id:
            session.provider_session_id = host.provider_session_id
            yield {"type": "session_bound", "provider_session_id": host.provider_session_id}

        async with self._submit_locks.setdefault(tid, asyncio.Lock()):
            # 0. model / effort / permission changed in the web UI: apply them first (only
            #    between turns: never with an earlier dashboard turn still in flight)
            if not [o for o in self._subs.get(tid, []) if o.seq < sub.seq]:
                try:
                    host, changed = await self._sync_settings(session, host)
                except HostError as exc:
                    yield {"type": "error", "message": f"Could not apply the new settings: {exc}"}
                    return
                if changed:
                    yield {"type": "pane_preview", "text": "Applied the new model / effort / permission settings."}
            # 1. wait until the TUI can take input (a dialog -> tell the web, wait for the user)
            awaiting = ""
            deadline = time.monotonic() + self.ready_timeout
            while True:
                st = await self._status(host)
                if st.state == "stopped":
                    yield {"type": "error", "message": f"The {self.harness_id} session exited before the message was sent."}
                    return
                if st.can_paste:
                    break
                if st.draft:
                    yield {
                        "type": "error",
                        "message": "Your terminal has an unsent draft in the agent's input box "
                        f"({st.draft[:80]!r}). Send or clear it in the terminal, then try again.",
                    }
                    return
                if st.state == "waiting" and st.summary != awaiting:
                    awaiting = st.summary
                    yield {"type": "awaiting_terminal", "active": True, "summary": st.summary}
                if sub.interrupted:
                    yield {"type": "cancelled"}
                    return
                if time.monotonic() > deadline:
                    yield {"type": "error", "message": "The agent's terminal never became ready for input."}
                    return
                await asyncio.sleep(self.poll_interval)
            if awaiting:
                yield {"type": "awaiting_terminal", "active": False, "summary": ""}

            # 2. submit (queued by the TUI if it is busy, or behind our own earlier turns)
            earlier = [o for o in self._subs.get(tid, []) if o.seq < sub.seq]
            queued = st.state == "busy" or bool(earlier)
            sid = host.provider_session_id or session.provider_session_id
            tail = self.open_tail(sid)
            try:
                await self._submit(host, prompt)
            except HostError as exc:
                yield {"type": "error", "message": str(exc)}
                return
            if queued:
                yield {"type": "queued", "message": "The agent is busy; your message is queued in its terminal."}

        # 3. follow the transcript until the TUI is idle again and the turn has landed
        tracker = self.make_tracker(prompt, queued)
        tracker.later_prompts = lambda: [o.prompt for o in self._subs.get(tid, []) if o.seq > sub.seq]
        was_landed = False
        idle_since: float | None = None
        land_idle = 0.0
        last_preview = 0.0
        last_preview_text = ""
        awaiting = ""
        while True:
            if tail.path is None:
                sid = sid or self.session_id_of_pid(host.pid or 0)
                if sid and sid != session.provider_session_id:
                    session.provider_session_id = sid
                    host.provider_session_id = sid
                    yield {"type": "session_bound", "provider_session_id": sid}
                if sid:
                    self.bind_tail(tail, sid)  # transcript appeared after the paste: all ours
            for rec in tail.read_new():
                for evt in tracker.feed(rec):
                    yield evt
            if tracker.landed and not was_landed:
                was_landed = True
                if queued:
                    yield {"type": "dequeued"}  # the TUI picked the queued message up
            if tracker.superseded:
                # A later dashboard message landed: the rest of the output answers that one.
                usage = tracker.usage_event()
                if usage:
                    yield usage
                if sub.interrupted or tracker.interrupted_marker:
                    # Stopped, and the TUI went straight on to the queued message: still a cancel.
                    yield {"type": "cancelled"}
                else:
                    yield {"type": "superseded"}
                return
            st = await self._status(host)
            now = time.monotonic()
            if st.state == "stopped":
                for rec in tail.read_new():
                    for evt in tracker.feed(rec):
                        yield evt
                if sub.interrupted:
                    yield {"type": "cancelled"}
                else:
                    yield {"type": "error", "message": f"The {self.harness_id} session exited during the turn."}
                return
            if st.state == "waiting":
                if st.summary != awaiting:
                    awaiting = st.summary
                    yield {"type": "awaiting_terminal", "active": True, "summary": st.summary}
            elif awaiting:
                awaiting = ""
                yield {"type": "awaiting_terminal", "active": False, "summary": ""}
            if st.state == "busy" and tracker.landed and st.preview and now - last_preview >= self.preview_interval:
                if st.preview != last_preview_text:
                    last_preview_text = st.preview
                    yield {"type": "pane_preview", "text": st.preview}
                last_preview = now
            if st.state == "idle":
                idle_since = idle_since or now
            else:
                idle_since = None
            if not tracker.landed and queued and st.state == "idle" and norm_text(st.draft) == norm_text(prompt):
                # Some TUIs (agy) answer Stop by putting queued messages back in the input box
                # unsent. Stop was for the turn before this one, so send it on.
                async with self._submit_locks.setdefault(tid, asyncio.Lock()):
                    ansi = await capture_pane(host.pane_id) or ""
                    box = self.parse_box(ansi)
                    if box is not None and box.has_draft and norm_text(box.text) == norm_text(prompt):
                        await send_keys(host.pane_id, *self.submit_keys(ansi, box))
                        land_idle = 0.0
            if not tracker.landed:
                land_idle = land_idle + self.poll_interval if st.state == "idle" else 0.0
                if land_idle > self.land_timeout:
                    if sub.interrupted:
                        yield {"type": "cancelled"}
                        return
                    yield {"type": "error", "message": "The message never reached the agent's transcript."}
                    return
            elif idle_since is not None and (
                (tracker.ended and now - idle_since >= self.poll_interval)
                or now - idle_since >= self.idle_grace
            ):
                for rec in tail.read_new():
                    for evt in tracker.feed(rec):
                        yield evt
                usage = tracker.usage_event()
                if usage:
                    yield usage
                if sub.interrupted or tracker.interrupted_marker:
                    yield {"type": "cancelled"}
                return
            await asyncio.sleep(self.poll_interval)

    async def _submit(self, host: Host, prompt: str) -> None:
        """Paste (after the draft guard) and press Enter."""
        ansi = await capture_pane(host.pane_id)
        box = self.parse_box(ansi or "")
        deadline = time.monotonic() + 1.5
        while box is None and time.monotonic() < deadline:
            # A busy TUI redraws its box (spinner/status in the rule): give it a moment.
            await asyncio.sleep(0.1)
            ansi = await capture_pane(host.pane_id)
            box = self.parse_box(ansi or "")
        if box is None:
            raise HostError("The agent's terminal is showing a dialog; answer it in the terminal first.")
        if box.has_draft:
            raise HostError(
                f"Your terminal has an unsent draft ({box.text[:80]!r}). Send or clear it in the terminal first."
            )
        text = prompt.replace("\r\n", "\n").rstrip("\n")
        await self._insert(host, text)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            await asyncio.sleep(0.1)
            ansi = await capture_pane(host.pane_id) or ""
            box = self.parse_box(ansi)
            if box is not None and box.has_draft:
                break
        else:
            raise HostError("The pasted message did not show up in the agent's input box.")
        await asyncio.sleep(0.15)
        await send_keys(host.pane_id, *self.submit_keys(ansi, box))

    async def _insert(self, host: Host, text: str) -> None:
        """Put `text` in the input box as one draft. Bracketed paste when the TUI has it on;
        a TUI sometimes has it off for a moment (seen with Antigravity: only the first line of
        a two-line message was submitted, the second was left in the box), so wait for it,
        then fall back to typing with the TUI's soft-newline key."""
        if "\n" not in text:
            await paste_text(host.pane_id, text)
            return
        deadline = time.monotonic() + 2.0
        while not await bracketed_paste_on(host.pane_id):
            if time.monotonic() >= deadline:
                if self.soft_newline_key is None:
                    raise HostError(
                        "The agent's terminal isn't accepting multi-line pastes right now; "
                        "send it again in a moment, or as one line."
                    )
                log.warning("bracketed paste is off in %s: typing the message instead", host.pane_id)
                await type_text(host.pane_id, text, self.soft_newline_key)
                return
            await asyncio.sleep(0.1)
        await paste_text(host.pane_id, text)

    async def interrupt(self, session: EngineSession) -> None:
        self._mark_interrupted(session.thread_id)
        try:
            host = await self._locate(session)
        except HostError:
            return
        if host is None:
            return
        st = await self._status(host)
        if st.state in ("busy", "waiting"):
            # One Escape only: a double Escape opens Claude's rewind picker.
            await send_keys(host.pane_id, "Escape")

    async def stop_session(self, session: EngineSession) -> bool:
        """End the hosted TUI gracefully: SIGTERM to the TUI process only (never typed
        `/exit`, which would be appended to a draft). The tmux session stays (shell)."""
        host = await self._locate(session)
        if host is None or host.pid is None:
            return False
        self._mark_interrupted(session.thread_id, everything=True)
        return await self._terminate_tui(session, host)

    # ----- model / effort / permission changes ----------------------------------------------
    @staticmethod
    def settings_of(session: EngineSession) -> dict[str, str]:
        return {
            "model": session.model or "",
            "effort": session.effort or "",
            "permission_mode": session.permission_mode or "auto",
        }

    def launch_applies_settings(self, session: EngineSession) -> bool:
        """Whether the launch command carries the thread's settings (Hermes: new sessions only)."""
        return True

    async def _record_settings(self, host: Host, settings: dict[str, str]) -> None:
        await run_tmux(["set-option", "-t", host.session_id, SETTINGS_OPT, json.dumps(settings, sort_keys=True)])

    async def _recorded_settings(self, host: Host) -> dict[str, str] | None:
        code, out, _ = await run_tmux(["show-options", "-qv", "-t", host.session_id, SETTINGS_OPT])
        if code != 0 or not out.strip():
            return None
        try:
            data = json.loads(out.strip())
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    async def apply_settings(
        self, session: EngineSession, host: Host, old: dict[str, str], new: dict[str, str]
    ) -> Host:
        """Make the idle TUI run with `new`. Default: restart it on the same session with the
        new launch flags (the conversation is resumed; nothing typed is lost — it is idle)."""
        if host.provider_session_id and not session.provider_session_id:
            session.provider_session_id = host.provider_session_id
        await self._terminate_tui(session, host)
        async with self._lock(session.thread_id):
            return await self._start(session)

    async def _sync_settings(
        self,
        session: EngineSession,
        host: Host,
        *,
        allow_waiting_bypass: bool = False,
    ) -> tuple[Host, bool]:
        """Apply web-UI model/effort/permission changes while the TUI is idle (or waiting on
        a prompt when switching to bypass on a launch-flag engine). Returns (host, changed)."""
        wanted = self.settings_of(session)
        recorded = await self._recorded_settings(host)
        if recorded is None:
            # Started before settings were tracked (or resumed without flags): assume current.
            await self._record_settings(host, wanted)
            return host, False
        if recorded == wanted:
            return host, False
        st = await self._status(host)
        can_bypass_waiting = (
            allow_waiting_bypass
            and st.state == "waiting"
            and wanted["permission_mode"] == "bypass"
            and self.launch_applies_settings(session)
        )
        if not can_bypass_waiting and (st.state != "idle" or st.draft):
            return host, False  # never disturb a turn or the user's typing; retried next turn
        host = await self.apply_settings(session, host, recorded, wanted)
        await self._record_settings(host, wanted)
        return host, True

    async def sync_settings_if_running(
        self,
        session: EngineSession,
        *,
        allow_waiting_bypass: bool = False,
    ) -> bool:
        """If the thread's TUI is already running and idle/eligible, apply updated settings now."""
        host = await self._locate(session)
        if host is None:
            return False
        _, changed = await self._sync_settings(session, host, allow_waiting_bypass=allow_waiting_bypass)
        return changed

    async def _terminate_tui(self, session: EngineSession, host: Host) -> bool:
        pid = host.pid
        if pid is None:
            return False
        for sig, wait_s in ((signal.SIGTERM, self.stop_timeout), (signal.SIGKILL, 2.0)):
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                break
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline and pid_alive(pid):
                await asyncio.sleep(0.05)
            if not pid_alive(pid):
                break
        self._hosts.pop(session.thread_id, None)
        return not pid_alive(pid)

    # ----- contract no-ops ---------------------------------------------------------------
    def terminal_command(self, session: EngineSession) -> str:
        argv, _ = self.build_launch(session)
        return shlex.join(argv)

    async def release_for_terminal(self, session: EngineSession) -> None:
        return None

    async def reclaim_from_terminal(self, session: EngineSession) -> None:
        return None

    async def shutdown(self) -> None:
        # Never stop hosted TUIs: they outlive the dashboard by design.
        self._hosts.clear()
