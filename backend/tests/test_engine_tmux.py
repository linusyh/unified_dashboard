"""TUI-in-tmux engines (Claude Code, agy): unit tests against a fake TUI in real tmux sessions.

Every tmux session here is created by the engine under test with the prefix `aod-tmuxtest-`
and tagged `@aod_thread=<random id>`; teardown kills exactly those sessions (found by tag, so
renamed ones too). No other tmux session is ever touched.
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.engines.antigravity_tmux import AgyTurnTracker, AntigravityTmuxEngine
from app.engines.base import EngineSession
from app.engines.claude_tmux import ClaudeTmuxEngine, ClaudeTurnTracker
from app.engines.tmux_host import (
    JsonlTail,
    list_panes,
    parse_input_box,
    proc_ancestors,
    pid_alive,
)

FIXTURES = Path(__file__).parent / "fixtures" / "tmux_panes"
FAKE = Path(__file__).parent / "fake_tui.py"
PREFIX = "aod-tmuxtest-"

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")


def _tmux(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=10)


# ----------------------------------------------------------------------------------------
# pane parsing against real captures
# ----------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "name, has_box, draft",
    [
        ("claude_idle", True, False),
        ("claude_draft", True, True),
        ("claude_busy", True, False),
        ("claude_busy_queued", True, False),  # dim "Press up to edit queued messages" placeholder
        ("claude_permission", False, False),
        ("claude_trust", False, False),
        ("agy_idle", True, False),
        ("agy_idle_placeholder", True, False),  # grey mode hint
        ("agy_idle_after_cancel", True, False),
        ("agy_draft", True, True),
        ("agy_busy", True, False),
        ("agy_busy_queued", True, False),
        ("agy_permission", False, False),
        ("agy_trust", False, False),
    ],
)
def test_parse_input_box_real_captures(name: str, has_box: bool, draft: bool) -> None:
    prompt = ("❯",) if name.startswith("claude") else (">",)
    box = parse_input_box((FIXTURES / f"{name}.ansi").read_text(), prompt)
    assert (box is not None) == has_box
    if box is not None:
        assert box.has_draft == draft
        if draft:
            assert "half typed" in box.text


def test_parse_input_box_with_background_agent_listing_in_bottom_bar() -> None:
    from types import SimpleNamespace

    rule = "─" * 100
    # 1. More than MAX_FOOTER_LINES (5) lines below the input box (e.g. active subagents/tasks)
    agy_pane = "\n".join(
        [
            "  Working on your request...",
            rule,
            "> \x1b[90mAuto mode\x1b[0m",
            rule,
            "  3 subagent(s) · 4 task(s) · /tasks",
            "  ● Codebase Researcher (running · 12s)",
            "  ● Test Runner (running · 8s)",
            "  ● Build Checker (running · 4s)",
            "  ● Background command: npm run build (running)",
            "  ● Background command: uv run pytest (running)",
            "  ? for shortcuts                                    auto · Gemini 3.8 Flash · low",
        ]
    )
    box = parse_input_box(agy_pane, (">",))
    assert box is not None
    assert not box.has_draft

    # 2. Boxed / ruled background-agent panel below the input box (e.g. Claude / agy)
    claude_pane = "\n".join(
        [
            "● Working...",
            rule,
            "❯ ",
            rule,
            "  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt",
            f"╭{'─' * 98}╮",
            "│ 3 local agents · ↓ to manage                                                                     │",
            "│ ● agent-1 (running · 15s)                                                                        │",
            "│ ● agent-2 (running · 9s)                                                                         │",
            "│ ● agent-3 (running · 3s)                                                                         │",
            f"╰{'─' * 98}╯",
        ]
    )
    cbox = parse_input_box(claude_pane, ("❯",))
    assert cbox is not None
    assert not cbox.has_draft

    # Both compute_status implementations must stay in idle/busy (can_paste=True), never awaiting_terminal.
    host = SimpleNamespace(pid=None, started_at=0.0)
    agy_st = asyncio.run(AntigravityTmuxEngine().compute_status(host, agy_pane))
    assert agy_st.state == "idle"
    assert agy_st.can_paste is True

    claude_st = asyncio.run(ClaudeTmuxEngine().compute_status(host, claude_pane))
    assert claude_st.state == "busy"
    assert claude_st.can_paste is True


def test_claude_tracker_maps_records() -> None:
    tr = ClaudeTurnTracker("hello there", queued=False)
    recs = [
        {"type": "user", "uuid": "a", "message": {"role": "user", "content": "older noise"}},
        {"type": "assistant", "uuid": "b", "message": {"id": "m1", "content": [
            {"type": "thinking", "thinking": "hmm"},
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}],
            "usage": {"input_tokens": 2, "output_tokens": 3}}},
        {"type": "user", "uuid": "c", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "ok", "is_error": False}]}},
        {"type": "assistant", "uuid": "d", "message": {"id": "m2", "content": [{"type": "text", "text": "done"}],
                                                        "usage": {"input_tokens": 1, "output_tokens": 4}}},
        {"type": "assistant", "uuid": "d", "message": {"id": "m2", "content": [{"type": "text", "text": "dup"}]}},
        {"type": "system", "uuid": "e", "subtype": "turn_duration"},
    ]  # fmt: skip
    events = [e for r in recs for e in tr.feed(r)]
    assert [e["type"] for e in events] == ["reasoning_delta", "tool_use", "tool_result", "text_delta"]
    assert tr.landed and tr.ended
    assert tr.usage_event() == {"type": "usage", "cost_usd": 0.0, "input_tokens": 3, "output_tokens": 7}


def test_claude_tracker_queued_waits_for_own_prompt() -> None:
    tr = ClaudeTurnTracker("second msg", queued=True)
    assert tr.feed({"type": "assistant", "uuid": "x", "message": {"content": [{"type": "text", "text": "A"}]}}) == []
    tr.feed({"type": "system", "uuid": "y", "subtype": "turn_duration"})
    assert not tr.ended  # the earlier turn's end is not ours
    tr.feed({"type": "attachment", "uuid": "z", "attachment": {"type": "queued_command", "prompt": "second msg"}})
    assert tr.landed
    out = tr.feed({"type": "assistant", "uuid": "w", "message": {"content": [{"type": "text", "text": "B"}]}})
    assert out == [{"type": "text_delta", "text": "B"}]


def test_agy_tracker_maps_records() -> None:
    tr = AgyTurnTracker("hi", queued=False)
    recs = [
        {"type": "USER_INPUT", "step_index": 0, "content": "<USER_REQUEST>\nhi\n</USER_REQUEST>"},
        {"type": "PLANNER_RESPONSE", "step_index": 1, "content": "", "tool_calls": [
            {"name": "run_command", "args": {"CommandLine": "ls"}}], "input_tokens": 5, "output_tokens": 1},
        {"type": "RUN_COMMAND", "step_index": 2, "content": "a b"},
        {"type": "PLANNER_RESPONSE", "step_index": 3, "content": "done", "thinking": "t"},
    ]  # fmt: skip
    events = [e for r in recs for e in tr.feed(r)]
    assert [e["type"] for e in events] == ["tool_use", "tool_result", "reasoning_delta", "text_delta"]
    assert events[0]["id"] == events[1]["id"] == "agy-step-1-0"


def test_jsonl_tail_reads_only_complete_lines(tmp_path: Path) -> None:
    p = tmp_path / "t.jsonl"
    p.write_text('{"a": 1}\n')
    tail = JsonlTail(p, from_end=True)
    with p.open("a") as fh:
        fh.write('{"b": 2}\n{"c": ')
    assert tail.read_new() == [{"b": 2}]
    with p.open("a") as fh:
        fh.write("3}\n")
    assert tail.read_new() == [{"c": 3}]


# ----------------------------------------------------------------------------------------
# fake TUI in real tmux
# ----------------------------------------------------------------------------------------
@pytest.fixture()
def sandbox(tmp_path: Path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    src = FAKE.read_text()
    for name in ("claude", "agy"):
        exe = bindir / name
        exe.write_text(f"#!{sys.executable}\n{src}")
        exe.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    threads: list[str] = []
    yield {"bin": bindir, "work": work, "root": tmp_path, "threads": threads}
    # Kill only sessions tagged with this test's thread ids (renamed ones included).
    for pane in asyncio.run(list_panes()):
        if pane.thread_tag in threads:
            _tmux("kill-session", "-t", pane.session_id)


def _tune(engine):
    engine.session_prefix = PREFIX
    engine.poll_interval = 0.1
    engine.startup_grace = 2.0
    engine.land_timeout = 6.0
    engine.idle_grace = 1.0
    engine.preview_interval = 0.3
    engine.ready_timeout = 20.0
    return engine


def _claude(sb) -> ClaudeTmuxEngine:
    home = sb["root"] / "claude_home"
    home.mkdir(exist_ok=True)
    return _tune(ClaudeTmuxEngine(claude_home=home, binary=[str(sb["bin"] / "claude")]))


def _agy(sb) -> AntigravityTmuxEngine:
    data = sb["root"] / "agy_data"
    data.mkdir(exist_ok=True)
    return _tune(AntigravityTmuxEngine(data_dir=data, binary=[str(sb["bin"] / "agy")]))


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


async def _wait_ready(engine, sess, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = await engine.hosted_status(sess)
        if st.can_paste and st.state == "idle":
            return st
        await asyncio.sleep(0.1)
    raise AssertionError("fake TUI never became ready")


@pytest.mark.parametrize("flavor", ["claude", "agy"])
def test_multiline_paste_is_one_message(sandbox, flavor) -> None:
    engine = _claude(sandbox) if flavor == "claude" else _agy(sandbox)
    sess = _session(sandbox)

    async def go():
        ev = await _collect(engine.send_turn(sess, "line one\nline two"))
        assert not [e for e in ev if e["type"] == "error"], ev
        assert "ECHO: line one | line two" in _text(ev)
        bound = [e for e in ev if e["type"] == "session_bound"]
        assert bound and sess.provider_session_id == bound[-1]["provider_session_id"]
        hist = await engine.load_history(sess.provider_session_id)
        users = [m["content"] for m in hist if m["role"] == "user"]
        assert users == ["line one\nline two"]
        # second turn continues the same session (same process)
        st = await engine.hosted_status(sess)
        pid = st.pid
        ev2 = await _collect(engine.send_turn(sess, "again"))
        assert "ECHO: again" in _text(ev2)
        assert (await engine.hosted_status(sess)).pid == pid
        if flavor == "claude":
            assert any(e["type"] == "usage" for e in ev2)

    asyncio.run(go())


def _tmux_reports_bracketed_paste() -> bool:
    server = ["tmux", "-L", f"aod-flag-{uuid.uuid4().hex[:6]}", "-f", "/dev/null"]
    try:
        subprocess.run([*server, "new-session", "-d", "cat"], check=True, capture_output=True)
        out = subprocess.run([*server, "display-message", "-p", "#{bracket_paste_flag}"], capture_output=True, text=True)
        return out.stdout.strip() in ("0", "1")
    finally:
        subprocess.run([*server, "kill-server"], capture_output=True)


@pytest.mark.parametrize("flavor", ["claude", "agy"])
def test_multiline_without_bracketed_paste(sandbox, flavor) -> None:
    """A TUI with bracketed paste off would get each newline as Enter (first line submitted
    alone, the rest left in the box); the engine types it with soft newlines instead."""
    if not _tmux_reports_bracketed_paste():
        pytest.skip("this tmux has no #{bracket_paste_flag} (the engine then assumes paste is on)")
    engine = _claude(sandbox) if flavor == "claude" else _agy(sandbox)
    engine.extra_env = {**engine.extra_env, "AOD_FAKE_NO_BRACKETED": "1"}
    sess = _session(sandbox)

    async def go():
        ev = await _collect(engine.send_turn(sess, "line one\nline two"))
        assert not [e for e in ev if e["type"] == "error"], ev
        assert "ECHO: line one | line two" in _text(ev)
        hist = await engine.load_history(sess.provider_session_id)
        assert [m["content"] for m in hist if m["role"] == "user"] == ["line one\nline two"]

    asyncio.run(go())


@pytest.mark.parametrize("flavor", ["claude", "agy"])
def test_draft_guard(sandbox, flavor) -> None:
    engine = _claude(sandbox) if flavor == "claude" else _agy(sandbox)
    sess = _session(sandbox)

    async def go():
        st = await engine.ensure_hosted(sess)
        await _wait_ready(engine, sess)
        _tmux("send-keys", "-t", st.tmux_session_id, "-l", "my unsent words")
        await asyncio.sleep(0.4)
        st = await engine.hosted_status(sess)
        assert st.draft == "my unsent words" and not st.can_paste
        ev = await _collect(engine.send_turn(sess, "from the web"))
        assert ev[-1]["type"] == "error" and "unsent draft" in ev[-1]["message"]
        pane = _tmux("capture-pane", "-p", "-t", st.tmux_session_id).stdout
        assert "from the web" not in pane  # nothing was appended to the draft

    asyncio.run(go())


def test_status_transitions_and_awaiting(sandbox) -> None:
    engine = _claude(sandbox)
    sess = _session(sandbox)

    async def go():
        await engine.ensure_hosted(sess)
        await _wait_ready(engine, sess)
        seen: list[str] = []

        async def watch():
            while True:
                seen.append((await engine.hosted_status(sess)).state)
                await asyncio.sleep(0.1)

        w = asyncio.create_task(watch())
        events: list[dict[str, Any]] = []

        async def turn():
            async for e in engine.send_turn(sess, "please ASK then SLOW"):
                events.append(e)
                if e["type"] == "awaiting_terminal" and e["active"]:
                    st = await engine.hosted_status(sess)
                    _tmux("send-keys", "-t", st.tmux_session_id, "1")  # approve in the "terminal"

        await asyncio.wait_for(turn(), 30)
        w.cancel()
        assert "waiting" in seen and "busy" in seen and seen[-1] == "idle"
        kinds = [e["type"] for e in events]
        assert "awaiting_terminal" in kinds
        assert any(e["type"] == "awaiting_terminal" and not e["active"] for e in events)
        assert "pane_preview" in kinds
        assert "ECHO: please ASK then SLOW" in _text(events)

    asyncio.run(go())


def test_tool_events_from_transcript(sandbox) -> None:
    engine = _claude(sandbox)
    sess = _session(sandbox)

    async def go():
        ev = await _collect(engine.send_turn(sess, "use a TOOL"))
        tu = [e for e in ev if e["type"] == "tool_use"]
        tr = [e for e in ev if e["type"] == "tool_result"]
        assert tu and tr and tu[0]["id"] == tr[0]["id"] == "toolu_1" and tr[0]["output"] == "hi"

    asyncio.run(go())


def test_message_while_busy_is_queued(sandbox) -> None:
    engine = _claude(sandbox)
    sess = _session(sandbox)

    async def go():
        await _collect(engine.send_turn(sess, "warm up"))
        st = await engine.hosted_status(sess)
        # A turn typed in the terminal keeps the TUI busy...
        _tmux("send-keys", "-t", st.tmux_session_id, "-l", "terminal SLOW work")
        _tmux("send-keys", "-t", st.tmux_session_id, "Enter")
        for _ in range(50):
            if (await engine.hosted_status(sess)).state == "busy":
                break
            await asyncio.sleep(0.05)
        # ...and the web message is queued behind it instead of refused.
        ev = await _collect(engine.send_turn(sess, "from web while busy"))
        assert any(e["type"] == "queued" for e in ev)
        assert "ECHO: from web while busy" in _text(ev)
        assert "terminal SLOW work" not in _text(ev)

    asyncio.run(go())


async def _wait_busy(engine, sess) -> None:
    for _ in range(100):
        if (await engine.hosted_status(sess)).state == "busy":
            return
        await asyncio.sleep(0.05)
    raise AssertionError("fake TUI never became busy")


def test_web_messages_sent_mid_turn_each_get_their_own_reply(sandbox) -> None:
    """No taking turns: messages sent while a turn runs go straight to the TUI's own queue, and
    each dashboard turn ends where the next one's message lands."""
    engine = _claude(sandbox)
    sess = _session(sandbox)

    async def go():
        await _collect(engine.send_turn(sess, "warm up"))
        first = asyncio.create_task(_collect(engine.send_turn(sess, "first SLOW")))
        await _wait_busy(engine, sess)
        second = asyncio.create_task(_collect(engine.send_turn(sess, "second")))
        await asyncio.sleep(0.3)
        third = asyncio.create_task(_collect(engine.send_turn(sess, "third")))
        a, b, c = await asyncio.gather(first, second, third)
        assert _text(a) == "ECHO: first SLOW", a
        assert _text(b) == "ECHO: second", b
        assert _text(c) == "ECHO: third", c
        assert a[-1]["type"] == "superseded"
        for ev in (b, c):
            kinds = [e["type"] for e in ev]
            assert "queued" in kinds and "dequeued" in kinds and "error" not in kinds
            assert kinds.index("dequeued") < kinds.index("text_delta")
            assert "pane_preview" not in kinds[: kinds.index("dequeued")]  # no other turn's output
        assert not engine._subs  # bookkeeping is cleaned up

    asyncio.run(go())


