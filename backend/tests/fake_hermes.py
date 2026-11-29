"""A tiny stand-in for the Hermes classic CLI (`hermes chat --cli`), run in a real tmux pane.

Copied into a temp bin dir as `hermes`. It draws the input box like Hermes v0.23 (full-width
rules around `❯ <italic hint>`, `☤ ❯` + spinner top rule + "ctrl+c stop" footer while busy,
a "Dangerous Command" dialog with a `⚠ ❯` prompt), understands bracketed paste, Enter, Tab,
Ctrl+C, Ctrl+U and Backspace, and writes what the real CLI+gateway write into $HERMES_HOME:

* state.db `sessions` / `messages` rows (a minimal subset of the real schema),
* the per-terminal breadcrumb `terminal-sessions/tty-dev-pts-N`.

Busy input mode: $FAKE_HERMES_BUSY_MODE = interrupt (default: Enter redirects the running turn,
Tab queues) or queue (Enter queues). Ctrl+C on an empty prompt interrupts the turn (and denies a
pending approval); a second Ctrl+C within 2 s exits, like the real CLI.

Prompt keywords: SLOW -> the turn takes 2.5 s; ASK -> an approval dialog ("1"/Enter approve);
TOOL -> a tool call + result.
"""

from __future__ import annotations

import json
import os
import re
import select
import shutil
import signal
import sqlite3
import sys
import termios
import time
import tty
import uuid
from pathlib import Path

