"""Parsers for ``bluetoothctl`` / ``bluealsactl`` text output.

bluetoothctl is meant for humans, so the parsers are deliberately forgiving:

* ANSI colour sequences, carriage returns and ``[bluetooth]#`` prompts are stripped
  (bluetoothctl prints them even in non-interactive mode on some versions);
* event lines (``[NEW]``, ``[CHG]``, ``[DEL]``) are ignored by the ``devices``/``info`` parsers;
* unknown keys are ignored, missing keys fall back to safe defaults;
* nested blocks (``MediaTransport1:``, ``Advertising Features:``) do not leak into the
  device's own fields (only the first occurrence of a top-level key is kept, except UUIDs).
"""
from __future__ import annotations

import re

from .backend import NON_AUDIO_ICONS, looks_like_audio

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[()][0-9A-Za-z]|\x01|\x02")
_PROMPT_RE = re.compile(r"^\s*\[[^\]]*\][#>]\s*")
_ADDR = r"[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}"
_DEVICE_LINE_RE = re.compile(rf"^Device ({_ADDR})(?: (.*))?$")
_EVENT_DEVICE_RE = re.compile(rf"^\[(NEW|CHG|DEL)\] Device ({_ADDR})(?: (.*))?$")
_UUID_RE = re.compile(r"\(([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\)")
_RSSI_RE = re.compile(r"\((-?\d+)\)\s*$|^(-?\d+)$")
_HEX_INT_RE = re.compile(r"^0x([0-9a-fA-F]+)")


def clean_lines(text: str) -> list[str]:
    """Strip colours/prompts/CRs; keep leading tabs (they mark nesting)."""
    out: list[str] = []
    for raw in (text or "").replace("\r\n", "\n").split("\n"):
        line = _ANSI_RE.sub("", raw)
        if "\r" in line:                      # prompt redraws: keep what follows the last CR
            line = line.rsplit("\r", 1)[-1]
        line = _PROMPT_RE.sub("", line)
        if line.strip():
            out.append(line.rstrip())
    return out


def _yes(value: str | None) -> bool:
    return (value or "").strip().lower() == "yes"


def _name_is_placeholder(address: str, name: str | None) -> bool:
    """BlueZ shows unnamed (usually BLE) devices with their address in dashed form."""
    if not name:
        return True
    return name.strip().upper().replace("-", ":") == address.upper()


def parse_devices(text: str) -> list[dict]:
    """``bluetoothctl devices`` → ``[{address, name}]`` (de-duplicated, order kept)."""
    seen: dict[str, dict] = {}
    for line in clean_lines(text):
        m = _DEVICE_LINE_RE.match(line.strip())
        if not m:
            continue
        addr = m.group(1).upper()
        name = (m.group(2) or "").strip()
        if addr not in seen:
            seen[addr] = {"address": addr,
                          "name": "" if _name_is_placeholder(addr, name) else name}
    return list(seen.values())


