"""Hermes Agent engine: the interactive `hermes chat --cli` REPL in a detached tmux session.

Verified live against Hermes v0.23.5 (classic prompt_toolkit CLI):

* Since v0.23 every chat surface is a *client* of the profile's Hermes gateway: `hermes chat`
  discovers or starts it (`hermes gateway ensure`) and the agent runs there. The gateway is a
  daemon (service or self-started, parented by init), so the agent session never depends on the
  dashboard backend, and the hosted REPL is just the one terminal the web UI and the user share.
  Closing the REPL detaches; SIGTERM exits cleanly ("Resume this session with: hermes -c ...").
* The classic CLI is hosted rather than the Ink TUI (`--tui`): its pane is a plain `❯` input box
  between two full-width rules, like Claude Code's, and it has no mouse/alt-screen tricks.
* Session id: the session row is created at launch and the CLI writes a per-terminal breadcrumb
  `$HERMES_HOME/terminal-sessions/tty-dev-pts-N` (`session_id`, `cwd`, `ts`), updated on /new.
  It is matched to the hosted process through the pane's tty, accepted only if written after
  the process started. Fallback: the newest cli session in the workspace since the launch.
* Output: message rows in `$HERMES_HOME/state.db` (see `hermes.py`), read-only.
* Pane markers: idle box line `❯ <italic hint>`; busy = a `☤ ❯` prompt, a braille spinner /
  "Working…" in the box's top rule and footer hints ending in "ctrl+c stop"; an approval or
  clarify prompt puts a dialog above the box and a different glyph before the prompt
  (`⚠ ❯`). Hints are italic (SGR 3), typed text is not.
* While busy, `display.busy_input_mode` decides what Enter does (default *interrupt*: redirect
  the running turn). The footer then reads "enter interrupt · tab queue · ctrl+c stop", and Tab
  queues the message for the next turn instead — so a web message sent while busy is pasted and
  submitted with Tab (Enter when the footer says "enter queue").
* Interrupt: one Ctrl+C on an empty prompt stops the turn (and denies a pending approval). A
  second Ctrl+C within 2 s exits the CLI, and Ctrl+C with a draft only clears the draft — so the
  engine sends exactly one, and only when the prompt holds no draft. Escape is never sent (on an
  idle prompt a double Escape opens the rewind browser).
* Resume (`--resume <id>`) refuses creation flags that differ from the session's (model, --yolo,
  --reasoning ...), so they are passed for new sessions only.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.services.tmux_pty import _clean_shell_env

from . import hermes as hstore
from .base import EngineSession, NativeSession
from .tmux_host import (
    MAX_BOX_LINES,
    MAX_FOOTER_LINES,
    Host,
    HostError,
    HostedStatus,
    InputBox,
    PaneInfo,
    TmuxHostedEngine,
    TurnTracker,
    _is_rule,
    above_box,
    capture_pane,
    footer_text,
    pane_excerpt,
    pid_alive,
    proc_argv,
    proc_stat,
    prompt_matches,
    send_keys,
    strip_ansi,
    styled_chars,
)

PROMPT = "❯"
BUSY_GLYPH = "☤"
_SPINNER_RE = re.compile(r"[⠀-⣿]")
_TTY_SANITIZE_RE = re.compile(r"[^A-Za-z0-9._-]")


@dataclass
class HermesBox(InputBox):
    glyph: str = ""  # "" idle, "☤" busy, anything else = a prompt waiting for the user
    top_text: str = ""  # the box's top rule (spinner / status while busy)


def _is_top_rule(plain: str, min_len: int) -> bool:
    s = plain.strip()
    return len(s) >= min_len and s.startswith("─") and s.endswith("─") and s.count("─") >= 0.4 * len(s)


# Hermes's status bar under the input box: " ☤ <model> · <ctx> · [██░░] ..."
_STATUS_BAR = re.compile(r"^\s*☤ \S+ · .*\[[█▓▒░]+\]")


def parse_hermes_box(ansi_text: str) -> HermesBox | None:
    """Hermes's input box near the bottom of a `capture-pane -e` dump."""
    lines = ansi_text.split("\n")
    plain = [strip_ansi(l).rstrip() for l in lines]
    width = max((len(p) for p in plain), default=0)
    min_len = max(10, int(width * 0.9))
    last = max((i for i, p in enumerate(plain) if p.strip()), default=-1)
    if last < 0:
        return None
    bottom = None
    footer = 0
    for i in range(last, -1, -1):
        if _is_rule(plain[i], min_len):
            bottom = i
            break
        if plain[i].strip():
            footer += 1
            if footer > MAX_FOOTER_LINES:
                return None
    if bottom is None:
        return None
    top = None
    for i in range(bottom - 1, max(-1, bottom - MAX_BOX_LINES - 1), -1):
        if _is_top_rule(plain[i], min_len):
            top = i
            break
    if top is None or top + 1 >= bottom:
        return None
    first = plain[top + 1].lstrip()
    idx = first.find(PROMPT)
    if idx < 0 or idx > 4:
        # A long multi-line draft scrolls inside Hermes's capped-height input area, pushing the
        # `❯` prompt row out of view. Rules plus a footer but no prompt row still mean "the
        # box holds a draft"; a dialog never draws this frame (it erases the box instead).
        body = [plain[i].strip() for i in range(top + 1, bottom)]
        status = next((p for p in plain[bottom + 1 :] if p.strip()), "")
        if not any(body) or any(b.startswith(PROMPT) for b in body) or not _STATUS_BAR.match(status):
            return None
        text = "\n".join(b.replace("\xa0", " ") for b in body if b)
        return HermesBox(
            top=top, bottom=bottom, prompt_char=PROMPT, text=text, has_draft=True,
            glyph="", top_text=plain[top].strip(),
        )  # fmt: skip
    glyph = first[:idx].strip()
    draft = False
    seen_prompt = False
    for ch, ph in styled_chars(lines[top + 1], italic_placeholder=True):
        if not seen_prompt:
            seen_prompt = ch == PROMPT
            continue
        if not ch.isspace() and ch != "\xa0" and not ph:
            draft = True
    for ln in lines[top + 2 : bottom]:
        if any(not ch.isspace() and ch != "\xa0" and not ph for ch, ph in styled_chars(ln, italic_placeholder=True)):
            draft = True
    text_lines = [first[idx + 1 :].replace("\xa0", " ").strip()] + [plain[i].strip() for i in range(top + 2, bottom)]
    text = "\n".join(t for t in text_lines if t)
    return HermesBox(
        top=top, bottom=bottom, prompt_char=PROMPT, text=text if draft else "", has_draft=draft,
        glyph=glyph, top_text=plain[top].strip(),
    )  # fmt: skip


