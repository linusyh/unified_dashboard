"""Codex app-server engine: protocol unit tests (fake server), detached-hosting tests (fake codex
binary in throwaway `aod-srvtest-*` systemd --user units) + live tests (real codex CLI)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import pytest

from app.engines import codex as codex_mod
from app.engines.base import EngineSession
from app.engines.codex import CodexEngine, turns_to_messages

TID = "01a2224c-d833-7b81-86b1-ee28661bc992"
TURN = "turn-1"


# --------------------------------------------------------------------------- fake server
class FakeServer:
    """In-memory app-server. Handlers return a result (or raise FakeRpcError) and may emit
    notifications/server requests via `emit`, which are delivered after the response."""

    def __init__(self) -> None:
        self.outbox: asyncio.Queue[Any] = asyncio.Queue()
        self.requests: list[dict[str, Any]] = []
        self.responses: list[dict[str, Any]] = []  # client answers to server requests
        self.handlers: dict[str, Callable[[dict[str, Any]], Any]] = {
            "initialize": lambda p: {"userAgent": "fake", "codexHome": "/tmp", "platformFamily": "unix", "platformOs": "linux"},
        }
        self.on_response: Callable[[dict[str, Any]], None] | None = None
        self._deferred: list[dict[str, Any]] = []

    def emit(self, msg: dict[str, Any]) -> None:
        self._deferred.append(msg)

    def notify(self, method: str, **params: Any) -> None:
        self.emit({"method": method, "params": params})

    def disconnect(self) -> None:
        self.outbox.put_nowait(None)

    def calls(self, method: str) -> list[dict[str, Any]]:
        return [r["params"] for r in self.requests if r.get("method") == method]

    # Transport protocol
    async def send(self, message: str) -> None:
        msg = json.loads(message)
        if "method" in msg and "id" in msg:
            self.requests.append(msg)
            handler = self.handlers.get(msg["method"])
            if handler is None:
                self.outbox.put_nowait(json.dumps({"id": msg["id"], "error": {"code": -32601, "message": "nope"}}))
                return
            try:
                result = handler(msg["params"])
                self.outbox.put_nowait(json.dumps({"id": msg["id"], "result": result}))
            except FakeRpcError as exc:
                self.outbox.put_nowait(json.dumps({"id": msg["id"], "error": {"code": -32600, "message": str(exc)}}))
            self._flush()
        elif "method" in msg:
            self.requests.append(msg)
        else:
            self.responses.append(msg)
            if self.on_response:
                self.on_response(msg)
            self._flush()

    def _flush(self) -> None:
        for m in self._deferred:
            self.outbox.put_nowait(None if m is None else json.dumps(m))
        self._deferred.clear()

    async def recv(self) -> str:
        item = await self.outbox.get()
        if item is None:
            raise ConnectionError("closed")
        return item

    async def close(self) -> None:
        pass


class FakeRpcError(Exception):
    pass


def make_engine(server: FakeServer) -> CodexEngine:
    async def factory(endpoint: str) -> FakeServer:
        return server

    return CodexEngine(endpoint="unix:///tmp/fake-codex.sock", transport_factory=factory,
                       private_socket=Path("/tmp/aod-fake/codex.sock"))


def thread_obj(tid: str = TID, **kw: Any) -> dict[str, Any]:
    return {"id": tid, "preview": "hello", "cwd": "/w", "updatedAt": 100, "createdAt": 90,
            "source": "cli", "status": {"type": "idle"}, "name": None, "parentThreadId": None, "turns": [], **kw}


def run(coro: Any, timeout: float = 10) -> Any:
    return asyncio.run(asyncio.wait_for(coro, timeout))


async def collect(agen: Any, until: Callable[[dict[str, Any]], Any] | None = None,
                  on_event: Callable[[dict[str, Any]], Any] | None = None) -> list[dict[str, Any]]:
    out = []
    async for evt in agen:
        out.append(evt)
        if on_event:
            r = on_event(evt)
            if asyncio.iscoroutine(r):
                await r
    return out


def standard_turn(server: FakeServer, turn_id: str = TURN) -> None:
    def turn_start(p: dict[str, Any]) -> dict[str, Any]:
        n = server.notify
        n("turn/started", threadId=TID, turn={"id": turn_id, "status": "inProgress", "items": []})
        # Noise from another client's turn on the same thread must be ignored.
        n("item/agentMessage/delta", threadId=TID, turnId="other-turn", itemId="x", delta="NOISE")
        n("item/reasoning/summaryTextDelta", threadId=TID, turnId=turn_id, itemId="r1", delta="thinking", summaryIndex=0)
        n("item/completed", threadId=TID, turnId=turn_id, item={"type": "reasoning", "id": "r1", "summary": ["thinking"], "content": []})
        n("item/agentMessage/delta", threadId=TID, turnId=turn_id, itemId="m1", delta="Hel")
        n("item/agentMessage/delta", threadId=TID, turnId=turn_id, itemId="m1", delta="lo")
        n("item/completed", threadId=TID, turnId=turn_id, item={"type": "agentMessage", "id": "m1", "text": "Hello"})
        cmd = {"type": "commandExecution", "id": "c1", "command": "/usr/bin/zsh -lc 'ls'",
               "commandActions": [{"type": "listFiles", "command": "ls", "path": None}], "status": "inProgress"}
        n("item/started", threadId=TID, turnId=turn_id, item=cmd)
        n("item/completed", threadId=TID, turnId=turn_id,
          item={**cmd, "status": "completed", "exitCode": 1, "aggregatedOutput": "boom"})
        n("thread/tokenUsage/updated", threadId=TID, turnId=turn_id,
          tokenUsage={"last": {"inputTokens": 10, "outputTokens": 2}, "total": {}})
        # A final message that arrives without deltas.
        n("item/completed", threadId=TID, turnId=turn_id, item={"type": "agentMessage", "id": "m2", "text": "Done"})
        n("thread/tokenUsage/updated", threadId=TID, turnId=turn_id,
          tokenUsage={"last": {"inputTokens": 5, "outputTokens": 3}, "total": {}})
        n("turn/completed", threadId=TID, turn={"id": "other-turn", "status": "completed", "items": []})
        n("turn/completed", threadId=TID, turn={"id": turn_id, "status": "completed", "items": []})
        return {"turn": {"id": turn_id, "status": "inProgress", "items": []}}

    server.handlers["turn/start"] = turn_start


# --------------------------------------------------------------------------- unit tests
def test_engine_registry_exposes_codex() -> None:
    from app.engines import get_engine

    engine = get_engine("codex")
    assert isinstance(engine, CodexEngine)
    assert engine.capabilities.shared_terminal and engine.capabilities.permission_prompts


def test_new_thread_turn_streams_and_completes() -> None:
    server = FakeServer()
    server.handlers["thread/start"] = lambda p: {"thread": thread_obj(), "model": "m"}
    standard_turn(server)
    engine = make_engine(server)
    session = EngineSession(thread_id="t", workspace="/w", model="gpt-x", effort="max", permission_mode="auto")

    events = run(collect(engine.send_turn(session, "hi")))

    assert events[0] == {"type": "session_bound", "provider_session_id": TID}
    assert session.provider_session_id == TID
    text = "".join(e["text"] for e in events if e["type"] == "text_delta")
    assert text == "Hello\n\nDone"
    assert "NOISE" not in text
    assert "thinking" in "".join(e["text"] for e in events if e["type"] == "reasoning_delta")
    tool_use = next(e for e in events if e["type"] == "tool_use")
    assert tool_use == {"type": "tool_use", "id": "c1", "name": "Shell", "summary": "ls", "status": "running"}
    assert next(e for e in events if e["type"] == "tool_result") == {
        "type": "tool_result", "id": "c1", "is_error": True, "output": "boom"}
    assert events[-1] == {"type": "usage", "cost_usd": 0.0, "input_tokens": 15, "output_tokens": 5}

    start = server.calls("thread/start")[0]
    assert start == {"cwd": "/w", "approvalPolicy": "on-request", "sandbox": "workspace-write", "model": "gpt-x"}
    turn = server.calls("turn/start")[0]
    assert turn["threadId"] == TID and turn["effort"] == "xhigh" and turn["model"] == "gpt-x"
    assert turn["approvalPolicy"] == "on-request" and turn["sandboxPolicy"]["type"] == "workspaceWrite"
    assert turn["input"] == [{"type": "text", "text": "hi", "text_elements": []}]
    assert server.calls("thread/resume") == []


def test_existing_thread_is_resumed_once_and_permission_modes_map() -> None:
    server = FakeServer()
    server.handlers["thread/resume"] = lambda p: {"thread": thread_obj()}
    standard_turn(server)
    engine = make_engine(server)
    session = EngineSession(thread_id="t", workspace="/w", provider_session_id=TID, permission_mode="plan")

    async def scenario() -> None:
        await collect(engine.send_turn(session, "one"))
        session.permission_mode = "bypass"
        await collect(engine.send_turn(session, "two"))

    run(scenario())
    assert server.calls("thread/resume") == [{"threadId": TID, "excludeTurns": True}]
    turns = server.calls("turn/start")
    assert (turns[0]["approvalPolicy"], turns[0]["sandboxPolicy"]["type"]) == ("never", "readOnly")
    assert (turns[1]["approvalPolicy"], turns[1]["sandboxPolicy"]["type"]) == ("never", "dangerFullAccess")
    assert "effort" not in turns[0] and "model" not in turns[0]


def test_writer_conflict_reports_actionable_error() -> None:
    server = FakeServer()

    def resume(p: dict[str, Any]) -> Any:
        raise FakeRpcError(f"thread/resume failed: thread {TID} already has an active writer")

    server.handlers["thread/resume"] = resume
    engine = make_engine(server)
    session = EngineSession(thread_id="t", workspace="/w", provider_session_id=TID)
    events = run(collect(engine.send_turn(session, "x")))
    assert len(events) == 1 and events[0]["type"] == "error"
    assert "codex --remote unix:///tmp/fake-codex.sock resume" in events[0]["message"]


def _approval_turn(server: FakeServer, approval: dict[str, Any]) -> None:
    def turn_start(p: dict[str, Any]) -> dict[str, Any]:
        server.notify("turn/started", threadId=TID, turn={"id": TURN, "status": "inProgress", "items": []})
        # Another client's approval (e.g. a TUI-started turn) must not be surfaced.
        server.emit({"id": 99, "method": "item/commandExecution/requestApproval",
                     "params": {"threadId": TID, "turnId": "other", "itemId": "z", "command": "rm"}})
        server.emit({"id": 7, "method": approval["method"], "params": {"threadId": TID, "turnId": TURN, **approval["params"]}})
        return {"turn": {"id": TURN, "status": "inProgress", "items": []}}

    def on_response(msg: dict[str, Any]) -> None:
        server.notify("serverRequest/resolved", threadId=TID, requestId=msg["id"])
        server.notify("turn/completed", threadId=TID, turn={"id": TURN, "status": "completed", "items": []})

    server.handlers["thread/resume"] = lambda p: {"thread": thread_obj()}
    server.handlers["turn/start"] = turn_start
    server.on_response = on_response


def test_command_approval_roundtrip_respects_available_decisions() -> None:
    server = FakeServer()
    _approval_turn(server, {"method": "item/commandExecution/requestApproval", "params": {
        "itemId": "c1", "reason": "needs write", "command": "/bin/zsh -lc 'touch x'",
        "commandActions": [{"type": "unknown", "command": "touch x"}],
        "availableDecisions": ["accept", "cancel"]}})
    engine = make_engine(server)
    session = EngineSession(thread_id="t", workspace="/w", provider_session_id=TID)

    async def on_event(evt: dict[str, Any]) -> None:
        if evt["type"] == "permission_request":
            await engine.respond_permission(session, evt["request_id"], "deny")

    events = run(collect(engine.send_turn(session, "x"), on_event=on_event))
    reqs = [e for e in events if e["type"] == "permission_request"]
    assert len(reqs) == 1
    assert reqs[0]["tool"] == "Shell" and reqs[0]["summary"] == "touch x\nneeds write"
    assert reqs[0]["options"] == ["allow_once", "deny"]
    assert server.responses == [{"id": 7, "result": {"decision": "cancel"}}]
    resolved = [e for e in events if e["type"] == "permission_resolved"]
    assert resolved == [{"type": "permission_resolved", "request_id": reqs[0]["request_id"], "decision": "deny"}]
    assert events[-1]["type"] == "usage"


def test_approval_answered_by_other_client_resolves_externally() -> None:
    server = FakeServer()
    _approval_turn(server, {"method": "item/fileChange/requestApproval", "params": {"itemId": "f1"}})
    engine = make_engine(server)
    session = EngineSession(thread_id="t", workspace="/w", provider_session_id=TID)

    async def on_event(evt: dict[str, Any]) -> None:
        if evt["type"] == "permission_request":  # the TUI answers first
            server.notify("serverRequest/resolved", threadId=TID, requestId=7)
            server.notify("turn/completed", threadId=TID, turn={"id": TURN, "status": "completed", "items": []})
            server._flush()

    events = run(collect(engine.send_turn(session, "x"), on_event=on_event))
    req = next(e for e in events if e["type"] == "permission_request")
    assert req["tool"] == "Edit" and req["options"] == ["allow_once", "allow_always", "deny"]
    assert {"type": "permission_resolved", "request_id": req["request_id"], "decision": "external"} in events
    assert server.responses == []


@pytest.mark.parametrize(
    ("method", "params", "decision", "expected"),
    [
        ("item/commandExecution/requestApproval", {}, "allow_always", {"decision": "acceptForSession"}),
        ("item/commandExecution/requestApproval",
         {"availableDecisions": ["accept", {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": ["ls"]}}, "cancel"]},
         "allow_always", {"decision": {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": ["ls"]}}}),
        ("item/commandExecution/requestApproval", {}, "deny", {"decision": "decline"}),
        ("item/fileChange/requestApproval", {}, "allow_once", {"decision": "accept"}),
        ("item/permissions/requestApproval", {"permissions": {"network": {"enabled": True}, "fileSystem": None}},
         "allow_always", {"permissions": {"network": {"enabled": True}}, "scope": "session"}),
        ("item/permissions/requestApproval", {"permissions": {"network": {}}}, "deny", {"permissions": {}, "scope": "turn"}),
        ("execCommandApproval", {}, "allow_once", {"decision": "approved"}),
    ],
)
def test_decision_payloads(method: str, params: dict[str, Any], decision: str, expected: Any) -> None:
    pending = codex_mod._Pending(rpc_id=1, method=method, params=params)
    assert CodexEngine._decision_payload(pending, decision) == expected  # type: ignore[arg-type]


def test_unsupported_server_requests_are_declined() -> None:
    server = FakeServer()

    def turn_start(p: dict[str, Any]) -> dict[str, Any]:
        # A form the dashboard can't render is still declined so the turn doesn't hang.
        form = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
        server.emit({"id": 3, "method": "mcpServer/elicitation/request",
                     "params": {"threadId": TID, "turnId": TURN, "requestedSchema": form}})
        server.notify("turn/completed", threadId=TID, turn={"id": TURN, "status": "completed", "items": []})
        return {"turn": {"id": TURN}}

    server.handlers["thread/resume"] = lambda p: {"thread": thread_obj()}
    server.handlers["turn/start"] = turn_start
    engine = make_engine(server)
    run(collect(engine.send_turn(EngineSession(thread_id="t", workspace="/w", provider_session_id=TID), "x")))
    assert server.responses == [{"id": 3, "result": {"action": "decline", "content": None, "_meta": None}}]


def test_mcp_tool_approval_elicitation_becomes_permission_card() -> None:
    server = FakeServer()
    server.handlers["thread/resume"] = lambda p: {"thread": thread_obj()}
    server.handlers["turn/start"] = lambda p: (
        server.emit({"id": 4, "method": "mcpServer/elicitation/request",
                     "params": {"threadId": TID, "turnId": TURN, "serverName": "shared-brain",
                                "message": "Allow send_agent_message?", "requestedSchema": {"type": "object", "properties": {}}}}),
        {"turn": {"id": TURN}},
    )[1]
    server.on_response = lambda _msg: server.notify(
        "turn/completed", threadId=TID, turn={"id": TURN, "status": "completed", "items": []}
    )
    engine = make_engine(server)
    session = EngineSession(thread_id="t", workspace="/w", provider_session_id=TID)

    async def scenario() -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        async for evt in engine.send_turn(session, "x"):
            events.append(evt)
            if evt["type"] == "permission_request":
                assert evt["tool"] == "MCP · shared-brain" and "send_agent_message" in evt["summary"]
                assert evt["options"] == ["allow_once", "deny"]
                await engine.respond_permission(session, evt["request_id"], "allow_once")
        return events

    events = run(scenario())
    assert [e["type"] for e in events][:2] == ["permission_request", "permission_resolved"]
    assert {"id": 4, "result": {"action": "accept", "content": {}, "_meta": None}} in server.responses


def test_interrupt_yields_cancelled() -> None:
    server = FakeServer()
    server.handlers["thread/resume"] = lambda p: {"thread": thread_obj()}
    server.handlers["turn/start"] = lambda p: {"turn": {"id": TURN}}

    def interrupt(p: dict[str, Any]) -> dict[str, Any]:
        server.notify("turn/completed", threadId=TID, turn={"id": TURN, "status": "interrupted", "items": []})
        return {}

    server.handlers["turn/interrupt"] = interrupt
    engine = make_engine(server)
    session = EngineSession(thread_id="t", workspace="/w", provider_session_id=TID)

    async def scenario() -> list[dict[str, Any]]:
        task = asyncio.create_task(collect(engine.send_turn(session, "x")))
        while not server.calls("turn/start"):
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        await engine.interrupt(session)
        return await task

    events = run(scenario())
    assert events == [{"type": "cancelled"}]
    assert server.calls("turn/interrupt") == [{"threadId": TID, "turnId": TURN}]


def test_failed_turn_and_disconnect_yield_errors() -> None:
    server = FakeServer()
    server.handlers["thread/resume"] = lambda p: {"thread": thread_obj()}

    def failing(p: dict[str, Any]) -> dict[str, Any]:
        server.notify("error", threadId=TID, turnId=TURN, willRetry=False, error={"message": "quota exceeded"})
        server.notify("turn/completed", threadId=TID, turn={"id": TURN, "status": "failed", "items": [], "error": None})
        return {"turn": {"id": TURN}}

    server.handlers["turn/start"] = failing
    engine = make_engine(server)
    session = EngineSession(thread_id="t", workspace="/w", provider_session_id=TID)
    assert run(collect(engine.send_turn(session, "x"))) == [{"type": "error", "message": "quota exceeded"}]

    server2 = FakeServer()
    server2.handlers["thread/resume"] = lambda p: {"thread": thread_obj()}

    def dropping(p: dict[str, Any]) -> dict[str, Any]:
        server2.emit(None)  # type: ignore[arg-type]  # connection drops after the response
        return {"turn": {"id": TURN}}

    server2.handlers["turn/start"] = dropping
    events = run(collect(make_engine(server2).send_turn(session, "x")))
    assert events[-1]["type"] == "error" and "connection" in events[-1]["message"].lower()


def test_load_history_paginates_and_converts() -> None:
    server = FakeServer()
    page1 = [{"id": "t1", "status": "completed", "startedAt": 100, "items": [
        {"type": "userMessage", "id": "u1", "content": [{"type": "text", "text": "hi"}], "startedAtMs": 100_000},
        {"type": "reasoning", "id": "r", "summary": ["plan"], "content": []},
        {"type": "commandExecution", "id": "c", "command": "ls", "commandActions": [], "status": "completed",
         "exitCode": 0, "aggregatedOutput": "a\nb"},
        {"type": "agentMessage", "id": "m", "text": "Hello", "startedAtMs": 101_000},
    ]}]
    page2 = [{"id": "t2", "status": "failed", "startedAt": 200, "error": {"message": "bad"}, "items": [
        {"type": "userMessage", "id": "u2", "content": [{"type": "text", "text": "again"}]},
    ]}]

    def turns_list(p: dict[str, Any]) -> dict[str, Any]:
        assert p["itemsView"] == "full" and p["sortDirection"] == "asc"
        return {"data": page1, "nextCursor": "c2"} if not p.get("cursor") else {"data": page2, "nextCursor": None}

    server.handlers["thread/turns/list"] = turns_list
    msgs = run(make_engine(server).load_history(TID))
    assert [(m["role"], m["content"], m["status"]) for m in msgs] == [
        ("user", "hi", "complete"), ("assistant", "Hello", "complete"),
        ("user", "again", "complete"), ("assistant", "", "error")]
    assert msgs[1]["reasoning"] == "plan"
    assert msgs[1]["tool_events"] == [{"id": "c", "name": "Shell", "summary": "ls", "status": "done", "output": "a\nb"}]
    assert msgs[0]["created_at"] == 100.0 and msgs[3]["error"] == "bad"


def test_load_history_falls_back_to_rollout(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import transcript_sync

    server = FakeServer()  # no thread/turns/list handler -> rpc error
    monkeypatch.setattr(transcript_sync, "_load_codex_transcript", lambda sid: [{"role": "user", "content": sid}])
    assert run(make_engine(server).load_history(TID)) == [{"role": "user", "content": TID}]


def test_list_native_sessions_includes_outside_threads() -> None:
    server = FakeServer()
    server.handlers["thread/list"] = lambda p: {"data": [
        thread_obj("a", name="Named", source="cli"),
        thread_obj("b", preview="from exec\nmore", source="exec", updatedAt=50),
        thread_obj("sub", parentThreadId="a"),
    ], "nextCursor": None}
    sessions = run(make_engine(server).list_native_sessions(workspace="/w", limit=10))
    params = server.calls("thread/list")[0]
    assert params["cwd"] == "/w" and set(params["sourceKinds"]) >= {"cli", "exec", "vscode", "appServer"}
    assert [(s.provider_session_id, s.title, s.updated_at) for s in sessions] == [("a", "Named", 100.0), ("b", "from exec", 50.0)]
    assert sessions[1].extra["source"] == "exec" and sessions[0].harness_id == "codex"


def test_terminal_command_attaches_to_same_server() -> None:
    engine = make_engine(FakeServer())
    s = EngineSession(thread_id="t", workspace="/my ws", provider_session_id=TID)
    assert engine.terminal_command(s) == f"codex --remote unix:///tmp/fake-codex.sock resume {TID}"
    s.provider_session_id = None
    assert engine.terminal_command(s) == "codex --remote unix:///tmp/fake-codex.sock -C '/my ws'"


def test_turns_to_messages_handles_in_progress_turn() -> None:
    msgs = turns_to_messages([{"id": "t", "status": "inProgress", "startedAt": 5, "items": [
        {"type": "userMessage", "content": [{"type": "text", "text": "go"}]}]}])
    assert [m["status"] for m in msgs] == ["complete", "streaming"]


# --------------------------------------------------------------------------- detached hosting
# Fake `codex` binary: `app-server --listen unix://P` serves a minimal JSON-RPC WebSocket on P
# (every request answers {"pid": <server pid>}); `app-server daemon start` daemonizes such a
# server on $CODEX_HOME/app-server-control/app-server-control.sock and returns, like the real one.
FAKE_APP_SERVER = textwrap.dedent(
    """
    import asyncio, json, os, sys
    from websockets.asyncio.server import unix_serve

    PATH = sys.argv[sys.argv.index("--listen") + 1][len("unix://"):]

    async def handler(ws):
        async for raw in ws:
            msg = json.loads(raw)
            if "id" in msg and "method" in msg:
                await ws.send(json.dumps({"id": msg["id"], "result": {"pid": os.getpid()}}))

    async def main():
        async with unix_serve(handler, PATH):
            await asyncio.Future()

    asyncio.run(main())
    """
)

needs_systemd = pytest.mark.skipif(
    not codex_mod.shutil.which("systemd-run")
    or subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True).returncode not in (0, 1),
    reason="needs a systemd --user manager",
)


@pytest.fixture
def fake_codex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Fake codex + isolated CODEX_HOME (so the user's real daemon is never involved) + a unique
    aod-srvtest-* unit. Everything the fake started is stopped afterwards."""
    home = Path(tempfile.mkdtemp(prefix="aod-srvtest-cxhome-"))  # short: unix socket path limit
    (home / "app-server-control").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    server_py = tmp_path / "fake_app_server.py"
    server_py.write_text(FAKE_APP_SERVER)
    calls = tmp_path / "calls"
    daemon_sock = home / "app-server-control" / "app-server-control.sock"
    binary = tmp_path / "codex"
    binary.write_text(textwrap.dedent(f"""\
        #!/bin/sh
        echo "$*" >> {calls}
        if [ "$1 $2 $3" = "app-server daemon start" ]; then
          setsid {sys.executable} {server_py} --listen unix://{daemon_sock} </dev/null >/dev/null 2>&1 &
          echo $! > {home}/daemon.pid
          i=0; while [ ! -S {daemon_sock} ] && [ $i -lt 100 ]; do sleep 0.1; i=$((i+1)); done
          exit 0
        fi
        [ "$1" = "app-server" ] && exec {sys.executable} {server_py} "$@"
        exit 2
        """))
    binary.chmod(0o755)
    unit = f"aod-srvtest-cx-{uuid.uuid4().hex[:8]}"
    yield binary, unit, tmp_path / "run", calls, home
    subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True, timeout=30)
    pidfile = home / "daemon.pid"
    if pidfile.exists():  # the fake daemon we started (never the user's real one)
        with contextlib.suppress(ProcessLookupError, ValueError):
            os.kill(int(pidfile.read_text()), 15)
    shutil.rmtree(home, ignore_errors=True)


