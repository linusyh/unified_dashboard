"""A tiny stand-in for the Claude Code / agy TUIs, run inside a real tmux pane by the tests.

Copied into a temp bin dir as `claude` or `agy` (the flavor is the file's basename). It draws
an input box like the real TUIs (full-width `─` rules around a `❯`/`>` prompt line, dim
placeholder), understands bracketed paste, Enter, Ctrl-U, Backspace and Escape, and writes the
harness's own transcript (+ Claude's live-session registry) into a sandbox:

* claude: $CLAUDE_CONFIG_DIR/projects/<enc cwd>/<sid>.jsonl, $CLAUDE_CONFIG_DIR/sessions/<pid>.json
* agy:    $AOD_FAKE_AGY_DIR/brain/<id>/.system_generated/logs/transcript_full.jsonl, and holds
          an flock on $AOD_FAKE_AGY_DIR/presence/<id>.lock (id created on first submit)

Prompt keywords: SLOW -> the turn takes 2.5 s; ASK -> a permission dialog (keys "1"/Enter
approve, Escape cancels); TOOL -> a tool call + result. Queued messages run one per turn,
except that (claude) queued messages containing MERGE are all taken into one turn, as Claude
Code does: one user record each, one reply.
"""

from __future__ import annotations

import datetime
import fcntl
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import termios
import time
import tty
import uuid
from pathlib import Path

FLAVOR = "agy" if os.path.basename(sys.argv[0]).startswith("agy") else "claude"
PROMPT = "❯" if FLAVOR == "claude" else ">"
CWD = os.getcwd()


def now_iso() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")


def arg_value(name: str) -> str | None:
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a == name and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return None


