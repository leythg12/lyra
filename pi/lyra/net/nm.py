"""NetworkManager adapter (nmcli, argument lists only - never a shell) used only by lyra-net.

Everything that touches NetworkManager lives here so the rest of lyra-net is testable with a fake
runner. Passwords are passed to nmcli as arguments (that is nmcli's interface); they are never
logged (SECURITY.md SEC-18: argv is briefly visible to local users).
"""
from __future__ import annotations

import logging
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

log = logging.getLogger("lyra.net.nm")

HOTSPOT_PROFILE = "lyra-hotspot"
HOTSPOT_IP = "10.42.0.1"
HOTSPOT_CHANNEL = 6                    # 2.4 GHz, allowed in every regulatory domain (incl. "00")
CONNECT_TIMEOUT_S = 45


class NmError(Exception):
    """User-presentable failure (message is shown on screen / web)."""

    def __init__(self, message: str, code: str = "network_error"):
        super().__init__(message)
        self.code = code


@dataclass
class Network:
    ssid: str
    signal: int
    security: str
    in_use: bool = False
    saved: bool = False
    uuid: str | None = None
    bands: list = field(default_factory=list)   # ["2.4", "5"]

    @property
    def secured(self) -> bool:
        return bool(self.security) and self.security != "--"

    def to_json(self) -> dict:
        return {"ssid": self.ssid, "signal": self.signal, "secured": self.secured,
                "security": self.security, "in_use": self.in_use, "saved": self.saved, "uuid": self.uuid,
                "bars": signal_bars(self.signal), "bands": list(self.bands),
                "enterprise": "802.1X" in self.security}


@dataclass
class Observation:
    device: str | None             # wlan0
    device_state: str              # connected | connecting | disconnected | unavailable | unmanaged
    radio_on: bool
    active_name: str | None = None
    active_uuid: str | None = None
    extra: dict = field(default_factory=dict)

    @property
    def hotspot_active(self) -> bool:
        return self.active_name == HOTSPOT_PROFILE and self.device_state in ("connected", "connecting")

    @property
    def client_connected(self) -> bool:
        return (self.device_state == "connected" and bool(self.active_name)
                and self.active_name != HOTSPOT_PROFILE)


Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]


def _default_runner(argv: Sequence[str], timeout: float) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout,
                          env={"LC_ALL": "C", "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"})


def signal_bars(signal: int | None) -> int:
    if not signal:
        return 0
    return 4 if signal >= 75 else 3 if signal >= 55 else 2 if signal >= 35 else 1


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


def validate_ssid(ssid: object) -> str:
    if not isinstance(ssid, str) or not ssid.strip() or len(ssid.encode("utf-8")) > 32 \
            or any(ord(c) < 32 for c in ssid):
        raise NmError("Network name must be 1-32 characters", "validation_failed")
    return ssid


def validate_psk(psk: object) -> str:
    if not isinstance(psk, str):
        raise NmError("Invalid password", "validation_failed")
    if re.fullmatch(r"[0-9A-Fa-f]{64}", psk):
        return psk
    if not (8 <= len(psk) <= 63) or any(not (32 <= ord(c) <= 126) for c in psk):
        raise NmError("Password must be 8-63 characters (letters, digits, symbols)", "validation_failed")
    return psk


def validate_uuid(uuid: object) -> str:
    if not isinstance(uuid, str) or not re.fullmatch(r"[0-9a-fA-F-]{36}", uuid):
        raise NmError("Invalid saved network", "validation_failed")
    return uuid


_FRIENDLY = (
    ("Secrets were required", "Wrong password"),
    ("802-1x", "Enterprise (802.1X) networks are not supported"),
    ("No network with SSID", "Network not found - move closer and try again"),
    ("not authorized", "Not allowed to change Wi-Fi (polkit rule missing)"),
    ("Timeout", "Timed out while connecting"),
    ("timed out", "Timed out while connecting"),
    ("radio is disabled", "Wi-Fi is switched off"),
)


def friendly_error(text: str) -> str:
    for needle, message in _FRIENDLY:
        if needle.lower() in (text or "").lower():
            return message
    text = text.strip().splitlines()[-1] if (text or "").strip() else "nmcli failed"
    return text.replace("Error: ", "")[:160]


PROFILE_PREFIX = "lyra-wifi-"


def profile_name(ssid: str) -> str:
    """Stable, readable NM connection name for LYRA's profile of ``ssid``."""
    import hashlib
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", ssid).strip("-")[:24] or "net"
    return f"{PROFILE_PREFIX}{slug}-{hashlib.sha1(ssid.encode()).hexdigest()[:6]}"


