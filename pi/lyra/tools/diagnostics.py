"""LYRA diagnostics: ``python -m lyra.tools.diagnostics [--offline] [--timeout S]``.

Prints one JSON document ``{ok, generated_at, version, checks:[{name, ok, detail}]}``.
``ok`` per check is ``true`` / ``false`` / ``null`` (not applicable / could not be determined, e.g.
on a developer machine). Exit status 0 when no check is ``false``, 1 otherwise.
Never prints the device secret. Read-only: safe to run while the services are running.
"""
from __future__ import annotations

import argparse
import json
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ..config import VERSION, Config, load_config
from ..device import system
from ..device.identity import load_identity

PROC = Path("/proc")
SYS = Path("/sys")

DISK_FREE_MIN = 200 * 1024 * 1024      # below this the check fails
DISK_FREE_WARN = 1024 * 1024 * 1024    # below this the check passes with a warning
TEMP_MAX_C = 80.0                      # Pi 4 soft-throttles from ~80 C, hard limit 85 C


def _check(name: str, fn: Callable[[], tuple[bool | None, object]]) -> dict:
    try:
        ok, detail = fn()
    except Exception as exc:  # a broken check must never break the report
        ok, detail = None, f"check error: {exc!r}"
    return {"name": name, "ok": ok, "detail": detail}


# ---- individual checks ---------------------------------------------------------------------
def check_tcp_banner(host: str, port: int, timeout: float, expect: bytes | None = None) -> tuple[bool | None, object]:
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            if expect is None:
                return True, f"{host}:{port} accepting connections"
            s.settimeout(timeout)
            banner = s.recv(64)
    except OSError as exc:
        return False, f"{host}:{port} unreachable: {exc}"
    text = banner.decode("utf-8", "replace").strip()
    return banner.startswith(expect), text or "no banner"


def check_bluetooth_adapter(sys_root: Path = SYS) -> tuple[bool | None, object]:
    bt = sys_root / "class" / "bluetooth"
    if not sys_root.exists() or not (sys_root / "class").exists():
        return None, "sysfs not available (not Linux)"
    adapters = sorted(p.name for p in bt.glob("hci*")) if bt.is_dir() else []
    blocked = []
    rf = sys_root / "class" / "rfkill"
    if rf.is_dir():
        for dev in rf.glob("rfkill*"):
            try:
                if (dev / "type").read_text().strip() == "bluetooth":
                    soft = (dev / "soft").read_text().strip() == "1"
                    hard = (dev / "hard").read_text().strip() == "1"
                    if soft or hard:
                        blocked.append(f"{dev.name}({'soft' if soft else ''}{'hard' if hard else ''})")
            except OSError:
                continue
    if not adapters:
        return False, "no bluetooth adapter (hci*) found"
    if blocked:
        return False, f"adapter {', '.join(adapters)} rfkill-blocked: {', '.join(blocked)} (run: rfkill unblock bluetooth)"
    return True, ", ".join(adapters)


def find_processes(names: set[str], proc_root: Path = PROC) -> list[int]:
    pids = []
    if not proc_root.is_dir():
        return pids
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            comm = (entry / "comm").read_text().strip()
        except OSError:
            continue
        if comm in names:
            pids.append(int(entry.name))
    return pids


def check_process(names: set[str], label: str, proc_root: Path = PROC) -> tuple[bool | None, object]:
    if not (proc_root / "self").exists():
        return None, "procfs not available (not Linux)"
    pids = find_processes(names, proc_root)
    return (True, f"{label} running (pid {', '.join(map(str, pids))})") if pids else (False, f"{label} not running")


def check_disk(root: Path) -> tuple[bool | None, object]:
    probe = root
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    u = shutil.disk_usage(probe)
    detail = {"path": str(probe), "free_bytes": u.free, "total_bytes": u.total}
    if u.free < DISK_FREE_MIN:
        return False, {**detail, "warning": "critically low free space"}
    if u.free < DISK_FREE_WARN:
        return True, {**detail, "warning": "less than 1 GiB free"}
    return True, detail


def check_db(db_path: Path) -> tuple[bool | None, object]:
    if not db_path.exists():
        return False, f"{db_path} does not exist (first boot not run?)"
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        res = conn.execute("PRAGMA quick_check").fetchone()
        tracks = conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
    finally:
        conn.close()
    return res[0] == "ok", {"quick_check": res[0], "tracks": tracks}


def parse_default_route(route_text: str) -> str | None:
    """Return the interface of the IPv4 default route from /proc/net/route content."""
    for line in route_text.splitlines()[1:]:
        f = line.split()
        # Iface Destination Gateway Flags RefCnt Use Metric Mask ... ; RTF_UP = 0x1
        if len(f) >= 8 and f[1] == "00000000" and f[7] == "00000000" and int(f[3], 16) & 0x1:
            return f[0]
    return None


def check_default_route(proc_root: Path = PROC) -> tuple[bool | None, object]:
    route = proc_root / "net" / "route"
    if not route.exists():
        return None, "/proc/net/route not available (not Linux)"
    iface = parse_default_route(route.read_text())
    if iface:
        return True, f"IPv4 default route via {iface}"
    v6 = proc_root / "net" / "ipv6_route"
    if v6.exists():
        for line in v6.read_text().splitlines():
            f = line.split()
            if len(f) >= 10 and f[0] == "0" * 32 and f[1] == "00" and f[9] != "lo":
                return True, f"IPv6 default route via {f[9]}"
    return False, "no default route (offline - playback is unaffected)"


def _with_timeout(fn: Callable[[], object], timeout: float) -> object:
    result: dict[str, object] = {}

    def run() -> None:
        try:
            result["value"] = fn()
        except Exception as exc:
            result["error"] = exc

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError(f"timed out after {timeout}s")
    if "error" in result:
        raise result["error"]  # type: ignore[misc]
    return result.get("value")


