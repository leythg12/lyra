"""Bluetooth management for the touchscreen.

Design note: lyra-core already owns BlueZ (``lyra.bluetooth.BluetoothManager``): it remembers the
preferred speaker, auto-reconnects it, enforces one sink at a time and switches the MPD output.
If the screen drove ``bluetoothctl`` itself, those two would fight (e.g. the core reconnecting a
device the screen just disconnected). So the screen calls the same local API endpoints the
lyra.local web UI uses; the result is identical behaviour from both places.
"""
from __future__ import annotations

from dataclasses import dataclass

from .api_client import ApiError, LocalApi, Unreachable

SCAN_SECONDS = 12


class BtError(Exception):
    """User-presentable failure."""


@dataclass
class BtDevice:
    address: str
    name: str
    paired: bool
    trusted: bool
    connected: bool
    rssi: int | None
    battery: int | None
    preferred: bool

    @classmethod
    def from_api(cls, d: dict) -> "BtDevice":
        return cls(d.get("address", ""), d.get("name") or d.get("address", "?"), bool(d.get("paired")),
                   bool(d.get("trusted")), bool(d.get("connected")), d.get("rssi"), d.get("battery"),
                   bool(d.get("preferred")))

    @property
    def status_text(self) -> str:
        if self.connected:
            return "Connected" + (f" · {self.battery}%" if self.battery is not None else "")
        if self.paired:
            return "Paired"
        return "Tap to pair"


@dataclass
class BtState:
    enabled: bool
    powered: bool
    discovering: bool
    devices: list[BtDevice]
    available: bool = True
    error: str | None = None

    @property
    def connected(self) -> BtDevice | None:
        return next((d for d in self.devices if d.connected), None)


@dataclass
class PairResult:
    paired: bool
    trusted: bool
    connected: bool
    device: BtDevice | None
    error: str | None = None

    @property
    def steps(self) -> list[tuple[str, bool]]:
        return [("Pair", self.paired), ("Trust", self.trusted), ("Connect", self.connected)]


def _msg(e: Exception) -> str:
    if isinstance(e, Unreachable):
        return "LYRA core is not responding"
    if isinstance(e, ApiError):
        return {
            "adapter_unavailable": "Bluetooth adapter unavailable",
            "pairing_failed": "Pairing refused - put the device in pairing mode",
            "device_not_found": "Device not found - is it in pairing mode and close by?",
            "connection_failed": "Could not connect - is the device on and in range?",
            # BlueZ br-connection-canceled: the speaker still holds a link to another host
            "device_busy": "Speaker is busy - disconnect it from your phone and retry",
        }.get(e.code, str(e))
    return str(e)


class BluetoothControl:
    def __init__(self, api: LocalApi):
        self.api = api

    def state(self) -> BtState:
        try:
            data = self.api.bt_devices()
        except (ApiError, Unreachable) as e:
            return BtState(False, False, False, [], available=False, error=_msg(e))
        a = data.get("adapter") or {}
        devices = [BtDevice.from_api(d) for d in data.get("items", [])]
        return BtState(a.get("enabled", True) is not False, bool(a.get("powered")),
                       bool(a.get("discovering")), devices, error=a.get("error"))

    def scan(self, seconds: int = SCAN_SECONDS) -> None:
        self._call("scan", seconds=seconds, timeout=10)

    def pair(self, address: str) -> PairResult:
        """Pair + trust + connect (lyra-core does the three steps and switches output)."""
        try:
            d = BtDevice.from_api(self.api.bt_action("pair", address, timeout=90))
        except (ApiError, Unreachable) as e:
            dev = next((x for x in self.state().devices if x.address == address), None)
            return PairResult(bool(dev and dev.paired), bool(dev and dev.trusted),
                              bool(dev and dev.connected), dev, _msg(e))
        return PairResult(d.paired, d.trusted, d.connected, d,
                          None if d.connected else "Paired, but the connection did not come up")

    def connect(self, address: str) -> BtDevice:
        return BtDevice.from_api(self._call("connect", address, timeout=60))

    def disconnect(self, address: str) -> None:
        self._call("disconnect", address, timeout=30)

    def forget(self, address: str) -> None:
        self._call("forget", address, timeout=30)

    def set_power(self, on: bool) -> None:
        self._call("power", on=bool(on), timeout=20)

    def _call(self, action: str, address: str | None = None, timeout: float = 30, **extra) -> dict:
        try:
            return self.api.bt_action(action, address, timeout=timeout, **extra)
        except (ApiError, Unreachable) as e:
            raise BtError(_msg(e)) from None
