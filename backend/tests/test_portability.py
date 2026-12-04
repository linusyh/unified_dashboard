"""procinfo works on the host OS; detached hosting (the macOS stand-in for systemd units)."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app import detached, procinfo


def test_procinfo_basics() -> None:
    proc = subprocess.Popen(["sleep", "30"])
    try:
        time.sleep(0.1)
        assert procinfo.argv(proc.pid) == ["sleep", "30"]
        state, ppid, start = procinfo.stat(proc.pid)
        assert state != "Z" and ppid == os.getpid()
        assert procinfo.alive(proc.pid) and proc.pid in procinfo.all_pids()
        assert procinfo.start_matches(proc.pid, str(start))
        assert not procinfo.start_matches(proc.pid, str(start + 1))
        assert abs(procinfo.start_epoch(proc.pid) - time.time()) < 5
        assert Path(procinfo.cwd(proc.pid)).samefile(os.getcwd())
        assert procinfo.comm(proc.pid) == "sleep"
        proc.kill()
        time.sleep(0.2)
        assert not procinfo.alive(proc.pid)  # zombie until reaped
    finally:
        proc.kill()
        proc.wait()
    assert procinfo.stat(proc.pid) is None and procinfo.argv(proc.pid) == []


def test_open_paths(tmp_path: Path) -> None:
    f = tmp_path / "x.db"
    with f.open("w"):
        assert os.path.realpath(f) in procinfo.open_paths(os.getpid())


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS registry format")
def test_start_matches_ctime() -> None:
    pid = os.getpid()
    started = procinfo.start_epoch(pid)
    fmt = "%a %b %d %H:%M:%S %Y"
    assert procinfo.start_matches(pid, time.strftime(fmt, time.gmtime(started)))
    assert not procinfo.start_matches(pid, time.strftime(fmt, time.gmtime(started - 3600 * 30)))
    assert procinfo.start_matches(pid, "some future format")


@pytest.mark.skipif(sys.platform != "darwin", reason="case-insensitive filesystem")
@pytest.mark.parametrize(
    "rel", [".ssh/config", ".SSH/config", "Library/Keychains/x", "library/KEYCHAINS/x", ".Claude.json", "a/ID_RSA", "x.PEM"]
)
def test_file_policy_blocks_macos_secrets(rel: str) -> None:
    from app.services import file_policy

    assert file_policy.blocked_reason(file_policy.home() / rel)


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(detached.settings, "data_dir", tmp_path)
    return tmp_path


def test_detached_unit_lifecycle(data_dir: Path) -> None:
    log = data_dir / "unit.log"
    env = {**os.environ, "AOD_X": "from-env"}
    detached.start("u1", ["/bin/sh", "-c", 'echo "$AOD_X"; exec sleep 60'], env, str(data_dir), log)
    pid = detached.main_pid("u1")
    try:
        assert pid and procinfo.stat(pid)[1] != os.getpid()  # not our child
        assert os.getpgid(pid) == pid and os.getsid(pid) == pid
        with pytest.raises(RuntimeError, match="already running"):
            detached.start("u1", ["sleep", "1"], env, str(data_dir), log)
        deadline = time.time() + 5
        while log.read_text() != "from-env\n" and time.time() < deadline:
            time.sleep(0.05)
        assert log.read_text() == "from-env\n"
        asyncio.run(detached.stop("u1"))
        assert detached.main_pid("u1") is None and not procinfo.alive(pid)
        asyncio.run(detached.stop("u1"))  # already stopped: no-op
    finally:
        if pid and procinfo.alive(pid):
            os.kill(pid, signal.SIGKILL)


def test_detached_never_signals_a_reused_pid(data_dir: Path) -> None:
    other = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        path = detached._path("u2")
        path.parent.mkdir(parents=True)
        path.write_text(f'{{"pid": {other.pid}, "start": 1}}')
        assert detached.main_pid("u2") is None
        asyncio.run(detached.stop("u2"))
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()