def check_dns(host: str, timeout: float) -> tuple[bool | None, object]:
    try:
        infos = _with_timeout(lambda: socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP), timeout)
    except (OSError, TimeoutError) as exc:
        return False, f"cannot resolve {host}: {exc}"
    addrs = sorted({i[4][0] for i in infos})  # type: ignore[union-attr]
    return True, {"host": host, "addresses": addrs[:4]}


def check_cloud(url: str, timeout: float) -> tuple[bool | None, object]:
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": f"lyra-diagnostics/{VERSION}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return True, f"{url} -> HTTP {resp.status}"
    except urllib.error.HTTPError as exc:  # any HTTP answer proves TLS + reachability
        return True, f"{url} -> HTTP {exc.code}"
    except (urllib.error.URLError, OSError) as exc:
        return False, f"{url} unreachable: {getattr(exc, 'reason', exc)}"


def check_temperature(sys_root: Path = SYS) -> tuple[bool | None, object]:
    t = system.cpu_temp_c(sys_root)
    if t is None:
        return None, "no thermal sensor"
    return t < TEMP_MAX_C, f"{t} C"


def check_throttling(sys_root: Path = SYS) -> tuple[bool | None, object]:
    value = system.read_throttled(sys_root)
    source = "sysfs"
    if value is None and shutil.which("vcgencmd"):
        try:
            out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=5).stdout
            value = system.parse_vcgencmd_throttled(out)
            source = "vcgencmd"
        except (OSError, subprocess.SubprocessError):
            value = None
    if value is None:
        return None, "throttling state unavailable (not a Raspberry Pi?)"
    flags = system.decode_throttled(value)
    current = [f for f in flags if not f.endswith("-occurred")]
    detail = {"raw": hex(value), "flags": flags, "source": source}
    if "under-voltage" in flags or "under-voltage-occurred" in flags:
        detail["hint"] = "use the official 5V 3A USB-C power supply"
    return not current, detail


def check_memory(proc_root: Path = PROC, sys_root: Path = SYS) -> tuple[bool | None, object]:
    d = system.system_details(proc_root, sys_root)
    if d["mem_total_bytes"] is None or d["mem_available_bytes"] is None:
        return None, "memory information unavailable"
    avail = d["mem_available_bytes"]
    zram = [s for s in d["swaps"] if "zram" in s["device"]]
    detail = {"total_mb": d["mem_total_bytes"] // 2**20, "available_mb": avail // 2**20,
              "swap_used_mb": (d["swap_used_bytes"] or 0) // 2**20, "zram": bool(zram)}
    return avail > 64 * 2**20, detail


def check_cgroup_memory(sys_root: Path = SYS) -> tuple[bool | None, object]:
    ctl = sys_root / "fs" / "cgroup" / "cgroup.controllers"
    if not ctl.exists():
        return None, "cgroup v2 not available"
    ok = "memory" in ctl.read_text().split()
    return ok, ("memory controller enabled (MemoryMax= enforced)" if ok else
                "memory controller disabled: add 'cgroup_enable=memory' to cmdline.txt (MemoryMax= not enforced)")


def check_identity(cfg: Config) -> tuple[bool | None, object]:
    ident = load_identity(cfg.paths)
    if ident is None:
        return False, "no valid identity/credentials (run: lyra-firstboot or `lyra id`)"
    return True, {"short_id": ident.short_id, "device_id": ident.device_id}


# ---- runner ----------------------------------------------------------------------------------
def run_diagnostics(cfg: Config, offline: bool = False, timeout: float = 4.0,
                    proc_root: Path = PROC, sys_root: Path = SYS) -> dict:
    host = urllib.parse.urlsplit(cfg.cloud_url).hostname or cfg.cloud_url
    checks = [
        _check("identity", lambda: check_identity(cfg)),
        _check("mpd", lambda: check_tcp_banner(cfg.mpd_host, cfg.mpd_port, timeout, b"OK MPD")),
        _check("local_api", lambda: check_tcp_banner("127.0.0.1", cfg.local_api_port, timeout)),
        _check("bluetooth_adapter", lambda: check_bluetooth_adapter(sys_root)),
        _check("bluealsa", lambda: check_process({"bluealsa", "bluealsad"}, "bluealsa", proc_root)),
        _check("disk_free", lambda: check_disk(cfg.paths.root)),
        _check("database", lambda: check_db(cfg.paths.database)),
        _check("memory", lambda: check_memory(proc_root, sys_root)),
        _check("cgroup_memory", lambda: check_cgroup_memory(sys_root)),
        _check("temperature", lambda: check_temperature(sys_root)),
        _check("throttling", lambda: check_throttling(sys_root)),
        _check("default_route", lambda: check_default_route(proc_root)),
    ]
    if offline:
        checks += [{"name": "dns", "ok": None, "detail": "skipped (--offline)"},
                   {"name": "cloud", "ok": None, "detail": "skipped (--offline)"}]
    else:
        checks.append(_check("dns", lambda: check_dns(host, timeout)))
        checks.append(_check("cloud", lambda: check_cloud(cfg.cloud_url, timeout)))
    return {
        "ok": all(c["ok"] is not False for c in checks),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "version": VERSION,
        "hostname": socket.gethostname(),
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m lyra.tools.diagnostics", description="LYRA health checks (JSON).")
    ap.add_argument("--offline", action="store_true", help="skip DNS and cloud checks")
    ap.add_argument("--timeout", type=float, default=4.0, help="per network check timeout (s)")
    args = ap.parse_args(argv)
    report = run_diagnostics(load_config(), offline=args.offline, timeout=args.timeout)
    json.dump(report, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
