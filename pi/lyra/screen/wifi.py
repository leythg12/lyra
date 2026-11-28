"""Wi-Fi + hotspot for the touchscreen, through lyra-core's /api/network/* only.

lyra-net is the single owner of network state (mode watchdog, hotspot profile, joins with
automatic fallback). The screen never runs nmcli itself any more - same reasoning as Bluetooth:
two owners would fight (e.g. the screen joining a network while lyra-net restarts the hotspot).
"""
from __future__ import annotations

import socket

from .api_client import ApiError, LocalApi, Unreachable

MODES = (("auto", "Auto"), ("client", "Wi-Fi only"), ("hotspot", "Hotspot"))


class WifiError(Exception):
    """User-presentable failure."""


def signal_bars(signal: int | None) -> int:
    if not signal:
        return 0
    return 4 if signal >= 75 else 3 if signal >= 55 else 2 if signal >= 35 else 1


def _msg(e: Exception) -> str:
    if isinstance(e, Unreachable):
        return "LYRA core is not responding"
    if isinstance(e, ApiError) and e.code == "unavailable":
        return "Network service is starting - try again in a moment"
    return str(e)


class NetworkControl:
    def __init__(self, api: LocalApi):
        self.api = api

    def _call(self, fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except (ApiError, Unreachable) as e:
            raise WifiError(_msg(e)) from None

    def status(self) -> dict:
        return self._call(self.api.network)

    def scan(self) -> dict:
        return self._call(self.api.network_action, "scan", timeout=45)

    def join(self, ssid: str | None = None, password: str | None = None, uuid: str | None = None) -> dict:
        body = {k: v for k, v in (("ssid", ssid), ("password", password), ("uuid", uuid)) if v}
        return self._call(self.api.network_action, "connect", **body)

    def forget(self, uuid: str) -> dict:
        return self._call(self.api.network_action, "forget", uuid=uuid)

    def set_mode(self, mode: str) -> dict:
        return self._call(self.api.network_action, "mode", mode=mode)

    def set_country(self, country: str) -> dict:
        return self._call(self.api.network_action, "country", country=country, timeout=30)

    def set_radio(self, on: bool) -> dict:
        return self._call(self.api.network_action, "radio", on=bool(on), timeout=30)

    def hotspot(self, start: bool) -> dict:
        return self._call(self.api.hotspot_action, "start" if start else "stop")

    def configure_hotspot(self, ssid: str | None = None, password: str | None = None) -> dict:
        body = {k: v for k, v in (("ssid", ssid), ("password", password)) if v is not None}
        return self._call(self.api.hotspot_action, "config", **body)

    def reveal(self) -> dict:
        return self._call(self.api.hotspot_action, "reveal", timeout=10)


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