def test_queued_messages_merged_into_one_turn(sandbox) -> None:
    """Claude Code takes all queued messages into one turn: the reply belongs to the last one,
    the earlier one ends superseded with no reply of its own."""
    engine = _claude(sandbox)
    sess = _session(sandbox)

    async def go():
        first = asyncio.create_task(_collect(engine.send_turn(sess, "first SLOW")))
        await _wait_busy(engine, sess)
        second = asyncio.create_task(_collect(engine.send_turn(sess, "b MERGE")))
        await asyncio.sleep(0.3)
        third = asyncio.create_task(_collect(engine.send_turn(sess, "c MERGE")))
        a, b, c = await asyncio.gather(first, second, third)
        assert _text(a) == "ECHO: first SLOW"
        assert _text(b) == "" and b[-1]["type"] == "superseded"
        assert _text(c) == "ECHO: b MERGE | c MERGE"

    asyncio.run(go())


@pytest.mark.parametrize("flavor", ["claude", "agy"])
def test_stop_interrupts_only_the_current_turn(sandbox, flavor) -> None:
    """Stop ends the current turn only. agy puts the queued message back in its input box
    unsent; the engine sends it on, so both TUIs end up running it."""
    engine = _claude(sandbox) if flavor == "claude" else _agy(sandbox)
    sess = _session(sandbox)

    async def go():
        first = asyncio.create_task(_collect(engine.send_turn(sess, "first SLOW")))
        await _wait_busy(engine, sess)
        second = asyncio.create_task(_collect(engine.send_turn(sess, "after stop")))
        await asyncio.sleep(0.4)
        await engine.interrupt(sess)
        a, b = await asyncio.gather(first, second)
        assert a[-1]["type"] == "cancelled" and "ECHO" not in _text(a)
        assert _text(b) == "ECHO: after stop" and b[-1]["type"] != "cancelled"

    asyncio.run(go())


