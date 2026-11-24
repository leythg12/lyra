"""Abstract Bluetooth backend used by :class:`lyra.bluetooth.manager.BluetoothManager`.

A backend talks to the Bluetooth stack and nothing else: no database, no policy, no events.
All addresses passed in are already normalized by the manager, but production backends must
re-validate them anyway (defence in depth, they end up on a command line).

Device dicts returned by backends have these keys::

    {"address": "AA:BB:CC:DD:EE:FF", "name": str, "paired": bool, "trusted": bool,
     "connected": bool, "rssi": int | None, "icon": str | None, "audio_sink": bool}

``audio_sink`` is True when the device advertises the A2DP sink UUID (0000110b) or its icon /
class says it is an audio device. It is ``None``-free: unknown means False.
"""
from __future__ import annotations

from typing import Callable

AUDIO_SINK_UUID = "0000110b-0000-1000-8000-00805f9b34fb"
AUDIO_ICONS = frozenset({"audio-headphones", "audio-headset", "audio-card", "audio-speakers"})
# Icons that are certainly not something we can play music to.
NON_AUDIO_ICONS = frozenset({"phone", "computer", "input-keyboard", "input-mouse",
                             "input-gaming", "input-tablet", "printer", "camera-photo",
                             "camera-video", "network-wireless", "modem", "video-display"})


class BluetoothBackend:
    """Interface. Methods raise :mod:`lyra.bluetooth.errors` exceptions on failure."""

    name = "abstract"

    def adapter(self) -> dict:
        """``{"present": bool, "powered": bool, "discovering": bool, "address": str|None,
        "blocked": bool}``. Never raises."""
        raise NotImplementedError

    def ensure_powered(self) -> dict:
        """Unblock (rfkill) and power the adapter on if needed. Returns :meth:`adapter`.
        Raises AdapterUnavailable if it cannot be made usable."""
        raise NotImplementedError

    def power_off(self) -> None:
        """Power the adapter off (user switched Bluetooth off). Pairings are kept by BlueZ."""
        raise NotImplementedError

    def devices(self) -> list[dict]:
        """All devices BlueZ currently knows (paired + recently discovered)."""
        raise NotImplementedError

    def info(self, address: str) -> dict | None:
        """One device or ``None`` if BlueZ does not know it."""
        raise NotImplementedError

    def connected_devices(self) -> list[dict]:
        """Devices with an active connection. Called every poll interval: keep it cheap."""
        raise NotImplementedError

    def scan(self, seconds: int, on_found: Callable[[dict], None]) -> None:
        """Run discovery for ``seconds`` (BLOCKING; the manager calls it from a thread) and call
        ``on_found(device_dict)`` for every device seen."""
        raise NotImplementedError

    def pair(self, address: str) -> None:
        raise NotImplementedError

    def trust(self, address: str) -> None:
        raise NotImplementedError

    def connect(self, address: str) -> None:
        raise NotImplementedError

    def disconnect(self, address: str) -> None:
        raise NotImplementedError

    def remove(self, address: str) -> None:
        raise NotImplementedError

    def codec(self, address: str) -> str | None:
        """Negotiated A2DP codec if it can be determined (optional), else None."""
        return None


def looks_like_audio(icon: str | None, uuids: list[str] | tuple[str, ...] = (),
                     device_class: int | None = None) -> bool:
    if any(u.lower().startswith("0000110b") for u in uuids):
        return True
    if icon in AUDIO_ICONS:
        return True
    if device_class is not None and (device_class >> 8) & 0x1F == 0x04:  # major: Audio/Video
        return True
    return False
