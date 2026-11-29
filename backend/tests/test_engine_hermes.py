"""Hermes engine: pane parsing on real captures, state.db parsing, and the hosted engine
driving a fake Hermes CLI (`fake_hermes.py`) in real tmux sessions.

Every tmux session is created by the engine under test with the prefix `aod-tmuxtest-` and
tagged `@aod_thread=<random id>`; teardown kills exactly those sessions.
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.engines import hermes as hstore
from app.engines.base import EngineSession
from app.engines.hermes_tmux import (
    HermesTmuxEngine,
    HermesTurnTracker,
    hermes_pane_state,
    is_hermes_cli,
    parse_hermes_box,
)
from app.engines.tmux_host import list_panes, pid_alive, proc_ancestors

FIXTURES = Path(__file__).parent / "fixtures" / "tmux_panes"
FAKE = Path(__file__).parent / "fake_hermes.py"
PREFIX = "aod-tmuxtest-"

needs_tmux = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")


def _tmux(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=10)


# ----------------------------------------------------------------------------------------
# pane parsing against real Hermes v0.23.5 captures
# ----------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "name, state, glyph, draft, keys",
    [
        ("hermes_idle", "idle", "", "", "Enter"),
        ("hermes_idle_after_cancel", "idle", "", "", "Enter"),
        ("hermes_draft", "idle", "", "line one\nline two", "Enter"),
        ("hermes_busy", "busy", "☤", "", "Enter"),  # busy_input_mode: queue ("enter queue")
        ("hermes_busy_queued", "busy", "☤", "", "Enter"),
        ("hermes_busy_interruptmode", "busy", "☤", "", "Tab"),  # default mode: Enter would redirect
        ("hermes_busy_draft", "busy", "☤", "five queued", "Tab"),
        ("hermes_busy_queued_im", "busy", "☤", "", "Tab"),
        ("hermes_perm", "waiting", "⚠", "", "Enter"),  # Dangerous Command approval dialog
    ],
)
def test_parse_hermes_box_real_captures(name: str, state: str, glyph: str, draft: str, keys: str) -> None:
    ansi = (FIXTURES / f"{name}.ansi").read_text()
    box = parse_hermes_box(ansi)
    assert box is not None
    assert hermes_pane_state(ansi, box) == state
    assert box.glyph == glyph
    assert box.has_draft == bool(draft)
    assert box.text == draft
    assert HermesTmuxEngine().submit_keys(ansi, box) == [keys]


def test_scrolled_multiline_draft_is_still_a_draft() -> None:
    """A long pasted message (agent_message envelope) scrolls the prompt row out of Hermes's
    capped input area; it must still read as a draft so the paste check succeeds."""
    ansi = (FIXTURES / "hermes_draft_scrolled.ansi").read_text()
    box = parse_hermes_box(ansi)
    assert box is not None and box.has_draft
    assert "</agent_message>" in box.text
    assert hermes_pane_state(ansi, box) == "idle"
    assert HermesTmuxEngine().submit_keys(ansi, box) == ["Enter"]


def test_parse_hermes_box_dialog_and_other_tuis() -> None:
    consent = "\n".join(
        ["Help improve Hermes?", "Shared metrics are bounded counters", "  ↑↓ navigate  ENTER/SPACE select  ESC cancel",
         "   (○) Share with Nous", " → (●) No thanks"]  # fmt: skip
    )
    assert parse_hermes_box(consent) is None
    assert hermes_pane_state(consent, None) == "none"
    # Claude's box uses the same glyph but a plain top rule and a dim placeholder: still parses
    # (Hermes never sees Claude panes), but agy's `>` box does not.
    assert parse_hermes_box((FIXTURES / "agy_idle.ansi").read_text()) is None


def test_transient_redraw_is_not_a_dialog(monkeypatch) -> None:
    """prompt_toolkit erases the box for a frame while printing output; only a box that stays
    gone past `box_gone_grace` is reported as a dialog (waiting)."""
    from app.engines import hermes_tmux
    from app.engines.tmux_host import Host

    eng = HermesTmuxEngine()
    monkeypatch.setattr(eng, "session_id_of_pid", lambda pid: None)
    host = Host("$1", "s", "%1", 1, pid=None, started_at=0.0)
    busy = (FIXTURES / "hermes_busy.ansi").read_text()
    gone = (FIXTURES / "hermes_transient_redraw.ansi").read_text()
    assert parse_hermes_box(gone) is None
    clock = [1000.0]
    monkeypatch.setattr(hermes_tmux.time, "monotonic", lambda: clock[0])
    assert asyncio.run(eng.compute_status(host, busy)).state == "busy"
    clock[0] += 1.0
    st = asyncio.run(eng.compute_status(host, gone))
    assert st.state == "busy" and not st.can_paste
    clock[0] += eng.box_gone_grace
    st = asyncio.run(eng.compute_status(host, gone))
    assert st.state == "waiting" and st.summary


# ----------------------------------------------------------------------------------------
# state.db parsing
# ----------------------------------------------------------------------------------------
def _row(rid: int, role: str, content: str | None = None, **kw: Any) -> dict[str, Any]:
    return {"id": rid, "session_id": "s1", "role": role, "content": content, "timestamp": 1000.0 + rid, **kw}


def test_tracker_maps_rows() -> None:
    tr = HermesTurnTracker("hello there", queued=False)
    calls = json.dumps([{"id": "call_1", "function": {"name": "terminal", "arguments": '{"command": "ls"}'}}])
    rows = [
        {"role": "_totals", "input_delta": 50, "output_delta": 50},  # before landing: not ours
        _row(1, "user", "hello there"),
        _row(2, "assistant", "", tool_calls=calls, finish_reason="tool_calls", reasoning_content="plan"),
        _row(3, "tool", '{"output": "a b", "exit_code": 0, "error": null}', tool_call_id="call_1"),
        _row(4, "assistant", "done", finish_reason="stop"),
        _row(4, "assistant", "dup", finish_reason="stop"),
        {"role": "_totals", "input_delta": 7, "output_delta": 9},
    ]
    events = [e for r in rows for e in tr.feed(r)]
    assert [e["type"] for e in events] == ["reasoning_delta", "tool_use", "tool_result", "text_delta"]
    assert events[1]["id"] == events[2]["id"] == "call_1" and events[1]["summary"] == "command: ls"
    assert events[2]["is_error"] is False
    assert tr.landed and tr.ended and not tr.interrupted_marker
    assert tr.usage_event() == {"type": "usage", "cost_usd": 0.0, "input_tokens": 7, "output_tokens": 9}


def test_tracker_queued_waits_for_own_prompt_and_sees_interrupt() -> None:
    tr = HermesTurnTracker("second msg", queued=True)
    assert tr.feed(_row(1, "user", "terminal work")) == []
    assert tr.feed(_row(2, "assistant", "A", finish_reason="stop")) == []
    assert not tr.ended  # the earlier turn's end is not ours
    tr.feed(_row(3, "user", "second msg"))
    assert tr.landed
    out = tr.feed(_row(4, "assistant", "B", display_metadata='{"interrupted": true}'))
    assert out == [{"type": "text_delta", "text": "B"}]
    assert tr.ended and tr.interrupted_marker


def _make_db(home: Path, old_schema: bool = False) -> sqlite3.Connection:
    home.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(home / "state.db")
    cwd_col = "" if old_schema else "cwd TEXT, last_activity_at REAL, hidden INTEGER DEFAULT 0, archived INTEGER DEFAULT 0,"
    conn.executescript(
        f"""
        CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL, model TEXT, {cwd_col}
            parent_session_id TEXT, started_at REAL NOT NULL, ended_at REAL, end_reason TEXT,
            message_count INTEGER DEFAULT 0, input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0,
            title TEXT);
        CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL,
            content TEXT, tool_call_id TEXT, tool_calls TEXT, tool_name TEXT, timestamp REAL NOT NULL,
            finish_reason TEXT, reasoning TEXT);
        """
    )
    return conn


def _add(conn, sid, role, content, ts, **kw):
    conn.execute(
        "INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls, timestamp, finish_reason)"
        " VALUES (?,?,?,?,?,?,?)",
        (sid, role, content, kw.get("tool_call_id"), kw.get("tool_calls"), ts, kw.get("finish_reason")),
    )


def test_history_lineage_and_listing(tmp_path: Path) -> None:
    home = tmp_path / "h"
    conn = _make_db(home)
    ws = str(tmp_path / "proj")
    conn.executemany(
        "INSERT INTO sessions (id, source, cwd, parent_session_id, started_at, end_reason, message_count, title)"
        " VALUES (?,?,?,?,?,?,?,?)",
        [
            ("parent", "cli", ws, None, 10, "compression", 2, None),
            ("child", "cli", ws, "parent", 20, None, 3, "Named"),
            ("cron1", "cron", ws, None, 30, None, 2, "cron job"),
            ("other", "cli", "/elsewhere", None, 40, None, 2, None),
            ("empty", "cli", ws, None, 50, None, 0, None),
        ],
    )
    calls = json.dumps([{"id": "c1", "function": {"name": "read_file", "arguments": {"path": "a.py"}}}])
    _add(conn, "parent", "user", "first question", 11)
    _add(conn, "parent", "assistant", "first answer", 12, finish_reason="stop")
    _add(conn, "child", "user", "second question", 21)
    _add(conn, "child", "assistant", "", 22, tool_calls=calls, finish_reason="tool_calls")
    _add(conn, "child", "tool", '{"error": "nope"}', 23, tool_call_id="c1")
    _add(conn, "child", "assistant", "second answer", 24, finish_reason="stop")
    _add(conn, "other", "user", "elsewhere prompt", 41)
    conn.commit()

    hist = hstore.load_history("child", home)
    assert [(m["role"], m["content"]) for m in hist] == [
        ("user", "first question"), ("assistant", "first answer"),
        ("user", "second question"), ("assistant", "second answer"),
    ]  # fmt: skip
    tool = hist[3]["tool_events"][0]
    assert tool["name"] == "read_file" and tool["summary"] == "path: a.py" and tool["status"] == "error"

    listed = hstore.list_sessions(home=home)
    assert [s.provider_session_id for s in listed] == ["other", "child"]  # no cron, no empty, no parent
    assert listed[1].title == "Named" and listed[0].title == "elsewhere prompt"
    assert [s.provider_session_id for s in hstore.list_sessions(workspace=ws, home=home)] == ["child"]
    assert {s.provider_session_id for s in hstore.list_sessions(home=home, sources=None)} == {"other", "cron1", "child"}

    sig1 = hstore.history_signature("child", home)
    _add(conn, "child", "user", "third", 25)
    conn.commit()
    assert hstore.history_signature("child", home) != sig1
    assert hstore.load_history("../etc", home) == []


def test_old_schema_is_supported(tmp_path: Path) -> None:
    """Hermes < 0.23 (schema v6): no cwd / last_activity_at / hidden / active columns."""
    home = tmp_path / "h"
    conn = _make_db(home, old_schema=True)
    conn.execute("INSERT INTO sessions (id, source, started_at, message_count) VALUES ('s', 'cli', 5, 2)")
    _add(conn, "s", "user", "hi", 6)
    _add(conn, "s", "assistant", "yo", 7, finish_reason="stop")
    conn.commit()
    assert [m["content"] for m in hstore.load_history("s", home)] == ["hi", "yo"]
    listed = hstore.list_sessions(workspace="/anything", home=home)
    assert [s.provider_session_id for s in listed] == ["s"] and listed[0].updated_at == 7


def test_state_db_tail_reads_new_rows_and_totals(tmp_path: Path) -> None:
    home = tmp_path / "h"
    conn = _make_db(home)
    conn.execute("INSERT INTO sessions (id, source, started_at) VALUES ('s', 'cli', 1)")
    _add(conn, "s", "user", "old", 2)
    conn.commit()
    tail = hstore.StateDbTail(home, "s", from_end=True)
    assert tail.read_new() == []
    _add(conn, "s", "user", "new", 3)
    conn.execute("UPDATE sessions SET input_tokens = 4, output_tokens = 2 WHERE id = 's'")
    conn.commit()
    rows = tail.read_new()
    assert [r.get("content") for r in rows if r["role"] == "user"] == ["new"]
    assert rows[-1] == {"role": "_totals", "input_delta": 4, "output_delta": 2}
    assert tail.read_new() == []
    unbound = hstore.StateDbTail(home, None)
    assert unbound.path is None and unbound.read_new() == []
    unbound.set_path("s", 0)
    assert [r["content"] for r in unbound.read_new() if r["role"] == "user"] == ["old", "new"]


def test_build_launch_new_vs_resume(tmp_path: Path) -> None:
    home = tmp_path / "h"
    conn = _make_db(home)
    conn.execute("INSERT INTO sessions (id, source, started_at) VALUES ('known-1', 'cli', 1)")
    conn.commit()
    eng = HermesTmuxEngine(home=home, binary=["hermes"])
    new = EngineSession("t", str(tmp_path), None, model="deepseek-chat", effort="high", permission_mode="bypass")
    assert eng.build_launch(new) == (
        ["hermes", "chat", "--cli", "-m", "deepseek-chat", "--reasoning", "high", "--yolo"], None
    )
    # resume must not restate creation options (Hermes refuses ones that differ)
    res = EngineSession("t", str(tmp_path), "known-1", model="other", permission_mode="bypass")
    assert eng.build_launch(res) == (["hermes", "chat", "--cli", "--resume", "known-1"], "known-1")
    gone = EngineSession("t", str(tmp_path), "deleted-1")
    assert eng.build_launch(gone) == (["hermes", "chat", "--cli"], None)
    assert eng.terminal_command(res) == "hermes chat --cli --resume known-1"
    assert eng.extra_env["HERMES_HOME"] == str(home)


# ----------------------------------------------------------------------------------------
# fake Hermes CLI in real tmux
# ----------------------------------------------------------------------------------------
@pytest.fixture()
def sandbox(tmp_path: Path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / "hermes"
    exe.write_text(f"#!{sys.executable}\n{FAKE.read_text()}")
    exe.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    threads: list[str] = []
    yield {"bin": bindir, "work": work, "root": tmp_path, "home": tmp_path / "hermes_home", "threads": threads}
    for pane in asyncio.run(list_panes()):
        if pane.thread_tag in threads:
            _tmux("kill-session", "-t", pane.session_id)


def _engine(sb, busy_mode: str = "interrupt") -> HermesTmuxEngine:
    eng = HermesTmuxEngine(home=sb["home"], binary=[str(sb["bin"] / "hermes")])
    eng.extra_env["FAKE_HERMES_BUSY_MODE"] = busy_mode
    eng.session_prefix = PREFIX
    eng.poll_interval = 0.1
    eng.startup_grace = 2.0
    eng.land_timeout = 6.0
    eng.idle_grace = 1.0
    eng.preview_interval = 0.3
    eng.ready_timeout = 20.0
    return eng


def _session(sb, sid: str | None = None) -> EngineSession:
    tid = uuid.uuid4().hex
    sb["threads"].append(tid)
    return EngineSession(thread_id=tid, workspace=str(sb["work"]), provider_session_id=sid)


async def _collect(it, limit: float = 30.0) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    async def _run() -> None:
        async for evt in it:
            out.append(evt)

    await asyncio.wait_for(_run(), limit)
    return out


def _text(events: list[dict[str, Any]]) -> str:
    return "".join(e["text"] for e in events if e["type"] == "text_delta")


async def _wait_state(engine, sess, want: str, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = await engine.hosted_status(sess)
        if st.state == want:
            return st
        await asyncio.sleep(0.05)
    raise AssertionError(f"fake Hermes never became {want}")


@needs_tmux
def test_two_turns_one_process_and_history(sandbox) -> None:
    engine = _engine(sandbox)
    sess = _session(sandbox)

    async def go():
        ev = await _collect(engine.send_turn(sess, "line one\nline two"))
        assert not [e for e in ev if e["type"] == "error"], ev
        assert _text(ev) == "ECHO: line one | line two"
        assert any(e["type"] == "reasoning_delta" for e in ev)
        assert any(e["type"] == "usage" and e["output_tokens"] == 5 for e in ev)
        bound = [e for e in ev if e["type"] == "session_bound"]
        assert bound and bound[-1]["provider_session_id"].startswith("local-")
        assert sess.provider_session_id == bound[-1]["provider_session_id"]
        st = await engine.hosted_status(sess)
        assert st.provider_session_id == sess.provider_session_id and is_hermes_cli(st.pid)
        ev2 = await _collect(engine.send_turn(sess, "use a TOOL"))
        tu = [e for e in ev2 if e["type"] == "tool_use"]
        tr = [e for e in ev2 if e["type"] == "tool_result"]
        assert tu and tr and tu[0]["id"] == tr[0]["id"] == "call_1" and tu[0]["summary"] == "command: echo hi"
        assert _text(ev2) == "ECHO: use a TOOL"
        assert (await engine.hosted_status(sess)).pid == st.pid
        hist = await engine.load_history(sess.provider_session_id)
        assert [m["content"] for m in hist if m["role"] == "user"] == ["line one\nline two", "use a TOOL"]
        assert hist[-1]["tool_events"][0]["output"].startswith('{"output": "hi"')
        native = await engine.list_native_sessions(workspace=str(sandbox["work"]))
        assert [n.provider_session_id for n in native] == [sess.provider_session_id]

    asyncio.run(go())


@needs_tmux
def test_draft_guard(sandbox) -> None:
    engine = _engine(sandbox)
    sess = _session(sandbox)

    async def go():
        st = await engine.ensure_hosted(sess)
        await _wait_state(engine, sess, "idle")
        _tmux("send-keys", "-t", st.tmux_session_id, "-l", "my unsent words")
        await asyncio.sleep(0.4)
        st = await engine.hosted_status(sess)
        assert st.draft == "my unsent words" and not st.can_paste
        ev = await _collect(engine.send_turn(sess, "from the web"))
        assert ev[-1]["type"] == "error" and "unsent draft" in ev[-1]["message"]
        assert "from the web" not in _tmux("capture-pane", "-p", "-t", st.tmux_session_id).stdout
        await engine.interrupt(sess)  # never Ctrl+C a draft (it would only clear it)
        await asyncio.sleep(0.3)
        assert (await engine.hosted_status(sess)).draft == "my unsent words"

    asyncio.run(go())


@needs_tmux
@pytest.mark.parametrize("busy_mode", ["interrupt", "queue"])
def test_message_while_busy_is_queued_not_redirected(sandbox, busy_mode) -> None:
    engine = _engine(sandbox, busy_mode)
    sess = _session(sandbox)

    async def go():
        await _collect(engine.send_turn(sess, "warm up"))
        st = await engine.hosted_status(sess)
        _tmux("send-keys", "-t", st.tmux_session_id, "-l", "terminal SLOW work")
        _tmux("send-keys", "-t", st.tmux_session_id, "Enter")
        await _wait_state(engine, sess, "busy")
        ev = await _collect(engine.send_turn(sess, "from web while busy"))
        assert any(e["type"] == "queued" for e in ev)
        assert _text(ev) == "ECHO: from web while busy"
        hist = await engine.load_history(sess.provider_session_id)
        # the terminal's turn finished normally: Enter (redirect) was not used
        assert [m["content"] for m in hist if m["role"] == "assistant"] == [
            "ECHO: warm up", "ECHO: terminal SLOW work", "ECHO: from web while busy"
        ]  # fmt: skip

    asyncio.run(go())


@needs_tmux
def test_interrupt_sends_one_ctrl_c(sandbox) -> None:
    engine = _engine(sandbox)
    sess = _session(sandbox)

    async def go():
        events: list[dict[str, Any]] = []

        async def turn():
            async for e in engine.send_turn(sess, "a SLOW one"):
                events.append(e)

        t = asyncio.create_task(turn())
        st = await _wait_state(engine, sess, "busy")
        await engine.interrupt(sess)
        await asyncio.wait_for(t, 15)
        assert events[-1]["type"] == "cancelled"
        after = await _wait_state(engine, sess, "idle")
        assert after.pid == st.pid  # one Ctrl+C: the CLI is still alive
        # a fast cancel can end the turn before it bound the session id: ask the CLI itself
        hist = await engine.load_history(after.provider_session_id)
        assert hist and hist[-1]["status"] == "cancelled", (events, after.provider_session_id, hist)

    asyncio.run(go())


@needs_tmux
def test_approval_prompt_is_awaiting_terminal(sandbox) -> None:
    engine = _engine(sandbox)
    sess = _session(sandbox)

    async def go():
        events: list[dict[str, Any]] = []

        async def turn():
            async for e in engine.send_turn(sess, "please ASK first"):
                events.append(e)
                if e["type"] == "awaiting_terminal" and e["active"]:
                    st = await engine.hosted_status(sess)
                    assert st.state == "waiting" and "Dangerous Command" in st.summary
                    _tmux("send-keys", "-t", st.tmux_session_id, "1")  # approve in the "terminal"

        await asyncio.wait_for(turn(), 30)
        kinds = [e["type"] for e in events]
        assert "awaiting_terminal" in kinds
        assert any(e["type"] == "awaiting_terminal" and not e["active"] for e in events)
        assert _text(events) == "ECHO: please ASK first"

    asyncio.run(go())


@needs_tmux
def test_stop_resume_and_reattach_after_restart(sandbox) -> None:
    engine = _engine(sandbox)
    sess = _session(sandbox)

    async def go():
        await _collect(engine.send_turn(sess, "first"))
        st = await engine.hosted_status(sess)
        new_name = f"{PREFIX}renamed-{uuid.uuid4().hex[:6]}"
        assert _tmux("rename-session", "-t", st.tmux_session_id, new_name).returncode == 0
        fresh = _engine(sandbox)  # "backend restart": no in-memory state
        st2 = await fresh.hosted_status(sess)
        assert st2.pid == st.pid and st2.tmux_session == new_name and st2.state == "idle"
        assert await fresh.stop_session(sess)
        assert not pid_alive(st.pid)
        assert (await fresh.hosted_status(sess)).state == "stopped"
        ev = await _collect(fresh.send_turn(sess, "second"))  # respawns with --resume
        assert _text(ev) == "ECHO: second"
        st3 = await fresh.hosted_status(sess)
        assert st3.pid != st.pid and st3.tmux_session_id == st.tmux_session_id
        hist = await fresh.load_history(sess.provider_session_id)
        assert [m["content"] for m in hist if m["role"] == "user"] == ["first", "second"]

    asyncio.run(go())


def _child_start(root: str, bindir: str, work: str, tid: str, q) -> None:
    from app.engines.hermes_tmux import HermesTmuxEngine as E

    eng = E(home=Path(root) / "hermes_home", binary=[str(Path(bindir) / "hermes")])
    eng.session_prefix = PREFIX
    st = asyncio.run(eng.ensure_hosted(EngineSession(thread_id=tid, workspace=work)))
    q.put(st.pid)
    time.sleep(120)


@needs_tmux
def test_cli_survives_backend_death(sandbox) -> None:
    sess = _session(sandbox)
    ctx = multiprocessing.get_context("spawn")
    q = ctx.Queue()
    child = ctx.Process(
        target=_child_start,
        args=(str(sandbox["root"]), str(sandbox["bin"]), str(sandbox["work"]), sess.thread_id, q),
    )
    child.start()
    try:
        pid = q.get(timeout=30)
        assert child.pid not in proc_ancestors(pid)
        os.kill(child.pid, signal.SIGKILL)  # we started this child
        child.join(10)
        time.sleep(0.5)
        assert pid_alive(pid)
        engine = _engine(sandbox)

        async def go():
            ev = await _collect(engine.send_turn(sess, "after backend death"))
            assert _text(ev) == "ECHO: after backend death"
            st = await engine.hosted_status(sess)
            assert st.pid == pid and st.provider_session_id == sess.provider_session_id
            # the session is found by its id too (e.g. an adopted thread with no tag)
            other = _session(sandbox, sess.provider_session_id)
            assert (await engine.hosted_status(other)).pid == pid

        asyncio.run(go())
    finally:
        if child.is_alive():
            child.kill()


# ----------------------------------------------------------------------------------------
# legacy per-turn runner (headless stream-json)
# ----------------------------------------------------------------------------------------
def _fake_headless(tmp_path: Path, monkeypatch, body: str) -> Path:
    bindir = tmp_path / "hbin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "argv.log"
    script = bindir / "hermes"
    script.write_text(f'#!/bin/sh\necho "$@" > {log}\ncat > {log}.stdin\n{body}')
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return log


def _run_turn(*args) -> list[dict[str, Any]]:
    from app.services.chat_runner import ChatRunHandle, stream_hermes_turn

    async def go():
        return [e async for e in stream_hermes_turn(*args, ChatRunHandle())]

    return asyncio.run(asyncio.wait_for(go(), 20))


def test_stream_hermes_turn_maps_stream_json(tmp_path: Path, monkeypatch) -> None:
    from app.services import chat_runner

    monkeypatch.setattr(chat_runner, "FINAL_EVENT_EXIT_GRACE_S", 0.3)
    log = _fake_headless(
        tmp_path,
        monkeypatch,
        """echo '{"type": "system", "subtype": "init", "model": "", "session_id": ""}'
