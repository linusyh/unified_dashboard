from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil
import time
from typing import Any

import psutil


_prev_net: tuple[float, int, int] | None = None

_IGNORED_FSTYPES = {
    "tmpfs",
    "devtmpfs",
    "squashfs",
    "overlay",
    "proc",
    "sysfs",
    "cgroup",
    "cgroup2",
    "autofs",
    "fuse.portal",
    "tracefs",
    "debugfs",
    "securityfs",
    "pstore",
    "efivarfs",
    "mqueue",
    "hugetlbfs",
    "ramfs",
}


def warmup_telemetry() -> None:
    """Prime psutil CPU percentage counters so the first snapshot has real numbers."""
    psutil.cpu_percent(interval=None)
    psutil.cpu_percent(interval=None, percpu=True)


async def _run_cmd(args: list[str], timeout: float = 2.0) -> tuple[int, str, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return (
            proc.returncode or 0,
            stdout.decode("utf-8", errors="replace").strip(),
            stderr.decode("utf-8", errors="replace").strip(),
        )
    except asyncio.TimeoutError:
        return 124, "", "Command timed out"
    except FileNotFoundError:
        return 127, "", f"Binary not found: {args[0]}"
    except Exception as exc:
        return 1, "", str(exc)


async def get_gpu_metrics() -> list[dict[str, Any]]:
    if not shutil.which("nvidia-smi"):
        return []
    code, out, _ = await _run_cmd(
        [
            "nvidia-smi",
            "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
            "--format=csv,noheader,nounits",
        ],
        timeout=1.5,
    )
    if code != 0 or not out:
        return []

    gpus: list[dict[str, Any]] = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 7:
            continue

        def _f(val: str) -> float | None:
            try:
                return float(val)
            except ValueError:
                return None

        mem_used = _f(parts[3]) or 0.0
        mem_total = _f(parts[4]) or 0.0
        gpus.append(
            {
                "index": int(parts[0]) if parts[0].isdigit() else len(gpus),
                "name": parts[1],
                "utilization_percent": _f(parts[2]),
                "memory_used_mb": mem_used,
                "memory_total_mb": mem_total,
                "memory_percent": round((mem_used / mem_total) * 100, 1) if mem_total > 0 else 0.0,
                "temperature_c": _f(parts[5]),
                "power_draw_w": _f(parts[6]),
            }
        )
    return gpus


def _collect_temperatures() -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    try:
        sensors = psutil.sensors_temperatures() or {}
    except Exception:
        return results

    for chip, entries in sensors.items():
        for entry in entries:
            if entry.current is None:
                continue
            results.append(
                {
                    "chip": chip,
                    "label": entry.label or chip,
                    "current_c": round(entry.current, 1),
                    "high_c": round(entry.high, 1) if entry.high else None,
                    "critical_c": round(entry.critical, 1) if entry.critical else None,
                }
            )
    return results[:12]


def _collect_disks() -> list[dict[str, Any]]:
    disks: list[dict[str, Any]] = []
    seen_devices: set[str] = set()
    for part in psutil.disk_partitions(all=False):
        if part.fstype in _IGNORED_FSTYPES or part.device.startswith("/dev/loop"):
            continue
        if part.device in seen_devices and part.mountpoint != "/":
            continue
        try:
            usage = psutil.disk_usage(part.mountpoint)
        except PermissionError:
            continue
        seen_devices.add(part.device)
        disks.append(
            {
                "device": part.device,
                "mountpoint": part.mountpoint,
                "fstype": part.fstype,
                "total_bytes": usage.total,
                "used_bytes": usage.used,
                "free_bytes": usage.free,
                "percent": round(usage.percent, 1),
            }
        )
    return disks


def _collect_top_processes(limit: int = 10) -> list[dict[str, Any]]:
    procs: list[dict[str, Any]] = []
    for p in psutil.process_iter(["pid", "name", "username", "cpu_percent", "memory_percent", "status"]):
        try:
            info = p.info
            procs.append(
                {
                    "pid": info["pid"],
                    "name": info["name"] or "unknown",
                    "username": info["username"] or "",
                    "cpu_percent": round(info["cpu_percent"] or 0.0, 1),
                    "memory_percent": round(info["memory_percent"] or 0.0, 1),
                    "status": info["status"] or "",
                }
            )
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    procs.sort(key=lambda item: (item["cpu_percent"], item["memory_percent"]), reverse=True)
    return procs[:limit]


async def get_system_snapshot() -> dict[str, Any]:
    global _prev_net

    now = time.time()
    boot_time = psutil.boot_time()
    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()
    cpu_freq = psutil.cpu_freq()
    net = psutil.net_io_counters()

    tx_bps = 0.0
    rx_bps = 0.0
    if _prev_net is not None:
        dt = max(now - _prev_net[0], 0.1)
        tx_bps = max(0.0, (net.bytes_sent - _prev_net[1]) / dt)
        rx_bps = max(0.0, (net.bytes_recv - _prev_net[2]) / dt)
    _prev_net = (now, net.bytes_sent, net.bytes_recv)

    try:
        load_avg = [round(x, 2) for x in os.getloadavg()]
    except OSError:
        load_avg = [0.0, 0.0, 0.0]

    gpus = await get_gpu_metrics()

    return {
        "timestamp": now,
        "host": {
            "hostname": platform.node(),
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "uptime_seconds": int(now - boot_time),
            "load_avg": load_avg,
        },
        "cpu": {
            "percent": round(psutil.cpu_percent(interval=None), 1),
            "per_core": [round(x, 1) for x in psutil.cpu_percent(interval=None, percpu=True)],
            "logical_cores": psutil.cpu_count(logical=True) or 0,
            "physical_cores": psutil.cpu_count(logical=False) or 0,
            "freq_mhz": round(cpu_freq.current, 0) if cpu_freq else None,
        },
        "memory": {
            "total_bytes": mem.total,
            "used_bytes": mem.used,
            "available_bytes": mem.available,
            "percent": round(mem.percent, 1),
        },
        "swap": {
            "total_bytes": swap.total,
            "used_bytes": swap.used,
            "percent": round(swap.percent, 1),
        },
        "network": {
            "bytes_sent": net.bytes_sent,
            "bytes_recv": net.bytes_recv,
            "tx_bytes_per_sec": round(tx_bps, 1),
            "rx_bytes_per_sec": round(rx_bps, 1),
        },
        "disks": _collect_disks(),
        "temperatures": _collect_temperatures(),
        "gpus": gpus,
        "top_processes": _collect_top_processes(10),
    }


async def get_tailscale_status() -> dict[str, Any]:
    binary = shutil.which("tailscale")
    if not binary:
        return {
            "installed": False,
            "running": False,
            "backend_state": "NotInstalled",
            "hostname": None,
            "dns_name": None,
            "tailscale_ips": [],
            "serve_status": None,
            "hint": "Install Tailscale to publish this dashboard privately over your tailnet.",
        }

    code, out, err = await _run_cmd([binary, "status", "--json"], timeout=2.0)
    if code != 0 or not out:
        return {
            "installed": True,
            "running": False,
            "backend_state": "Stopped",
            "hostname": None,
            "dns_name": None,
            "tailscale_ips": [],
            "serve_status": None,
            "hint": err or "Start tailscaled with: sudo systemctl enable --now tailscaled",
        }

    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return {
            "installed": True,
            "running": False,
            "backend_state": "Error",
            "hostname": None,
            "dns_name": None,
            "tailscale_ips": [],
            "serve_status": None,
            "hint": "Could not parse tailscale status JSON.",
        }

    self_node = data.get("Self") or {}
    serve_code, serve_out, _ = await _run_cmd([binary, "serve", "status"], timeout=2.0)

    return {
        "installed": True,
        "running": data.get("BackendState") == "Running",
        "backend_state": data.get("BackendState", "Unknown"),
        "hostname": self_node.get("HostName"),
        "dns_name": (self_node.get("DNSName") or "").rstrip(".") or None,
        "tailscale_ips": self_node.get("TailscaleIPs") or [],
        "serve_status": serve_out if serve_code == 0 and serve_out else None,
        "hint": "Run `tailscale serve --bg http://127.0.0.1:8420` to publish over HTTPS.",
    }
