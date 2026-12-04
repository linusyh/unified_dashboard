"""Antigravity ACP engine: fast tests against a fake `agy acp`, plus opt-in live tests."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.engines import antigravity as agy_mod
from app.engines.antigravity import AntigravityEngine, WriterConflictError
from app.engines.base import EngineSession

FAKE_AGENT = textwrap.dedent(
    r'''
    import json, os, sys, threading, time, uuid

    LOG = os.environ.get("FAKE_ACP_LOG")
    NO_AUTO = os.environ.get("FAKE_ACP_NO_AUTO") == "1"
    lock = threading.Lock()
    cancel = threading.Event()
    perm_replies = {}
    perm_events = {}

    def send(obj):
        with lock:
            sys.stdout.write(json.dumps(obj) + "\n"); sys.stdout.flush()

    def log(obj):
        if LOG:
            with open(LOG, "a") as f:
                f.write(json.dumps(obj) + "\n")

    def update(sid, u):
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": u}})

    def chunk(sid, text, kind="agent_message_chunk"):
        update(sid, {"sessionUpdate": kind, "content": {"type": "text", "text": text}})

    def run_prompt(rid, p):
        sid = p["sessionId"]; text = p["prompt"][0]["text"]
        cancel.clear()
        if "PERM" in text:
            update(sid, {"sessionUpdate": "tool_call", "toolCallId": "t1", "name": "run_command",
                         "title": "echo hi", "kind": "execute", "status": "pending",
                         "rawInput": {"CommandLine": "echo hi", "toolSummary": "Say hi"}})
            ev = threading.Event(); perm_events["p1"] = ev
            send({"jsonrpc": "2.0", "id": "p1", "method": "session/request_permission",
                  "params": {"sessionId": sid, "toolCall": {"toolCallId": "t1", "name": "run_command", "title": "echo hi"},
                             "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                                         {"optionId": "deny", "name": "Deny", "kind": "reject_once"}]}})
            ev.wait(10)
            outcome = perm_replies.get("p1", {}).get("outcome", {})
            if outcome.get("optionId") == "allow":
                update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "completed",
                             "rawOutput": {"output": "hi\n", "exit_code": 0}})
                chunk(sid, "ran it")
            elif outcome.get("outcome") == "cancelled":
                send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled"}}); return
            else:
                update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "failed",
                             "rawOutput": {"output": "denied"}})
                chunk(sid, "denied")
        elif "SLOW" in text:
            for i in range(200):
                if cancel.is_set():
                    send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled"}}); return
                chunk(sid, f"{i} "); time.sleep(0.05)
        elif "DIE" in text:
            chunk(sid, "bye"); sys.stderr.write("fatal: boom\n"); sys.stderr.flush(); os._exit(3)
        else:
            chunk(sid, "thinking...", "agent_thought_chunk")
            chunk(sid, "O"); chunk(sid, "K")
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn",
              "usage": {"inputTokens": 10, "outputTokens": 2, "totalTokens": 12}}})

    for line in sys.stdin:
        msg = json.loads(line); log(msg)
        m = msg.get("method"); rid = msg.get("id"); p = msg.get("params") or {}
        if m is None:
            perm_replies[rid] = msg.get("result") or {}
            if rid in perm_events: perm_events[rid].set()
        elif m == "initialize":
            send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1,
                  "agentCapabilities": {"loadSession": True, "sessionCapabilities": {"resume": {}}}}})
        elif m == "session/new":
            send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": os.environ.get("FAKE_ACP_SID") or str(uuid.uuid4())}})
        elif m == "session/resume":
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif m == "session/set_mode":
            if NO_AUTO and p.get("modeId") == "auto":
                send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "auto is not available for this account"}})
            else:
                send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif m in ("session/set_model", "session/set_config_option"):
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif m == "session/prompt":
            threading.Thread(target=run_prompt, args=(rid, p), daemon=True).start()
        elif m == "session/cancel":
            cancel.set()
            for ev in perm_events.values(): ev.set()
        elif rid is not None:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "nope"}})
    '''
)


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    script = tmp_path / "fake_acp.py"
    script.write_text(FAKE_AGENT)
    log = tmp_path / "acp.log"
    monkeypatch.setenv("FAKE_ACP_LOG", str(log))
    eng = AntigravityEngine()
    eng.agy_command = [sys.executable, str(script)]
    eng.data_dir = tmp_path / "agy-data"
    eng.ide_data_dir = tmp_path / "ide-data"
    eng.cancel_grace_s = 3.0

    def calls() -> list[dict[str, Any]]:
        if not log.exists():
            return []
        return [json.loads(x) for x in log.read_text().splitlines() if x.strip()]

    return eng, calls, tmp_path


def _sess(tmp_path: Path, **kw: Any) -> EngineSession:
    base = {"thread_id": "thread-" + uuid.uuid4().hex, "workspace": str(tmp_path)}
    base.update(kw)
    return EngineSession(**base)


async def _collect(it, on_event=None, timeout: float = 20.0) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    async def run() -> None:
        async for evt in it:
            out.append(evt)
            if on_event is not None:
                await on_event(evt)

    await asyncio.wait_for(run(), timeout)
    return out


def test_two_turns_share_one_process(fake) -> None:
    eng, calls, tmp = fake

    async def main() -> None:
        s = _sess(tmp, model="gemini-3.8-flash-low", effort="max", permission_mode="auto")
        ev1 = await _collect(eng.send_turn(s, "hello"))
        bound = [e for e in ev1 if e["type"] == "session_bound"]
        assert len(bound) == 1
        s.provider_session_id = bound[0]["provider_session_id"]
        pid1 = eng.worker_pid(s.thread_id)
        assert "".join(e["text"] for e in ev1 if e["type"] == "text_delta") == "OK"
        assert [e["text"] for e in ev1 if e["type"] == "reasoning_delta"] == ["thinking..."]
        assert {"type": "usage", "cost_usd": 0.0, "input_tokens": 10, "output_tokens": 2} in ev1
        ev2 = await _collect(eng.send_turn(s, "again"))
        assert not [e for e in ev2 if e["type"] == "session_bound"]
        assert eng.worker_pid(s.thread_id) == pid1
        await eng.shutdown()

    asyncio.run(main())
    methods = [c.get("method") for c in calls()]
    assert methods.count("initialize") == 1 and methods.count("session/new") == 1
    assert methods.count("session/prompt") == 2
    # settings applied once, effort "max" mapped to agy's top level
    assert methods.count("session/set_model") == 1
    effort = [c for c in calls() if c.get("method") == "session/set_config_option"]
    assert effort[0]["params"] == {"sessionId": effort[0]["params"]["sessionId"], "configId": "thought_level", "value": "xhigh"}
    assert [c["params"]["modeId"] for c in calls() if c.get("method") == "session/set_mode"] == ["auto"]


def test_resume_existing_session_and_mode_fallback(fake, monkeypatch) -> None:
    eng, calls, tmp = fake
    monkeypatch.setenv("FAKE_ACP_NO_AUTO", "1")

    async def main() -> None:
        s = _sess(tmp, provider_session_id="11111111-2222-3333-4444-555555555555", permission_mode="auto")
        ev = await _collect(eng.send_turn(s, "hi"))
        assert not [e for e in ev if e["type"] in ("session_bound", "error")]
        assert "".join(e["text"] for e in ev if e["type"] == "text_delta") == "OK"
        await eng.shutdown()

    asyncio.run(main())
    methods = [c.get("method") for c in calls()]
    assert "session/resume" in methods and "session/new" not in methods
    modes = [c["params"]["modeId"] for c in calls() if c.get("method") == "session/set_mode"]
    assert modes == ["auto", "default"]


@pytest.mark.parametrize("decision,expected_text,is_error", [("allow_once", "ran it", False), ("deny", "denied", True)])
def test_permission_roundtrip(fake, decision, expected_text, is_error) -> None:
    eng, calls, tmp = fake

    async def main() -> None:
        s = _sess(tmp, permission_mode="default")

        async def on_event(evt):
            if evt["type"] == "permission_request":
                assert evt["options"] == ["allow_once", "deny"]
                assert evt["tool"] == "run_command" and evt["summary"] == "echo hi"
                await eng.respond_permission(s, evt["request_id"], decision)

        ev = await _collect(eng.send_turn(s, "PERM please"), on_event)
        types = [e["type"] for e in ev]
        assert types.index("tool_use") < types.index("permission_request") < types.index("permission_resolved")
        assert [e for e in ev if e["type"] == "permission_resolved"][0]["decision"] == decision
        result = [e for e in ev if e["type"] == "tool_result"][0]
        assert result["is_error"] is is_error
        assert expected_text in "".join(e["text"] for e in ev if e["type"] == "text_delta")
        await eng.shutdown()

    asyncio.run(main())
    replies = [c for c in calls() if c.get("id") == "p1" and "result" in c]
    option = replies[0]["result"]["outcome"].get("optionId")
    assert option == ("allow" if decision == "allow_once" else "deny")


def test_interrupt_yields_cancelled_and_process_survives(fake) -> None:
    eng, calls, tmp = fake

    async def main() -> None:
        s = _sess(tmp)

        async def on_event(evt):
            if evt["type"] == "text_delta" and evt["text"] == "3 ":
                await eng.interrupt(s)

        ev = await _collect(eng.send_turn(s, "SLOW"), on_event)
        assert ev[-1] == {"type": "cancelled"}
        pid = eng.worker_pid(s.thread_id)
        assert pid is not None
        ev2 = await _collect(eng.send_turn(s, "next"))
        assert "".join(e["text"] for e in ev2 if e["type"] == "text_delta") == "OK"
        assert eng.worker_pid(s.thread_id) == pid
        await eng.shutdown()

    asyncio.run(main())
    assert "session/cancel" in [c.get("method") for c in calls()]


def test_interrupt_during_permission_cancels_it(fake) -> None:
    eng, calls, tmp = fake

    async def main() -> None:
        s = _sess(tmp, permission_mode="default")

        async def on_event(evt):
            if evt["type"] == "permission_request":
                await eng.interrupt(s)

        ev = await _collect(eng.send_turn(s, "PERM"), on_event)
        assert ev[-1] == {"type": "cancelled"}
        await eng.shutdown()

    asyncio.run(main())
    replies = [c for c in calls() if c.get("id") == "p1"]
    assert replies and replies[0]["result"]["outcome"]["outcome"] == "cancelled"


def test_process_death_mid_turn_is_an_error(fake) -> None:
    eng, _calls, tmp = fake

    async def main() -> None:
        s = _sess(tmp)
        ev = await _collect(eng.send_turn(s, "DIE"))
        assert ev[-1]["type"] == "error" and "boom" in ev[-1]["message"]
        assert eng.worker_pid(s.thread_id) is None
        ev2 = await _collect(eng.send_turn(s, "recover"))  # respawns
        assert "".join(e["text"] for e in ev2 if e["type"] == "text_delta") == "OK"
        await eng.shutdown()

    asyncio.run(main())


def test_release_then_resume_and_idle_reaper(fake) -> None:
    eng, calls, tmp = fake

    async def main() -> None:
        s = _sess(tmp)
        ev = await _collect(eng.send_turn(s, "one"))
        s.provider_session_id = next(e["provider_session_id"] for e in ev if e["type"] == "session_bound")
        pid = eng.worker_pid(s.thread_id)
        assert pid is not None
        # presence lock held by the dashboard while it owns the conversation
        lock = eng.data_dir / "presence" / f"{s.provider_session_id}.lock"
        assert os.getpid() in agy_mod.procinfo.flock_holders(lock)

        await eng.release_for_terminal(s)
        assert eng.worker_pid(s.thread_id) is None
        assert os.getpid() not in agy_mod.procinfo.flock_holders(lock)
        await eng.reclaim_from_terminal(s)  # nothing else running: no-op
        await _collect(eng.send_turn(s, "two"))
        assert eng.worker_pid(s.thread_id) not in (None, pid)

        eng.idle_timeout_s = 0.0
        assert await eng.reap_idle() == 1
        assert eng.worker_pid(s.thread_id) is None
        await eng.shutdown()

    asyncio.run(main())
    methods = [c.get("method") for c in calls()]
    assert methods.count("session/new") == 1 and methods.count("session/resume") == 1


def _spawn_fake_tui(sid: str) -> subprocess.Popen:
    # argv[0] == "agy" and the id on the command line, like `agy --resume=<id>`.
    if sys.platform == "darwin":  # framework Python re-execs itself and loses argv[0]
        return subprocess.Popen(["agy", "-c", "sleep 30; :", f"--resume={sid}"], executable="/bin/bash")
    return subprocess.Popen(
        ["agy", "-c", "import time; time.sleep(30)", f"--resume={sid}"],
        executable=sys.executable,
    )


def test_reclaim_refuses_unmanaged_writer(fake) -> None:
    eng, _calls, tmp = fake
    sid = str(uuid.uuid4())
    proc = _spawn_fake_tui(sid)
    try:
        time.sleep(0.2)

        async def main() -> None:
            s = _sess(tmp, provider_session_id=sid)

            async def no_panes(_name: str) -> set[int]:
                return set()

            eng._managed_pane_pids = no_panes  # type: ignore[method-assign]
            with pytest.raises(WriterConflictError, match=str(proc.pid)):
                await eng.reclaim_from_terminal(s)
            # and a turn refuses to start a second writer
            ev = await _collect(eng.send_turn(s, "hi"))
            assert ev[-1]["type"] == "error" and "not managed" in ev[-1]["message"]
            await eng.shutdown()

        asyncio.run(main())
        assert proc.poll() is None  # never signalled
    finally:
        proc.kill()
        proc.wait()


def test_reclaim_terminates_managed_tui(fake) -> None:
    eng, _calls, tmp = fake
    sid = str(uuid.uuid4())
    proc = _spawn_fake_tui(sid)
    try:
        time.sleep(0.2)

        async def main() -> None:
            s = _sess(tmp, provider_session_id=sid)
            seen: list[str] = []

            async def panes(name: str) -> set[int]:
                seen.append(name)
                return {os.getpid()}  # the fake TUI is our child, i.e. "inside" the pane

            eng._managed_pane_pids = panes  # type: ignore[method-assign]
            await eng.reclaim_from_terminal(s)
            assert seen == [f"antigravity-{s.thread_id[:8]}"]
            await eng.shutdown()

        asyncio.run(main())
        assert proc.wait(timeout=5) is not None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_flock_holder_detection(tmp_path: Path) -> None:
    import fcntl

    lock = tmp_path / "x.lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        assert os.getpid() not in agy_mod.procinfo.flock_holders(lock)
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert os.getpid() in agy_mod.procinfo.flock_holders(lock)
    finally:
        os.close(fd)


def _make_store(root: Path) -> None:
    (root / "conversations").mkdir(parents=True)
    con = sqlite3.connect(root / "conversation_summaries.db")
    con.execute(
        "CREATE TABLE conversation_summaries (conversation_id text, title text, preview text, step_count int,"
        " last_modified_time datetime, workspace_uris text, status text, source text, project_id text,"
        " app_data_dir text, parent_conversation_id text, last_user_input_time datetime)"
    )
    rows = [
        ("aaaa", "", "Reply with just: OK", 2, "2026-11-28 10:38:20.749029306+00:00", '["file:///home/u/proj"]', "", "antigravity-cli", ""),
        ("bbbb", "Newer", "x", 4, "2026-11-28 12:00:00.1+00:00", '["file:///tmp/other"]', "", "antigravity-cli", ""),
        ("cccc", "Empty", "", 0, "2026-11-28 13:00:00+00:00", '["file:///home/u/proj"]', "", "antigravity-cli", ""),
        ("dddd", "IDE only", "", 9, "2026-11-28 14:00:00+00:00", "", "", "antigravity", ""),
        ("eeee", "Subagent", "", 3, "2026-11-28 15:00:00+00:00", '["file:///home/u/proj"]', "", "antigravity-cli", "aaaa"),
    ]
    for cid, title, preview, steps, mod, uris, status, app, parent in rows:
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (cid, title, preview, steps, mod, uris, status, "", "default-cli-project", app, parent, "0001-01-01 00:00:00+00:00"),
        )
        if app == "antigravity-cli":
            (root / "conversations" / f"{cid}.db").write_bytes(b"")
    con.commit()
    con.close()


def test_list_native_sessions(tmp_path: Path) -> None:
    eng = AntigravityEngine()
    eng.data_dir = tmp_path / "cli"
    _make_store(eng.data_dir)

    sessions = asyncio.run(eng.list_native_sessions())
    assert [s.provider_session_id for s in sessions] == ["bbbb", "aaaa"]
    assert sessions[1].title == "Reply with just: OK"  # falls back to the first prompt
    assert sessions[1].workspace == "/home/u/proj"
    assert sessions[0].updated_at > sessions[1].updated_at > 1.7e9
    only = asyncio.run(eng.list_native_sessions(workspace="/home/u/proj/"))
    assert [s.provider_session_id for s in only] == ["aaaa"]
    assert asyncio.run(eng.list_native_sessions(limit=1))[0].provider_session_id == "bbbb"


def test_load_history(tmp_path: Path) -> None:
    eng = AntigravityEngine()
    eng.data_dir = tmp_path / "cli"
    eng.ide_data_dir = tmp_path / "ide"
    sid = "76aa158f-7f22-46c2-94a7-b09a4b2ace50"
    logs = eng.data_dir / "brain" / sid / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    recs = [
        {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-11-28T13:16:21Z",
         "content": "<USER_REQUEST>\nRun it\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nx\n</ADDITIONAL_METADATA>"},
        {"step_index": 1, "type": "SYSTEM_MESSAGE", "content": "The following is a <SYSTEM_MESSAGE> ..."},
        {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-11-28T13:16:22Z", "content": "",
         "thinking": "plan", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "echo hi", "toolSummary": "Say hi"}}]},
        {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0."},
        {"step_index": 4, "type": "PLANNER_RESPONSE", "created_at": "2026-11-28T13:16:24Z", "content": "DONE"},
        {"step_index": 5, "type": "USER_INPUT", "created_at": "2026-11-28T13:17:00Z", "content": "<USER_REQUEST>\nnext\n</USER_REQUEST>"},
        {"step_index": 6, "type": "PLANNER_RESPONSE", "created_at": "2026-11-28T13:17:01Z", "content": "OK"},
    ]
    (logs / "transcript_full.jsonl").write_text("\n".join(json.dumps(r) for r in recs) + "\n")

    msgs = asyncio.run(eng.load_history(sid))
    assert [(m["role"], m["content"]) for m in msgs] == [
        ("user", "Run it"), ("assistant", "DONE"), ("user", "next"), ("assistant", "OK")
    ]
    assert msgs[1]["reasoning"] == "plan"
    tool = msgs[1]["tool_events"][0]
    assert tool["name"] == "run_command" and tool["summary"] == "Say hi"
    assert tool["status"] == "done" and tool["output"] == "Command exited with code 0."
    assert msgs[0]["created_at"] < msgs[1]["created_at"] < msgs[2]["created_at"]
    assert asyncio.run(eng.load_history("../../etc")) == []
    assert asyncio.run(eng.load_history("missing")) == []


def test_terminal_command() -> None:
    eng = AntigravityEngine()
    s = EngineSession(thread_id="t", workspace="/tmp", provider_session_id="abc-123",
                      model="gemini-3.8-flash-low", effort="max", permission_mode="acceptEdits")
    assert eng.terminal_command(s) == (
        "agy --model=gemini-3.8-flash-low --effort=xhigh --mode=accept-edits --resume=abc-123"
    )
    s2 = EngineSession(thread_id="t", workspace="/tmp", permission_mode="bypass")
    assert eng.terminal_command(s2) == "agy --dangerously-skip-permissions"


def test_registry_exposes_engine() -> None:
    from app.engines import get_engine

    from app.engines.antigravity_tmux import AntigravityTmuxEngine

    # `live` antigravity threads now run the agy TUI hosted in tmux (antigravity.py keeps
    # the ACP engine and the transcript/listing helpers).
    eng = get_engine("antigravity")
    assert isinstance(eng, AntigravityTmuxEngine)
    assert eng.capabilities.shared_terminal is True and not eng.capabilities.permission_prompts


# ----- live: drives the real `agy acp` (costs subscription usage) ---------------------------
LIVE_DIR = Path("/tmp/aod-engine-agy")
LIVE_MODEL = "gemini-3.8-flash-low"


def _tmux(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", *args], check=False, capture_output=True, text=True, timeout=10)


@pytest.mark.live
@pytest.mark.skipif(shutil.which("agy") is None or shutil.which("tmux") is None, reason="needs agy and tmux")
def test_live_owned_writer_handoff_roundtrip() -> None:
    LIVE_DIR.mkdir(parents=True, exist_ok=True)
    eng = AntigravityEngine()
    eng.cancel_grace_s = 15.0
    thread_id = "aodlive" + uuid.uuid4().hex[:8]
    tmux_name = f"antigravity-{thread_id[:8]}"
    s = EngineSession(thread_id=thread_id, workspace=str(LIVE_DIR), model=LIVE_MODEL, permission_mode="default")
    marker = LIVE_DIR / f"perm-{uuid.uuid4().hex[:6]}.txt"

    def text(ev):
        return "".join(e["text"] for e in ev if e["type"] == "text_delta")

    async def main() -> None:
        # 1) two turns on one persistent process
        ev1 = await _collect(eng.send_turn(s, "Reply with exactly: OK"), timeout=120)
        assert not [e for e in ev1 if e["type"] == "error"], ev1
        s.provider_session_id = next(e["provider_session_id"] for e in ev1 if e["type"] == "session_bound")
        pid = eng.worker_pid(thread_id)
        assert "OK" in text(ev1)
        ev2 = await _collect(eng.send_turn(s, "Reply with exactly: OK2"), timeout=120)
        assert "OK2" in text(ev2) and eng.worker_pid(thread_id) == pid
        assert any(e["type"] == "usage" and e["input_tokens"] > 0 for e in ev2)

        # 2) permission prompt in agy's default mode
        perms: list[dict] = []

        async def allow(evt):
            if evt["type"] == "permission_request":
                perms.append(evt)
                await eng.respond_permission(s, evt["request_id"], "allow_once")

        ev3 = await _collect(
            eng.send_turn(s, f"Use your terminal tool to run exactly: echo hi > {marker}  Then reply DONE."),
            allow,
            timeout=180,
        )
        assert perms, ev3
        assert any(e["type"] == "tool_result" and not e["is_error"] for e in ev3), ev3
        assert marker.read_text().strip() == "hi"

        # 3) cancel
        async def stop(evt):
            if evt["type"] in ("text_delta", "reasoning_delta", "tool_use"):
                await eng.interrupt(s)

        task = asyncio.create_task(
            _collect(eng.send_turn(s, "Write the numbers from 1 to 400, one per line, nothing else."), stop, 120)
        )
        await asyncio.sleep(4)
        await eng.interrupt(s)  # in case nothing streamed yet
        ev4 = await task
        assert ev4[-1] == {"type": "cancelled"}, ev4[-3:]

        # 4) hand off to a TUI in a managed tmux session, then reclaim
        await eng.release_for_terminal(s)
        assert eng.worker_pid(thread_id) is None
        _tmux("new-session", "-d", "-s", tmux_name, "-x", "160", "-y", "45", "-c", str(LIVE_DIR))
        _tmux("send-keys", "-t", tmux_name, eng.terminal_command(s), "C-m")
        deadline = time.time() + 30
        pane = ""
        while time.time() < deadline:
            await asyncio.sleep(1)
            pane = _tmux("capture-pane", "-p", "-t", tmux_name).stdout
            if "OK2" in pane:
                break
        assert "OK2" in pane, pane  # TUI resumed the same conversation
        assert eng._find_writers(s.provider_session_id), "TUI should be detected as a writer"
        await eng.reclaim_from_terminal(s)
        assert not eng._find_writers(s.provider_session_id)
        assert "Resume with" in _tmux("capture-pane", "-p", "-t", tmux_name).stdout

        ev5 = await _collect(eng.send_turn(s, "Reply with exactly: OK3"), timeout=120)
        assert "OK3" in text(ev5) and not [e for e in ev5 if e["type"] == "session_bound"]
        await eng.shutdown()

        hist = await eng.load_history(s.provider_session_id)
        users = [m["content"] for m in hist if m["role"] == "user"]
        assert users[0] == "Reply with exactly: OK" and users[1] == "Reply with exactly: OK2"
        assert users[-1] == "Reply with exactly: OK3" and len(users) == 5
        native = await eng.list_native_sessions(workspace=str(LIVE_DIR))
        assert s.provider_session_id in [n.provider_session_id for n in native]

    try:
        asyncio.run(main())
    finally:
        _tmux("kill-session", "-t", f"={tmux_name}")
        marker.unlink(missing_ok=True)
