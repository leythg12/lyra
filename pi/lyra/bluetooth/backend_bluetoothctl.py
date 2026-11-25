"""Production Bluetooth backend driving BlueZ through ``bluetoothctl`` one-shot commands.

Design notes (see docs/AUDIO.md for the full rationale):

* Every call is ``subprocess.run([...], shell=False, timeout=...)`` with an argument list. The
  only variable part ever placed on a command line is a Bluetooth address, which is validated
  against ``^[0-9A-F]{2}(:[0-9A-F]{2}){5}$`` here *and* in the manager. Every other argument
  comes from a fixed allow-list (:data:`_ALLOWED_TOKENS`); anything else raises before spawning.
* bluetoothctl exit codes are not reliable across BlueZ versions, so every state-changing call
  (pair/trust/connect/disconnect/remove/power) is **verified** afterwards with ``info``/``show``.
* Change detection is done by the manager polling :meth:`connected_devices` every 5 s (one or
  two short-lived ``bluetoothctl`` processes, ~20-40 ms CPU each on a Pi 4 — estimate). A
  long-lived ``dbus-monitor``/``btmon`` process was rejected: more RSS, a second text format to
  parse, and it must be supervised/restarted; 5 s detection latency is fine because the player is
  paused immediately anyway by MPD failing to write to a vanished bluealsa PCM.
* Codec: bluez-alsa negotiates the codec with the sink. We never force one; we only *report* it
  when ``bluealsactl`` (bluez-alsa 4.x, Debian trixie) or ``bluealsa-cli`` (3.x, bookworm) exists.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterable

from . import parse
from .backend import BluetoothBackend
from .errors import (AdapterUnavailable, BluetoothError, ConnectionFailed, DeviceBusy,
                     DeviceNotFound, PairingFailed, is_busy_error, normalize_address)

log = logging.getLogger("lyra.bluetooth.bluetoothctl")

_ALLOWED_TOKENS = frozenset({
    "--timeout", "--agent", "NoInputNoOutput", "show", "devices", "Connected", "Paired",
    "info", "scan", "on", "off", "pair", "trust", "connect", "disconnect", "remove", "power",
    "unblock", "bluetooth", "list-pcms", "list", "agent", "default-agent",
})
_SEARCH_PATH = os.pathsep.join(["/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin",
                                "/sbin", "/bin"])
MAX_INFO_LOOKUPS = 32          # bound the cost of devices() when many BLE devices are around


@dataclass
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    @property
    def output(self) -> str:
        return (self.stdout or "") + ("\n" + self.stderr if self.stderr else "")


class SubprocessRunner:
    """Runs commands without a shell. Swapped for a fake in tests."""

    def __init__(self) -> None:
        self.env = dict(os.environ)
        self.env.update({"LC_ALL": "C", "LANG": "C", "NO_COLOR": "1", "TERM": "dumb"})

    def run(self, argv: list[str], timeout: float) -> CommandResult:
        try:
            cp = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                timeout=timeout, env=self.env, shell=False, check=False,
                                errors="replace")
            return CommandResult(cp.returncode, cp.stdout, cp.stderr)
        except subprocess.TimeoutExpired as e:
            out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
            return CommandResult(-1, out, "", timed_out=True)
        except FileNotFoundError:
            return CommandResult(127, "", f"{argv[0]}: not found")
        except OSError as e:
            return CommandResult(126, "", f"{argv[0]}: {e}")

    def spawn(self, argv: list[str]) -> subprocess.Popen:
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, env=self.env, shell=False,
                                errors="replace", bufsize=1)


def _which(name: str) -> str | None:
    return shutil.which(name) or shutil.which(name, path=_SEARCH_PATH)


def check_args(args: Iterable[str]) -> list[str]:
    """Allow-list every argument; addresses must be canonical. Raises BluetoothError."""
    out: list[str] = []
    for a in args:
        if not isinstance(a, str):
            raise BluetoothError("non-string command argument")
        if a in _ALLOWED_TOKENS or (a.isdigit() and len(a) <= 3):
            out.append(a)
        elif a.startswith("/org/bluealsa/") and all(c.isalnum() or c in "/_" for c in a):
            out.append(a)
        else:
            out.append(normalize_address(a))  # raises InvalidAddress for anything else
            if out[-1] != a:
                raise BluetoothError("address must be normalized before use")
    return out


class BluetoothctlBackend(BluetoothBackend):
    name = "bluetoothctl"

    def __init__(self, runner: SubprocessRunner | None = None, *, bluetoothctl: str | None = None,
                 rfkill: str | None = None, bluealsactl: str | None = None,
                 sleep: Callable[[float], None] = time.sleep, resolve_paths: bool = True):
        self.runner = runner or SubprocessRunner()
        self.sleep = sleep
        if resolve_paths:
            bluetoothctl = bluetoothctl or _which("bluetoothctl")
            rfkill = rfkill or _which("rfkill")
            bluealsactl = bluealsactl or _which("bluealsactl") or _which("bluealsa-cli")
        self.bluetoothctl = bluetoothctl or "bluetoothctl"
        self.rfkill = rfkill or "rfkill"
        self.bluealsactl = bluealsactl          # None → codec reporting disabled
        self._filter_supported: bool | None = None
        self._lock = threading.Lock()

    # ---- low level ----------------------------------------------------------------------
    def _ctl(self, *args: str, timeout: float = 10) -> CommandResult:
        argv = [self.bluetoothctl, *check_args(args)]
        res = self.runner.run(argv, timeout)
        if res.returncode == 127 and "not found" in res.stderr:
            raise AdapterUnavailable("bluetoothctl is not installed (apt install bluez)")
        if ("org.freedesktop.DBus.Error.ServiceUnknown" in res.output
                or ("Waiting to connect to bluetoothd" in res.output and res.timed_out)):
            raise AdapterUnavailable("bluetoothd is not running (systemctl start bluetooth)")
        return res

    @staticmethod
    def _addr(address: str) -> str:
        return normalize_address(address)

    # ---- adapter ------------------------------------------------------------------------
    def adapter(self) -> dict:
        try:
            res = self._ctl("show", timeout=5)
        except AdapterUnavailable:
            return {"present": False, "powered": False, "discovering": False, "address": None,
                    "blocked": False}
        return parse.parse_show(res.output)

    def _rfkill_unblock(self) -> bool:
        argv = [self.rfkill, *check_args(["unblock", "bluetooth"])]
        res = self.runner.run(argv, 5)
        if res.returncode != 0:
            log.warning("rfkill unblock bluetooth failed (rc=%s): %s", res.returncode,
                        res.output.strip()[:200])
            return False
        return True

    def ensure_powered(self) -> dict:
        a = self.adapter()
        if not a["present"]:
            # A hard/soft rfkill block before bluetoothd starts can hide the controller.
            if self._rfkill_unblock():
                self.sleep(1.0)
                a = self.adapter()
            if not a["present"]:
                raise AdapterUnavailable("no Bluetooth controller found (hci0 missing, "
                                         "dtoverlay=disable-bt, or bluetoothd stopped)")
        if a["powered"]:
            return a
        if a.get("blocked"):
            self._rfkill_unblock()
            self.sleep(0.5)
        res = self._ctl("power", "on", timeout=8)
        a = self.adapter()
        if not a["powered"]:
            err = parse.bluez_error(res.output) or "power on failed"
            if "Blocked" in err or a.get("blocked"):
                raise AdapterUnavailable("Bluetooth is blocked by rfkill "
                                         "(run: sudo rfkill unblock bluetooth)")
            raise AdapterUnavailable(f"cannot power on Bluetooth adapter: {err}")
        return a

    def power_off(self) -> None:
        if not self.adapter()["present"]:
            return
        res = self._ctl("power", "off", timeout=8)
        if self.adapter()["powered"]:
            raise AdapterUnavailable("cannot power off Bluetooth adapter: "
                                     + (parse.bluez_error(res.output) or "power off failed"))

    # ---- devices ------------------------------------------------------------------------
    def info(self, address: str) -> dict | None:
        addr = self._addr(address)
        res = self._ctl("info", addr, timeout=5)
        dev = parse.parse_info(res.output)
        if dev is None or dev["address"] != addr:
            return None
        return dev

    def devices(self) -> list[dict]:
        res = self._ctl("devices", timeout=5)
        out: list[dict] = []
        for i, d in enumerate(parse.parse_devices(res.output)):
            full = self.info(d["address"]) if i < MAX_INFO_LOOKUPS else None
            if full is None:
                full = {"address": d["address"], "name": d["name"], "paired": False,
                        "trusted": False, "connected": False, "blocked": False, "rssi": None,
                        "icon": None, "uuids": [], "audio_sink": False}
            out.append(full)
        return out

    def connected_devices(self) -> list[dict]:
        if self._filter_supported is not False:
            res = self._ctl("devices", "Connected", timeout=5)
            text = res.output
            if "Too many arguments" in text or "Invalid" in text or (
                    res.returncode not in (0,) and "Device " not in text):
                self._filter_supported = False      # BlueZ < 5.65: no filter argument
            else:
                self._filter_supported = True
                out = []
                for d in parse.parse_devices(text):
                    full = self.info(d["address"])
                    if full and full["connected"]:
                        out.append(full)
                return out
        return [d for d in self.devices() if d["connected"]]

    # ---- discovery ----------------------------------------------------------------------
    def scan(self, seconds: int, on_found: Callable[[dict], None]) -> None:
        seconds = max(1, min(int(seconds), 120))
        argv = [self.bluetoothctl, *check_args(["--timeout", str(seconds), "scan", "on"])]
        try:
            proc = self.runner.spawn(argv)
        except FileNotFoundError as e:
            raise AdapterUnavailable("bluetoothctl is not installed") from e
        killer = threading.Timer(seconds + 5, proc.kill)
        killer.daemon = True
        killer.start()
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                ev = parse.parse_scan_line(line)
                if ev and ev[0] == "NEW":
                    _, addr, rest = ev
                    name = "" if parse._name_is_placeholder(addr, rest) else rest
                    try:
                        on_found({"address": addr, "name": name})
                    except Exception:  # noqa: BLE001 — never let a listener kill the scan
                        log.exception("scan listener failed")
            proc.wait(timeout=5)
        finally:
            killer.cancel()
            if proc.poll() is None:
                proc.kill()

    # ---- actions ------------------------------------------------------------------------
    def _require_known(self, addr: str) -> dict:
        dev = self.info(addr)
        if dev is None:
            raise DeviceNotFound("device not found — put it in pairing mode and scan again",
                                 address=addr)
        return dev

    def pair(self, address: str) -> None:
        addr = self._addr(address)
        with self._lock:
            dev = self._require_known(addr)
            if dev["paired"]:
                return
            # The agent answers "Just Works" confirmations for headphones without a keypad.
            res = self._ctl("--agent", "NoInputNoOutput", "pair", addr, timeout=45)
            after = self.info(addr)
            if after and after["paired"]:
                return
            err = parse.bluez_error(res.output) or ("timed out" if res.timed_out else "unknown error")
            if "AlreadyExists" in err:
                return
            if "not available" in err:
                raise DeviceNotFound("device went away during pairing", address=addr)
            if is_busy_error(err) or is_busy_error(res.output):
                raise DeviceBusy(address=addr)
            raise PairingFailed(f"pairing refused or failed: {err}", address=addr)

    def trust(self, address: str) -> None:
        addr = self._addr(address)
        res = self._ctl("trust", addr, timeout=8)
        after = self.info(addr)
        if not (after and after["trusted"]):
            raise BluetoothError(f"trust failed: {parse.bluez_error(res.output) or 'unknown'}",
                                 address=addr)

    def connect(self, address: str) -> None:
        addr = self._addr(address)
        with self._lock:
            self._require_known(addr)
            res = self._ctl("connect", addr, timeout=35)
            after = self.info(addr)
            if after and after["connected"]:
                return
            if "InProgress" in res.output:
                for _ in range(10):        # another connect (e.g. BlueZ policy) is running
                    self.sleep(1.0)
                    after = self.info(addr)
                    if after and after["connected"]:
                        return
            err = parse.bluez_error(res.output) or ("timed out" if res.timed_out else "unknown error")
            if "not available" in err:
                raise DeviceNotFound("device not available (out of range or forgotten)", address=addr)
            if is_busy_error(err) or is_busy_error(res.output):
                raise DeviceBusy(address=addr)
            if "profile-unavailable" in err:
                raise ConnectionFailed("A2DP profile unavailable — is bluealsa.service running?",
                                       address=addr)
            if any(k in err for k in ("page-timeout", "HostDown", "host-down", "timed out")):
                raise ConnectionFailed("device unreachable (switched off or out of range)",
                                       address=addr)
            raise ConnectionFailed(f"connect failed: {err}", address=addr)

    def disconnect(self, address: str) -> None:
        addr = self._addr(address)
        with self._lock:
            res = self._ctl("disconnect", addr, timeout=10)
            after = self.info(addr)
            if after and after["connected"]:
                raise BluetoothError(
                    f"disconnect failed: {parse.bluez_error(res.output) or 'unknown'}", address=addr)

    def remove(self, address: str) -> None:
        addr = self._addr(address)
        with self._lock:
            res = self._ctl("remove", addr, timeout=10)
            after = self.info(addr)
            if after and after["paired"]:
                raise BluetoothError(
                    f"remove failed: {parse.bluez_error(res.output) or 'unknown'}", address=addr)

    def codec(self, address: str) -> str | None:
        if not self.bluealsactl:
            return None
        addr = self._addr(address)
        try:
            res = self.runner.run([self.bluealsactl, *check_args(["list-pcms"])], 3)
            for path in parse.parse_bluealsa_pcms(res.output, addr):
                info = self.runner.run([self.bluealsactl, *check_args(["info", path])], 3)
                codec = parse.parse_bluealsa_codec(info.output)
                if codec:
                    return codec
        except BluetoothError:
            return None
        return None