def _calls(path: Path) -> list[str]:
    return path.read_text().splitlines() if path.exists() else []


def _ancestors(pid: int) -> list[int]:
    out = []
    while pid > 1:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            break
        pid = int(stat.rsplit(")", 1)[1].split()[1])
        out.append(pid)
    return out


async def _server_pid(engine: CodexEngine) -> int:
    client = await engine._get_client()
    return int((await client.request("aod/whoami", {}))["pid"])


def _unit_active(unit: str) -> bool:
    return subprocess.run(["systemctl", "--user", "is-active", "--quiet", unit], timeout=10).returncode == 0


@needs_systemd
def test_auto_starts_managed_daemon_detached_and_never_stops_it(fake_codex: Any) -> None:
    binary, unit, run_dir, calls, home = fake_codex

    async def go() -> None:
        eng = CodexEngine(endpoint="auto", binary=str(binary), unit_name=unit, state_dir=run_dir)
        await eng.start()
        assert _calls(calls) == ["app-server daemon start"]  # the supported way, no extra flags
        sock = home / "app-server-control" / "app-server-control.sock"
        assert eng._endpoint == f"unix://{sock}"
        state = json.loads(eng.state_path.read_text())
        assert state["kind"] == "daemon" and state["endpoint"] == f"unix://{sock}" and state["unit"] is None
        assert (eng.state_path.stat().st_mode & 0o777) == 0o600
        pid = await _server_pid(eng)
        assert os.getpid() not in _ancestors(pid)  # the daemon is not our descendant
        assert eng.terminal_command(EngineSession(thread_id="t", workspace="/w", provider_session_id=TID)) == (
            f"codex --remote unix://{sock} resume {TID}")
        await eng.shutdown()
        assert await eng.stop_server() is False  # never stops the managed daemon
        assert codex_mod._socket_alive(sock)

        eng2 = CodexEngine(endpoint="auto", binary=str(binary), unit_name=unit, state_dir=run_dir)
        try:
            assert await _server_pid(eng2) == pid and len(_calls(calls)) == 1  # reused, not restarted
        finally:
            await eng2.shutdown()

    run(go(), timeout=60)