def test_interrupt_sends_escape(sandbox) -> None:
    engine = _claude(sandbox)
    sess = _session(sandbox)

    async def go():
        events: list[dict[str, Any]] = []

        async def turn():
            async for e in engine.send_turn(sess, "a SLOW one"):
                events.append(e)

        t = asyncio.create_task(turn())
        for _ in range(100):
            if (await engine.hosted_status(sess)).state == "busy":
                break
            await asyncio.sleep(0.05)
        await engine.interrupt(sess)
        await asyncio.wait_for(t, 15)
        assert events[-1]["type"] == "cancelled"
        assert (await engine.hosted_status(sess)).state == "idle"  # TUI still alive

    asyncio.run(go())


def test_rename_and_restart_reattach(sandbox) -> None:
    """Sessions are found by their @aod_thread tag: a user rename, plus a fresh engine (backend
    restart, no in-memory state), still reaches the same TUI."""
    engine = _claude(sandbox)
    sess = _session(sandbox)

    async def go():
        await _collect(engine.send_turn(sess, "before rename"))
        st = await engine.hosted_status(sess)
        new_name = f"{PREFIX}renamed-{uuid.uuid4().hex[:6]}"
        assert _tmux("rename-session", "-t", st.tmux_session_id, new_name).returncode == 0
        fresh = _claude(sandbox)  # "backend restart"
        st2 = await fresh.hosted_status(sess)
        assert st2.pid == st.pid and st2.tmux_session == new_name and st2.state == "idle"
        ev = await _collect(fresh.send_turn(sess, "after rename"))
        assert "ECHO: after rename" in _text(ev)
        # legacy-name fallback must not create a second session
        names = [p.session_name for p in await list_panes() if p.thread_tag == sess.thread_id]
        assert names == [new_name]

    asyncio.run(go())


