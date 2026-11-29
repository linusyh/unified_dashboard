"""tmux session-list parsing: last-use timestamps (no real tmux server involved)."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app
from app.services import tmux_pty


def test_format_requests_activity_and_last_attached():
    assert "#{session_activity}" in tmux_pty.TMUX_SESSION_FORMAT
    assert "#{session_last_attached}" in tmux_pty.TMUX_SESSION_FORMAT


def test_parse_tmux_sessions_last_used():
    out = "\n".join(
        [
            # output activity newer than the last attach
            "claude-a\t1\t0\t1000\tclaude\t/home/x\t1500\t1200",
            # attached more recently than the last output
            "shell-b\t2\t1\t2000\tzsh\t/tmp\t2100\t2300",
            # never attached: tmux prints an empty last_attached
            "codex-c\t1\t0\t1800\tcodex\t/srv\t1900\t",
            # old 6-field output (e.g. older tmux / format) still parses
            "legacy\t1\t0\t500\tbash\t/",
            "garbage line",
        ]
    )
    sessions = tmux_pty.parse_tmux_sessions(out)
    by_name = {s["name"]: s for s in sessions}
    assert [s["name"] for s in sessions] == ["shell-b", "codex-c", "claude-a", "legacy"]  # by created desc

    assert by_name["claude-a"] == {
        "name": "claude-a",
        "windows": 1,
        "attached": False,
        "created": 1000,
        "current_command": "claude",
        "current_path": "/home/x",
        "activity": 1500,
        "last_attached": 1200,
        "last_used": 1500,
        "session_id": None,
        "aod_harness": None,
        "aod_thread": None,
        "pane_pid": None,
    }
    assert by_name["shell-b"]["last_used"] == 2300
    assert by_name["shell-b"]["attached"] is True
    assert by_name["codex-c"]["last_attached"] == 0
    assert by_name["codex-c"]["last_used"] == 1900
    assert by_name["legacy"]["activity"] == 0 and by_name["legacy"]["last_used"] == 0


def test_sessions_api_exposes_last_used(monkeypatch):
    calls: list[list[str]] = []

    async def fake_run_tmux(args, timeout=5.0, capture_output=True):
        calls.append(args)
        assert args[0] == "list-sessions"  # nothing else may reach tmux here
        return 0, "opencode-z\t1\t0\t10\topencode\t/w\t40\t55", ""

    monkeypatch.setattr(tmux_pty, "_run_tmux", fake_run_tmux)
    res = TestClient(app).get("/api/terminal/sessions")
    assert res.status_code == 200
    [s] = res.json()["sessions"]
    assert (s["activity"], s["last_attached"], s["last_used"]) == (40, 55, 55)
    assert calls and calls[0][2] == tmux_pty.TMUX_SESSION_FORMAT


# ----- rename-proof identity -----------------------------------------------------------------
import asyncio  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402
import tempfile  # noqa: E402
import uuid  # noqa: E402

import pytest  # noqa: E402

from app.routers import chat as chat_router  # noqa: E402
from app.services.chat_store import chat_store  # noqa: E402


def _line(name, cmd="zsh", sid="$1", harness="", thread="", pane_pid=4242, created=100):
    return f"{name}\t1\t0\t{created}\t{cmd}\t/w\t50\t60\t{sid}\t{harness}\t{thread}\t{pane_pid}"


class FakeTmux:
    """Records every tmux call; answers list-sessions / has-session from a fixed table."""

    def __init__(self, lines=(), existing=()):
        self.lines = list(lines)
        self.existing = set(existing)
        self.calls: list[list[str]] = []

    async def __call__(self, args, timeout=5.0, capture_output=True):
        self.calls.append(list(args))
        if args[0] == "list-sessions":
            return 0, "\n".join(self.lines), ""
        if args[0] == "has-session":
            return (0 if args[2] in self.existing else 1), "", ""
        if args[0] in ("new-session", "set-option", "send-keys"):
            return 0, "", ""
        return 1, "", "refused by test"


def test_format_requests_identity_fields():
    for field in ("#{session_id}", "#{@aod_harness}", "#{@aod_thread}", "#{pane_pid}"):
        assert field in tmux_pty.TMUX_SESSION_FORMAT


def test_parse_identity_fields():
    [s] = tmux_pty.parse_tmux_sessions(_line("Workhorse", sid="$7", harness="claude", thread="abc123"))
    assert (s["session_id"], s["aod_harness"], s["aod_thread"], s["pane_pid"]) == ("$7", "claude", "abc123", 4242)
    # unknown harness tag values are ignored; empty fields become None
    [s] = tmux_pty.parse_tmux_sessions(_line("x", harness="evil", sid="", pane_pid=""))
    assert (s["aod_harness"], s["session_id"], s["pane_pid"], s["aod_thread"]) == (None, None, None, None)


@pytest.mark.parametrize(
    ("argv", "harness"),
    [
        (["claude", "--resume", "s1"], "claude"),
        (["/home/u/.local/bin/claude"], "claude"),
        (["node", "/usr/lib/node_modules/@anthropic-ai/claude-code/cli.js"], "claude"),
        (["node", "/usr/lib/node_modules/@openai/codex/bin/codex.js", "resume", "x"], "codex"),
        (["bun", "/home/u/.bun/install/global/node_modules/opencode-ai/bin/opencode"], "opencode"),
        (["agy", "--resume=abc"], "antigravity"),
        (["hermes", "chat", "--cli"], "hermes"),
        (["/home/u/.hermes/tools/python-3.14/bin/python3", "-I", "-c",
          "import sys; sys.path.insert(0, '/home/u/.hermes/hermes-agent')", "chat", "--cli"], "hermes"),
        (["/usr/bin/python3", "-m", "hermes_cli.main", "--profile", "default", "gateway", "run"], None),
        (["nvim", "claude.md"], None),
        (["node", "server.js"], None),
        ([], None),
    ],
)
def test_harness_from_argv(argv, harness):
    assert tmux_pty.harness_from_argv(argv) == harness


@pytest.mark.parametrize(
    ("harness", "argv", "sid"),
    [
        ("claude", ["claude", "--permission-mode", "auto", "--resume", "c-1"], "c-1"),
        ("claude", ["claude", "--resume=c-2"], "c-2"),
        ("claude", ["claude"], None),
        ("codex", ["codex", "--remote", "unix:///s", "resume", "019a"], "019a"),
        ("codex", ["codex", "resume", "--last"], None),
        ("opencode", ["opencode", "attach", "http://x", "--session", "ses_1"], "ses_1"),
        ("opencode", ["opencode", "-s", "ses_2"], "ses_2"),
        ("antigravity", ["agy", "--model=m", "--resume=g-1"], "g-1"),
        ("hermes", ["python3", "-I", "-c", "boot", "chat", "--cli", "--resume", "local-ab12"], "local-ab12"),
        ("hermes", ["hermes", "chat", "--cli"], None),
    ],
)
def test_session_id_from_argv(harness, argv, sid):
    assert tmux_pty.session_id_from_argv(harness, argv) == sid


def _resolve(line, processes=None, registry=None):
    [s] = tmux_pty.parse_tmux_sessions(line)
    return tmux_pty.resolve_session_identity(s, registry or {}, processes=processes)


def test_resolution_tag_wins_over_process_and_name():
    s = _resolve(_line("codex-renamed", cmd="zsh", harness="opencode", thread="t1"))
    assert (s["harness"], s["thread_id"]) == ("opencode", "t1")


def test_resolution_renamed_session_by_running_process():
    # Renamed, untagged Claude session: pane shows the node wrapper, the registry has the pid.
    procs = [(900, ["node", "/opt/@anthropic-ai/claude-code/cli.js"]), (901, ["rg", "foo"])]
    s = _resolve(_line("Workhorse", cmd="node"), processes=procs, registry={900: "claude-sid-1"})
    assert (s["harness"], s["provider_session_id"], s["thread_id"]) == ("claude", "claude-sid-1", None)
    # Claude may show its version as the process title; the session id comes from argv.
    s = _resolve(_line("Workhorse", cmd="2.1.3"), processes=[(5, ["claude", "--resume", "c-9"])])
    assert (s["harness"], s["provider_session_id"]) == ("claude", "c-9")


def test_resolution_codex_command_line_and_name_fallback():
    s = _resolve(_line("mine", cmd="codex"), processes=[(7, ["codex", "resume", "019b"])])
    assert (s["harness"], s["provider_session_id"]) == ("codex", "019b")
    # idle shell: nothing running, only the name prefix is left
    s = _resolve(_line("agy-1234", cmd="zsh"), processes=[])
    assert (s["harness"], s["provider_session_id"]) == ("antigravity", None)
    s = _resolve(_line("Workhorse", cmd="zsh"), processes=[])
    assert s["harness"] is None


def test_api_fills_thread_from_provider_session(monkeypatch):
    sid = f"sid-{uuid.uuid4().hex[:8]}"
    thread = chat_store.create_thread("claude", title="t", provider_session_id=sid)
    fake = FakeTmux(
        [
            _line("Workhorse", cmd="claude", sid="$3"),
            _line("Tagged", cmd="zsh", sid="$4", harness="codex", thread="tagged-thread"),
            _line("Lonely", cmd="claude", sid="$5", pane_pid=77),
        ]
    )
    monkeypatch.setattr(tmux_pty, "_run_tmux", fake)
    procs = {4242: [(1, ["claude", "--resume", sid])], 77: [(2, ["claude"])]}
    monkeypatch.setattr(tmux_pty, "pane_foreground_processes", lambda pid: procs[pid])
    monkeypatch.setattr(tmux_pty, "claude_session_registry", lambda: {})
    res = TestClient(app).get("/api/terminal/sessions")
    by = {s["name"]: s for s in res.json()["sessions"]}
    assert by["Workhorse"]["harness"] == "claude"
    assert by["Workhorse"]["thread_id"] == thread["id"]
    assert by["Workhorse"]["session_id"] == "$3"
    assert (by["Tagged"]["harness"], by["Tagged"]["thread_id"]) == ("codex", "tagged-thread")
    assert (by["Lonely"]["harness"], by["Lonely"]["thread_id"], by["Lonely"]["provider_session_id"]) == ("claude", None, None)
    assert all(c[0] == "list-sessions" for c in fake.calls)  # read-only


def test_ensure_tags_only_new_sessions(monkeypatch):
    fake = FakeTmux(existing={"aod-old"})
    monkeypatch.setattr(tmux_pty, "_run_tmux", fake)
    asyncio.run(tmux_pty.ensure_tmux_session("aod-new", harness="claude", thread_id="th1"))
    sets = [c for c in fake.calls if c[0] == "set-option" and c[3].startswith("@aod")]
    assert sets == [
        ["set-option", "-t", "aod-new", "@aod_harness", "claude"],
        ["set-option", "-t", "aod-new", "@aod_thread", "th1"],
    ]
    fake.calls.clear()
    asyncio.run(tmux_pty.ensure_tmux_session("aod-old", harness="codex", thread_id="th2"))
    assert not [c for c in fake.calls if c[0] in ("set-option", "new-session")]  # never re-tag
    with pytest.raises(ValueError):
        asyncio.run(tmux_pty.ensure_tmux_session("aod-x", harness="bogus"))


def test_thread_session_lookup_prefers_tag(monkeypatch):
    fake = FakeTmux(
        [
            _line("claude-th123456", sid="$1"),  # stale default-named session
            _line("Workhorse", sid="$2", harness="claude", thread="th123456xyz"),
        ]
    )
    monkeypatch.setattr(tmux_pty, "_run_tmux", fake)
    thread = {"id": "th123456xyz", "harness_id": "claude"}
    assert asyncio.run(chat_router._thread_tmux_session_name(thread)) == "Workhorse"
    assert asyncio.run(tmux_pty.resolve_thread_tmux_name("other-thread", "claude-other")) == "claude-other"
    fake.lines = [_line("claude-th123456", sid="$1")]
    assert asyncio.run(chat_router._thread_tmux_session_name(thread)) == "claude-th123456"
    fake.lines = []
    assert asyncio.run(chat_router._thread_tmux_session_name(thread)) is None


def test_release_follows_renamed_session(monkeypatch):
    fake = FakeTmux([_line("Workhorse", cmd="zsh", harness="claude", thread="th9")])
    monkeypatch.setattr(tmux_pty, "_run_tmux", fake)
    seen = []

    async def fake_busy(name):
        seen.append(name)
        return False

    monkeypatch.setattr(tmux_pty, "_pane_busy", fake_busy)
    assert asyncio.run(tmux_pty.release_interactive_cli_in_tmux("claude-th9", "claude", thread_id="th9")) is False
    assert seen == ["Workhorse"]


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")
def test_tags_survive_rename_on_private_tmux_server(monkeypatch):
    """Real tmux, but on a private server (own TMUX_TMPDIR socket dir); the user's is untouched."""
    sock_dir = tempfile.mkdtemp(prefix="aodtmx")
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("TMUX_TMPDIR", sock_dir)
    name, renamed = f"aod-id-{uuid.uuid4().hex[:6]}", f"aod-renamed-{uuid.uuid4().hex[:6]}"

    async def scenario():
        await tmux_pty.ensure_tmux_session(name, harness="codex", thread_id="thread42")
        await tmux_pty.rename_tmux_session(name, renamed)
        sessions = [s for s in await tmux_pty.describe_tmux_sessions() if s["name"].startswith("aod-")]
        found = await tmux_pty.find_thread_tmux_session("thread42", "codex-thread42")
        return sessions, found

    try:
        sessions, found = asyncio.run(scenario())
        [s] = sessions
        assert (s["name"], s["aod_harness"], s["harness"], s["thread_id"]) == (renamed, "codex", "codex", "thread42")
        assert s["session_id"].startswith("$")
        assert found is not None and found["name"] == renamed
    finally:
        for n in (name, renamed):
            asyncio.run(tmux_pty._run_tmux(["kill-session", "-t", f"={n}"]))
        assert os.environ["TMUX_TMPDIR"] == sock_dir
        shutil.rmtree(sock_dir, ignore_errors=True)