def key_mgmt_for(security: str | None, password: str | None) -> str | None:
    """NetworkManager ``wifi-sec.key-mgmt`` for a scanned SECURITY string; None = open network.

    ""/"--" -> open; "WPA3" only -> "sae"; "WPA2 WPA3" (transition) and any WPA1/WPA2 -> "wpa-psk";
    802.1X (enterprise) is refused. Unknown security (typed SSID, hidden network): password ->
    wpa-psk, no password -> open."""
    sec = (security or "").upper().replace("--", "").strip()
    if "802.1X" in sec:
        raise NmError("Enterprise (802.1X) networks are not supported", "validation_failed")
    if "WEP" in sec and "WPA" not in sec:
        raise NmError("WEP networks are not supported (insecure)", "validation_failed")
    if not sec:
        if security is None:              # not from a scan: decide from the password
            return "wpa-psk" if password else None
        return None
    tokens = set(sec.split())
    if "WPA3" in tokens and not ({"WPA1", "WPA2", "WPA"} & tokens):
        return "sae"
    return "wpa-psk"


def freq_band(freq: str) -> str | None:
    m = re.match(r"(\d+)", freq or "")
    if not m:
        return None
    mhz = int(m.group(1))
    return "2.4" if mhz < 3000 else "5" if mhz < 5950 else "6"