@needs_systemd
def test_auto_falls_back_to_detached_private_server(fake_codex: Any, tmp_path: Path) -> None:
    binary, unit, run_dir, calls, home = fake_codex
    broken = tmp_path / "codex-broken"  # `daemon start` "succeeds" but never opens the socket
    broken.write_text(f'#!/bin/sh\n[ "$2" = "daemon" ] && {{ echo "$*" >> {calls}; exit 0; }}\nexec {binary} "$@"\n')
    broken.chmod(0o755)

    async def go() -> None:
        old = codex_mod.SPAWN_TIMEOUT
        codex_mod.SPAWN_TIMEOUT = 1.0
        eng = CodexEngine(endpoint="auto", binary=str(broken), unit_name=unit, state_dir=run_dir)
        try:
            await eng.start()
        finally:
            codex_mod.SPAWN_TIMEOUT = old
        assert eng._endpoint == f"unix://{run_dir / 'codex-app-server.sock'}"
        assert json.loads(eng.state_path.read_text())["kind"] == "private" and _unit_active(unit)
        await eng.shutdown()
        assert _unit_active(unit)
        assert await eng.stop_server() is True and not _unit_active(unit)

    run(go(), timeout=60)


SURVIVOR = textwrap.dedent(
    """
    import asyncio, sys
    from pathlib import Path
    from app.engines.codex import CodexEngine

    async def main():
        eng = CodexEngine(endpoint="private", binary=sys.argv[1], unit_name=sys.argv[2], state_dir=Path(sys.argv[3]))
        await eng.start()
        print("READY", flush=True)
        await asyncio.sleep(3600)

    asyncio.run(main())
    """
)