def test_stop_session_and_resume(sandbox) -> None:
    engine = _claude(sandbox)
    sess = _session(sandbox)

    async def go():
        await _collect(engine.send_turn(sess, "first"))
        st = await engine.hosted_status(sess)
        assert await engine.stop_session(sess)
        assert not pid_alive(st.pid)
        assert not (engine.claude_home / "sessions" / f"{st.pid}.json").exists()
        assert (await engine.hosted_status(sess)).state == "stopped"
        assert _tmux("has-session", "-t", st.tmux_session_id).returncode == 0  # pane kept (shell)
        ev = await _collect(engine.send_turn(sess, "second"))  # respawns with --resume
        assert "ECHO: second" in _text(ev)
        st2 = await engine.hosted_status(sess)
        assert st2.pid != st.pid and st2.tmux_session_id == st.tmux_session_id
        hist = await engine.load_history(sess.provider_session_id)
        assert [m["content"] for m in hist if m["role"] == "user"] == ["first", "second"]

    asyncio.run(go())


def _child_start(root: str, bindir: str, work: str, tid: str, q) -> None:
    from app.engines.claude_tmux import ClaudeTmuxEngine as E

    eng = E(claude_home=Path(root) / "claude_home", binary=[str(Path(bindir) / "claude")])
    eng.session_prefix = PREFIX
    st = asyncio.run(eng.ensure_hosted(EngineSession(thread_id=tid, workspace=work)))
    q.put((st.pid, st.provider_session_id))
    time.sleep(120)


