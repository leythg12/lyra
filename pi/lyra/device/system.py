"""System and storage metrics for the local API, heartbeat reports and diagnostics.

Linux: read straight from ``/proc`` and ``/sys`` (no subprocesses, no dependencies, cheap enough to
call on every heartbeat). Other OSes (developer machines running the test-suite or a simulation)
get best-effort values or ``None`` instead of exceptions.

The dictionaries returned by :func:`system_metrics` and :func:`storage_metrics` are part of the
cloud ``DeviceState`` contract (docs/API.md) - keep their keys exactly as documented. Extra,
diagnostics-only information lives in :func:`system_details`.
"""
from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path
from typing import Callable

from ..config import Paths

PROC = Path("/proc")
SYS = Path("/sys")

# Raspberry Pi firmware driver exposes the same bitmask as `vcgencmd get_throttled`.
THROTTLED_SYSFS = "devices/platform/soc/soc:firmware/get_throttled"

THROTTLE_BITS = {
    0: "under-voltage",
    1: "arm-frequency-capped",
    2: "throttled",
    3: "soft-temperature-limit",
    16: "under-voltage-occurred",
    17: "arm-frequency-capped-occurred",
    18: "throttling-occurred",
    19: "soft-temperature-limit-occurred",
}


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="ascii", errors="replace")
    except OSError:
        return None