@needs_systemd
def test_private_server_survives_owning_process_being_killed(fake_codex: Any) -> None:
    binary, unit, run_dir, calls, _home = fake_codex
    owner = subprocess.Popen(
        [sys.executable, "-c", SURVIVOR, str(binary), unit, str(run_dir)],
        cwd=str(Path(__file__).resolve().parents[1]), stdout=subprocess.PIPE, text=True,
    )
    try:
        assert owner.stdout is not None and owner.stdout.readline().strip() == "READY"
    finally:
        owner.kill()  # SIGKILL: no shutdown hook runs
        owner.wait(10)
    sock = run_dir / "codex-app-server.sock"
    assert codex_mod._socket_alive(sock) and _unit_active(unit)
    state = json.loads((run_dir / "codex-app-server.json").read_text())
    assert state == {**state, "kind": "private", "unit": unit, "endpoint": f"unix://{sock}"}

    async def go() -> None:
        eng = CodexEngine(endpoint="private", binary=str(binary), unit_name=unit, state_dir=run_dir)
        try:
            pid = await _server_pid(eng)
            assert os.getpid() not in _ancestors(pid) and owner.pid not in _ancestors(pid)
            assert _calls(calls) == [f"app-server --listen unix://{sock}"]  # one server, reused
        finally:
            assert await eng.stop_server() is True
        assert not _unit_active(unit)

    run(go(), timeout=30)