def test_tui_survives_backend_death(sandbox) -> None:
    """The engine runs inside a child "backend" process; killing it leaves the TUI running,
    with no backend process in its ancestry, and a new engine can keep using it."""
    (sandbox["root"] / "claude_home").mkdir(exist_ok=True)
    sess = _session(sandbox)
    ctx = multiprocessing.get_context("spawn")
    q = ctx.Queue()
    child = ctx.Process(
        target=_child_start,
        args=(str(sandbox["root"]), str(sandbox["bin"]), str(sandbox["work"]), sess.thread_id, q),
    )
    child.start()
    try:
        pid, sid = q.get(timeout=30)
        assert child.pid not in proc_ancestors(pid)
        assert os.getpid() not in proc_ancestors(pid)
        os.kill(child.pid, signal.SIGKILL)  # we started this child
        child.join(10)
        time.sleep(0.5)
        assert pid_alive(pid)
        from app.engines.tmux_host import proc_argv

        assert any(os.path.basename((proc_argv(a) or [""])[0]).startswith("tmux") for a in proc_ancestors(pid))
        sess.provider_session_id = sid
        engine = _claude(sandbox)

        async def go():
            ev = await _collect(engine.send_turn(sess, "after backend death"))
            assert "ECHO: after backend death" in _text(ev)
            assert (await engine.hosted_status(sess)).pid == pid

        asyncio.run(go())
    finally:
        if child.is_alive():
            child.kill()