class State:
    def __init__(self) -> None:
        self.buf = ""
        self.history: list[str] = []
        self.busy = False
        self.waiting = False
        self.turn_deadline = 0.0
        self.current = ""
        self.queue: list[str] = []
        self.last_uuid: str | None = None
        self.step = 0
        self.sid = arg_value("--session-id") or arg_value("--resume") or arg_value("--conversation")
        self.lock_fd: int | None = None
        if FLAVOR == "claude":
            self.home = Path(os.environ["CLAUDE_CONFIG_DIR"])
        else:
            self.home = Path(os.environ["AOD_FAKE_AGY_DIR"])
        if FLAVOR == "agy" and self.sid:
            self.take_lock()
        if self.sid and self.transcript().exists():  # resume: continue the parent chain
            for line in self.transcript().read_text().splitlines():
                rec = json.loads(line)
                self.last_uuid = rec.get("uuid") or self.last_uuid
                self.step = max(self.step, int(rec.get("step_index") or 0) + 1)
        self.write_registry("idle")

    # ----- files -------------------------------------------------------------------------
    def take_lock(self) -> None:
        lock_dir = self.home / "presence"
        lock_dir.mkdir(parents=True, exist_ok=True)
        self.lock_fd = os.open(lock_dir / f"{self.sid}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def transcript(self) -> Path:
        if FLAVOR == "claude":
            enc = "".join(c if c.isalnum() else "-" for c in CWD)
            p = self.home / "projects" / enc / f"{self.sid}.jsonl"
        else:
            p = self.home / "brain" / str(self.sid) / ".system_generated" / "logs" / "transcript_full.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def append(self, rec: dict) -> None:
        if FLAVOR == "claude":
            uid = str(uuid.uuid4())
            rec = {"uuid": uid, "parentUuid": self.last_uuid, "isSidechain": False, "sessionId": self.sid,
                   "timestamp": now_iso(), "cwd": CWD, **rec}  # fmt: skip
            self.last_uuid = uid
        else:
            rec = {"step_index": self.step, "status": "DONE", "created_at": now_iso(), **rec}
            self.step += 1
        with self.transcript().open("a") as fh:
            fh.write(json.dumps(rec) + "\n")

    def write_registry(self, status: str, waiting_for: str | None = None) -> None:
        if FLAVOR != "claude":
            return
        reg = self.home / "sessions"
        reg.mkdir(parents=True, exist_ok=True)
        if sys.platform.startswith("linux"):
            stat = Path("/proc/self/stat").read_text()
            start = stat[stat.rindex(")") + 2 :].split()[19]
        else:  # macOS: Claude records a ctime string
            start = subprocess.run(
                ["/bin/ps", "-o", "lstart=", "-p", str(os.getpid())],
                capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"},
            ).stdout.strip()  # fmt: skip
        tmux_loc = ""
        if os.environ.get("TMUX_PANE"):
            res = subprocess.run(
                ["tmux", "display", "-p", "-t", os.environ["TMUX_PANE"], "#S:#{window_id}.#{pane_id}"],
                capture_output=True, text=True,
            )  # fmt: skip
            tmux_loc = res.stdout.strip()
        data = {"pid": os.getpid(), "sessionId": self.sid, "cwd": CWD, "procStart": start, "kind": "interactive",
                "tmux": tmux_loc, "status": status}  # fmt: skip
        if waiting_for:
            data["waitingFor"] = waiting_for
        tmp = reg / f".{os.getpid()}.tmp"
        tmp.write_text(json.dumps(data))
        os.replace(tmp, reg / f"{os.getpid()}.json")

    def remove_registry(self) -> None:
        if FLAVOR == "claude":
            (self.home / "sessions" / f"{os.getpid()}.json").unlink(missing_ok=True)

    # ----- turns -------------------------------------------------------------------------
    def submit(self, text: str) -> None:
        if self.busy or self.waiting:
            self.queue.append(text)
            if FLAVOR == "claude":
                with self.transcript().open("a") as fh:
                    fh.write(json.dumps({"type": "queue-operation", "operation": "enqueue", "content": text}) + "\n")
            return
        self.start_turn(text)

    def start_turn(self, text: str, *more: str) -> None:
        if FLAVOR == "agy" and not self.sid:
            self.sid = str(uuid.uuid4())
            self.take_lock()
        for t in (text, *more):
            self.history.append(f"{PROMPT} {t}")
            if FLAVOR == "claude":
                self.append({"type": "user", "message": {"role": "user", "content": t}})
            else:
                self.append({"type": "USER_INPUT", "content": f"<USER_REQUEST>\n{t}\n</USER_REQUEST>"})
        text = "\n".join((text, *more))
        self.current = text
        self.busy = True
        self.write_registry("busy")
        if "ASK" in text:
            self.waiting = True
            self.write_registry("waiting", "permission prompt")
        self.turn_deadline = time.monotonic() + (2.5 if "SLOW" in text else 0.4)

    def finish_turn(self) -> None:
        text = self.current
        reply = "ECHO: " + " | ".join(text.splitlines())
        if FLAVOR == "claude":
            if "TOOL" in text:
                self.append({"type": "assistant", "message": {"id": "msg_t", "role": "assistant", "content": [
                    {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "echo hi"}}]}})  # fmt: skip
                self.append({"type": "user", "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": "hi", "is_error": False}]}})  # fmt: skip
            self.append({"type": "assistant", "message": {"id": f"msg_{self.step}", "role": "assistant",
                         "content": [{"type": "text", "text": reply}], "usage": {"input_tokens": 3, "output_tokens": 5}}})  # fmt: skip
            self.append({"type": "system", "subtype": "turn_duration", "durationMs": 400})
        else:
            calls = [{"name": "run_command", "args": {"CommandLine": "echo hi"}}] if "TOOL" in text else []
            self.append({"type": "PLANNER_RESPONSE", "content": "" if calls else reply, "tool_calls": calls,
                         "input_tokens": 3, "output_tokens": 5})  # fmt: skip
            if calls:
                self.append({"type": "RUN_COMMAND", "content": "hi"})
                self.append({"type": "PLANNER_RESPONSE", "content": reply, "input_tokens": 1, "output_tokens": 2})
        self.history.append(f"● {reply}")
        self.end_turn()

    def interrupt(self) -> None:
        if FLAVOR == "claude":
            self.append({"type": "user", "message": {"role": "user", "content": [
                {"type": "text", "text": "[Request interrupted by user]"}]}})  # fmt: skip
        self.history.append("  ⎿  Interrupted · What should Claude do instead?")
        if FLAVOR == "agy" and self.queue:
            # agy puts queued messages back in the input box instead of running them.
            self.buf, self.queue = "\n".join(self.queue), []
        self.end_turn()

    def end_turn(self) -> None:
        self.busy = self.waiting = False
        self.write_registry("idle")
        if FLAVOR == "claude" and any("MERGE" in q for q in self.queue):
            batch, self.queue = self.queue, []
            self.start_turn(*batch)
        elif self.queue:
            self.start_turn(self.queue.pop(0))

    # ----- drawing -----------------------------------------------------------------------
    def draw(self) -> None:
        cols, rows = shutil.get_terminal_size((120, 40))
        rule = "\x1b[38;5;244m" + "─" * cols + "\x1b[39m"
        lines = list(self.history[-(rows - 10) :])
        if self.waiting:
            lines += ["─" * cols, " Bash command", "   echo hi", " Do you want to proceed?", " ❯ 1. Yes", "   2. No",
                      " Esc to cancel"]  # fmt: skip
        else:
            if self.busy:
                lines.append("⣷ Working…" if FLAVOR == "agy" else "✻ Working…")
            for q in self.queue:
                lines.append(f"▸ {q} (alt+m to send immediately)" if FLAVOR == "agy" else f"❯ {q}")
            lines.append(rule)
            if self.buf:
                blines = self.buf.split("\n")
                lines.append(f"\x1b[39m{PROMPT}\xa0{blines[0]}")
                lines += [f"  {b}" for b in blines[1:]]
            else:
                lines.append(f"\x1b[39m{PROMPT}\xa0\x1b[2mTry \"something\"\x1b[0m")
            lines.append(rule)
            if FLAVOR == "claude":
                lines.append("  ⏵⏵ auto mode on" + (" · esc to interrupt" if self.busy else ""))
            else:
                lines.append("esc to cancel" if self.busy else "? for shortcuts")
        out = "\x1b[2J\x1b[H" + "\r\n".join(lines[-rows + 1 :])
        sys.stdout.write(out)
        sys.stdout.flush()


