from __future__ import annotations

import asyncio
import json
import os
import platform
import plistlib
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import psutil


IS_MAC = platform.system() == "Darwin"

_prev_net: tuple[float, int, int] | None = None
_pci_name_cache: dict[str, str] = {}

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


_MAC_TAILSCALE = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"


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


def _read_sysfs_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _read_sysfs_float(path: Path) -> float | None:
    raw = _read_sysfs_text(path)
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _resolve_amd_gpu_name(device_dir: Path, vram_total_mb: float) -> str:
    product = _read_sysfs_text(device_dir / "product_name")
    if product:
        return product

    slot = ""
    uevent = _read_sysfs_text(device_dir / "uevent") or ""
    for line in uevent.splitlines():
        if line.startswith("PCI_SLOT_NAME="):
            slot = line.split("=", 1)[1].strip()
            break

    cache_key = f"{slot}:{int(vram_total_mb)}"
    if cache_key in _pci_name_cache:
        return _pci_name_cache[cache_key]

    name = f"AMD GPU ({slot or device_dir.parent.name})"
    lspci_bin = shutil.which("lspci")
    if lspci_bin and slot:
        try:
            res = subprocess.run(
                [lspci_bin, "-s", slot],
                capture_output=True,
                text=True,
                timeout=1.5,
                close_fds=True,
            )
            if res.returncode == 0 and res.stdout.strip():
                line = res.stdout.strip().splitlines()[0]
                # Prefer bracketed marketing name(s) like [Radeon RX 7900 XT/7900 XTX/...] or [Radeon 610M]
                brackets = re.findall(r"\[([^\]]+)\]", line)
                # Skip the vendor bracket "[AMD/ATI]"
                model_brackets = [b for b in brackets if b.upper() != "AMD/ATI"]
                if model_brackets:
                    label = model_brackets[-1]
                    # Disambiguate Navi 31 shared PCI ID by VRAM capacity
                    if "7900 XTX" in label and vram_total_mb >= 23000:
                        label = "Radeon RX 7900 XTX"
                    elif "7900 XT" in label and 19000 <= vram_total_mb < 23000:
                        label = "Radeon RX 7900 XT"
                    elif "7900 GRE" in label and 15000 <= vram_total_mb < 19000:
                        label = "Radeon RX 7900 GRE"
                    name = f"AMD {label}" if not label.upper().startswith("AMD") else label
                else:
                    after_colon = line.split(":", 2)[-1].strip()
                    if after_colon:
                        name = re.sub(r"\s*\(rev [^)]+\)\s*$", "", after_colon)
        except Exception:
            pass

    _pci_name_cache[cache_key] = name
    return name


def _collect_amd_gpus(start_index: int = 0) -> list[dict[str, Any]]:
    drm_root = Path("/sys/class/drm")
    if not drm_root.is_dir():
        return []

    amd_gpus: list[dict[str, Any]] = []
    card_dirs = sorted(
        (p for p in drm_root.iterdir() if re.fullmatch(r"card\d+", p.name)),
        key=lambda p: int(p.name[4:]),
    )
    for card in card_dirs:
        dev = card / "device"
        if not dev.is_dir():
            continue
        vendor = (_read_sysfs_text(dev / "vendor") or "").lower()
        uevent = _read_sysfs_text(dev / "uevent") or ""
        if vendor != "0x1002" and "DRIVER=amdgpu" not in uevent:
            continue

        util = _read_sysfs_float(dev / "gpu_busy_percent")
        vram_used_b = _read_sysfs_float(dev / "mem_info_vram_used") or 0.0
        vram_total_b = _read_sysfs_float(dev / "mem_info_vram_total") or 0.0
        mem_used_mb = round(vram_used_b / (1024 * 1024), 1)
        mem_total_mb = round(vram_total_b / (1024 * 1024), 1)

        temp_c: float | None = None
        power_w: float | None = None
        hwmon_root = dev / "hwmon"
        if hwmon_root.is_dir():
            for hdir in sorted(hwmon_root.iterdir()):
                if not hdir.is_dir():
                    continue
                t_raw = _read_sysfs_float(hdir / "temp1_input")
                if t_raw is not None:
                    temp_c = round(t_raw / 1000.0, 1)
                p_raw = _read_sysfs_float(hdir / "power1_average")
                if p_raw is None:
                    p_raw = _read_sysfs_float(hdir / "power1_input")
                if p_raw is not None:
                    power_w = round(p_raw / 1_000_000.0, 1)
                break

        amd_gpus.append(
            {
                "index": start_index + len(amd_gpus),
                "vendor": "amd",
                "name": _resolve_amd_gpu_name(dev, mem_total_mb),
                "utilization_percent": round(util, 1) if util is not None else None,
                "memory_used_mb": mem_used_mb,
                "memory_total_mb": mem_total_mb,
                "memory_percent": round((mem_used_mb / mem_total_mb) * 100, 1) if mem_total_mb > 0 else 0.0,
                "temperature_c": temp_c,
                "power_draw_w": power_w,
            }
        )
    return amd_gpus