# ----------------------------------------------------------------------------------------
# router: watcher sync of a terminal-typed turn, snapshot awaiting overlay, stop endpoint
# ----------------------------------------------------------------------------------------
@pytest.fixture()
def watchdog():
    def _boom(*_):
        raise TimeoutError("tmux engine test exceeded its time budget")

    prev = signal.signal(signal.SIGALRM, _boom)
    signal.alarm(60)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, prev)


def test_router_watcher_syncs_terminal_turn(sandbox, monkeypatch, watchdog) -> None:
    from fastapi.testclient import TestClient

    import app.engines as engines_mod
    import app.routers.chat as chat_router
    from app.main import app

    engine = _claude(sandbox)
    monkeypatch.setitem(engines_mod._instances, "claude", engine)
    monkeypatch.setattr(chat_router, "WATCH_INTERVAL_S", 0.2)
    with TestClient(app) as c:
        thread = c.post(
            "/api/chat/threads",
            json={"harness_id": "claude", "workspace_path": str(sandbox["work"]), "engine": "live"},
        ).json()["thread"]
        sandbox["threads"].append(thread["id"])
        assert c.get("/api/chat/engines").json()["engines"]["claude"]["hosted_tmux"] is True
        res = c.post(f"/api/chat/threads/{thread['id']}/terminal")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["hosted"] and body["command"] is None
        tmux_id = body["tmux_session_id"]
        assert c.get(f"/api/chat/threads/{thread['id']}").json()["thread"]["provider_session_id"]

        # rename mid-life: the watcher and sends must not care
        _tmux("rename-session", "-t", tmux_id, f"{PREFIX}Workhorse-{uuid.uuid4().hex[:4]}")
        with c.websocket_connect(f"/ws/chat/{thread['id']}") as ws:
            assert ws.receive_json()["type"] == "sync"
            time.sleep(1.0)
            _tmux("send-keys", "-t", tmux_id, "-l", "typed in terminal")
            _tmux("send-keys", "-t", tmux_id, "Enter")
            for _ in range(200):
                evt = ws.receive_json()
                if evt["type"] == "sync" and any(
                    "ECHO: typed in terminal" in (m["content"] or "") for m in evt["thread"]["messages"]
                ):
                    break
            else:
                raise AssertionError("watcher never synced the terminal-typed turn")

            # a dashboard turn on the same process
            ws.send_json({"type": "send", "prompt": "from the web"})
            text = ""
            for _ in range(500):
                evt = ws.receive_json()
                if evt["type"] == "text_delta":
                    text += evt["text"]
                if evt["type"] == "turn_completed":
                    break
            assert evt["status"] == "complete", evt
            assert "ECHO: from the web" in text

            # waiting in the terminal shows up in the snapshot overlay
            _tmux("send-keys", "-t", tmux_id, "-l", "ASK me")
            _tmux("send-keys", "-t", tmux_id, "Enter")
            for _ in range(300):
                evt = ws.receive_json()
                if evt["type"] == "awaiting_terminal" and evt["active"]:
                    break
            snap = c.get(f"/api/chat/threads/{thread['id']}").json()["thread"]
            assert snap["awaiting_terminal"]["active"] is True
            _tmux("send-keys", "-t", tmux_id, "1")

        stopped = c.post(f"/api/chat/threads/{thread['id']}/stop-session").json()
        assert stopped == {"ok": True, "stopped": True}
        # deleting a thread never stops its session
        assert c.delete(f"/api/chat/threads/{thread['id']}").status_code == 200