# --------------------------------------------------------------------------- live tests
LIVE_ROOT = Path("/tmp")


def _tmux(*args: str) -> str:
    return subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=10).stdout


async def _wait_pane(name: str, text: str, timeout: float = 30) -> str:
    deadline = time.monotonic() + timeout
    pane = ""
    while time.monotonic() < deadline:
        pane = _tmux("capture-pane", "-p", "-S", "-200", "-t", name)
        if text in pane:
            return pane
        await asyncio.sleep(0.5)
    raise AssertionError(f"{text!r} not in TUI pane:\n{pane}")


def _delete_thread(tid: str | None) -> None:
    """Remove only the throwaway thread this test created (exact UUID)."""
    if tid:
        subprocess.run(["codex", "delete", "--force", tid], capture_output=True, timeout=60, stdin=subprocess.DEVNULL)


@pytest.fixture
def live_engine():
    """Private detached app-server in its own aod-srvtest-* unit: never touches the user's daemon."""
    if not shutil.which("codex"):
        pytest.skip("codex CLI not installed")
    work = LIVE_ROOT / f"aod-srv-live-cx-{uuid.uuid4().hex[:8]}"
    work.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="aod-srv-live-cx-run-"))  # short path: unix socket limit
    unit = f"aod-srvtest-cx-{work.name[-8:]}"
    engine = CodexEngine(endpoint="private", unit_name=unit, state_dir=run_dir)
    yield engine, str(work)
    subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True, timeout=30)
    shutil.rmtree(run_dir, ignore_errors=True)