echo 'Session: local-abc'
echo '{"type": "tool_use", "name": "terminal", "tool_call_id": "c1", "input": {"command": "echo hi"}}'
echo '{"type": "tool_result", "name": "terminal", "tool_call_id": "c1", "output": "hi", "is_error": false}'
printf '%s\\n' '{"type": "text", "text": "\\n\\nall"}'
echo '{"type": "text", "text": " done"}'
echo '{"type": "result", "session_id": "local-abc", "exit_code": 0, "text": "all done", "tokens": {"input": 9, "output": 4}}'
sleep 30
""",
    )
    ev = _run_turn("-dash prompt\nline 2", str(tmp_path), None, "openrouter:x/y", "high", "bypass")
    assert [e["type"] for e in ev] == ["session_bound", "tool_use", "tool_result", "text_delta", "text_delta", "usage"]
    assert ev[0]["provider_session_id"] == "local-abc"
    assert _text(ev) == "all done"
    assert ev[1]["summary"] == "command: echo hi" and ev[2]["output"] == "hi"
    assert ev[-1]["input_tokens"] == 9 and ev[-1]["output_tokens"] == 4
    assert log.read_text().split() == [
        "chat", "--query-file", "-", "--oneshot", "--format", "stream-json",
        "--provider", "openrouter", "-m", "x/y", "--reasoning", "high", "--yolo",
    ]  # fmt: skip
    assert Path(f"{log}.stdin").read_text() == "-dash prompt\nline 2"  # via stdin, never argv


def test_stream_hermes_turn_resume_and_error(tmp_path: Path, monkeypatch) -> None:
    log = _fake_headless(
        tmp_path,
        monkeypatch,
        """echo '{"type": "result", "session_id": "", "exit_code": 1, "text": "", "error": "Gateway inaccessible: x"}'