async def get_gpu_metrics() -> list[dict[str, Any]]:
    gpus: list[dict[str, Any]] = []

    # 1. NVIDIA GPUs via nvidia-smi
    if shutil.which("nvidia-smi"):
        code, out, _ = await _run_cmd(
            [
                "nvidia-smi",
                "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
                "--format=csv,noheader,nounits",
            ],
            timeout=1.5,
        )
        if code == 0 and out:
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
                        "index": len(gpus),
                        "vendor": "nvidia",
                        "name": parts[1],
                        "utilization_percent": _f(parts[2]),
                        "memory_used_mb": mem_used,
                        "memory_total_mb": mem_total,
                        "memory_percent": round((mem_used / mem_total) * 100, 1) if mem_total > 0 else 0.0,
                        "temperature_c": _f(parts[5]),
                        "power_draw_w": _f(parts[6]),
                    }
                )

    # 2. AMD GPUs via Linux amdgpu DRM + hwmon sysfs
    gpus.extend(_collect_amd_gpus(start_index=len(gpus)))
    if IS_MAC:
        gpus.extend(await _collect_mac_gpus(start_index=len(gpus)))
    return gpus


async def _collect_mac_gpus(start_index: int = 0) -> list[dict[str, Any]]:
    """Apple GPUs via ioreg (no root needed). Memory is unified, so total is system RAM;
    temperature and power need root (powermetrics) and are left empty."""
    code, out, _ = await _run_cmd(["/usr/sbin/ioreg", "-r", "-d", "1", "-a", "-c", "IOAccelerator"], timeout=1.5)
    if code != 0 or not out:
        return []
    try:
        entries = plistlib.loads(out.encode())
    except Exception:
        return []
    gpus: list[dict[str, Any]] = []
    for entry in entries if isinstance(entries, list) else []:
        stats = entry.get("PerformanceStatistics") or {}
        util = stats.get("Device Utilization %")
        used_mb = round((stats.get("In use system memory") or 0) / (1024 * 1024), 1)
        total_mb = round(psutil.virtual_memory().total / (1024 * 1024), 1)
        model = entry.get("model")
        if isinstance(model, bytes):
            model = model.decode(errors="replace").strip("\0")
        gpus.append(
            {
                "index": start_index + len(gpus),
                "vendor": "apple",
                "name": model or "Apple GPU",
                "utilization_percent": round(float(util), 1) if util is not None else None,
                "memory_used_mb": used_mb,
                "memory_total_mb": total_mb,
                "memory_percent": round((used_mb / total_mb) * 100, 1) if total_mb > 0 else 0.0,
                "temperature_c": None,
                "power_draw_w": None,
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
        # APFS helper volumes (VM, Preboot, ...) share the container with / and Data.
        if IS_MAC and part.mountpoint.startswith("/System/Volumes/") and part.mountpoint != "/System/Volumes/Data":
            continue
        if IS_MAC and part.mountpoint == "/":
            continue  # sealed system snapshot; Data is the volume that fills up
        try:
            usage = psutil.disk_usage(part.mountpoint)
        except OSError:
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
            # psutil reports nonsense (e.g. 4) on some Apple Silicon chips
            "freq_mhz": round(cpu_freq.current, 0) if cpu_freq and cpu_freq.current >= 100 else None,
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
    cli = [binary] if binary else []
    if not binary and IS_MAC and os.access(_MAC_TAILSCALE, os.X_OK):
        # The app's binary doubles as the CLI; outside a terminal it needs to be told so.
        cli = ["/usr/bin/env", "TAILSCALE_BE_CLI=1", _MAC_TAILSCALE]
        binary = _MAC_TAILSCALE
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

    code, out, err = await _run_cmd([*cli, "status", "--json"], timeout=2.0)
    if code != 0 or not out:
        return {
            "installed": True,
            "running": False,
            "backend_state": "Stopped",
            "hostname": None,
            "dns_name": None,
            "tailscale_ips": [],
            "serve_status": None,
            "hint": err or ("Open the Tailscale app and connect." if IS_MAC else "Start tailscaled with: sudo systemctl enable --now tailscaled"),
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
    serve_code, serve_out, _ = await _run_cmd([*cli, "serve", "status"], timeout=2.0)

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
