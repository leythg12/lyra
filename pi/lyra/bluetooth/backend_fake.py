"""Stateful simulated Bluetooth adapter.

Used by the unit tests and to run the whole stack on a PC (``bluetooth_backend = fake``).
Devices are scriptable::

    fake = FakeBluetoothBackend()
    fake.add_device("00:1B:66:A1:B2:C3", "MOMENTUM 4", icon="audio-headset")
    fake.set_in_range(addr, False)      # walk away: connect fails, a live link drops
    fake.drop_connection(addr)          # link lost (battery died, out of range)
    fake.set_refuse_pairing(addr)       # pairing attempts fail
    fake.peer_connect(addr)             # headphones reconnect on their own when switched on

All methods are thread-safe. ``calls`` records every action for assertions.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Callable

from .backend import BluetoothBackend, looks_like_audio
from .errors import (AdapterUnavailable, ConnectionFailed, DeviceBusy, DeviceNotFound, PairingFailed,
                     normalize_address)


@dataclass
class FakeDevice:
    address: str
    name: str
    icon: str | None = "audio-headphones"
    audio: bool = True
    in_range: bool = True
    discovered: bool = False     # known to "BlueZ" (scanned at least once or paired)
    paired: bool = False
    trusted: bool = False
    connected: bool = False
    refuse_pairing: bool = False
    refuse_connect: bool = False
    busy_with_other_host: bool = False   # simulates br-connection-canceled (speaker held by a phone)
    rssi: int | None = -60
    battery: int | None = None
    codec: str | None = "SBC"
    uuids: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        uuids = list(self.uuids) or (["0000110b-0000-1000-8000-00805f9b34fb"] if self.audio else [])
        return {"address": self.address, "name": self.name, "paired": self.paired,
                "trusted": self.trusted, "connected": self.connected, "blocked": False,
                "rssi": self.rssi if (self.in_range and not self.connected) else None,
                "icon": self.icon, "uuids": uuids,
                "battery": self.battery if self.connected else None,
                "audio_sink": looks_like_audio(self.icon, uuids)}


class FakeBluetoothBackend(BluetoothBackend):
    name = "fake"

    def __init__(self, *, present: bool = True, powered: bool = True, blocked: bool = False,
                 address: str = "DC:A6:32:00:00:01"):
        self._lock = threading.RLock()
        self.present = present
        self.powered = powered
        self.blocked = blocked
        self.discovering = False
        self.address = address
        self.devs: dict[str, FakeDevice] = {}
        self.calls: list[tuple] = []
        self.fail_next: dict[str, Exception] = {}   # method name → exception to raise once

    @classmethod
    def with_demo_devices(cls) -> "FakeBluetoothBackend":
        f = cls()
        f.add_device("00:1B:66:A1:B2:C3", "Demo Headphones", icon="audio-headphones",
                     discovered=True)
        f.add_device("4C:87:5D:12:34:56", "Demo Speaker", icon="audio-card", discovered=True)
        f.add_device("F8:4E:17:AA:01:02", "Someone's Phone", icon="phone", audio=False,
                     discovered=True)
        return f

    # ---- scripting ----------------------------------------------------------------------
    def add_device(self, address: str, name: str, **kw) -> FakeDevice:
        addr = normalize_address(address)
        with self._lock:
            d = FakeDevice(addr, name, **kw)
            self.devs[addr] = d
            return d

    def set_in_range(self, address: str, in_range: bool) -> None:
        with self._lock:
            d = self.devs[normalize_address(address)]
            d.in_range = in_range
            if not in_range:
                d.connected = False

    def drop_connection(self, address: str) -> None:
        with self._lock:
            self.devs[normalize_address(address)].connected = False

    def peer_connect(self, address: str) -> None:
        with self._lock:
            d = self.devs[normalize_address(address)]
            if d.paired and d.trusted and d.in_range:
                d.connected = True
                d.discovered = True

    def set_refuse_pairing(self, address: str, refuse: bool = True) -> None:
        with self._lock:
            self.devs[normalize_address(address)].refuse_pairing = refuse

    def _maybe_fail(self, method: str) -> None:
        exc = self.fail_next.pop(method, None)
        if exc is not None:
            raise exc

    def _known(self, address: str) -> FakeDevice:
        addr = normalize_address(address)
        d = self.devs.get(addr)
        if d is None or not (d.discovered or d.paired):
            raise DeviceNotFound("device not found", address=addr)
        return d

    def _check_adapter(self) -> None:
        if not self.present or self.blocked or not self.powered:
            raise AdapterUnavailable("adapter unavailable")

    # ---- BluetoothBackend ---------------------------------------------------------------
    def adapter(self) -> dict:
        with self._lock:
            return {"present": self.present, "powered": self.powered and self.present,
                    "discovering": self.discovering, "address": self.address if self.present else None,
                    "blocked": self.blocked}

    def ensure_powered(self) -> dict:
        with self._lock:
            self.calls.append(("ensure_powered",))
            if not self.present:
                raise AdapterUnavailable("no Bluetooth controller found")
            self.blocked = False          # simulated successful rfkill unblock
            self.powered = True
            return self.adapter()

    def power_off(self) -> None:
        with self._lock:
            self.calls.append(("power_off",))
            self.powered = False
            self.discovering = False
            for d in self.devs.values():
                d.connected = False

    def devices(self) -> list[dict]:
        with self._lock:
            return [d.as_dict() for d in self.devs.values() if d.discovered or d.paired]

    def info(self, address: str) -> dict | None:
        with self._lock:
            d = self.devs.get(normalize_address(address))
            return d.as_dict() if d and (d.discovered or d.paired) else None

    def connected_devices(self) -> list[dict]:
        with self._lock:
            self._maybe_fail("connected_devices")
            return [d.as_dict() for d in self.devs.values() if d.connected]

    def scan(self, seconds: int, on_found: Callable[[dict], None]) -> None:
        with self._lock:
            self.calls.append(("scan", seconds))
            self._check_adapter()
            self.discovering = True
            found = []
            for d in self.devs.values():
                if d.in_range and not d.connected:
                    d.discovered = True
                    found.append({"address": d.address, "name": d.name})
        try:
            for f in found:
                on_found(f)
        finally:
            with self._lock:
                self.discovering = False

    def pair(self, address: str) -> None:
        with self._lock:
            self.calls.append(("pair", address))
            self._check_adapter()
            self._maybe_fail("pair")
            d = self._known(address)
            if not d.in_range:
                raise DeviceNotFound("device went away during pairing", address=d.address)
            if d.refuse_pairing:
                raise PairingFailed("pairing refused or failed: org.bluez.Error.AuthenticationFailed",
                                    address=d.address)
            d.paired = True

    def trust(self, address: str) -> None:
        with self._lock:
            self.calls.append(("trust", address))
            self._known(address).trusted = True

    def connect(self, address: str) -> None:
        with self._lock:
            self.calls.append(("connect", address))
            self._check_adapter()
            self._maybe_fail("connect")
            d = self._known(address)
            if not d.in_range:
                raise ConnectionFailed("device unreachable (switched off or out of range)",
                                       address=d.address)
            if d.busy_with_other_host:
                raise DeviceBusy(address=d.address)
            if d.refuse_connect or not d.paired:
                raise ConnectionFailed("connect failed: org.bluez.Error.Failed", address=d.address)
            d.connected = True

    def disconnect(self, address: str) -> None:
        with self._lock:
            self.calls.append(("disconnect", address))
            d = self.devs.get(normalize_address(address))
            if d:
                d.connected = False

    def remove(self, address: str) -> None:
        with self._lock:
            self.calls.append(("remove", address))
            d = self.devs.get(normalize_address(address))
            if d:
                d.connected = d.paired = d.trusted = False
                d.discovered = False

    def codec(self, address: str) -> str | None:
        with self._lock:
            d = self.devs.get(normalize_address(address))
            return d.codec if d and d.connected else None
