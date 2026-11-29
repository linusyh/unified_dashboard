"""Claude engine tests.

Default tests drive a fake `claude` (a small Python script put first on PATH) that speaks the
stream-json control protocol. Tests marked `live` drive the real CLI (AOD_LIVE_TESTS=1).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from app.engines import claude as claude_mod
from app.engines.base import EngineSession
from app.engines.claude import (
    ClaudeEngine,
    ClaudeWriterConflict,
    find_session_writers,
    load_claude_history,
    transcript_branch_points,
)

FAKE_CLAUDE = r"""#!__PY__
import json, os, queue, signal, subprocess, sys, threading, time
argv = sys.argv[1:]
log = os.environ.get("FAKE_CLAUDE_LOG")
if log:
    with open(log, "a") as fh:
        fh.write(json.dumps({"pid": os.getpid(), "argv": argv}) + "\n")

def opt(name):
    return argv[argv.index(name) + 1] if name in argv else None

sid = opt("--session-id") or opt("--resume") or "no-session"

if "-p" not in argv:  # fake TUI: records every line it receives; exits on /exit or SIGTERM
    print("fake tui ready", flush=True)
    tui_log = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "tui_input.log")
    for line in sys.stdin:
        with open(tui_log, "a") as fh:
            fh.write(line)
        if "/exit" in line:
            sys.exit(0)
    sys.exit(0)

if os.environ.get("FAKE_CLAUDE_IGNORE_TERM"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

home = os.environ["CLAUDE_CONFIG_DIR"]
proj = os.path.join(home, "projects", "-fake-ws")
os.makedirs(proj, exist_ok=True)
transcript = os.path.join(proj, sid + ".jsonl")
stdin_log = os.environ.get("FAKE_CLAUDE_STDIN_LOG")

inbox = queue.Queue()
def reader():
    for line in sys.stdin:
        if stdin_log:
            with open(stdin_log, "a") as fh:
                fh.write(line)
        try:
            inbox.put(json.loads(line))
        except ValueError:
            pass
    inbox.put(None)
threading.Thread(target=reader, daemon=True).start()

total = 0.0
interrupted = threading.Event()
deferred = []

def out(obj):
    obj.setdefault("session_id", sid)
    sys.stdout.write(json.dumps(obj) + "\n"); sys.stdout.flush()

def ctrl_ok(rid, resp=None):
    sys.stdout.write(json.dumps({"type": "control_response", "response": {"subtype": "success", "request_id": rid, "response": resp or {}}}) + "\n"); sys.stdout.flush()

def next_msg(block=True, timeout=None):
    if deferred:
        return deferred.pop(0)
    return inbox.get(block, timeout)

def wait_for_control_response(rid):
    while True:
        m = inbox.get()
        if m is None:
            sys.exit(0)
        if m.get("type") == "control_response" and m["response"].get("request_id") == rid:
            return m["response"]["response"]
        if m.get("type") == "control_request":
            handle_control(m)
        else:
            deferred.append(m)

def handle_control(m):
    sub = m["request"].get("subtype")
    if sub == "interrupt":
        interrupted.set()
    ctrl_ok(m["request_id"], {"commands": []} if sub == "initialize" else {})

def result(text, is_error=False, subtype="success"):
    global total
    total += 0.01
    out({"type": "result", "subtype": subtype, "is_error": is_error, "result": text,
         "total_cost_usd": total, "usage": {"input_tokens": 3, "output_tokens": 2},
         "model_usage_since_last_result": {"fake": {"costUSD": 0.01}}})

def turn(prompt):
    with open(transcript, "a") as fh:
        fh.write(json.dumps({"type": "user", "uuid": os.urandom(4).hex(), "message": {"role": "user", "content": prompt}}) + "\n")
    interrupted.clear()
    out({"type": "system", "subtype": "init"})
    if prompt == "crash":
        sys.stderr.write("boom: fake crash\n"); sys.stderr.flush(); os._exit(3)
    if prompt == "perm":
        out({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "touch x"}}]}})
        sys.stdout.write(json.dumps({"type": "control_request", "request_id": "perm-1", "request": {
            "subtype": "can_use_tool", "tool_name": "Bash", "input": {"command": "touch x"},
            "permission_suggestions": [{"type": "addRules", "rules": [{"toolName": "Bash", "ruleContent": "touch x"}], "behavior": "allow", "destination": "localSettings"},
                                       {"type": "setMode", "mode": "acceptEdits", "destination": "session"}],
            "tool_use_id": "toolu_1"}}) + "\n"); sys.stdout.flush()
        resp = wait_for_control_response("perm-1")
        ok = resp.get("behavior") == "allow"
        out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_1", "is_error": not ok, "content": "ran" if ok else resp.get("message", "")}]}})
        out({"type": "assistant", "message": {"content": [{"type": "text", "text": "allowed" if ok else "denied"}]}})
        result("allowed" if ok else "denied"); return
    if prompt == "slow":
        out({"type": "stream_event", "event": {"type": "message_start"}})
        for _ in range(400):
            try:
                m = inbox.get(timeout=0.05)
            except queue.Empty:
                m = False
            if m is None:
                sys.exit(0)
            if m and m.get("type") == "control_request":
                handle_control(m)
            if interrupted.is_set():
                out({"type": "user", "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]}})
                result("", True, "error_during_execution"); return
            out({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "tick "}}})
        result("never interrupted"); return
    if prompt == "bgjob":
        child = subprocess.Popen(["sleep", "30"])  # inherits our stdout/stderr, like run_in_background
        with open(os.environ["FAKE_CLAUDE_CHILD_PIDS"], "a") as fh:
            fh.write(f"{child.pid}\n")
    out({"type": "stream_event", "event": {"type": "message_start"}})
    out({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "hmm"}}})
    out({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hel"}}})
    out({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "lo"}}})
    out({"type": "assistant", "message": {"content": [{"type": "text", "text": "Hello"}]}})
    result("Hello")

