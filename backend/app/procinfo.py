"""Read-only process inspection that works on Linux (/proc) and macOS (psutil, ps, lsof).

Nothing here signals a process. "Start" values are opaque integers that only identify one
incarnation of a pid on this host (clock ticks on Linux, microseconds elsewhere)."""

from __future__ import annotations

import fcntl
import os
import re
import struct
import subprocess
import sys
import time
from calendar import timegm
from pathlib import Path

import psutil

_INTERPRETER_RE = re.compile(r"^(sh|bash|zsh|dash|env|node|bun|python[\d.]*)$", re.IGNORECASE)
HAS_PROC = sys.platform.startswith("linux")


def argv(pid: int) -> list[str]:
    if HAS_PROC:
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return []
        return [p.decode("utf-8", errors="replace") for p in raw.split(b"\0") if p]
    try:
        return [a for a in psutil.Process(pid).cmdline() if a]
    except (psutil.Error, OSError, ValueError):
        return []


def _proc_stat_fields(pid: int) -> list[str] | None:
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
        return text[text.rindex(")") + 2 :].split()
    except (OSError, ValueError):
        return None


def stat(pid: int) -> tuple[str, int, int] | None:
    """(state, ppid, start); state is "Z" for a zombie."""
    if HAS_PROC:
        f = _proc_stat_fields(pid)
        try:
            return (f[0], int(f[1]), int(f[19])) if f else None
        except (ValueError, IndexError):
            return None
    try:
        p = psutil.Process(pid)
        state = "Z" if p.status() == psutil.STATUS_ZOMBIE else "R"
        return state, p.ppid(), int(p.create_time() * 1_000_000)
    except (psutil.Error, OSError, ValueError):
        return None


def alive(pid: int | None) -> bool:
    """Running, i.e. it exists and is not a zombie."""
    if not pid:
        return False
    st = stat(pid)
    return st is not None and st[0] not in ("Z", "X")


def start_epoch(pid: int) -> float | None:
    st = stat(pid)
    if st is None:
        return None
    if not HAS_PROC:
        return st[2] / 1_000_000
    boot = 0.0
    try:
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                boot = float(line.split()[1])
                break
    except OSError:
        pass
    return boot + st[2] / os.sysconf("SC_CLK_TCK")


def start_matches(pid: int, recorded: str) -> bool:
    """Whether `recorded` (Claude's registry `procStart`) is this incarnation of `pid`. Claude
    writes clock ticks on Linux and a ctime string on macOS; an unknown format never rules a
    live process out."""
    st = stat(pid)
    if st is None:
        return False
    if recorded.isdigit():
        return int(recorded) == st[2]
    if HAS_PROC or not recorded:
        return True
    try:
        parsed = time.strptime(recorded, "%a %b %d %H:%M:%S %Y")
    except ValueError:
        return True
    started = st[2] / 1_000_000
    return any(abs(started - t) <= 2 for t in (timegm(parsed), time.mktime(parsed)))


def all_pids() -> list[int]:
    if HAS_PROC:
        return [int(e.name) for e in Path("/proc").iterdir() if e.name.isdigit()]
    return psutil.pids()


def comm(pid: int) -> str:
    if HAS_PROC:
        try:
            return Path(f"/proc/{pid}/comm").read_text().strip()
        except OSError:
            return ""
    try:
        name = psutil.Process(pid).name()
    except (psutil.Error, OSError, ValueError):
        return ""
    # macOS names a script's process after its interpreter; Linux after the script file.
    args = argv(pid)
    if len(args) > 1 and not args[1].startswith("-") and _INTERPRETER_RE.match(name):
        return os.path.basename(args[1])
    return name


def memory(pid: int) -> tuple[int, int] | None:
    """(resident, swapped) bytes where there is no /proc (swap is not reported per process)."""
    try:
        p = psutil.Process(pid)
        try:
            return p.memory_full_info().uss, 0
        except psutil.AccessDenied:
            return p.memory_info().rss, 0
    except (psutil.Error, OSError, ValueError):
        return None


def cwd(pid: int) -> str | None:
    try:
        return os.readlink(f"/proc/{pid}/cwd") if HAS_PROC else psutil.Process(pid).cwd()
    except (psutil.Error, OSError, ValueError):
        return None


def tty(pid: int) -> str | None:
    """Terminal device of the process."""
    if not HAS_PROC:
        try:
            return psutil.Process(pid).terminal()
        except (psutil.Error, OSError, ValueError):
            return None
    for fd in (0, 1, 2):
        try:
            target = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            continue
        if target.startswith("/dev/pts/") or target.startswith("/dev/tty"):
            return target
    return None


def open_paths(pid: int) -> list[str]:
    """Paths of the regular files a process has open (best effort)."""
    out: list[str] = []
    if HAS_PROC:
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            return out
        for fd in fds:
            try:
                out.append(os.readlink(f"/proc/{pid}/fd/{fd}"))
            except OSError:
                continue
        return out
    try:
        return [f.path for f in psutil.Process(pid).open_files()]
    except (psutil.Error, OSError, ValueError):
        return out


def foreground_pgid(pid: int) -> int | None:
    """Foreground process group of the process's controlling terminal (tpgid)."""
    try:
        if HAS_PROC:
            f = _proc_stat_fields(pid)
            pgid = int(f[5]) if f else 0
        else:
            res = subprocess.run(
                ["/bin/ps", "-o", "tpgid=", "-p", str(pid)], capture_output=True, text=True, timeout=2
            )
            pgid = int(res.stdout.strip() or 0)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None
    return pgid if pgid > 0 else None


def flock_holders(path: Path) -> set[int]:
    """PIDs holding a lock on `path`. Never takes the lock itself.

    macOS does not say who owns a flock, so there this asks the kernel whether the file is
    locked at all and, if it is, reports every process that has it open (may over-report)."""
    if HAS_PROC:
        return _proc_locks_holders(path)
    holders: set[int] = set()
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return holders
    try:
        # struct flock (Darwin): off_t l_start, l_len; pid_t l_pid; short l_type, l_whence
        query = struct.pack("qqihh", 0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET)
        l_type = struct.unpack("qqihh", fcntl.fcntl(fd, fcntl.F_GETLK, query))[3]
    except OSError:
        return holders
    finally:
        os.close(fd)
    if l_type == fcntl.F_UNLCK:
        return holders
    try:
        res = subprocess.run(
            ["/usr/sbin/lsof", "-nP", "-t", "--", str(path)], capture_output=True, text=True, timeout=5
        )
    except (OSError, subprocess.SubprocessError):
        return holders
    return {int(x) for x in res.stdout.split() if x.isdigit()}


def _proc_locks_holders(path: Path) -> set[int]:
    holders: set[int] = set()
    try:
        st = path.stat()
        text = Path("/proc/locks").read_text()
    except OSError:
        return holders
    major, minor = os.major(st.st_dev), os.minor(st.st_dev)
    for line in text.splitlines():
        parts = line.split()
        # "1: FLOCK  ADVISORY  WRITE 204256 00:20:2812539 0 EOF" (blocked waiters have "->")
        if "->" in parts:
            continue
        try:
            pid = int(parts[4])
            dmaj, dmin, lino = parts[5].split(":")
            same = int(lino) == st.st_ino and int(dmaj, 16) == major and int(dmin, 16) == minor
        except (IndexError, ValueError):
            continue
        if same:
            holders.add(pid)
    return holders