def test_router_mid_turn_sends_reach_the_tui_queue(sandbox, monkeypatch, watchdog) -> None:
    """Through the WebSocket: sends during a turn are accepted, queued in the TUI, and a message
    the harness answered together with a later one loses its empty reply bubble."""
    from fastapi.testclient import TestClient

    import app.engines as engines_mod
    from app.main import app

    engine = _claude(sandbox)
    monkeypatch.setitem(engines_mod._instances, "claude", engine)
    with TestClient(app) as c:
        thread = c.post(
            "/api/chat/threads",
            json={"harness_id": "claude", "workspace_path": str(sandbox["work"]), "engine": "live"},
        ).json()["thread"]
        sandbox["threads"].append(thread["id"])
        with c.websocket_connect(f"/ws/chat/{thread['id']}") as ws:
            assert ws.receive_json()["type"] == "sync"
            ws.send_json({"type": "send", "prompt": "first SLOW"})
            ids: list[str] = []
            texts: dict[str, str] = {}
            completed: dict[str, dict[str, Any]] = {}
            removed: list[str] = []
            sent_more = False
            for _ in range(2000):
                evt = ws.receive_json()
                if evt["type"] == "turn_started":
                    ids.append(evt["assistant_message"]["id"])
                elif evt["type"] == "pane_preview" and not sent_more:
                    sent_more = True  # the first turn is visibly running: type two more
                    ws.send_json({"type": "send", "prompt": "b MERGE"})
                    ws.send_json({"type": "send", "prompt": "c MERGE"})
                elif evt["type"] == "text_delta":
                    texts[evt["message_id"]] = texts.get(evt["message_id"], "") + evt["text"]
                elif evt["type"] == "message_removed":
                    removed.append(evt["message_id"])
                elif evt["type"] == "turn_completed":
                    completed[evt["message_id"]] = evt
                    if len(completed) == 3:
                        break
            assert len(ids) == 3, ids
            first, second, third = ids
            assert texts.get(first) == "ECHO: first SLOW"
            assert removed == [second] and second not in texts
            assert texts.get(third) == "ECHO: b MERGE | c MERGE"
            assert completed[third]["thread"]["status"] == "idle"
        msgs = c.get(f"/api/chat/threads/{thread['id']}").json()["thread"]["messages"]
        assert [(m["role"], m["content"]) for m in msgs] == [
            ("user", "first SLOW"),
            ("assistant", "ECHO: first SLOW"),
            ("user", "b MERGE"),
            ("user", "c MERGE"),
            ("assistant", "ECHO: b MERGE | c MERGE"),
        ]