def parse_meminfo(text: str) -> dict[str, int]:
    """Parse /proc/meminfo into bytes (``{"MemTotal": 1023410176, ...}``)."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if not parts:
            continue
        try:
            value = int(parts[0])
        except ValueError:
            continue
        if len(parts) > 1 and parts[1].lower() == "kb":
            value *= 1024
        out[key.strip()] = value
    return out


def _memory(proc: Path) -> tuple[int | None, int | None, dict[str, int]]:
    text = _read(proc / "meminfo")
    if text is not None:
        mi = parse_meminfo(text)
        total = mi.get("MemTotal")
        avail = mi.get("MemAvailable")
        if avail is None and total is not None:  # very old kernels
            avail = mi.get("MemFree", 0) + mi.get("Buffers", 0) + mi.get("Cached", 0)
        used = None if total is None or avail is None else max(total - avail, 0)
        return used, total, mi
    # Non-Linux fallback: total only (POSIX sysconf), used unknown.
    try:
        total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")  # type: ignore[attr-defined]
        return None, int(total), {}
    except (AttributeError, ValueError, OSError):
        return None, None, {}


def _uptime(proc: Path) -> float:
    text = _read(proc / "uptime")
    if text:
        try:
            return float(text.split()[0])
        except (ValueError, IndexError):
            pass
    # monotonic clock is boot-relative on Linux, macOS and Windows: a fair approximation.
    return round(time.monotonic(), 2)


def _load_1m(proc: Path) -> float | None:
    text = _read(proc / "loadavg")
    if text:
        try:
            return float(text.split()[0])
        except (ValueError, IndexError):
            pass
    try:
        return float(os.getloadavg()[0])
    except (AttributeError, OSError):
        return None


def cpu_temp_c(sys_root: Path = SYS) -> float | None:
    """SoC temperature (thermal_zone0 on a Pi; sysfs reports millidegrees C)."""
    thermal = sys_root / "class" / "thermal"
    candidates = [thermal / "thermal_zone0" / "temp"]
    if thermal.is_dir():
        candidates += sorted(p for p in thermal.glob("thermal_zone*/temp") if p != candidates[0])
    for path in candidates:
        text = _read(path)
        if not text:
            continue
        try:
            return round(int(text.strip()) / 1000.0, 1)
        except ValueError:
            continue
    return None


def system_metrics(proc_root: str | os.PathLike[str] = PROC,
                   sys_root: str | os.PathLike[str] = SYS) -> dict:
    """``{cpu_temp_c, mem_used_bytes, mem_total_bytes, uptime_s, load_1m, throttled}`` (cloud
    contract; ``throttled`` is an additive optional field, ``None`` when unknown)."""
    proc, sysr = Path(proc_root), Path(sys_root)
    used, total, _ = _memory(proc)
    return {
        "cpu_temp_c": cpu_temp_c(sysr),
        "mem_used_bytes": used,
        "mem_total_bytes": total,
        "uptime_s": round(_uptime(proc), 2),
        "load_1m": _load_1m(proc),
        "throttled": throttled_now(sysr),
    }


# Bits 0-3 of the firmware mask describe the *current* state (under-voltage, frequency capped,
# throttled, soft temperature limit); bits 16-19 are "has occurred since boot".
THROTTLED_NOW_MASK = 0xF
_VCGENCMD_CACHE: dict[str, tuple[float, int | None]] = {}
VCGENCMD_TTL_S = 60.0


def _vcgencmd_throttled(clock: Callable[[], float] = time.monotonic) -> int | None:
    """Fallback for kernels without the sysfs node: ``vcgencmd get_throttled``, at most once a
    minute (it forks a process; only used when the binary exists)."""
    now = clock()
    hit = _VCGENCMD_CACHE.get("v")
    if hit and now - hit[0] < VCGENCMD_TTL_S:
        return hit[1]
    value: int | None = None
    exe = shutil.which("vcgencmd")
    if exe:
        import subprocess
        try:
            out = subprocess.run([exe, "get_throttled"], capture_output=True, text=True, timeout=2,
                                 check=False)
            if out.returncode == 0:
                value = parse_vcgencmd_throttled(out.stdout)
        except (OSError, subprocess.SubprocessError):
            value = None
    _VCGENCMD_CACHE["v"] = (now, value)
    return value


def throttled_now(sys_root: str | os.PathLike[str] = SYS,
                  vcgencmd: Callable[[], int | None] | None = None) -> bool | None:
    """True while the Pi is under-voltage, frequency-capped or throttled right now; None if the
    platform does not expose it (non-Pi hosts). Prefers the sysfs node (no subprocess)."""
    value = read_throttled(sys_root)
    if value is None:
        value = (vcgencmd or _vcgencmd_throttled)()
    if value is None:
        return None
    return bool(value & THROTTLED_NOW_MASK)


def decode_throttled(value: int) -> list[str]:
    return [name for bit, name in THROTTLE_BITS.items() if value & (1 << bit)]


def read_throttled(sys_root: str | os.PathLike[str] = SYS) -> int | None:
    """Throttling bitmask from sysfs (hex, no vcgencmd/video group needed); None if unavailable."""
    text = _read(Path(sys_root) / THROTTLED_SYSFS)
    if text is None:
        return None
    try:
        return int(text.strip(), 16)
    except ValueError:
        return None


def parse_vcgencmd_throttled(output: str) -> int | None:
    """Parse ``throttled=0x50000`` as printed by ``vcgencmd get_throttled``."""
    _, _, value = output.strip().partition("=")
    try:
        return int(value, 16)
    except ValueError:
        return None


def system_details(proc_root: str | os.PathLike[str] = PROC,
                   sys_root: str | os.PathLike[str] = SYS) -> dict:
    """Diagnostics-only extras (not part of the cloud contract)."""
    proc = Path(proc_root)
    used, total, mi = _memory(proc)
    swaps = []
    text = _read(proc / "swaps")
    if text:
        for line in text.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 4:
                try:
                    swaps.append({"device": parts[0], "type": parts[1],
                                  "size_bytes": int(parts[2]) * 1024, "used_bytes": int(parts[3]) * 1024})
                except ValueError:
                    continue
    throttled = read_throttled(sys_root)
    return {
        **system_metrics(proc_root, sys_root),
        "mem_available_bytes": mi.get("MemAvailable"),
        "swap_total_bytes": mi.get("SwapTotal"),
        "swap_used_bytes": (mi["SwapTotal"] - mi.get("SwapFree", 0)) if "SwapTotal" in mi else None,
        "swaps": swaps,
        "throttled": None if throttled is None else hex(throttled),
        "throttled_flags": [] if throttled is None else decode_throttled(throttled),
        "cpu_count": os.cpu_count(),
    }


# ---- storage -------------------------------------------------------------------------------
_MUSIC_CACHE: dict[str, tuple[float, int]] = {}
_MUSIC_LOCK = threading.Lock()
MUSIC_CACHE_TTL_S = 60.0


def _dir_size(path: Path) -> int:
    total = 0
    stack = [str(path)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def music_bytes(paths: Paths, max_age_s: float = MUSIC_CACHE_TTL_S,
                clock: Callable[[], float] = time.monotonic) -> int:
    """Total size of files under ``paths.music``; walked at most once per ``max_age_s``."""
    key = str(paths.music)
    now = clock()
    with _MUSIC_LOCK:
        cached = _MUSIC_CACHE.get(key)
        if cached and now - cached[0] < max_age_s:
            return cached[1]
    size = _dir_size(paths.music)
    with _MUSIC_LOCK:
        _MUSIC_CACHE[key] = (now, size)
    return size


def clear_cache() -> None:
    with _MUSIC_LOCK:
        _MUSIC_CACHE.clear()


def storage_metrics(paths: Paths, max_age_s: float = MUSIC_CACHE_TTL_S,
                    clock: Callable[[], float] = time.monotonic) -> dict:
    """``{total_bytes, free_bytes, music_bytes}`` for the filesystem holding ``paths.root``."""
    probe = Path(paths.root)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
        total, free = int(usage.total), int(usage.free)
    except OSError:
        total, free = 0, 0
    return {"total_bytes": total, "free_bytes": free,
            "music_bytes": music_bytes(paths, max_age_s, clock)}
