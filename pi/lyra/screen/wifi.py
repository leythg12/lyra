"""Wi-Fi management for the touchscreen via NetworkManager's ``nmcli`` (no root needed: the
``lyra-screen`` user is granted NetworkManager actions by pi/os/polkit/50-lyra-network.rules).

All commands are argument lists (never a shell). The Wi-Fi password is passed to nmcli as an
argument (``password <psk>``), which is how nmcli expects it; it is never logged. (Same accepted
risk as the first-boot Wi-Fi import, SECURITY.md SEC-18: argv is briefly visible to local users.)
"""
from __future__ import annotations

import logging
import re
import shutil
import socket
import subprocess
from dataclasses import dataclass, field
from typing import Callable, Sequence

log = logging.getLogger("lyra.screen.wifi")

CONNECT_TIMEOUT_S = 45


class WifiError(Exception):
    """User-presentable failure (message is shown on screen)."""


@dataclass
class Network:
    ssid: str
    signal: int                 # 0-100
    security: str               # "" = open
    in_use: bool = False
    saved: bool = False
    uuid: str | None = None     # saved connection UUID

    @property
    def secured(self) -> bool:
        return bool(self.security) and self.security != "--"

    @property
    def bars(self) -> int:
        return signal_bars(self.signal)


@dataclass
class WifiStatus:
    radio_on: bool
    device: str | None          # e.g. "wlan0"; None = no Wi-Fi hardware / NetworkManager down
    state: str                  # connected | connecting | disconnected | unavailable | unknown
    ssid: str | None = None
    signal: int | None = None
    ip: str | None = None
    available: bool = True      # nmcli present and answering
    extra: dict = field(default_factory=dict)


Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]


def _default_runner(argv: Sequence[str], timeout: float) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout,
                          env={"LC_ALL": "C", "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"})


def signal_bars(signal: int | None) -> int:
    if signal is None:
        return 0
    if signal >= 75:
        return 4
    if signal >= 55:
        return 3
    if signal >= 35:
        return 2
    return 1 if signal > 0 else 0