while True:
    m = next_msg()
    if m is None:
        if os.environ.get("FAKE_CLAUDE_IGNORE_EOF"):
            while True:
                time.sleep(1)
        sys.exit(0)
    if m.get("type") == "control_request":
        handle_control(m)
    elif m.get("type") == "user":
        turn(m["message"]["content"])
"""


# --------------------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------------------
@pytest.fixture
def fake_env(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "claude"
    fake.write_text(FAKE_CLAUDE.replace("__PY__", sys.executable))
    fake.chmod(0o755)
    home = tmp_path / "claude-home"
    (home / "projects").mkdir(parents=True)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(tmp_path / "argv.log"))
    monkeypatch.setenv("FAKE_CLAUDE_STDIN_LOG", str(tmp_path / "stdin.log"))
    monkeypatch.setenv("FAKE_CLAUDE_CHILD_PIDS", str(tmp_path / "children.txt"))
    monkeypatch.setattr(claude_mod, "CLOSE_GRACE_S", 2.0)
    monkeypatch.setattr(claude_mod, "TERM_GRACE_S", 1.0)
    monkeypatch.setattr(claude_mod, "INTERRUPT_GRACE_S", 3.0)
    ws = tmp_path / "ws"
    ws.mkdir()
    yield {"tmp": tmp_path, "bin": bindir, "fake": fake, "home": home, "ws": ws}
    children = tmp_path / "children.txt"
    if children.exists():
        for pid in children.read_text().split():
            try:
                os.kill(int(pid), signal.SIGKILL)  # sleep processes the fake (i.e. this test) started
            except ProcessLookupError:
                pass


def _argv_log(env) -> list[dict]:
    path = env["tmp"] / "argv.log"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def run(coro, timeout: float = 30.0):
    return asyncio.run(asyncio.wait_for(coro, timeout))


async def collect(engine, session, prompt, on_event=None):
    events = []
    async for evt in engine.send_turn(session, prompt):
        events.append(evt)
        if on_event is not None:
            await on_event(evt)
    return events


def _session(env, **kw) -> EngineSession:
    return EngineSession(thread_id=kw.pop("thread_id", "thread-1234abcd"), workspace=str(env["ws"]), **kw)


def _texts(events) -> str:
    return "".join(e["text"] for e in events if e["type"] == "text_delta")


# --------------------------------------------------------------------------------------
# turns on one persistent process
# --------------------------------------------------------------------------------------
def test_two_turns_share_one_process(fake_env):
    async def main():
        engine = ClaudeEngine(claude_home=fake_env["home"])
        s = _session(fake_env, model="sonnet", effort="xhigh", permission_mode="auto")
        try:
            ev1 = await collect(engine, s, "hi")
            pid1 = engine.owned_pid(s.thread_id)
            sid = next(e["provider_session_id"] for e in ev1 if e["type"] == "session_bound")
            s.provider_session_id = sid
            ev2 = await collect(engine, s, "again")
            assert engine.owned_pid(s.thread_id) == pid1
            return ev1, ev2, sid
        finally:
            await engine.shutdown()

    ev1, ev2, sid = run(main())
    uuid.UUID(sid)  # a fresh session gets a pre-assigned UUID
    for events in (ev1, ev2):
        assert _texts(events) == "Hello"
        assert [e["text"] for e in events if e["type"] == "reasoning_delta"] == ["hmm"]
        usage = [e for e in events if e["type"] == "usage"]
        assert usage == [{"type": "usage", "cost_usd": 0.01, "input_tokens": 3, "output_tokens": 2}]
        assert sum(e["type"] == "session_bound" for e in events) == 1
    spawns = _argv_log(fake_env)
    assert len(spawns) == 1
    argv = spawns[0]["argv"]
    for flag in ("--input-format", "--output-format", "--include-partial-messages", "--verbose"):
        assert flag in argv
    assert argv[argv.index("--permission-prompts") + 1] == "host"
    assert argv[argv.index("--permission-prompt-tool") + 1] == "stdio"
    assert argv[argv.index("--permission-mode") + 1] == "auto"
    assert argv[argv.index("--effort") + 1] == "xhigh"
    assert argv[argv.index("--session-id") + 1] == sid and "--resume" not in argv
    stdin = [json.loads(l) for l in (fake_env["tmp"] / "stdin.log").read_text().splitlines()]
    users = [m for m in stdin if m["type"] == "user"]
    assert users[0]["message"] == {"role": "user", "content": "hi"}
    assert stdin[0]["request"]["subtype"] == "initialize"


def test_turn_completes_on_result_even_if_background_job_holds_stdout(fake_env):
    async def main():
        engine = ClaudeEngine(claude_home=fake_env["home"])
        s = _session(fake_env)
        try:
            t0 = time.monotonic()
            events = await collect(engine, s, "bgjob")
            return events, time.monotonic() - t0
        finally:
            await engine.shutdown()

    events, elapsed = run(main())
    assert events[-1]["type"] == "usage"
    assert elapsed < 5


def test_crash_reports_stderr(fake_env):
    async def main():
        engine = ClaudeEngine(claude_home=fake_env["home"])
        try:
            return await collect(engine, _session(fake_env), "crash")
        finally:
            await engine.shutdown()

    events = run(main())
    assert events[-1]["type"] == "error" and "boom" in events[-1]["message"]


def test_config_change_restarts_with_resume(fake_env):
    async def main():
        engine = ClaudeEngine(claude_home=fake_env["home"])
        s = _session(fake_env)
        try:
            ev = await collect(engine, s, "hi")
            s.provider_session_id = next(e["provider_session_id"] for e in ev if e["type"] == "session_bound")
            pid1 = engine.owned_pid(s.thread_id)
            s.model = "opus"
            await collect(engine, s, "hi")
            return s.provider_session_id, pid1, engine.owned_pid(s.thread_id)
        finally:
            await engine.shutdown()

    sid, pid1, pid2 = run(main())
    assert pid1 != pid2
    argv2 = _argv_log(fake_env)[1]["argv"]
    assert argv2[argv2.index("--resume") + 1] == sid and argv2[argv2.index("--model") + 1] == "opus"


# --------------------------------------------------------------------------------------
# permissions and interrupt
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize("decision", ["allow_once", "allow_always", "deny"])
def test_permission_round_trip(fake_env, decision):
    async def main():
        engine = ClaudeEngine(claude_home=fake_env["home"])
        s = _session(fake_env)

        async def on_event(evt):
            if evt["type"] == "permission_request":
                await engine.respond_permission(s, evt["request_id"], decision)

        try:
            return await collect(engine, s, "perm", on_event)
        finally:
            await engine.shutdown()

    events = run(main())
    req = next(e for e in events if e["type"] == "permission_request")
    assert req == {
        "type": "permission_request",
        "request_id": "perm-1",
        "tool": "Bash",
        "summary": "command: touch x",
        "options": ["allow_once", "allow_always", "deny"],
    }
    assert {"type": "permission_resolved", "request_id": "perm-1", "decision": decision} in events
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["is_error"] is (decision == "deny")
    stdin = [json.loads(l) for l in (fake_env["tmp"] / "stdin.log").read_text().splitlines()]
    resp = next(m for m in stdin if m["type"] == "control_response")["response"]
    assert resp["request_id"] == "perm-1" and resp["subtype"] == "success"
    if decision == "deny":
        assert resp["response"]["behavior"] == "deny" and resp["response"]["message"]
    else:
        assert resp["response"]["behavior"] == "allow"
        assert resp["response"]["updatedInput"] == {"command": "touch x"}
        if decision == "allow_always":  # only rule/dir suggestions, never a session-wide mode switch
            assert [p["type"] for p in resp["response"]["updatedPermissions"]] == ["addRules"]
        else:
            assert "updatedPermissions" not in resp["response"]


def test_interrupt_keeps_session_process(fake_env):
    async def main():
        engine = ClaudeEngine(claude_home=fake_env["home"])
        s = _session(fake_env)
        ticks = 0

        async def on_event(evt):
            nonlocal ticks
            if evt["type"] == "text_delta":
                ticks += 1
                if ticks == 3:
                    asyncio.create_task(engine.interrupt(s))

        try:
            ev1 = await collect(engine, s, "slow", on_event)
            pid1 = engine.owned_pid(s.thread_id)
            ev2 = await collect(engine, s, "after")
            return ev1, ev2, pid1, engine.owned_pid(s.thread_id)
        finally:
            await engine.shutdown()

    ev1, ev2, pid1, pid2 = run(main())
    assert ev1[-1] == {"type": "cancelled"}
    assert not any(e["type"] == "error" for e in ev1)
    assert pid1 is not None and pid1 == pid2
    assert _texts(ev2) == "Hello"
    stdin = [json.loads(l) for l in (fake_env["tmp"] / "stdin.log").read_text().splitlines()]
    assert any(m.get("request", {}).get("subtype") == "interrupt" for m in stdin)


def test_abandoned_turn_is_interrupted_and_drained(fake_env):
    async def main():
        engine = ClaudeEngine(claude_home=fake_env["home"])
        s = _session(fake_env)
        try:
            gen = engine.send_turn(s, "slow")
            async for evt in gen:
                if evt["type"] == "text_delta":
                    break
            await gen.aclose()
            pid1 = engine.owned_pid(s.thread_id)
            ev2 = await collect(engine, s, "after")
            return ev2, pid1, engine.owned_pid(s.thread_id)
        finally:
            await engine.shutdown()

    ev2, pid1, pid2 = run(main())
    assert pid1 == pid2
    assert _texts(ev2) == "Hello" and ev2[-1]["type"] == "usage"


# --------------------------------------------------------------------------------------
# idle reaper and terminal handoff
# --------------------------------------------------------------------------------------
def test_idle_reaper_closes_and_next_turn_resumes(fake_env):
    async def main():
        engine = ClaudeEngine(idle_minutes=0.5 / 60, claude_home=fake_env["home"])
        s = _session(fake_env)
        try:
            ev = await collect(engine, s, "hi")
            s.provider_session_id = next(e["provider_session_id"] for e in ev if e["type"] == "session_bound")
            proc = engine._owned[s.thread_id].proc
            deadline = time.monotonic() + 10
            while engine.owned_pid(s.thread_id) is not None and time.monotonic() < deadline:
                await asyncio.sleep(0.1)  # background reaper loop does the work
            assert engine.owned_pid(s.thread_id) is None
            assert proc.returncode == 0  # clean exit on stdin close
            ev2 = await collect(engine, s, "again")
            return ev2
        finally:
            await engine.shutdown()

    ev2 = run(main())
    assert _texts(ev2) == "Hello"
    spawns = _argv_log(fake_env)
    assert len(spawns) == 2 and "--resume" in spawns[1]["argv"]


def test_release_for_terminal_closes_stdin_cleanly(fake_env):
    async def main():
        engine = ClaudeEngine(claude_home=fake_env["home"])
        s = _session(fake_env)
        try:
            await collect(engine, s, "hi")
            proc = engine._owned[s.thread_id].proc
            await engine.release_for_terminal(s)
            return proc.returncode, engine.owned_pid(s.thread_id)
        finally:
            await engine.shutdown()

    code, pid = run(main())
    assert code == 0 and pid is None


def test_release_escalates_only_for_hung_owned_process(fake_env, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_IGNORE_EOF", "1")
    monkeypatch.setenv("FAKE_CLAUDE_IGNORE_TERM", "1")
    monkeypatch.setattr(claude_mod, "CLOSE_GRACE_S", 0.5)
    monkeypatch.setattr(claude_mod, "TERM_GRACE_S", 0.5)

    async def main():
        engine = ClaudeEngine(claude_home=fake_env["home"])
        s = _session(fake_env)
        try:
            await collect(engine, s, "hi")
            proc = engine._owned[s.thread_id].proc
            await engine.release_for_terminal(s)
            return proc.returncode
        finally:
            await engine.shutdown()

    assert run(main()) == -signal.SIGKILL


def test_terminal_command(fake_env):
    engine = ClaudeEngine(claude_home=fake_env["home"])
    s = _session(
        fake_env, provider_session_id="abc-123", model="opus", effort="high", permission_mode="bypass"
    )
    cmd = engine.terminal_command(s)
    assert cmd.startswith(f"cd {fake_env['ws']} && claude ")
    assert "--permission-mode bypassPermissions --allow-dangerously-skip-permissions" in cmd
    assert "--model opus --effort high --resume abc-123" in cmd


def _spawn_fake_tui(env, sid) -> subprocess.Popen:
    return subprocess.Popen(
        [str(env["fake"]), "--resume", sid], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True
    )


def test_unmanaged_writer_blocks_turn_and_is_never_signalled(fake_env):
    sid = str(uuid.uuid4())
    tui = _spawn_fake_tui(fake_env, sid)
    try:
        time.sleep(0.3)
        writers = find_session_writers(sid, fake_env["home"])
        assert [w.pid for w in writers] == [tui.pid]

        async def main():
            engine = ClaudeEngine(claude_home=fake_env["home"])
            s = _session(fake_env, provider_session_id=sid)
            try:
                with pytest.raises(ClaudeWriterConflict):
                    await engine.reclaim_from_terminal(s)
                return await collect(engine, s, "hi")
            finally:
                await engine.shutdown()

        events = run(main())
        assert events == [events[0]] and events[0]["type"] == "error"
        assert str(tui.pid) in events[0]["message"]
        assert tui.poll() is None  # untouched
        assert _argv_log(fake_env)[-1]["pid"] == tui.pid  # no -p writer was spawned
    finally:
        tui.kill()
        tui.wait()


def test_non_claude_process_mentioning_session_is_ignored(fake_env):
    sid = str(uuid.uuid4())
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", sid])
    try:
        time.sleep(0.2)
        assert find_session_writers(sid, fake_env["home"]) == []
    finally:
        other.kill()
        other.wait()


def test_registry_writer_detected_and_stale_entries_ignored(fake_env):
    sid = str(uuid.uuid4())
    sleeper = subprocess.Popen(["sleep", "30"])  # stands in for `claude -c` (no id on its cmdline)
    try:
        reg = fake_env["home"] / "sessions"
        reg.mkdir()
        start = claude_mod._proc_stat(sleeper.pid)[1]
        entry = {
            "pid": sleeper.pid,
            "sessionId": sid,
            "procStart": str(start),
            "tmux": "shell-x:@1.%1",
            "status": "idle",
        }
        (reg / f"{sleeper.pid}.json").write_text(json.dumps(entry))
        writers = find_session_writers(sid, fake_env["home"])
        assert [(w.pid, w.source, w.tmux) for w in writers] == [(sleeper.pid, "registry", "shell-x")]
        entry["procStart"] = str(start + 1)  # pid reused by another process
        (reg / f"{sleeper.pid}.json").write_text(json.dumps(entry))
        assert find_session_writers(sid, fake_env["home"]) == []
    finally:
        sleeper.kill()
        sleeper.wait()


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")
def test_managed_tmux_tui_is_terminated_without_typing(fake_env):
    sid = str(uuid.uuid4())
    thread_id = "t" + uuid.uuid4().hex[:7] + "-thread"
    name = ClaudeEngine.managed_tmux_name(thread_id)
    subprocess.run(
        [
            "tmux",
            "new-session",
            "-d",
            "-s",
            name,
            "-c",
            str(fake_env["ws"]),
            "-e",
            f"CLAUDE_CONFIG_DIR={fake_env['home']}",
            f"{fake_env['fake']} --resume {sid}; exec sleep 60",
        ],
        check=True,
        env={**os.environ},
    )
    try:
        deadline = time.time() + 5
        while not find_session_writers(sid, fake_env["home"]) and time.time() < deadline:
            time.sleep(0.1)
        tui_pid = find_session_writers(sid, fake_env["home"])[0].pid
        # The user left half-typed text in the TUI: reclaiming must not turn it into a prompt.
        subprocess.run(["tmux", "send-keys", "-t", f"={name}:", "-l", "half typed thought"], check=True)
        time.sleep(0.3)

        async def main():
            engine = ClaudeEngine(claude_home=fake_env["home"])
            s = _session(fake_env, thread_id=thread_id, provider_session_id=sid)
            try:
                await engine.reclaim_from_terminal(s)
                return await collect(engine, s, "hi")
            finally:
                await engine.shutdown()

        events = run(main())
        assert not claude_mod._pid_alive(tui_pid)
        assert _texts(events) == "Hello"
        tui_log = Path(fake_env["home"]) / "tui_input.log"
        received = tui_log.read_text() if tui_log.exists() else ""
        assert received == "", f"reclaim typed into the TUI: {received!r}"
    finally:
        subprocess.run(["tmux", "kill-session", "-t", f"={name}"], check=False)


# --------------------------------------------------------------------------------------
# native sessions and history
# --------------------------------------------------------------------------------------
def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))


def _rec(kind, uid, parent, content, ts, **kw):
    return {
        "type": kind,
        "uuid": uid,
        "parentUuid": parent,
        "timestamp": ts,
        "cwd": "/w/proj",
        "message": {"role": kind, "content": content},
        **kw,
    }


def test_history_follows_active_branch_and_lists_sessions(fake_env):
    home = fake_env["home"]
    proj = home / "projects" / "-w-proj"
    sid = "11111111-0000-0000-0000-000000000001"
    _write_jsonl(
        proj / f"{sid}.jsonl",
        [
            {"type": "session-owner"},
            _rec(
                "user",
                "u0",
                None,
                "<local-command-caveat>x</local-command-caveat>",
                "2026-01-01T00:00:00Z",
                isMeta=True,
            ),
            _rec("user", "u1", None, "Fix the login bug please", "2026-01-01T00:00:01Z"),
            _rec(
                "assistant",
                "a1",
                "u1",
                [
                    {"type": "thinking", "thinking": "think"},
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}},
                ],
                "2026-01-01T00:00:02Z",
            ),
            _rec(
                "user",
                "r1",
                "a1",
                [{"type": "tool_result", "tool_use_id": "t1", "content": "file.py"}],
                "2026-01-01T00:00:03Z",
            ),
            _rec("assistant", "a2", "r1", [{"type": "text", "text": "Found it."}], "2026-01-01T00:00:04Z"),
            _rec("user", "sc", "a2", "subagent prompt", "2026-01-01T00:00:04Z", isSidechain=True),
            _rec("user", "old", "a2", "abandoned branch", "2026-01-01T00:00:05Z"),
            _rec("user", "u2", "a2", "Now add a test", "2026-01-01T00:00:06Z"),
            {"type": "attachment", "uuid": "at", "parentUuid": "u2"},
            _rec("assistant", "a3", "at", [{"type": "text", "text": "1\n2"}], "2026-01-01T00:00:07Z"),
            _rec(
                "user",
                "i1",
                "a3",
                [{"type": "text", "text": "[Request interrupted by user]"}],
                "2026-01-01T00:00:08Z",
            ),
        ],
    )
    meta_only = "22222222-0000-0000-0000-000000000002"
    _write_jsonl(
        proj / f"{meta_only}.jsonl",
        [_rec("user", "m", None, "<command-name>/model</command-name>", "2026-01-01T00:00:00Z")],
    )
    other = "33333333-0000-0000-0000-000000000003"
    _write_jsonl(
        home / "projects" / "-w-other" / f"{other}.jsonl",
        [{**_rec("user", "o", None, "Other project prompt", "2026-01-02T00:00:00Z"), "cwd": "/w/other"}],
    )
    _write_jsonl(
        proj / sid / "subagents" / "agent-x.jsonl", [_rec("user", "s", None, "sub", "2026-01-01T00:00:00Z")]
    )
    os.utime(proj / f"{sid}.jsonl", (time.time() + 10, time.time() + 10))

    history = load_claude_history(sid, home)
    assert [(m["role"], m["content"]) for m in history] == [
        ("user", "Fix the login bug please"),
        ("assistant", "Found it."),
        ("user", "Now add a test"),
        ("assistant", "1\n2"),
    ]
    assert history[1]["reasoning"] == "think"
    assert history[1]["tool_events"] == [
        {"id": "t1", "name": "Bash", "summary": "command: ls", "status": "done", "output": "file.py"}
    ]
    assert history[3]["status"] == "cancelled"
    assert transcript_branch_points(sid, home) == ["a2"]

    engine = ClaudeEngine(claude_home=home)
    sessions = asyncio.run(engine.list_native_sessions())
    assert [s.provider_session_id for s in sessions] == [sid, other]
    assert sessions[0].title == "Fix the login bug please" and sessions[0].workspace == "/w/proj"
    assert sessions[0].harness_id == "claude"
    only = asyncio.run(engine.list_native_sessions(workspace="/w/other"))
    assert [s.provider_session_id for s in only] == [other]
    assert asyncio.run(engine.load_history("does-not-exist")) == []


# --------------------------------------------------------------------------------------
# live: real `claude` CLI (AOD_LIVE_TESTS=1)
# --------------------------------------------------------------------------------------
LIVE_MODEL = os.environ.get("AOD_LIVE_CLAUDE_MODEL", "haiku")


def _tmux(*args: str) -> str:
    return subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=10, check=False).stdout


@pytest.mark.live
def test_live_claude_engine_end_to_end():
    if shutil.which("claude") is None or shutil.which("tmux") is None:
        pytest.skip("claude and tmux are required")
    scratch = Path("/tmp/aod-engine-claude") / f"live-{int(time.time())}"
    scratch.mkdir(parents=True)
    thread_id = "aodtest1-" + uuid.uuid4().hex[:8]
    tmux_name = ClaudeEngine.managed_tmux_name(thread_id)  # claude-aodtest1, created and killed here
    assert tmux_name == "claude-aodtest1"
    report: dict = {}

    async def turn(engine, s, prompt, on_event=None):
        events = await asyncio.wait_for(collect(engine, s, prompt, on_event), 180)
        sid = next((e["provider_session_id"] for e in events if e["type"] == "session_bound"), None)
        if sid:
            s.provider_session_id = sid
        report.setdefault("turns", []).append(
            (prompt[:40], [e["type"] for e in events if e["type"] != "text_delta"], _texts(events)[:80])
        )
        return events

    async def main():
        engine = ClaudeEngine()
        s = EngineSession(
            thread_id=thread_id, workspace=str(scratch), model=LIVE_MODEL, permission_mode="manual"
        )
        try:
            ev = await turn(engine, s, "Reply with exactly: APPLE")
            assert "APPLE" in _texts(ev).upper() and ev[-1]["type"] == "usage"
            pid = engine.owned_pid(thread_id)
            ev = await turn(engine, s, "Reply with exactly: BANANA")
            assert "BANANA" in _texts(ev).upper() and engine.owned_pid(thread_id) == pid

            for decision, fname in (("allow_once", "allowed.txt"), ("deny", "denied.txt")):

                async def on_perm(evt, decision=decision):
                    if evt["type"] == "permission_request":
                        await engine.respond_permission(s, evt["request_id"], decision)

                ev = await turn(
                    engine,
                    s,
                    f"Use the Bash tool to run exactly `touch {fname}` (nothing else), then reply with exactly: DONE",
                    on_perm,
                )
                assert any(e["type"] == "permission_request" and e["tool"] == "Bash" for e in ev)
                assert {
                    "type": "permission_resolved",
                    "request_id": next(e["request_id"] for e in ev if e["type"] == "permission_request"),
                    "decision": decision,
                } in ev
                assert (scratch / fname).exists() is (decision == "allow_once")
            assert engine.owned_pid(thread_id) == pid

            fired_flag: list[int] = []

            async def on_text(evt, fired=fired_flag):
                if evt["type"] == "text_delta" and not fired:
                    fired.append(1)
                    asyncio.create_task(engine.interrupt(s))

            ev = await turn(engine, s, "Count from 1 to 300, one number per line, no other text.", on_text)
            assert ev[-1] == {"type": "cancelled"} and engine.owned_pid(thread_id) == pid

            # Hand off to a TUI in our own managed tmux session, take one TUI turn, reclaim.
            sid = s.provider_session_id
            owned = engine._owned[thread_id]
            t0 = time.monotonic()
            await engine.release_for_terminal(s)
            report["release"] = {
                "rc": owned.proc.returncode,
                "seconds": round(time.monotonic() - t0, 2),
                "stderr_tail": owned.stderr_tail[-5:],
            }
            # exited by itself on stdin EOF (rc 1 after an interrupted last turn), not by a signal
            assert owned.proc.returncode is not None and owned.proc.returncode >= 0
            assert (
                report["release"]["seconds"] < claude_mod.CLOSE_GRACE_S
                and engine.owned_pid(thread_id) is None
            )
            assert find_session_writers(sid) == []
            _tmux("new-session", "-d", "-s", tmux_name, "-x", "160", "-y", "50", "-c", str(scratch))
            _tmux("send-keys", "-t", f"={tmux_name}:", engine.terminal_command(s), "Enter")
            deadline = time.time() + 60
            prompt_sent = False
            seen_writer_at = None
            while time.time() < deadline:
                await asyncio.sleep(1.0)
                pane = _tmux("capture-pane", "-p", "-t", f"={tmux_name}:").lower()
                if "trust" in pane and ("folder" in pane or "directory" in pane):
                    # trust our own scratch dir: the default choice is "No, exit"
                    await asyncio.sleep(1.5)
                    _tmux("send-keys", "-t", f"={tmux_name}:", "Down")
                    await asyncio.sleep(0.7)
                    if "❯ yes" in _tmux("capture-pane", "-p", "-t", f"={tmux_name}:").lower():
                        _tmux("send-keys", "-t", f"={tmux_name}:", "Enter")
                        await asyncio.sleep(1.5)
                    continue
                if find_session_writers(sid):
                    seen_writer_at = seen_writer_at or time.time()
                    if time.time() - seen_writer_at >= 4:
                        _tmux("send-keys", "-t", f"={tmux_name}:", "-l", "Reply with exactly: CHERRY")
                        await asyncio.sleep(0.5)
                        _tmux("send-keys", "-t", f"={tmux_name}:", "Enter")
                        prompt_sent = True
                        break
            assert prompt_sent, _tmux("capture-pane", "-p", "-t", f"={tmux_name}:")
            deadline = time.time() + 90
            while time.time() < deadline:
                await asyncio.sleep(1.0)
                hist = await engine.load_history(sid)
                writers = find_session_writers(sid)
                if (
                    hist
                    and hist[-1]["role"] == "assistant"
                    and "CHERRY" in hist[-1]["content"].upper()
                    and all(w.status != "busy" for w in writers)
                ):
                    break
            report["tui_pane"] = _tmux("capture-pane", "-p", "-t", f"={tmux_name}:")[-1500:]
            tui_writers = find_session_writers(sid)
            report["tui_writers"] = [(w.pid, w.source, w.tmux, w.status) for w in tui_writers]
            assert tui_writers, "TUI should be a live writer"

            ev = await turn(engine, s, "Reply with exactly: DATE")  # reclaims: SIGTERM the managed TUI
            assert "DATE" in _texts(ev).upper()
            assert all(not claude_mod._pid_alive(w.pid) for w in tui_writers)
            writers_now = [w.pid for w in find_session_writers(sid)]
            assert writers_now == [engine.owned_pid(thread_id)]

            hist = await engine.load_history(sid)
            report["history"] = [(m["role"], m["content"][:40], m["status"]) for m in hist]
            report["branch_points"] = transcript_branch_points(sid)
            users = [m["content"] for m in hist if m["role"] == "user"]
            assert users[0] == "Reply with exactly: APPLE" and users[-2:] == [
                "Reply with exactly: CHERRY",
                "Reply with exactly: DATE",
            ]
            assert len(users) == 7
            assert report["branch_points"] == []
            listed = await engine.list_native_sessions(workspace=str(scratch))
            assert sid in [n.provider_session_id for n in listed]
            report["sid"] = sid
        finally:
            await engine.shutdown()

    try:
        asyncio.run(asyncio.wait_for(main(), 900))
    finally:
        subprocess.run(["tmux", "kill-session", "-t", f"={tmux_name}"], check=False, capture_output=True)
        Path("/tmp/aod-engine-claude/live-report.json").write_text(json.dumps(report, indent=1, default=str))


def test_history_marks_compaction_summaries(tmp_path):
    """Claude Code writes its compaction summary as a `user` record with isCompactSummary, right
    after a `compact_boundary` system record: it becomes a `system` message with the token counts."""
    from app.services.transcript_sync import compaction_label

    home = tmp_path / "claude"
    proj = home / "projects" / "-w-proj"
    sid = "44444444-0000-0000-0000-000000000004"
    _write_jsonl(
        proj / f"{sid}.jsonl",
        [
            _rec("user", "u1", None, "Start", "2026-01-01T00:00:01Z"),
            _rec("assistant", "a1", "u1", [{"type": "text", "text": "Working."}], "2026-01-01T00:00:02Z"),
            {
                "type": "system", "subtype": "compact_boundary", "uuid": "b1", "parentUuid": None,
                "logicalParentUuid": "a1", "timestamp": "2026-01-01T00:00:03Z",
                "compactMetadata": {"trigger": "auto", "preTokens": 479493, "postTokens": 18714},
            },
            _rec("user", "c1", "b1", "This session is being continued…", "2026-01-01T00:00:03Z",
                 isCompactSummary=True, isVisibleInTranscriptOnly=True),
            _rec("assistant", "a2", "c1", [{"type": "text", "text": "Carrying on."}], "2026-01-01T00:00:04Z"),
        ],
    )
    history = load_claude_history(sid, home)
    assert [(m["role"], m["content"]) for m in history] == [
        ("user", "Start"),
        ("assistant", "Working."),
        ("system", "This session is being continued…"),
        ("assistant", "Carrying on."),
    ]
    meta = history[2]["meta"]
    assert meta == {"kind": "compaction", "trigger": "auto", "pre_tokens": 479493, "post_tokens": 18714}
    assert compaction_label(meta) == "Context compaction summary (auto · 479k → 19k tokens)"
    sessions = asyncio.run(ClaudeEngine(claude_home=home).list_native_sessions())
    assert sessions[0].message_count == 3  # the summary is not counted as a prompt