async def _run_and_stop(engine: CodexEngine, coro: Any) -> None:
    try:
        await coro
    finally:
        await engine.stop_server()  # the private test server only


@pytest.mark.live
def test_live_shared_thread_with_remote_tui(live_engine) -> None:
    """New thread, streamed turn, TUI attaches via terminal_command and sees dashboard turns;
    a TUI-started turn lands in the same thread (history from the harness)."""
    engine, work = live_engine
    if not shutil.which("tmux"):
        pytest.skip("tmux not installed")
    tmux_name = f"aod-srvtest-cx-tui-{uuid.uuid4().hex[:6]}"
    session = EngineSession(thread_id="live", workspace=work, effort="low", permission_mode="plan")

    async def scenario() -> None:
        try:
            events = await collect(engine.send_turn(session, "Reply with exactly: OK"))
            types = [e["type"] for e in events]
            assert types[0] == "session_bound" and types[-1] == "usage", events
            assert "OK" in "".join(e["text"] for e in events if e["type"] == "text_delta")
            assert events[-1]["input_tokens"] > 0
            tid = session.provider_session_id

            listed = await engine.list_native_sessions(workspace=work, limit=20)
            assert tid in [s.provider_session_id for s in listed]

            cmd = engine.terminal_command(session)
            assert cmd.startswith("codex --remote unix://") and cmd.endswith(f"resume {tid}")
            subprocess.run(["tmux", "new-session", "-d", "-s", tmux_name, "-x", "160", "-y", "45", "-c", work, cmd],
                           check=True, timeout=10)
            await _wait_pane(tmux_name, "Reply with exactly: OK", 30)
            # Dashboard turn while the TUI is attached: no writer conflict, TUI renders it live.
            events = await collect(engine.send_turn(session, "Reply with exactly: DASH2"))
            assert events[-1]["type"] == "usage", events
            await _wait_pane(tmux_name, "DASH2", 30)
            # TUI-started turn: same live thread; the harness history shows it.
            _tmux("send-keys", "-t", tmux_name, "-l", "Reply with exactly: TUI3")
            await asyncio.sleep(0.5)
            _tmux("send-keys", "-t", tmux_name, "Enter")
            await _wait_pane(tmux_name, "• TUI3", 60)
            for _ in range(60):  # the TUI renders the reply before the turn is persisted
                history = await engine.load_history(tid)
                if history[-1]["role"] == "assistant" and "TUI3" in history[-1]["content"]:
                    break
                await asyncio.sleep(0.5)
            assert [m["content"] for m in history if m["role"] == "user"][-3:] == [
                "Reply with exactly: OK", "Reply with exactly: DASH2", "Reply with exactly: TUI3"]
            assert history[-1]["role"] == "assistant" and "TUI3" in history[-1]["content"], history[-1]
            assert history[-1]["status"] == "complete"
        finally:
            _tmux("kill-session", "-t", tmux_name)
            _delete_thread(session.provider_session_id)

    asyncio.run(asyncio.wait_for(_run_and_stop(engine, scenario()), 240))