HOME = Path(os.environ["HERMES_HOME"])
BUSY_MODE = os.environ.get("FAKE_HERMES_BUSY_MODE", "interrupt")
CWD = os.path.realpath(os.getcwd())
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def arg_value(name: str) -> str | None:
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a == name and i + 1 < len(argv):
            return argv[i + 1]
    return None


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(HOME / "state.db", timeout=5)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL, created_source TEXT,
            model TEXT,
            cwd TEXT, title TEXT, started_at REAL NOT NULL, ended_at REAL, end_reason TEXT,
            parent_session_id TEXT, message_count INTEGER DEFAULT 0, input_tokens INTEGER DEFAULT 0,
            output_tokens INTEGER DEFAULT 0, last_activity_at REAL, hidden INTEGER NOT NULL DEFAULT 0,
            archived INTEGER NOT NULL DEFAULT 0, transcript_revision INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
            role TEXT NOT NULL, content TEXT, tool_call_id TEXT, tool_calls TEXT, tool_name TEXT,
            timestamp REAL NOT NULL, finish_reason TEXT, reasoning TEXT, reasoning_content TEXT,
            display_kind TEXT, display_metadata TEXT, active INTEGER NOT NULL DEFAULT 1,
            _compressed_summary INTEGER NOT NULL DEFAULT 0);
        """
    )
    return conn


class State:
    def __init__(self) -> None:
        HOME.mkdir(parents=True, exist_ok=True)
        self.buf = ""
        self.history: list[str] = []
        self.busy = False
        self.waiting = False
        self.turn_deadline = 0.0
        self.current = ""
        self.queue: list[str] = []
        self.last_ctrl_c = 0.0
        self.spin = 0
        self.sid = arg_value("--resume")
        with db() as conn:
            if self.sid is None or conn.execute("SELECT 1 FROM sessions WHERE id=?", (self.sid,)).fetchone() is None:
                self.sid = self.sid or "local-" + uuid.uuid4().hex
                conn.execute(
                    "INSERT INTO sessions (id, source, created_source, model, cwd, started_at)"
                    " VALUES (?, 'local', 'cli', ?, ?, ?)",
                    (self.sid, arg_value("-m") or "fake-model", CWD, time.time()),
                )
        self.write_breadcrumb()

    def write_breadcrumb(self) -> None:
        name = "tty-" + re.sub(r"[^A-Za-z0-9._-]", "-", os.ttyname(0).strip("/"))
        d = HOME / "terminal-sessions"
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f".{name}.tmp"
        tmp.write_text(json.dumps({"session_id": self.sid, "cwd": CWD, "ts": time.time()}))
        os.replace(tmp, d / name)

    def row(self, role: str, content: str | None, **kw) -> None:
        with db() as conn:
            conn.execute(
                "INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp,"
                " finish_reason, reasoning, reasoning_content, display_kind, display_metadata)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (self.sid, role, content, kw.get("tool_call_id"), kw.get("tool_calls"), kw.get("tool_name"),
                 time.time(), kw.get("finish_reason"), kw.get("reasoning"), kw.get("reasoning"),
                 kw.get("display_kind"), kw.get("display_metadata")),
            )  # fmt: skip
            conn.execute(
                "UPDATE sessions SET message_count = message_count + 1, last_activity_at = ?,"
                " input_tokens = input_tokens + ?, output_tokens = output_tokens + ? WHERE id = ?",
                (time.time(), 3 if role == "assistant" else 0, 5 if role == "assistant" else 0, self.sid),
            )

    # ----- turns -------------------------------------------------------------------------
    def start_turn(self, text: str) -> None:
        self.history.append(f"❯ {text}")
        self.row("user", text)
        self.current = text
        self.busy = True
        self.waiting = "ASK" in text
        self.turn_deadline = time.monotonic() + (2.5 if "SLOW" in text else 0.4)

    def finish_turn(self) -> None:
        text = self.current
        reply = "ECHO: " + " | ".join(text.splitlines())
        if "TOOL" in text:
            calls = [{"id": "call_1", "type": "function", "function": {"name": "terminal",
                                                                         "arguments": '{"command": "echo hi"}'}}]
            self.row("assistant", "", tool_calls=json.dumps(calls), finish_reason="tool_calls", reasoning="plan it")
            self.row("tool", '{"output": "hi", "exit_code": 0, "error": null}', tool_call_id="call_1",
                     tool_name="terminal")  # fmt: skip
        self.row("assistant", reply, finish_reason="stop", reasoning="thinking")
        self.history.append(f"☤ {reply}")
        self.end_turn()

    def interrupt(self) -> None:
        self.row("assistant", "partial", display_metadata='{"interrupted": true}')
        self.history.append("⚡ Interrupted during API call.")
        self.end_turn()

    def end_turn(self) -> None:
        self.busy = self.waiting = False
        if self.queue:
            self.start_turn(self.queue.pop(0))

    # ----- drawing -----------------------------------------------------------------------
    def draw(self) -> None:
        cols, rows = shutil.get_terminal_size((120, 40))
        grey = "\x1b[38;5;102m"
        lines = list(self.history[-(rows - 14) :])
        if self.waiting:
            lines += ["╭" + "─" * 40 + "╮", "│ ⚠️  Dangerous Command", "│ ❯ 1. Allow once", "│   4. Deny",
                      "╰" + "─" * 40 + "╯", "  ↑/↓ to select, Enter to confirm"]  # fmt: skip
        if self.queue:
            lines.append(f" Queue · {len(self.queue)} queued")
            lines += [f" {n}. {q}" for n, q in enumerate(self.queue, 1)]
        if self.busy:
            self.spin = (self.spin + 1) % len(SPIN)
            head = f"── {SPIN[self.spin]} Working… · 1s "
            lines.append(grey + head + "─" * (cols - len(head)) + "\x1b[39m")
        else:
            lines.append(grey + "─" * cols + "\x1b[39m")
        glyph = "⚠ " if self.waiting else ("☤ " if self.busy else "")
        hint = "type to redirect this turn · Tab queues it for after" if self.busy else "Ask anything"
        if self.buf:
            blines = self.buf.split("\n")
            lines.append(f"\x1b[38;5;230m{glyph}❯ \x1b[39m{blines[0]}")
            lines += blines[1:]
        else:
            lines.append(f"\x1b[3m\x1b[38;5;136m{glyph}❯ {hint if not self.waiting else ''}\x1b[0m")
        lines.append(grey + "─" * cols + "\x1b[39m")
        if self.busy and BUSY_MODE == "interrupt":
            foot = "enter interrupt · tab queue · ctrl+c stop"
        elif self.busy:
            foot = "enter queue · ctrl+c stop"
        else:
            foot = "/ commands · @ files · ! shell"
        lines.append(f" ☤ fake-model · ~/work  {foot}")
        sys.stdout.write("\x1b[2J\x1b[H" + "\r\n".join(lines[-rows + 1 :]))
        sys.stdout.flush()


def main() -> None:
    st = State()
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)

    def _bye(*_a) -> None:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write(f"\x1b[?2004l\r\nResume this session with:\r\n  hermes --resume {st.sid}\r\n")
        sys.stdout.flush()
        os._exit(0)

    signal.signal(signal.SIGTERM, _bye)
    signal.signal(signal.SIGHUP, _bye)
    tty.setraw(fd)
    sys.stdout.write("\x1b[?2004h")
    st.draw()
    pending = b""
    in_paste = False
    last_draw = 0.0
    while True:
        r, _, _ = select.select([fd], [], [], 0.05)
        changed = False
        if r:
            data = os.read(fd, 65536)
            if not data:
                _bye()
            pending += data
            while pending:
                if in_paste:
                    end = pending.find(b"\x1b[201~")
                    if end < 0:
                        st.buf += pending.decode(errors="replace").replace("\r", "\n")
                        pending = b""
                        break
                    st.buf += pending[:end].decode(errors="replace").replace("\r", "\n")
                    pending = pending[end + 6 :]
                    in_paste = False
                    changed = True
                    continue
                if pending.startswith(b"\x1b[200~"):
                    in_paste, pending = True, pending[6:]
                    continue
                if pending.startswith(b"\x1b["):
                    if len(pending) < 3:
                        break
                    pending = pending[3:]
                    continue
                ch, pending = pending[:1], pending[1:]
                changed = True
                if ch == b"\x03":  # Ctrl+C
                    if st.buf:
                        st.buf = ""
                    elif st.busy or st.waiting:
                        if time.monotonic() - st.last_ctrl_c < 2.0:
                            _bye()
                        st.last_ctrl_c = time.monotonic()
                        st.interrupt()
                    elif time.monotonic() - st.last_ctrl_c < 2.0:
                        _bye()
                    else:
                        st.last_ctrl_c = time.monotonic()
                elif ch == b"\x1b":
                    pass  # Escape never interrupts (idle: primes the rewind browser)
                elif st.waiting and not st.buf:
                    if ch in (b"1", b"\r"):
                        st.waiting = False
                elif ch == b"\t":
                    if st.busy and st.buf.strip():
                        st.queue.append(st.buf)
                        st.buf = ""
                elif ch == b"\r":
                    if st.buf.strip():
                        text, st.buf = st.buf, ""
                        if text.startswith("/") and not st.busy:
                            # Slash commands run locally (no transcript row): log them for tests.
                            with (HOME / "slash_commands.log").open("a") as fh:
                                fh.write(text + "\n")
                            st.history.append(f"❯ {text}")
                            st.history.append("  ✓ ok")
                        elif st.busy and BUSY_MODE == "queue":
                            st.queue.append(text)
                        elif st.busy:  # interrupt mode: redirect the running turn
                            st.interrupt()
                            st.start_turn(text)
                        else:
                            st.start_turn(text)
                elif ch == b"\x15":
                    st.buf = ""
                elif ch == b"\x7f":
                    st.buf = st.buf[:-1]
                else:
                    st.buf += ch.decode(errors="replace")
        if st.busy and not st.waiting and time.monotonic() >= st.turn_deadline:
            st.finish_turn()
            changed = True
        if changed or (st.busy and time.monotonic() - last_draw > 0.3):
            st.draw()
            last_draw = time.monotonic()


if __name__ == "__main__":
    main()
