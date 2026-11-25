"""Bluetooth error types and address validation.

Every Bluetooth address that reaches a subprocess command line goes through
:func:`normalize_address` first. The accepted form is exactly six colon-separated hex octets;
anything else (shell metacharacters, option-looking strings such as ``--help``, whitespace,
newlines) raises :class:`InvalidAddress` before any command is built.
"""
from __future__ import annotations

import re

ADDRESS_RE = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")


class BluetoothError(Exception):
    """Base class. ``code`` is a stable machine-readable string for the local API."""

    code = "bluetooth_error"

    def __init__(self, message: str, *, address: str | None = None):
        super().__init__(message)
        self.address = address


class InvalidAddress(BluetoothError, ValueError):
    code = "invalid_address"


class AdapterUnavailable(BluetoothError):
    """No controller, controller blocked by rfkill, or bluetoothd not running."""

    code = "adapter_unavailable"


class DeviceNotFound(BluetoothError):
    """BlueZ does not know the device (never discovered / expired / out of range)."""

    code = "device_not_found"


class PairingFailed(BluetoothError):
    code = "pairing_failed"


class ConnectionFailed(BluetoothError):
    code = "connection_failed"


BUSY_MESSAGE = "Speaker is busy — disconnect it from your phone and retry"
# BlueZ reasons meaning "the speaker refused because another host holds the link".
BUSY_MARKERS = ("br-connection-canceled", "br-connection-busy", "ConnectionAttemptFailed",
                "le-connection-abort-by-local")


class DeviceBusy(ConnectionFailed):
    """The speaker is still connected to another host (typically a phone)."""

    code = "device_busy"

    def __init__(self, message: str = BUSY_MESSAGE, *, address: str | None = None):
        super().__init__(message, address=address)


def is_busy_error(text: str) -> bool:
    return any(m.lower() in (text or "").lower() for m in BUSY_MARKERS)


def normalize_address(address: object) -> str:
    """Return the upper-case canonical address or raise :class:`InvalidAddress`."""
    if not isinstance(address, str):
        raise InvalidAddress("bluetooth address must be a string")
    candidate = address.strip().upper()
    # strip() only removes surrounding whitespace; the regex rejects anything embedded.
    if len(candidate) != 17 or not ADDRESS_RE.fullmatch(candidate):
        raise InvalidAddress("invalid bluetooth address (expected AA:BB:CC:DD:EE:FF)")
    return candidate


def is_valid_address(address: object) -> bool:
    try:
        normalize_address(address)
        return True
    except InvalidAddress:
        return False