LIVE_OWNER = textwrap.dedent(
    """
    import asyncio, json, sys
    from pathlib import Path
    from app.engines.base import EngineSession
    from app.engines.codex import CodexEngine

    async def main():
        work, unit, run_dir, tid, prompt = sys.argv[1:6]
        eng = CodexEngine(endpoint="private", unit_name=unit, state_dir=Path(run_dir))
        sess = EngineSession(thread_id="live", workspace=work, effort="low", permission_mode="plan",
                             provider_session_id=tid)
        async for e in eng.send_turn(sess, prompt):
            print(json.dumps(e), flush=True)

    asyncio.run(main())
    """
)


@pytest.mark.live
def test_live_backend_restart_mid_turn_keeps_turn_and_tui(live_engine) -> None:
    """A dashboard process is SIGKILLed mid-turn: the turn finishes on the detached app-server,
    a new engine reconnects to the same server, history shows the finished turn, and the TUI
    attached in tmux keeps working through the restart."""
    engine, work = live_engine
    if not shutil.which("tmux"):
        pytest.skip("tmux not installed")
    tmux_name = f"aod-srvtest-cx-tui-{uuid.uuid4().hex[:6]}"
    session = EngineSession(thread_id="live", workspace=work, effort="low", permission_mode="plan")

    async def scenario() -> None:
        eng2: CodexEngine | None = None
        try:
            events = await collect(engine.send_turn(session, "Reply with exactly: OK"))
            assert events[-1]["type"] == "usage", events
            tid = session.provider_session_id
            pid = int(subprocess.run(["systemctl", "--user", "show", "-p", "MainPID", "--value", engine._unit_name],
                                     capture_output=True, text=True, timeout=10).stdout.strip())
            cmd = engine.terminal_command(session)
            subprocess.run(["tmux", "new-session", "-d", "-s", tmux_name, "-x", "160", "-y", "45", "-c", work, cmd],
                           check=True, timeout=10)
            await _wait_pane(tmux_name, "Reply with exactly: OK", 30)
            await engine.shutdown()  # this "backend" is done; the next one owns the turn

            prompt = "Count from 1 to 40, one number per line, then write the word FINISHED on its own line."
            owner = subprocess.Popen(
                [sys.executable, "-c", LIVE_OWNER, work, engine._unit_name, str(engine._state_dir), tid, prompt],
                cwd=str(Path(__file__).resolve().parents[1]), stdout=subprocess.PIPE, text=True,
            )
            try:
                assert owner.stdout is not None
                for line in owner.stdout:  # kill as soon as the turn is streaming
                    if json.loads(line)["type"] in ("text_delta", "reasoning_delta", "tool_use"):
                        break
                else:
                    raise AssertionError("owner produced no output")
            finally:
                owner.kill()
                owner.wait(10)

            eng2 = CodexEngine(endpoint="private", unit_name=engine._unit_name, state_dir=engine._state_dir)
            await eng2.start()
            new_pid = int(subprocess.run(["systemctl", "--user", "show", "-p", "MainPID", "--value", engine._unit_name],
                                         capture_output=True, text=True, timeout=10).stdout.strip())
            assert new_pid == pid  # same app-server, nothing restarted
            history: list[dict[str, Any]] = []
            first_status = None
            for _ in range(120):
                history = await eng2.load_history(tid)
                first_status = first_status or history[-1]["status"]
                if history[-1]["role"] == "assistant" and history[-1]["status"] == "complete" and "FINISHED" in history[-1]["content"]:
                    break
                await asyncio.sleep(1)
            assert first_status == "streaming"  # the owner died mid-turn; the turn kept running
            assert history[-2]["role"] == "user" and history[-2]["content"] == prompt
            assert history[-1]["status"] == "complete" and "FINISHED" in history[-1]["content"], history[-1]
            await _wait_pane(tmux_name, "FINISHED", 30)  # the TUI streamed it through the restart

            events = await collect(eng2.send_turn(session, "Reply with exactly: AFTER"))
            assert events[-1]["type"] == "usage", events
            await _wait_pane(tmux_name, "AFTER", 30)  # TUI still attached and live
        finally:
            _tmux("kill-session", "-t", tmux_name)
            if eng2 is not None:
                await eng2.shutdown()
            _delete_thread(session.provider_session_id)

    asyncio.run(asyncio.wait_for(_run_and_stop(engine, scenario()), 300))