def parse_info(text: str) -> dict | None:
    """``bluetoothctl info <addr>`` → device dict (see backend module) or None if unknown."""
    lines = clean_lines(text)
    address = None
    fields: dict[str, str] = {}
    uuids: list[str] = []
    for line in lines:
        stripped = line.strip()
        if address is None:
            m = re.match(rf"^Device ({_ADDR})(?:\s|$)", stripped)
            if m and "not available" not in stripped:
                address = m.group(1).upper()
            continue
        depth = len(line) - len(line.lstrip("\t"))
        if not line.startswith("\t") and not line.startswith(" "):
            # A new top-level block (another device / controller) ends this one.
            break
        if depth >= 2:
            continue                                   # nested block contents
        if stripped.endswith(":") and ":" not in stripped[:-1]:
            continue                                   # nested header, e.g. "MediaTransport1:"
        if ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        key, value = key.strip(), value.strip()
        if key == "UUID":
            m = _UUID_RE.search(value)
            if m:
                uuids.append(m.group(1).lower())
            continue
        fields.setdefault(key, value)
    if address is None:
        return None
    name = fields.get("Alias") or fields.get("Name") or ""
    if _name_is_placeholder(address, name):
        name = ""
    icon = fields.get("Icon") or None
    rssi = None
    if "RSSI" in fields:
        m = _RSSI_RE.search(fields["RSSI"])
        if m:
            rssi = int(m.group(1) or m.group(2))
    battery = None
    if "Battery Percentage" in fields:        # "0x50 (80)" (BlueZ Battery1, needs a headset that reports it)
        m = re.search(r"\((\d{1,3})\)", fields["Battery Percentage"]) or \
            re.match(r"^0x([0-9a-fA-F]{1,2})\b", fields["Battery Percentage"])
        if m:
            raw = m.group(1)
            value = int(raw) if raw.isdigit() and "(" in fields["Battery Percentage"] else int(raw, 16)
            battery = value if 0 <= value <= 100 else None
    device_class = None
    if "Class" in fields:
        m = _HEX_INT_RE.match(fields["Class"])
        if m:
            device_class = int(m.group(1), 16)
    return {
        "address": address,
        "name": name,
        "paired": _yes(fields.get("Paired")),
        "trusted": _yes(fields.get("Trusted")),
        "connected": _yes(fields.get("Connected")),
        "blocked": _yes(fields.get("Blocked")),
        "rssi": rssi,
        "battery": battery,
        "icon": icon,
        "uuids": uuids,
        "audio_sink": looks_like_audio(icon, uuids, device_class)
                      and icon not in NON_AUDIO_ICONS,
    }


def parse_show(text: str) -> dict:
    """``bluetoothctl show`` → adapter dict. Missing controller → present=False."""
    lines = clean_lines(text)
    address = None
    fields: dict[str, str] = {}
    for line in lines:
        stripped = line.strip()
        if address is None:
            m = re.match(rf"^Controller ({_ADDR})", stripped)
            if m:
                address = m.group(1).upper()
            continue
        if not line.startswith(("\t", " ")):
            break
        if ":" in stripped:
            k, _, v = stripped.partition(":")
            fields.setdefault(k.strip(), v.strip())
    if address is None:
        return {"present": False, "powered": False, "discovering": False,
                "address": None, "blocked": False}
    power_state = fields.get("PowerState", "").lower()
    return {
        "present": True,
        "powered": _yes(fields.get("Powered")),
        "discovering": _yes(fields.get("Discovering")),
        "address": address,
        "blocked": "blocked" in power_state,
    }


def parse_scan_line(line: str) -> tuple[str, str, str] | None:
    """One line of ``scan on`` output → ``(event, address, rest)`` for device events."""
    for cleaned in clean_lines(line):
        m = _EVENT_DEVICE_RE.match(cleaned.strip())
        if m:
            return m.group(1), m.group(2).upper(), (m.group(3) or "").strip()
    return None


def bluez_error(text: str) -> str | None:
    """Extract ``org.bluez.Error.X [detail]`` or a ``Failed to ...`` message."""
    for line in clean_lines(text):
        m = re.search(r"(org\.bluez\.Error\.[A-Za-z]+(?:\s+[\w-]+)?)", line)
        if m:
            return m.group(1)
    for line in clean_lines(text):
        s = line.strip()
        if s.lower().startswith(("failed", "no default controller", "device ")) and (
                "fail" in s.lower() or "not available" in s.lower() or "no default" in s.lower()):
            return s
    return None


def parse_bluealsa_pcms(text: str, address: str) -> list[str]:
    """PCM object paths for ``address`` from ``bluealsactl list-pcms``/``bluealsa-cli list-pcms``."""
    token = "dev_" + address.upper().replace(":", "_")
    return [l.strip() for l in clean_lines(text)
            if token in l and "a2dp" in l.lower() and l.strip().startswith("/org/bluealsa/")]


def parse_bluealsa_codec(text: str) -> str | None:
    """``Selected codec: AAC`` (4.x) or ``Codec: SBC`` (3.x) → ``"AAC"``."""
    for key in ("selected codec", "codec"):
        for line in clean_lines(text):
            k, sep, v = line.strip().partition(":")
            if sep and k.strip().lower() == key and v.strip():
                return v.strip().split()[0]
    return None