def split_terse(line: str) -> list[str]:
    r"""Split one ``nmcli -t`` line on unescaped ':' and unescape ``\:`` and ``\\``."""
    out, cur, i = [], [], 0
    while i < len(line):
        c = line[i]
        if c == "\\" and i + 1 < len(line):
            cur.append(line[i + 1])
            i += 2
            continue
        if c == ":":
            out.append("".join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    out.append("".join(cur))
    return out


def validate_ssid(ssid: str) -> str:
    if not isinstance(ssid, str) or not ssid or len(ssid.encode("utf-8")) > 32 or "\x00" in ssid:
        raise WifiError("Invalid network name")
    return ssid


def validate_psk(psk: str) -> str:
    if not isinstance(psk, str):
        raise WifiError("Invalid password")
    if re.fullmatch(r"[0-9A-Fa-f]{64}", psk):
        return psk
    if not (8 <= len(psk) <= 63) or any(not (32 <= ord(c) <= 126) for c in psk):
        raise WifiError("Password must be 8-63 characters")
    return psk


_FRIENDLY = (
    ("Secrets were required", "Wrong password"),
    ("802-1x", "Enterprise (802.1X) networks are not supported here"),
    ("No network with SSID", "Network not found - move closer and scan again"),
    ("not authorized", "Not allowed to change Wi-Fi (polkit rule missing)"),
    ("Timeout", "Timed out while connecting"),
    ("radio", "Wi-Fi is switched off"),
)


def friendly_error(text: str) -> str:
    for needle, message in _FRIENDLY:
        if needle.lower() in text.lower():
            return message
    text = text.strip().splitlines()[-1] if text.strip() else "nmcli failed"
    return text.replace("Error: ", "")[:120]


class WifiManager:
    def __init__(self, runner: Runner | None = None, nmcli: str | None = None):
        self.runner = runner or _default_runner
        self.nmcli = nmcli or shutil.which("nmcli") or "/usr/bin/nmcli"

    # ---- low level ------------------------------------------------------------------------
    def _run(self, *args: str, timeout: float = 15, check: bool = True) -> str:
        argv = [self.nmcli, *args]
        try:
            res = self.runner(argv, timeout)
        except FileNotFoundError:
            raise WifiError("NetworkManager (nmcli) is not installed") from None
        except subprocess.TimeoutExpired:
            raise WifiError("Timed out while talking to NetworkManager") from None
        if check and res.returncode != 0:
            # never include argv in logs: it may hold the password
            log.info("nmcli %s failed (rc=%s): %s", args[0] if args else "", res.returncode,
                     (res.stderr or res.stdout).strip()[:200])
            raise WifiError(friendly_error(res.stderr or res.stdout))
        return res.stdout

    # ---- queries ----------------------------------------------------------------------------
    def radio_on(self) -> bool:
        return self._run("-t", "radio", "wifi", timeout=5).strip().lower() == "enabled"

    def wifi_device(self) -> tuple[str | None, str, str | None]:
        """``(device, state, connection)`` of the first Wi-Fi interface."""
        out = self._run("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status", timeout=5)
        for line in out.splitlines():
            parts = split_terse(line)
            if len(parts) >= 4 and parts[1] == "wifi":
                state = parts[2].split(" ")[0]
                return parts[0], state, (parts[3] or None)
        return None, "unavailable", None

    def ip_address(self, device: str | None = None) -> str | None:
        if device:
            try:
                out = self._run("-t", "-g", "IP4.ADDRESS", "device", "show", device, timeout=5)
                for token in re.split(r"[\s|]+", out.strip()):
                    if token:
                        return token.split("/")[0]
            except WifiError:
                pass
        return local_ip()

    def status(self) -> WifiStatus:
        try:
            radio = self.radio_on()
            device, state, _conn = self.wifi_device()
        except WifiError as e:
            return WifiStatus(False, None, "unknown", available=False, extra={"error": str(e)})
        ssid = signal = None
        if device and state == "connected":
            for n in self.scan_results():
                if n.in_use:
                    ssid, signal = n.ssid, n.signal
                    break
        return WifiStatus(radio, device, state, ssid, signal, self.ip_address(device))

    def saved_connections(self) -> dict[str, str]:
        """``{ssid: uuid}`` of saved Wi-Fi connections."""
        out = self._run("-t", "-f", "NAME,UUID,TYPE", "connection", "show", timeout=8)
        saved: dict[str, str] = {}
        for line in out.splitlines():
            parts = split_terse(line)
            if len(parts) >= 3 and parts[2] in ("802-11-wireless", "wifi"):
                uuid = parts[1]
                try:
                    ssid = self._run("-t", "-g", "802-11-wireless.ssid", "connection", "show", uuid,
                                     timeout=5).strip()
                except WifiError:
                    ssid = parts[0]
                if ssid:
                    saved.setdefault(ssid, uuid)
        return saved

    def scan_results(self) -> list[Network]:
        out = self._run("-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "device", "wifi", "list",
                        "--rescan", "no", timeout=10)
        best: dict[str, Network] = {}
        for line in out.splitlines():
            parts = split_terse(line)
            if len(parts) < 4 or not parts[1]:
                continue                                    # hidden networks are not listed
            try:
                sig = max(0, min(100, int(parts[2])))
            except ValueError:
                sig = 0
            n = Network(ssid=parts[1], signal=sig, security=parts[3].strip(), in_use=parts[0].strip() == "*")
            prev = best.get(n.ssid)
            if prev is None or n.in_use or (not prev.in_use and n.signal > prev.signal):
                best[n.ssid] = n
        return sorted(best.values(), key=lambda n: (not n.in_use, -n.signal, n.ssid.lower()))

    def scan(self) -> list[Network]:
        """Trigger a fresh scan (best effort) and return networks with saved/in-use flags."""
        try:
            self._run("device", "wifi", "rescan", timeout=15)
        except WifiError as e:
            log.info("rescan not possible right now: %s", e)   # e.g. scan already running
        nets = self.scan_results()
        try:
            saved = self.saved_connections()
        except WifiError:
            saved = {}
        for n in nets:
            if n.ssid in saved:
                n.saved, n.uuid = True, saved[n.ssid]
        return nets

    # ---- actions ----------------------------------------------------------------------------
    def set_radio(self, on: bool) -> None:
        self._run("radio", "wifi", "on" if on else "off", timeout=10)

    def connect(self, ssid: str, password: str | None = None, uuid: str | None = None) -> None:
        """Connect to a saved connection (``uuid``) or a new network (``ssid`` + password)."""
        if uuid:
            if not re.fullmatch(r"[0-9a-fA-F-]{36}", uuid):
                raise WifiError("Invalid saved connection")
            self._run("--wait", str(CONNECT_TIMEOUT_S), "connection", "up", "uuid", uuid,
                      timeout=CONNECT_TIMEOUT_S + 10)
            return
        ssid = validate_ssid(ssid)
        args = ["--wait", str(CONNECT_TIMEOUT_S), "device", "wifi", "connect", ssid]
        if password:
            args += ["password", validate_psk(password)]
        device, _state, _ = self.wifi_device()
        if device:
            args += ["ifname", device]
        self._run(*args, timeout=CONNECT_TIMEOUT_S + 10)

    def forget(self, uuid: str) -> None:
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", uuid or ""):
            raise WifiError("Invalid saved connection")
        self._run("connection", "delete", "uuid", uuid, timeout=15)


def local_ip() -> str | None:
    """Primary IPv4 address without sending packets (UDP connect only selects a route)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))
        ip = s.getsockname()[0]
        return None if ip.startswith("0.") else ip
    except OSError:
        return None
    finally:
        s.close()