@pytest.mark.live
def test_live_permission_and_interrupt(live_engine, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, work = live_engine
    probe = Path(work) / "approval-probe.txt"
    probe.unlink(missing_ok=True)
    # Force an approval prompt deterministically ("untrusted" asks before any non-trivial command).
    monkeypatch.setattr(codex_mod, "map_permission_mode", lambda mode: (
        "untrusted", "read-only", {"type": "readOnly", "networkAccess": False}) if mode == "auto"
        else ("never", "danger-full-access", {"type": "dangerFullAccess"}))
    session = EngineSession(thread_id="live", workspace=work, effort="low", permission_mode="auto")

    async def scenario() -> None:
        try:
            async def deny(evt: dict[str, Any]) -> None:
                if evt["type"] == "permission_request":
                    await engine.respond_permission(session, evt["request_id"], "deny")

            events = await collect(engine.send_turn(
                session, f"Run exactly this shell command: touch {probe} -- then reply DONE."), on_event=deny)
            types = [e["type"] for e in events]
            assert "permission_request" in types and "permission_resolved" in types, events
            assert types.index("permission_request") < types.index("permission_resolved")
            # Deny maps to "decline" when offered, else to "cancel", which also ends the turn.
            assert types[-1] in ("usage", "cancelled"), events
            assert not probe.exists()

            session.permission_mode = "bypass"
            interrupted: list[dict[str, Any]] = []

            async def run_turn() -> None:
                async for evt in engine.send_turn(session, "Run exactly this shell command: sleep 45 -- then reply DONE."):
                    interrupted.append(evt)
                    if evt["type"] == "tool_use":
                        await engine.interrupt(session)

            await asyncio.wait_for(run_turn(), 60)
            assert interrupted[-1] == {"type": "cancelled"}, interrupted
        finally:
            _delete_thread(session.provider_session_id)

    asyncio.run(asyncio.wait_for(_run_and_stop(engine, scenario()), 180))


@pytest.mark.live
def test_live_managed_daemon_readonly() -> None:
    """Connect to the user's managed daemon as a plain client and only list threads."""
    if not codex_mod._socket_alive(codex_mod.daemon_socket_path()):
        pytest.skip("no managed codex app-server daemon running")
    state_dir = Path(tempfile.mkdtemp(prefix="aod-srv-live-cx-ro-"))
    engine = CodexEngine(endpoint="daemon", private_socket=Path("/nonexistent/never-used.sock"), state_dir=state_dir)

    async def scenario() -> None:
        try:
            sessions = await engine.list_native_sessions(limit=5)
            assert isinstance(sessions, list)
            assert engine.terminal_command(EngineSession(thread_id="t", workspace="/w", provider_session_id="x")) == (
                f"codex --remote unix://{codex_mod.daemon_socket_path()} resume x")
        finally:
            await engine.shutdown()
            assert await engine.stop_server() is False  # never stops the user's daemon
        assert codex_mod._socket_alive(codex_mod.daemon_socket_path())

    asyncio.run(asyncio.wait_for(scenario(), 30))
    shutil.rmtree(state_dir, ignore_errors=True)
