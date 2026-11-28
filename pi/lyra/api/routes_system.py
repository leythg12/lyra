"""System + display settings for the touchscreen and lyra.local (registered by LocalApi).

  GET  /api/system                 timezone, NTP sync, verbose boot, SSH state, image/app version
  POST /api/system/timezone        {timezone}                   -> lyra-apply@timezone
  POST /api/system/verbose-boot    {enabled}                    -> lyra-apply@boot-verbose (next boot)
  POST /api/system/ssh             {enabled, password_auth?, add_key?}  -> lyra-apply@ssh
  GET  /api/display                display settings (idle clock, clock style, night schedule, ...)
  PATCH /api/display               partial update (validated)

Privileged changes are written as request files to /var/lib/lyra/system-requests/ and applied by
the root helper unit ``lyra-apply@<what>.service`` (polkit lets user ``lyra`` start only those).
All POST/PATCH routes have the usual X-Lyra-Local + optional PIN protection.
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
from pathlib import Path
from typing import Any, Callable

from .server import ApiError, json_response

DISPLAY_DEFAULTS: dict[str, Any] = {
    "idle_timeout_s": 120,          # idle clock after 2 min; 0 = never
    "clock_24h": True,
    "night_enabled": True,
    "night_start": "22:00",
    "night_end": "07:00",
    "night_off_delay_s": 30,        # in night mode the clock goes dark after this
    "night_now_until": None,        # ISO time: manual "Night mode now" until the next morning
    "brightness": 100,              # only used if the panel backlight is controllable
}
HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
TZ_RE = re.compile(r"^[A-Za-z0-9_+\-]+(/[A-Za-z0-9_+\-]+){0,2}$")


def _run(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=20)


class SystemSettings:
    def __init__(self, api: Any, runner: Callable[[list[str]], Any] = _run,
                 boot_dir: Path | None = None, zoneinfo: Path = Path("/usr/share/zoneinfo")):
        self.api = api
        self.run = runner
        self.boot_dir = boot_dir
        self.zoneinfo = zoneinfo
        self.req_dir = api.paths.root / "system-requests"

    # ---- helpers ------------------------------------------------------------------------
    def _request(self, what: str, data: dict) -> None:
        self.req_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.req_dir / f".{what}.tmp"
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(tmp, 0o640)
        os.replace(tmp, self.req_dir / f"{what}.json")
        res = self.run(["systemctl", "start", f"lyra-apply@{what}.service"])
        if getattr(res, "returncode", 0) != 0:
            err = (getattr(res, "stderr", "") or "").strip()
            raise ApiError(502, "apply_failed", f"could not apply {what}: {err[:200] or 'see journalctl -u lyra-apply@' + what}")

    def _cmdline(self) -> str:
        for d in ([self.boot_dir] if self.boot_dir else [Path("/boot/firmware"), Path("/boot")]):
            p = d / "cmdline.txt"
            if p.exists():
                return p.read_text(encoding="utf-8")
        return ""

    def timezone(self) -> str:
        try:
            link = os.readlink("/etc/localtime")
            if "zoneinfo/" in link:
                return link.split("zoneinfo/", 1)[1]
        except OSError:
            pass
        try:
            return Path("/etc/timezone").read_text(encoding="utf-8").strip() or "UTC"
        except OSError:
            return "UTC"

    @staticmethod
    def ntp_synced() -> bool:
        # systemd-timesyncd creates this file after the first successful synchronisation.
        return Path("/run/systemd/timesync/synchronized").exists()

    def ssh_state(self) -> dict:
        active = self.run(["systemctl", "is-active", "ssh.service"])
        enabled = self.run(["systemctl", "is-enabled", "ssh.service"])
        req = {}
        try:
            req = json.loads((self.req_dir / "ssh.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        return {"active": (getattr(active, "stdout", "") or "").strip() == "active",
                "enabled": (getattr(enabled, "stdout", "") or "").strip() == "enabled",
                "password_auth": bool(req.get("password_auth", False)),
                "keys": len(req.get("authorized_keys") or []), "ip": _ip()}

    def state(self) -> dict:
        cmd = self._cmdline()
        return {"timezone": self.timezone(), "ntp_synced": self.ntp_synced(),
                "verbose_boot": bool(cmd) and "quiet" not in cmd.split(),
                "ssh": self.ssh_state(), "version": _version(), "image_version": _image_version()}

    # ---- handlers -----------------------------------------------------------------------
    def h_get(self, body: dict, query: dict):
        return json_response(self.state())

    def h_action(self, action: str, body: dict, query: dict):
        if action == "timezone":
            tz = body.get("timezone")
            if set(body) - {"timezone"} or not isinstance(tz, str) or not TZ_RE.match(tz) or ".." in tz \
                    or not (self.zoneinfo / tz).is_file():
                raise ApiError(422, "validation_failed", "unknown timezone")
            self._request("timezone", {"timezone": tz})
        elif action == "verbose-boot":
            if set(body) != {"enabled"} or not isinstance(body["enabled"], bool):
                raise ApiError(422, "validation_failed", "enabled must be true or false")
            self._request("boot-verbose", {"verbose": body["enabled"]})
        elif action == "ssh":
            if set(body) - {"enabled", "password_auth", "add_key", "clear_keys"} or \
                    not isinstance(body.get("enabled"), bool):
                raise ApiError(422, "validation_failed", "enabled (bool) required")
            prev = {}
            try:
                prev = json.loads((self.req_dir / "ssh.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
            keys = [] if body.get("clear_keys") else list(prev.get("authorized_keys") or [])
            if body.get("add_key"):
                k = str(body["add_key"]).strip()
                from ..sys.apply import KEY_RE
                if not KEY_RE.match(k):
                    raise ApiError(422, "validation_failed", "paste one OpenSSH public key line (ssh-ed25519 AAAA...)")
                if k not in keys:
                    keys.append(k)
            pw = body.get("password_auth", prev.get("password_auth", False))
            if not isinstance(pw, bool):
                raise ApiError(422, "validation_failed", "password_auth must be a boolean")
            self._request("ssh", {"enabled": body["enabled"], "password_auth": pw, "authorized_keys": keys})
        else:
            raise ApiError(404, "not_found", "no such endpoint")
        return json_response(self.state())

    def display(self) -> dict:
        out = dict(DISPLAY_DEFAULTS)
        for k in DISPLAY_DEFAULTS:
            v = self.api.db.get_setting(f"display.{k}", "__unset__")
            if v != "__unset__":
                out[k] = v
        out["backlight_control"] = backlight_available()
        return out

    def h_display_get(self, body: dict, query: dict):
        return json_response(self.display())

    def h_display_patch(self, body: dict, query: dict):
        if not body or set(body) - set(DISPLAY_DEFAULTS):
            raise ApiError(422, "validation_failed", "unknown display setting")
        for k, v in body.items():
            if k == "idle_timeout_s" and not (isinstance(v, int) and not isinstance(v, bool) and
                                              (v == 0 or 30 <= v <= 3600)):
                raise ApiError(422, "validation_failed", "idle_timeout_s must be 0 (never) or 30-3600")
            if k in ("clock_24h", "night_enabled") and not isinstance(v, bool):
                raise ApiError(422, "validation_failed", f"{k} must be true or false")
            if k in ("night_start", "night_end") and not (isinstance(v, str) and HHMM.match(v)):
                raise ApiError(422, "validation_failed", f"{k} must be HH:MM")
            if k == "night_off_delay_s" and not (isinstance(v, int) and 5 <= v <= 600):
                raise ApiError(422, "validation_failed", "night_off_delay_s must be 5-600")
            if k == "night_now_until" and v is not None and not (isinstance(v, str) and len(v) <= 40):
                raise ApiError(422, "validation_failed", "night_now_until must be an ISO time or null")
            if k == "brightness" and not (isinstance(v, int) and 5 <= v <= 100):
                raise ApiError(422, "validation_failed", "brightness must be 5-100")
        for k, v in body.items():
            self.api.db.set_setting(f"display.{k}", v)
        return json_response(self.display())


def backlight_available() -> bool:
    """True if the kernel exposes a controllable backlight (``/sys/class/backlight/*``). The
    GeeekPi/piscreen 3.5" panel's backlight is wired to 3.3 V (always on), so LYRA emulates
    dimming with a dark theme and "screen off" with a black frame (docs/SCREEN.md)."""
    try:
        return any(Path("/sys/class/backlight").iterdir())
    except OSError:
        return False


def _ip() -> str | None:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def _version() -> str:
    from ..config import VERSION
    return VERSION


def _image_version() -> str | None:
    try:
        for line in Path("/etc/lyra-release").read_text(encoding="utf-8").splitlines():
            if line.startswith("LYRA_IMAGE_VERSION="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return None


def register(api: Any, route: Callable, route_raw: Callable) -> None:
    ss = SystemSettings(api)
    api.system_settings = ss
    route("GET", "/api/system", ss.h_get)
    route("POST", "/api/system/(timezone|verbose-boot|ssh)", ss.h_action)
    route("GET", "/api/display", ss.h_display_get)
    route("PATCH", "/api/display", ss.h_display_patch)