exit 1
""",
    )
    ev = _run_turn("hi", str(tmp_path), "local-abc", "some-model", "high", "bypass")
    assert ev == [{"type": "error", "message": "Gateway inaccessible: x"}]
    assert log.read_text().split()[-2:] == ["--resume", "local-abc"]  # no creation options on resume


def test_transcript_sync_and_split_model(tmp_path: Path, monkeypatch) -> None:
    from app.services.transcript_sync import load_native_transcript

    home = tmp_path / "h"
    conn = _make_db(home)
    conn.execute("INSERT INTO sessions (id, source, started_at, message_count) VALUES ('sx', 'cli', 1, 1)")
    _add(conn, "sx", "user", "hey", 2)
    conn.commit()
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert [m["content"] for m in load_native_transcript("hermes", "sx")] == ["hey"]
    assert hstore.split_model("openrouter:google/gemini") == ("openrouter", "google/gemini")
    assert hstore.split_model("deepseek/deepseek-chat:free") == (None, "deepseek/deepseek-chat:free")
    assert hstore.split_model("deepseek-chat") == (None, "deepseek-chat")


# ----------------------------------------------------------------------------------------
# agent messaging identity, MCP registration, skill sync
# ----------------------------------------------------------------------------------------
def test_sender_hints_inside_hermes(tmp_path: Path) -> None:
    """A tool subprocess of Hermes: an ancestor process named `hermes` (the launcher renames
    itself) plus the HERMES_SESSION_ID Hermes binds into tool environments."""
    backend = Path(__file__).resolve().parents[1]
    probe = "import json; from app.agent_client import sender_hints; print(json.dumps(sender_hints()))"
    launcher = tmp_path / "hermes"  # comm of a script process = its file name
    launcher.write_text(f'#!/bin/sh\n"{sys.executable}" -c "{probe}"\n')
    launcher.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in ("AOD_THREAD_ID", "TMUX", "TMUX_PANE", "AOD_HARNESS",
                                                            "CODEX_THREAD_ID")}  # fmt: skip
    # AOD_THREAD_ID / TMUX_PANE in a Hermes tool env were inherited by the gateway from some
    # other terminal: they must not decide the sender.
    env.update(PYTHONPATH=str(backend), HERMES_SESSION_ID="local-feed", AOD_THREAD_ID="someone-else")
    out = subprocess.run([str(launcher)], capture_output=True, text=True, env=env, cwd=backend, timeout=30)
    hints = json.loads(out.stdout.strip().splitlines()[-1])
    assert hints["from_harness"] == "hermes" and hints["from_session_id"] == "local-feed"
    assert hints["from_thread_id"] is None
    # MCP servers get a filtered env (no HERMES_SESSION_ID): the ancestry alone still names Hermes
    env.pop("HERMES_SESSION_ID")
    out = subprocess.run([str(launcher)], capture_output=True, text=True, env=env, cwd=backend, timeout=30)
    hints = json.loads(out.stdout.strip().splitlines()[-1])
    assert hints["from_harness"] == "hermes" and hints["from_session_id"] is None


def test_whoami_resolves_hermes_session(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services.chat_store import chat_store

    with TestClient(app) as c:
        t = c.post("/api/chat/threads", json={"harness_id": "hermes", "workspace_path": str(tmp_path),
                                              "engine": "live"}).json()["thread"]  # fmt: skip
        chat_store.update_thread(t["id"], provider_session_id="local-whoami-1")
        data = c.post(
            "/api/agents/whoami",
            json={"to_thread_id": "", "body": "", "from_harness": "hermes", "from_session_id": "local-whoami-1"},
        ).json()
        assert data["thread"]["thread_id"] == t["id"] and data["harness_id"] == "hermes"
        assert c.get("/api/chat/engines").json()["engines"]["hermes"]["hosted_tmux"] is True
        assert c.delete(f"/api/chat/threads/{t['id']}").status_code == 200


def test_register_mcp_hermes_without_cli_keeps_config(tmp_path: Path, monkeypatch) -> None:
    from app.services import brain_svc

    monkeypatch.setattr(brain_svc, "_hermes_cli", lambda: None)
    hdir = tmp_path / ".hermes"
    monkeypatch.setenv("HERMES_HOME", str(hdir))
    svc = brain_svc.BrainService(brain_dir=tmp_path / "brain", home_dir=tmp_path)
    cfg = hdir / "config.yaml"
    hdir.mkdir()
    original = "# my settings\nmodel:\n  default: deepseek-chat   # keep me\nmcp_servers:\n    other:\n        command: npx\n"
    cfg.write_text(original)
    status = {h["id"]: h for h in svc.get_mcp_status()["harnesses"]}
    assert status["hermes"]["registered"] is False and status["hermes"]["config_path"] == str(cfg)
    assert svc.register_mcp("hermes")["config_path"] == str(cfg)
    text = cfg.read_text()
    assert text.startswith("# my settings\nmodel:\n  default: deepseek-chat   # keep me\nmcp_servers:\n")
    import yaml

    data = yaml.safe_load(text)
    assert set(data["mcp_servers"]) == {"other", "shared-brain"}
    entry = data["mcp_servers"]["shared-brain"]
    assert entry["args"] == ["-m", "app.mcp_server"] and "AOD_DATA_DIR" in entry["env"]
    assert {h["id"]: h for h in svc.get_mcp_status()["harnesses"]}["hermes"]["registered"] is True
    svc.register_mcp("hermes")  # idempotent
    assert cfg.read_text() == text
    # no mcp_servers key at all / empty file
    cfg.write_text("model:\n  default: x\n")
    svc.register_mcp("hermes")
    assert "shared-brain" in yaml.safe_load(cfg.read_text())["mcp_servers"]
    cfg.write_text("")
    svc.register_mcp("hermes")
    assert "shared-brain" in yaml.safe_load(cfg.read_text())["mcp_servers"]


def test_register_mcp_hermes_delegates_to_cli(tmp_path: Path, monkeypatch) -> None:
    from app.services import brain_svc

    log = tmp_path / "args.json"
    fake = tmp_path / "hermes"
    fake.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                    f"json.dump({{'argv': sys.argv[1:], 'home': os.environ['HERMES_HOME']}}, open({str(log)!r}, 'w'))\n")  # fmt: skip
    fake.chmod(0o755)
    monkeypatch.setattr(brain_svc, "_hermes_cli", lambda: str(fake))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hh"))
    svc = brain_svc.BrainService(brain_dir=tmp_path / "brain", home_dir=tmp_path)
    svc.register_mcp("hermes")
    got = json.loads(log.read_text())
    assert got["home"] == str(tmp_path / "hh")
    assert got["argv"][:3] == ["config", "set", "mcp_servers.shared-brain"]
    assert json.loads(got["argv"][3])["args"] == ["-m", "app.mcp_server"]


def test_skill_sync_links_into_hermes_skills(tmp_path: Path, monkeypatch) -> None:
    from app.services import brain_svc

    hdir = tmp_path / "hh"
    monkeypatch.setenv("HERMES_HOME", str(hdir))
    svc = brain_svc.BrainService(brain_dir=tmp_path / "brain", home_dir=tmp_path / "home")
    sk = svc.upsert_skill(slug="hermes-check", name="Hermes check", description="d", body="b")
    assert "hermes" in sk["targets"] and sk["sync_status"]["hermes"] == "synced"
    link = hdir / "skills" / "hermes-check"
    assert link.is_symlink() and (link / "SKILL.md").read_text().startswith("---")
    svc.delete_skill("hermes-check")
    assert not link.exists()


def test_settings_change_uses_hermes_slash_commands(sandbox) -> None:
    """Hermes's resume refuses changed creation flags, so changes go in as its own slash
    commands on the idle REPL (no restart), and are never sent as a prompt."""
    engine = _engine(sandbox)
    sess = _session(sandbox)
    log = sandbox["home"] / "slash_commands.log"

    async def go():
        await _collect(engine.send_turn(sess, "first"))
        pid1 = (await engine.hosted_status(sess)).pid
        sess.model, sess.effort, sess.permission_mode = "openrouter:google/gemini-flash", "high", "bypass"
        ev = await _collect(engine.send_turn(sess, "second"))
        assert _text(ev) == "ECHO: second"
        assert (await engine.hosted_status(sess)).pid == pid1  # switched in place
        assert log.read_text().splitlines() == [
            "/model google/gemini-flash --provider openrouter --session",
            "/reasoning high",
            "/yolo",
        ]
        hist = await engine.load_history(sess.provider_session_id)
        assert [m["content"] for m in hist if m["role"] == "user"] == ["first", "second"]
        sess.model = None
        await _collect(engine.send_turn(sess, "third"))
        assert log.read_text().splitlines()[-1] == "/model reset"

    asyncio.run(go())