def hermes_pane_state(ansi: str, box: HermesBox | None) -> str:
    """idle | busy | waiting | none (no box: a dialog or still starting)."""
    if box is None:
        return "none"
    if box.glyph and box.glyph != BUSY_GLYPH:
        return "waiting"
    footer = footer_text(ansi, box)
    top_status = box.top_text.strip("─ ")
    if (
        box.glyph == BUSY_GLYPH
        or "ctrl+c stop" in footer
        or _SPINNER_RE.search(top_status[:4] if top_status else "")
        or top_status.split(" · ")[0].endswith("Working…")
    ):
        return "busy"
    return "idle"


class HermesTurnTracker(TurnTracker):
    """state.db message rows -> engine events for one dashboard turn."""

    def __init__(self, prompt: str, queued: bool) -> None:
        super().__init__(prompt, queued)
        self.seen: set[int] = set()
        self.emitted_text = False

    def feed(self, rec: dict[str, Any]) -> list[dict[str, Any]]:
        if self.superseded:
            return []
        role = rec.get("role")
        if role == "_totals":
            if self.landed:
                self.input_tokens += max(0, int(rec.get("input_delta") or 0))
                self.output_tokens += max(0, int(rec.get("output_delta") or 0))
            return []
        rid = rec.get("id")
        if isinstance(rid, int):
            if rid in self.seen:
                return []
            self.seen.add(rid)
        out: list[dict[str, Any]] = []
        if role == "user":
            text = str(rec.get("content") or "")
            if self.check_superseded(text):
                return out
            if not self.landed and (prompt_matches(self.prompt, text) or not self.queued):
                self.landed = True
            return out
        if not self.landed:
            return out
        if role == "assistant":
            reasoning = hstore.reasoning_of(rec)
            if reasoning:
                out.append({"type": "reasoning_delta", "text": reasoning})
            text = "" if hstore.is_hidden(rec) else str(rec.get("content") or "").strip()
            if text:
                out.append({"type": "text_delta", "text": ("\n\n" + text) if self.emitted_text else text})
                self.emitted_text = True
            calls = hstore.tool_calls_of(rec)
            for call in calls:
                out.append({**call, "type": "tool_use", "status": "running"})
            if hstore.is_interrupted(rec):
                self.interrupted_marker = self.ended = True
            elif str(rec.get("finish_reason") or "") == "stop" and not calls:
                self.ended = True
        elif role == "tool":
            output, is_error = hstore.tool_output(rec)
            out.append({"type": "tool_result", "id": str(rec.get("tool_call_id") or ""), "is_error": is_error,
                        "output": output})  # fmt: skip
        return out