class NM:
    def __init__(self, runner: Runner | None = None, nmcli: str | None = None, iw: str | None = None,
                 sysfs_rfkill: str = "/sys/class/rfkill"):
        self.runner = runner or _default_runner
        self.sysfs_rfkill = sysfs_rfkill
        self.nmcli = nmcli or shutil.which("nmcli") or "/usr/bin/nmcli"
        self.iw = iw or shutil.which("iw") or "/usr/sbin/iw"

    # ---- low level ------------------------------------------------------------------------
    def _run(self, *args: str, timeout: float = 15, check: bool = True, quiet_args: bool = False) -> str:
        argv = [self.nmcli, *args]
        try:
            res = self.runner(argv, timeout)
        except FileNotFoundError:
            raise NmError("NetworkManager (nmcli) is not installed", "unavailable") from None
        except subprocess.TimeoutExpired:
            raise NmError("Timed out while talking to NetworkManager", "timeout") from None
        if check and res.returncode != 0:
            what = args[0] if quiet_args or not args else " ".join(a for a in args[:3])
            log.info("nmcli %s failed (rc=%s): %s", what, res.returncode,
                     (res.stderr or res.stdout).strip()[:200])
            raise NmError(friendly_error(res.stderr or res.stdout))
        return res.stdout

    # ---- observation ----------------------------------------------------------------------
    def wifi_device(self) -> tuple[str | None, str, str | None]:
        """``(device, state, connection)`` of the first Wi-Fi interface. ``state`` is NM's first
        word: connected | connecting | disconnected | unavailable | unmanaged | ..."""
        out = self._run("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status", timeout=8)
        for line in out.splitlines():
            parts = split_terse(line)
            if len(parts) >= 4 and parts[1] == "wifi":
                return parts[0], parts[2].split(" ")[0], (parts[3] or None)
        return None, "unavailable", None

    def radio_on(self) -> bool:
        return self._run("-t", "radio", "wifi", timeout=5).strip().lower() == "enabled"

    def rfkill(self) -> dict:
        """Kernel rfkill state of the Wi-Fi radio from sysfs (readable without privileges):
        ``{present, soft_blocked, hard_blocked}``. Raspberry Pi OS soft-blocks Wi-Fi until a
        WLAN country is set - that is the classic "wlan0 unavailable" on first boot."""
        root = Path(self.sysfs_rfkill)
        found = {"present": False, "soft_blocked": False, "hard_blocked": False}
        try:
            entries = sorted(root.iterdir())
        except OSError:
            return found
        for d in entries:
            try:
                if (d / "type").read_text().strip() != "wlan":
                    continue
                found["present"] = True
                found["soft_blocked"] |= (d / "soft").read_text().strip() == "1"
                found["hard_blocked"] |= (d / "hard").read_text().strip() == "1"
            except OSError:
                continue
        return found

    def active_uuid(self, device: str) -> str | None:
        out = self._run("-t", "-f", "UUID,DEVICE", "connection", "show", "--active", timeout=8)
        for line in out.splitlines():
            parts = split_terse(line)
            if len(parts) >= 2 and parts[1] == device:
                return parts[0]
        return None

    def observe(self) -> Observation:
        radio = self.radio_on()
        dev, state, conn = self.wifi_device()
        uuid = self.active_uuid(dev) if (dev and conn) else None
        obs = Observation(dev, state, radio, conn, uuid)
        obs.extra["rfkill"] = self.rfkill()
        return obs

    def ip_address(self, device: str | None) -> str | None:
        if not device:
            return None
        try:
            out = self._run("-t", "-g", "IP4.ADDRESS", "device", "show", device, timeout=5)
        except NmError:
            return None
        for token in re.split(r"[\s|]+", out.strip()):
            if token:
                return token.split("/")[0]
        return None

    def station_count(self, device: str) -> int | None:
        """Clients associated to the hotspot (``iw dev <dev> station dump``); None if unknown."""
        try:
            res = self.runner([self.iw, "dev", device, "station", "dump"], 5)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return None
        if res.returncode != 0:
            return None
        return sum(1 for line in res.stdout.splitlines() if line.startswith("Station "))

    def regdomain(self) -> str | None:
        """Current kernel regulatory domain (``iw reg get``): "SA", or None for the world domain."""
        try:
            res = self.runner([self.iw, "reg", "get"], 5)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return None
        m = re.search(r"^country ([A-Z0-9]{2}):", res.stdout or "", re.M)
        return None if not m or m.group(1) == "00" else m.group(1)

    # ---- scanning ---------------------------------------------------------------------------
    def rescan(self) -> None:
        self._run("device", "wifi", "rescan", timeout=15)

    def scan_results(self, rescan: bool = False) -> list[Network]:
        """Visible networks, one entry per SSID (2.4 and 5 GHz merged, strongest signal kept).
        ``rescan=True`` makes nmcli trigger a scan and WAIT for its results; a separate
        ``device wifi rescan`` returns before the scan finished (field bug: empty list)."""
        out = self._run("-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY,FREQ", "device", "wifi", "list",
                        "--rescan", "yes" if rescan else "no", timeout=30 if rescan else 10)
        best: dict[str, Network] = {}
        bands: dict[str, set[str]] = {}
        for line in out.splitlines():
            parts = split_terse(line)
            if len(parts) < 4 or not parts[1]:
                continue
            try:
                sig = max(0, min(100, int(parts[2])))
            except ValueError:
                sig = 0
            band = freq_band(parts[4] if len(parts) > 4 else "")
            n = Network(parts[1], sig, parts[3].strip(), in_use=parts[0].strip() == "*")
            bands.setdefault(n.ssid, set())
            if band:
                bands[n.ssid].add(band)
            prev = best.get(n.ssid)
            if prev is None or n.in_use or (not prev.in_use and n.signal > prev.signal):
                best[n.ssid] = n
        for ssid, n in best.items():
            n.bands = sorted(bands.get(ssid, set()))
        return sorted(best.values(), key=lambda n: (not n.in_use, -n.signal, n.ssid.lower()))

    def saved_wifi(self) -> list[dict]:
        """Saved client Wi-Fi profiles ``[{name, uuid, ssid, origin}]`` (hotspot excluded).
        ``origin``: "netplan" (generated by netplan/cloud-init), "lyra" (ours) or "nm" (nmtui,
        nmcli, Imager keyfiles, ...)."""
        out = self._run("-t", "-f", "NAME,UUID,TYPE,FILENAME", "connection", "show", timeout=8)
        saved = []
        for line in out.splitlines():
            parts = split_terse(line)
            if len(parts) < 3 or parts[2] not in ("802-11-wireless", "wifi") or parts[0] == HOTSPOT_PROFILE:
                continue
            try:
                ssid = self._run("-t", "-g", "802-11-wireless.ssid", "connection", "show", "uuid", parts[1],
                                 timeout=5).strip()
            except NmError:
                ssid = parts[0]
            filename = parts[3] if len(parts) > 3 else ""
            origin = ("netplan" if parts[0].startswith("netplan-") or "/netplan" in filename
                      else "lyra" if parts[0].startswith(PROFILE_PREFIX) else "nm")
            saved.append({"name": parts[0], "uuid": parts[1], "ssid": ssid or parts[0], "origin": origin})
        return saved

    # ---- client actions -----------------------------------------------------------------------
    def set_radio(self, on: bool) -> None:
        self._run("radio", "wifi", "on" if on else "off", timeout=10)

    def ensure_profile(self, ssid: str, password: str | None, security: str | None,
                       device: str | None, hidden: bool = False) -> str:
        """Create or update LYRA's explicit profile for ``ssid`` and return its UUID.

        Never ``nmcli device wifi connect``: it reuses whatever profile already exists for the
        SSID - in the field a netplan/cloud-init one without key-mgmt ->
        "802-11-wireless-security.key-mgmt: property is missing". The key management is derived
        from the scanned security (open / WPA-PSK / WPA2+WPA3 transition / WPA3-SAE). An existing
        LYRA or nmtui/nmcli profile for the same SSID is updated in place; netplan-generated
        profiles are left alone (lyra.net.importer converts them at boot) and ours gets a higher
        autoconnect priority. No band/BSSID lock: the same SSID on 2.4 and 5 GHz just works."""
        ssid = validate_ssid(ssid)
        km = key_mgmt_for(security, password)
        if km is not None and password is None:
            raise NmError("This network needs a password", "validation_failed")
        if km is not None:
            password = validate_psk(password)
        settings = ["802-11-wireless.ssid", ssid, "802-11-wireless.mode", "infrastructure",
                    "connection.autoconnect", "yes", "connection.autoconnect-priority", "10",
                    "connection.autoconnect-retries", "0", "802-11-wireless.hidden", "yes" if hidden else "no"]
        if km is not None:
            settings += ["wifi-sec.key-mgmt", km, "wifi-sec.psk", password]
            if km == "sae":
                settings += ["wifi-sec.pmf", "required"]
        existing = [p for p in self.saved_wifi() if p["ssid"] == ssid and p["origin"] != "netplan"]
        if existing:
            uuid = existing[0]["uuid"]
            if km is None:     # open network: drop any stale security section
                self._run("connection", "modify", "uuid", uuid, "remove", "802-11-wireless-security",
                          timeout=15, check=False)
            self._run("connection", "modify", "uuid", uuid, *settings, timeout=15, quiet_args=True)
            for dup in existing[1:]:                         # one profile per SSID
                self._run("connection", "delete", "uuid", dup["uuid"], timeout=15, check=False)
            return uuid
        name = profile_name(ssid)
        out = self._run("connection", "add", "type", "wifi", "ifname", device or "*", "con-name", name,
                        *settings, timeout=15, quiet_args=True)
        m = re.search(r"\(([0-9a-fA-F-]{36})\)", out)
        if m:
            return m.group(1)
        for p in self.saved_wifi():
            if p["name"] == name:
                return p["uuid"]
        raise NmError("NetworkManager did not create the profile")

    def connect_new(self, ssid: str, password: str | None, device: str | None,
                    security: str | None = None, hidden: bool = False) -> str:
        """Explicit profile + ``connection up``; returns the profile UUID."""
        uuid = self.ensure_profile(ssid, password, security, device, hidden)
        self._run("--wait", str(CONNECT_TIMEOUT_S), "connection", "up", "uuid", uuid,
                  timeout=CONNECT_TIMEOUT_S + 15, quiet_args=True)
        return uuid

    def connect_saved(self, uuid: str) -> None:
        self._run("--wait", str(CONNECT_TIMEOUT_S), "connection", "up", "uuid", validate_uuid(uuid),
                  timeout=CONNECT_TIMEOUT_S + 15)

    def delete(self, uuid: str) -> None:
        self._run("connection", "delete", "uuid", validate_uuid(uuid), timeout=15)

    # ---- hotspot ------------------------------------------------------------------------------
    def hotspot_exists(self) -> bool:
        out = self._run("-t", "-f", "NAME", "connection", "show", timeout=8)
        return HOTSPOT_PROFILE in out.splitlines()

    def ensure_hotspot(self, ssid: str, password: str, device: str | None) -> None:
        """Create or update the AP profile: WPA2-PSK (CCMP), 2.4 GHz channel 6, shared IPv4
        (NetworkManager's own dnsmasq: DHCP + DNS + NAT), never autoconnected by NM itself."""
        ssid, password = validate_ssid(ssid), validate_psk(password)
        settings = ["802-11-wireless.ssid", ssid, "802-11-wireless.mode", "ap",
                    "802-11-wireless.band", "bg", "802-11-wireless.channel", str(HOTSPOT_CHANNEL),
                    "ipv4.method", "shared", "ipv4.addresses", f"{HOTSPOT_IP}/24",
                    "ipv6.method", "disabled",
                    "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password,
                    "wifi-sec.proto", "rsn", "wifi-sec.pairwise", "ccmp", "wifi-sec.group", "ccmp",
                    "wifi-sec.pmf", "disable",          # brcmfmac AP + many phones: PMF off is the reliable setting
                    "connection.autoconnect", "no"]
        if self.hotspot_exists():
            self._run("connection", "modify", HOTSPOT_PROFILE, *settings, timeout=15, quiet_args=True)
        else:
            self._run("connection", "add", "type", "wifi", "ifname", device or "*", "con-name", HOTSPOT_PROFILE,
                      *settings, timeout=15, quiet_args=True)

    def hotspot_up(self) -> None:
        self._run("--wait", "30", "connection", "up", "id", HOTSPOT_PROFILE, timeout=45)

    def hotspot_down(self) -> None:
        self._run("connection", "down", "id", HOTSPOT_PROFILE, timeout=20, check=False)