def test_router_stop_with_a_queued_message(sandbox, monkeypatch, watchdog) -> None:
    """Stop marks the current turn cancelled (its bubble stays) and the queued message still runs."""
    from fastapi.testclient import TestClient

    import app.engines as engines_mod
    from app.main import app

    engine = _claude(sandbox)
    monkeypatch.setitem(engines_mod._instances, "claude", engine)
    with TestClient(app) as c:
        thread = c.post(
            "/api/chat/threads",
            json={"harness_id": "claude", "workspace_path": str(sandbox["work"]), "engine": "live"},
        ).json()["thread"]
        sandbox["threads"].append(thread["id"])
        with c.websocket_connect(f"/ws/chat/{thread['id']}") as ws:
            assert ws.receive_json()["type"] == "sync"
            ws.send_json({"type": "send", "prompt": "first SLOW"})
            ids: list[str] = []
            completed: dict[str, dict[str, Any]] = {}
            removed: list[str] = []
            stage = 0
            for _ in range(2000):
                evt = ws.receive_json()
                if evt["type"] == "turn_started":
                    ids.append(evt["assistant_message"]["id"])
                elif evt["type"] == "pane_preview" and stage == 0:
                    stage = 1
                    ws.send_json({"type": "send", "prompt": "after stop"})
                elif evt["type"] == "queued" and stage == 1:
                    stage = 2
                    ws.send_json({"type": "cancel"})
                elif evt["type"] == "message_removed":
                    removed.append(evt["message_id"])
                elif evt["type"] == "turn_completed":
                    completed[evt["message_id"]] = evt
                    if len(completed) == 2:
                        break
            first, second = ids
            assert completed[first]["status"] == "cancelled" and not removed
            assert completed[second]["status"] == "complete"
        msgs = c.get(f"/api/chat/threads/{thread['id']}").json()["thread"]["messages"]
        assert [(m["role"], m["status"]) for m in msgs] == [
            ("user", "complete"), ("assistant", "cancelled"), ("user", "complete"), ("assistant", "complete"),
        ]
        assert msgs[-1]["content"] == "ECHO: after stop"


def test_model_change_restarts_idle_tui_on_the_same_session(sandbox) -> None:
    """Model/effort/permission are TUI launch flags: a web-UI change restarts the idle TUI with
    the new flags (resuming the same conversation) before the next turn."""
    from app.engines.tmux_host import proc_argv

    engine = _claude(sandbox)
    sess = _session(sandbox)

    async def go():
        await _collect(engine.send_turn(sess, "first"))
        pid1 = (await engine.hosted_status(sess)).pid
        await _collect(engine.send_turn(sess, "same settings"))
        assert (await engine.hosted_status(sess)).pid == pid1  # unchanged settings: no restart
        sess.model, sess.effort = "sonnet", "high"
        ev = await _collect(engine.send_turn(sess, "after the switch"))
        assert _text(ev) == "ECHO: after the switch"
        assert any(e["type"] == "pane_preview" and "new model" in e["text"] for e in ev)
        st = await engine.hosted_status(sess)
        assert st.pid != pid1
        argv = proc_argv(st.pid)
        assert argv[argv.index("--model") + 1] == "sonnet" and argv[argv.index("--effort") + 1] == "high"
        assert "--resume" in argv
        hist = await engine.load_history(sess.provider_session_id)
        assert [m["content"] for m in hist if m["role"] == "user"] == ["first", "same settings", "after the switch"]

    asyncio.run(go())


def test_model_change_waits_for_the_running_turn(sandbox) -> None:
    """Never restart mid-turn: a change made while busy applies at the first idle send."""
    from app.engines.tmux_host import proc_argv

    engine = _claude(sandbox)
    sess = _session(sandbox)

    async def go():
        first = asyncio.create_task(_collect(engine.send_turn(sess, "first SLOW")))
        await _wait_busy(engine, sess)
        pid1 = (await engine.hosted_status(sess)).pid
        sess.model = "haiku"
        second = await _collect(engine.send_turn(sess, "queued meanwhile"))
        a = await first
        assert _text(a) == "ECHO: first SLOW" and _text(second) == "ECHO: queued meanwhile"
        assert (await engine.hosted_status(sess)).pid == pid1  # not restarted under a turn
        await _collect(engine.send_turn(sess, "now idle"))
        st = await engine.hosted_status(sess)
        assert st.pid != pid1 and proc_argv(st.pid)[proc_argv(st.pid).index("--model") + 1] == "haiku"

    asyncio.run(go())


def test_sync_settings_if_running_applies_bypass_immediately(sandbox) -> None:
    """Switching permission_mode to bypass restarts an idle hosted TUI immediately."""
    from app.engines.tmux_host import proc_argv

    engine = _claude(sandbox)
    sess = _session(sandbox)

    async def go():
        await _collect(engine.send_turn(sess, "hello"))
        pid1 = (await engine.hosted_status(sess)).pid
        assert "--allow-dangerously-skip-permissions" not in proc_argv(pid1)
        sess.permission_mode = "bypass"
        changed = await engine.sync_settings_if_running(sess, allow_waiting_bypass=True)
        assert changed is True
        st = await engine.hosted_status(sess)
        assert st.pid != pid1
        argv = proc_argv(st.pid)
        assert "--permission-mode" in argv and argv[argv.index("--permission-mode") + 1] == "bypassPermissions"
        assert "--allow-dangerously-skip-permissions" in argv

    asyncio.run(go())