def _comm(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return ""


def is_hermes_cli(pid: int) -> bool:
    """An interactive Hermes chat client (the launcher renames its process to `hermes`). The
    gateway daemon and headless one-shot runs are not TUIs."""
    argv = proc_argv(pid)
    if not argv:
        return False
    if not (_comm(pid) == "hermes" or os.path.basename(argv[0]) == "hermes"
            or (len(argv) > 1 and os.path.basename(argv[1]) == "hermes")):  # fmt: skip
        return False
    if "gateway" in argv or "acp" in argv or "--oneshot" in argv or "-z" in argv:
        return False
    if "-q" in argv or "--query" in argv or "--query-file" in argv or "--format" in argv:
        return False
    return pid_alive(pid)


def _boot_time() -> float:
    try:
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except OSError:
        pass
    return 0.0


def proc_start_epoch(pid: int) -> float | None:
    st = proc_stat(pid)
    if st is None:
        return None
    return _boot_time() + st[2] / os.sysconf("SC_CLK_TCK")


def proc_tty(pid: int) -> str | None:
    for fd in (0, 1, 2):
        try:
            target = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            continue
        if target.startswith("/dev/pts/") or target.startswith("/dev/tty"):
            return target
    return None


class HermesTmuxEngine(TmuxHostedEngine):
    harness_id = "hermes"
    tui_names = ("hermes",)
    prompt_chars = (PROMPT,)
    # prompt_toolkit: Ctrl-J is Enter (submits), so no typed fallback for multi-line text.
    soft_newline_key = None
    thread_env = False  # tools run in the gateway, which may inherit the first pane's env
    startup_grace = 15.0  # loading + attaching to the gateway takes a few seconds
    idle_grace = 2.0
    # prompt_toolkit erases the box + footer for a frame or two while it prints output above;
    # only a box that stays gone this long is a dialog (a real dialog keeps it hidden).
    box_gone_grace = 2.5

    def __init__(self, home: Path | None = None, binary: list[str] | None = None) -> None:
        super().__init__()
        self._home = home
        self.binary = binary  # tests: a fake CLI
        env_home = os.environ.get("HERMES_HOME", "").strip()
        if home is not None:
            self.extra_env["HERMES_HOME"] = str(home)
        elif env_home:
            self.extra_env["HERMES_HOME"] = env_home
        self._last_box: dict[str, tuple[float, str]] = {}  # pane id -> (seen at, idle|busy|waiting)

    @property
    def home(self) -> Path:
        return self._home or hstore.hermes_home()

    # ----- launch ------------------------------------------------------------------------
    def _exe(self) -> list[str]:
        if self.binary:
            return list(self.binary)
        return [shutil.which("hermes", path=_clean_shell_env().get("PATH")) or "hermes"]

    def _session_exists(self, sid: str) -> bool:
        with hstore.open_ro(self.home) as conn:
            if conn is None:
                return False
            try:
                return hstore.session_row(conn, sid) is not None
            except Exception:
                return False

    def build_launch(self, session: EngineSession) -> tuple[list[str], str | None]:
        argv = [*self._exe(), "chat", "--cli"]
        sid = session.provider_session_id
        if sid and hstore.safe_id(sid) and self._session_exists(sid):
            # Creation options are frozen into the session; resume must not restate them.
            return [*argv, "--resume", sid], sid
        return [*argv, *hstore.creation_args(session.model, session.effort, session.permission_mode)], None

    # ----- discovery ---------------------------------------------------------------------
    def _tui_pid_in_pane(self, pane: PaneInfo) -> int | None:
        from .tmux_host import proc_descendants

        if pane.dead:
            return None
        for pid in [pane.pane_pid, *proc_descendants(pane.pane_pid)]:
            if is_hermes_cli(pid):
                return pid
        return None

    def session_id_of_pid(self, pid: int) -> str | None:
        if not pid:
            return None
        started = proc_start_epoch(pid)
        tty = proc_tty(pid)
        if tty:
            name = "tty-" + _TTY_SANITIZE_RE.sub("-", tty.strip().strip("/"))[:120]
            try:
                crumb = json.loads((self.home / "terminal-sessions" / name).read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                crumb = None
            if isinstance(crumb, dict):
                sid = str(crumb.get("session_id") or "").strip()
                ts = crumb.get("ts")
                fresh = started is None or (isinstance(ts, (int, float)) and ts >= started - 1.0)
                if sid and fresh and hstore.safe_id(sid):
                    return sid
        if started is None:
            return None
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            cwd = None
        return hstore.newest_session_since(started - 1.0, cwd, self.home)

    def find_session_tui(self, provider_session_id: str) -> tuple[int | None, str | None]:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if is_hermes_cli(pid) and self.session_id_of_pid(pid) == provider_session_id:
                return pid, None
        return None, None

    # ----- status ------------------------------------------------------------------------
    def parse_box(self, ansi: str) -> HermesBox | None:
        return parse_hermes_box(ansi)

    async def compute_status(self, host: Host, ansi: str | None) -> HostedStatus:
        ansi = ansi or ""
        box = parse_hermes_box(ansi)
        pane_state = hermes_pane_state(ansi, box)
        now = time.monotonic()
        young = now - host.started_at < self.startup_grace
        summary = ""
        last = self._last_box.get(host.pane_id)
        if pane_state != "none":
            self._last_box[host.pane_id] = (now, pane_state)
        if pane_state == "none" and last is not None and now - last[0] < self.box_gone_grace:
            # transient redraw: keep the last state, but nothing can be pasted right now
            return HostedStatus(state=last[1], provider_session_id=host.provider_session_id, can_paste=False)
        if pane_state == "none":
            state = "starting" if young else "waiting"
            if state == "waiting":
                summary = pane_excerpt(ansi)
        elif pane_state == "waiting":
            state = "waiting"
            summary = above_box(ansi, box, 14)
        else:
            state = pane_state
        sid = await asyncio.to_thread(self.session_id_of_pid, host.pid) if host.pid else None
        return HostedStatus(
            state=state,
            provider_session_id=sid,
            summary=summary[-800:],
            preview=above_box(ansi, box) if state == "busy" else "",
            can_paste=box is not None and not box.has_draft and state in ("idle", "busy"),
            draft=box.text if box is not None and box.has_draft else "",
        )

    # ----- sending -------------------------------------------------------------------------
    def submit_keys(self, ansi: str, box: InputBox) -> list[str]:
        assert isinstance(box, HermesBox)
        footer = footer_text(ansi, box)
        if hermes_pane_state(ansi, box) == "busy" and "tab queue" in footer:
            return ["Tab"]  # Enter would redirect (interrupt) the running turn
        return ["Enter"]

    async def _submit(self, host: Host, prompt: str) -> None:
        ansi_before = await capture_pane(host.pane_id) or ""
        box = parse_hermes_box(ansi_before)
        await super()._submit(host, prompt)
        if box is None or hermes_pane_state(ansi_before, box) != "busy":
            return
        # Tab only queues while busy; if the turn ended between paste and Tab the draft is
        # still in an idle box — send it normally.
        await asyncio.sleep(0.5)
        ansi = await capture_pane(host.pane_id) or ""
        after = parse_hermes_box(ansi)
        if after is not None and after.has_draft and hermes_pane_state(ansi, after) == "idle":
            await send_keys(host.pane_id, "Enter")

    # ----- model / effort / permission changes --------------------------------------------
    def launch_applies_settings(self, session: EngineSession) -> bool:
        # `--resume` refuses creation flags, so a resumed session runs with what it was created
        # with (unknown here): only a brand-new session's flags are known.
        return not session.provider_session_id

    async def apply_settings(
        self, session: EngineSession, host: Host, old: dict[str, str], new: dict[str, str]
    ) -> Host:
        """Hermes switches settings in place with its own slash commands (session scope), so
        the REPL is never restarted: `/model`, `/reasoning`, `/yolo` (a toggle)."""
        cmds: list[str] = []
        if new["model"] != old.get("model", ""):
            provider, model_id = hstore.split_model(new["model"])
            if model_id:
                cmds.append(f"/model {model_id}" + (f" --provider {provider}" if provider else "") + " --session")
            else:
                cmds.append("/model reset")
        if new["effort"] != old.get("effort", "") and new["effort"] in ("low", "medium", "high", "xhigh", "max"):
            cmds.append(f"/reasoning {new['effort']}")
        if (new["permission_mode"] == "bypass") != (old.get("permission_mode") == "bypass"):
            cmds.append("/yolo")
        for cmd in cmds:
            await self._submit(host, cmd)
            await self._wait_settled(host)
        return host

    async def _wait_settled(self, host: Host, timeout: float = 20.0) -> None:
        """Wait for a slash command to finish: the prompt idle again with an empty box."""
        deadline = time.monotonic() + timeout
        await asyncio.sleep(self.poll_interval)
        while time.monotonic() < deadline:
            st = await self._status(host)
            if st.state == "idle" and st.can_paste:
                return
            if st.state in ("waiting", "stopped"):
                break
            await asyncio.sleep(self.poll_interval)
        raise HostError("Hermes did not accept the settings change; check its terminal.")

    async def interrupt(self, session: EngineSession) -> None:
        self._mark_interrupted(session.thread_id)
        try:
            host = await self._locate(session)
        except Exception:
            return
        if host is None or not pid_alive(host.pid):
            return
        ansi = await capture_pane(host.pane_id) or ""
        box = parse_hermes_box(ansi)
        if box is None or box.has_draft:
            return  # a dialog without a prompt, or the user's draft (Ctrl+C would only clear it)
        if hermes_pane_state(ansi, box) in ("busy", "waiting"):
            await send_keys(host.pane_id, "C-c")  # exactly one: a second within 2 s exits Hermes

    # ----- transcript ----------------------------------------------------------------------
    def transcript_path(self, provider_session_id: str) -> Path | None:
        if not hstore.safe_id(provider_session_id):
            return None
        return hstore.db_path(self.home)

    def open_tail(self, provider_session_id: str | None) -> Any:
        return hstore.StateDbTail(self.home, provider_session_id, from_end=True)

    def bind_tail(self, tail: Any, provider_session_id: str) -> None:
        tail.set_path(provider_session_id, 0)

    def history_signature(self, provider_session_id: str | None) -> tuple[Any, ...] | None:
        if not provider_session_id:
            return None
        return hstore.history_signature(provider_session_id, self.home)

    def make_tracker(self, prompt: str, queued: bool) -> TurnTracker:
        return HermesTurnTracker(prompt, queued)

    async def load_history(self, provider_session_id: str) -> list[dict[str, Any]]:
        return await asyncio.to_thread(hstore.load_history, provider_session_id, self.home)

    async def list_native_sessions(self, workspace: str | None = None, limit: int = 50) -> list[NativeSession]:
        return await asyncio.to_thread(hstore.list_sessions, workspace, limit, self.home)


ENGINE_CLASS = HermesTmuxEngine