def main() -> None:
    st = State()
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)

    def _bye(*_a) -> None:
        st.remove_registry()
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write("\x1b[?2004l\r\nResume this session with: fake --resume\r\n")
        sys.stdout.flush()
        os._exit(0)

    signal.signal(signal.SIGTERM, _bye)
    signal.signal(signal.SIGHUP, _bye)
    tty.setraw(fd)
    # AOD_FAKE_NO_BRACKETED=1: never enable bracketed paste, so tmux pastes newlines as Enter.
    if not os.environ.get("AOD_FAKE_NO_BRACKETED"):
        sys.stdout.write("\x1b[?2004h")
    st.draw()
    pending = b""
    in_paste = False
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
                    pending = pending[3:]  # ignore other short CSI keys
                    continue
                ch, pending = pending[:1], pending[1:]
                changed = True
                if ch == b"\x1b":
                    if st.busy or st.waiting:
                        st.interrupt()
                elif st.waiting:
                    if ch in (b"1", b"\r"):
                        st.waiting = False
                        st.write_registry("busy")
                elif ch == b"\r":
                    if st.buf.strip():
                        text, st.buf = st.buf, ""
                        st.submit(text)
                elif ch == b"\x15":
                    st.buf = ""
                elif ch == b"\x7f":
                    st.buf = st.buf[:-1]
                elif ch == b"\x03":
                    _bye()
                else:
                    st.buf += ch.decode(errors="replace")
        if st.busy and not st.waiting and time.monotonic() >= st.turn_deadline:
            st.finish_turn()
            changed = True
        if changed:
            st.draw()


if __name__ == "__main__":
    main()
