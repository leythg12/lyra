"""Bluetooth manager: policy on top of a :class:`~lyra.bluetooth.backend.BluetoothBackend`.

Responsibilities
* merge what BlueZ knows with the ``bt_devices`` table (the table survives BlueZ cache loss);
* pairing (pair + trust + connect), connect / disconnect / forget, persistence of the
  *preferred* device (``bt_devices.preferred`` + setting ``audio.bt_address``);
* a background monitor thread that polls the backend every ``poll_interval`` seconds, emits
  ``connected`` / ``disconnected`` events and auto-reconnects the preferred device:

  - at boot: immediately, then after 5 s, 15 s, 60 s;
  - after an *unexpected* disconnect: after 5 s, 15 s, 60 s;
  - afterwards every 5 min, but only while the device is still preferred and the user's output
    preference (setting ``audio.output``) is ``bluetooth``.

* single-sink policy: bluealsa's ``DEV=00:00:00:00:00:00`` PCM means "most recently connected
  device", so while the preferred sink is connected and output is bluetooth, any *other* audio
  sink that connects is disconnected again (otherwise audio could jump to it).

Events (``on_event(event, data)`` and every :meth:`add_listener` callback, called from the
monitor thread or the caller's thread, never while internal locks are held):

=================  =====================================================================
``connected``      ``{"address", "name", "preferred": bool}``
``disconnected``   ``{"address", "name", "preferred": bool, "expected": bool}``
                   (``expected`` = initiated by LYRA: user disconnect/forget/single-sink)
``discovered``     ``{"address", "name"}`` during :meth:`scan`
``pair_failed``    ``{"address", "error", "code"}``
=================  =====================================================================

Wiring in lyra-core (the output manager needs the BT manager and vice versa)::

    bt = BluetoothManager(db, create_backend(config))
    outputs = OutputManager(db, mpd, bt, on_output_lost=player.pause_for_output_loss)
    bt.add_listener(outputs.on_bluetooth_event)
    outputs.restore(); bt.start()
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from ..db import utc_now
from .backend import NON_AUDIO_ICONS, BluetoothBackend
from .errors import (AdapterUnavailable, BluetoothError, ConnectionFailed, DeviceBusy, DeviceNotFound,
                     normalize_address)

log = logging.getLogger("lyra.bluetooth")

EventCallback = Callable[[str, dict], None]

POLL_INTERVAL_S = 5.0
DISCONNECT_RETRY_DELAYS_S = (5.0, 15.0, 60.0)
BOOT_RETRY_DELAYS_S = (0.0, 5.0, 15.0, 60.0)
STEADY_RETRY_S = 300.0
SCAN_MIN_S, SCAN_MAX_S = 5, 30
PAIR_DISCOVERY_S = 10


def create_backend(config: Any) -> BluetoothBackend:
    """``config.bluetooth_backend`` (or a plain string): ``"bluetoothctl"`` | ``"fake"``."""
    kind = config if isinstance(config, str) else getattr(config, "bluetooth_backend", "bluetoothctl")
    kind = (kind or "bluetoothctl").strip().lower()
    if kind == "fake":
        from .backend_fake import FakeBluetoothBackend
        return FakeBluetoothBackend.with_demo_devices()
    if kind == "bluetoothctl":
        from .backend_bluetoothctl import BluetoothctlBackend
        return BluetoothctlBackend()
    raise ValueError(f"unknown bluetooth_backend {kind!r} (expected 'bluetoothctl' or 'fake')")


@dataclass
class _Reconnect:
    address: str
    schedule: tuple[float, ...]
    attempt: int
    next_at: float
    reason: str


class BluetoothManager:
    def __init__(self, db, backend: BluetoothBackend, on_event: EventCallback | None = None, *,
                 clock: Callable[[], float] = time.monotonic,
                 poll_interval: float = POLL_INTERVAL_S):
        self.db = db
        self.backend = backend
        self.on_event = on_event
        self.clock = clock
        self.poll_interval = poll_interval
        self._listeners: list[EventCallback] = []
        self._lock = threading.RLock()          # protects the fields below
        self._op_lock = threading.Lock()        # serializes state-changing backend calls
        self._connected: dict[str, dict] = {}   # last observed connected devices
        self._primed = False                    # first poll done
        self._expected: set[str] = set()        # disconnects initiated by us
        self._reconnect: _Reconnect | None = None
        self._scan_thread: threading.Thread | None = None
        self._scanning = False
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._adapter_ready = False
        self._last_adapter_warning = -1e9

    # ---- events -------------------------------------------------------------------------
    def add_listener(self, fn: EventCallback) -> None:
        with self._lock:
            if fn not in self._listeners:
                self._listeners.append(fn)

    def remove_listener(self, fn: EventCallback) -> None:
        with self._lock:
            if fn in self._listeners:
                self._listeners.remove(fn)

    def _emit(self, event: str, data: dict) -> None:
        with self._lock:
            targets = ([self.on_event] if self.on_event else []) + list(self._listeners)
        for fn in targets:
            try:
                fn(event, dict(data))
            except Exception:  # noqa: BLE001 — a listener must never break BT handling
                log.exception("bluetooth event listener failed for %s", event)

    # ---- lifecycle ----------------------------------------------------------------------
    def start(self) -> None:
        """Start the monitor thread (non-blocking). Schedules the boot reconnect."""
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            pref = self.preferred_address()
            if pref:
                self._reconnect = _Reconnect(pref, BOOT_RETRY_DELAYS_S, 0,
                                             self.clock() + BOOT_RETRY_DELAYS_S[0], "boot")
            self._thread = threading.Thread(target=self._run, name="lyra-bt-monitor", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=10)
        self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 — the monitor must survive anything
                log.exception("bluetooth monitor tick failed")
            self._stop.wait(self.poll_interval)

    # ---- monitor ------------------------------------------------------------------------
    def _ensure_adapter(self) -> bool:
        try:
            self.backend.ensure_powered()
            self._adapter_ready = True
        except BluetoothError as e:
            self._adapter_ready = False
            now = self.clock()
            if now - self._last_adapter_warning > 300:
                log.warning("bluetooth adapter unavailable: %s", e)
                self._last_adapter_warning = now
        return self._adapter_ready

    def enabled(self) -> bool:
        """User switch (setting ``bluetooth.enabled``, default on). Off = adapter powered down,
        no polling side effects, no auto-reconnect."""
        return self.db.get_setting("bluetooth.enabled", True) is not False

    def set_power(self, on: bool) -> dict:
        """Switch Bluetooth on/off (touchscreen / local UI). Persisted across reboots."""
        if on:
            self.db.set_setting("bluetooth.enabled", True)
            with self._op_lock:
                self.backend.ensure_powered()
            self._adapter_ready = True
            pref = self.preferred_address()
            with self._lock:
                if pref and pref not in self._connected:
                    self._reconnect = _Reconnect(pref, BOOT_RETRY_DELAYS_S, 0,
                                                 self.clock() + BOOT_RETRY_DELAYS_S[0], "bluetooth on")
            return self.adapter()
        self.db.set_setting("bluetooth.enabled", False)
        with self._lock:
            self._reconnect = None
            was_connected = list(self._connected)
            self._expected.update(was_connected)
        with self._op_lock:
            self.backend.power_off()
        self._adapter_ready = False
        for addr in was_connected:
            self._mark_disconnected(addr, expected=True)
        return self.adapter()

    def tick(self) -> None:
        """One monitor iteration (public so tests can drive it with a fake clock)."""
        if not self.enabled():
            return
        if not self._adapter_ready and not self._ensure_adapter():
            self._maybe_reconnect()   # still advances the retry schedule
            return
        try:
            current = {d["address"]: d for d in self.backend.connected_devices()}
        except AdapterUnavailable:
            self._adapter_ready = False
            return
        except BluetoothError as e:
            log.debug("connected_devices failed: %s", e)
            return
        events: list[tuple[str, dict]] = []
        pref = self.preferred_address()
        with self._lock:
            prev = self._connected
            for addr in current.keys() - prev.keys():
                dev = current[addr]
                self._touch_connected(addr, dev)
                if self._reconnect and self._reconnect.address == addr:
                    self._reconnect = None
                events.append(("connected", {"address": addr, "name": self._name_for(addr, dev),
                                             "preferred": addr == pref}))
            for addr in prev.keys() - current.keys():
                expected = addr in self._expected
                self._expected.discard(addr)
                events.append(("disconnected", {"address": addr,
                                                "name": self._name_for(addr, prev[addr]),
                                                "preferred": addr == pref,
                                                "expected": expected}))
                if not expected and addr == pref:
                    self._reconnect = _Reconnect(addr, DISCONNECT_RETRY_DELAYS_S, 0,
                                                 self.clock() + DISCONNECT_RETRY_DELAYS_S[0],
                                                 "link lost")
            self._connected = current
            self._primed = True
        for ev in events:
            self._emit(*ev)
        self._enforce_single_sink(current, pref)
        self._maybe_reconnect()

    def _enforce_single_sink(self, current: dict[str, dict], pref: str | None) -> None:
        if not pref or pref not in current or self.db.get_setting("audio.output") != "bluetooth":
            return
        known = self._db_addresses()
        for addr, dev in current.items():
            if addr != pref and (dev.get("audio_sink") or addr in known):
                log.info("disconnecting second audio sink %s (preferred %s is connected)", addr, pref)
                try:
                    self._disconnect_backend(addr)
                except BluetoothError as e:
                    log.warning("could not disconnect %s: %s", addr, e)

    def _maybe_reconnect(self) -> None:
        now = self.clock()
        with self._lock:
            r = self._reconnect
            if r is None or now < r.next_at:
                return
            pref = self.preferred_address()
            if pref != r.address or r.address in self._connected:
                self._reconnect = None
                return
        log.info("bluetooth reconnect attempt %d to %s (%s)", r.attempt + 1, r.address, r.reason)
        try:
            dev = self._connect_backend(r.address)
        except BluetoothError as e:
            if isinstance(e, AdapterUnavailable):
                self._adapter_ready = False
            with self._lock:
                if self._reconnect is not r:
                    return
                r.attempt += 1
                if r.attempt < len(r.schedule):
                    r.next_at = now + r.schedule[r.attempt]
                elif self.db.get_setting("audio.output") == "bluetooth":
                    r.next_at = now + STEADY_RETRY_S
                else:
                    log.info("giving up reconnecting %s (output is not bluetooth): %s", r.address, e)
                    self._reconnect = None
            return
        self._mark_connected(r.address, dev)

    # ---- backend helpers ----------------------------------------------------------------
    def _connect_backend(self, addr: str) -> dict:
        with self._op_lock:
            info = self.backend.info(addr)
            if not (info and info.get("connected")):
                self.backend.connect(addr)
                info = self.backend.info(addr) or info
            if info and not info.get("trusted"):
                try:
                    self.backend.trust(addr)     # needed for the device to reconnect by itself
                except BluetoothError as e:
                    log.debug("trust %s failed: %s", addr, e)
        return info or {"address": addr, "name": "", "connected": True}

    def _disconnect_backend(self, addr: str) -> None:
        with self._lock:
            self._expected.add(addr)
        with self._op_lock:
            self.backend.disconnect(addr)

    def _mark_connected(self, addr: str, dev: dict) -> None:
        """Record a connection we made ourselves and emit ``connected`` once."""
        pref = self.preferred_address()
        with self._lock:
            was = addr in self._connected
            self._connected[addr] = {**dev, "connected": True}
            self._expected.discard(addr)
            if self._reconnect and self._reconnect.address == addr:
                self._reconnect = None
            self._touch_connected(addr, dev)
        if not was:
            self._emit("connected", {"address": addr, "name": self._name_for(addr, dev),
                                     "preferred": addr == pref})

    def _mark_disconnected(self, addr: str, expected: bool) -> None:
        pref = self.preferred_address()
        with self._lock:
            dev = self._connected.pop(addr, None)
            self._expected.discard(addr)
            if self._reconnect and self._reconnect.address == addr:
                self._reconnect = None
        if dev is not None:
            self._emit("disconnected", {"address": addr, "name": self._name_for(addr, dev),
                                        "preferred": addr == pref, "expected": expected})

    # ---- database -----------------------------------------------------------------------
    def _db_rows(self) -> dict[str, dict]:
        return {r["address"]: dict(r) for r in self.db.query("SELECT * FROM bt_devices")}

    def _db_addresses(self) -> set[str]:
        return {r["address"] for r in self.db.query("SELECT address FROM bt_devices")}

    def _name_for(self, addr: str, dev: dict | None) -> str:
        if dev and dev.get("name"):
            return dev["name"]
        row = self.db.one("SELECT name FROM bt_devices WHERE address=?", (addr,))
        return row["name"] if row and row["name"] else addr

    def _upsert(self, addr: str, dev: dict | None, *, paired: bool | None = None,
                trusted: bool | None = None) -> None:
        name = (dev or {}).get("name") or ""
        row = self.db.one("SELECT * FROM bt_devices WHERE address=?", (addr,))
        if row is None:
            self.db.execute("INSERT INTO bt_devices(address,name,paired,trusted) VALUES(?,?,?,?)",
                            (addr, name or addr, int(bool(paired)), int(bool(trusted))))
            return
        self.db.execute(
            "UPDATE bt_devices SET name=?, paired=?, trusted=? WHERE address=?",
            (name or row["name"], int(row["paired"] if paired is None else paired),
             int(row["trusted"] if trusted is None else trusted), addr))

    def _touch_connected(self, addr: str, dev: dict) -> None:
        """Refresh name + last_connected_at for devices we already know (never inserts)."""
        if self.db.one("SELECT 1 FROM bt_devices WHERE address=?", (addr,)) is None:
            return
        if dev.get("name"):
            self.db.execute("UPDATE bt_devices SET name=?, last_connected_at=? WHERE address=?",
                            (dev["name"], utc_now(), addr))
        else:
            self.db.execute("UPDATE bt_devices SET last_connected_at=? WHERE address=?",
                            (utc_now(), addr))

    def _set_preferred(self, addr: str) -> None:
        with self.db.transaction() as conn:
            conn.execute("UPDATE bt_devices SET preferred=0 WHERE preferred=1 AND address<>?", (addr,))
            conn.execute("UPDATE bt_devices SET preferred=1, last_connected_at=? WHERE address=?",
                         (utc_now(), addr))
        self.db.set_setting("audio.bt_address", addr)

    def preferred_address(self) -> str | None:
        value = self.db.get_setting("audio.bt_address")
        if isinstance(value, str) and value:
            try:
                return normalize_address(value)
            except BluetoothError:
                log.warning("ignoring invalid audio.bt_address setting")
        row = self.db.one("SELECT address FROM bt_devices WHERE preferred=1 "
                          "ORDER BY last_connected_at DESC LIMIT 1")
        return row["address"] if row else None

    # ---- public API ---------------------------------------------------------------------
    def adapter(self) -> dict:
        a = self.backend.adapter()
        with self._lock:
            scanning = self._scanning
        return {"powered": bool(a.get("powered")),
                "discovering": bool(a.get("discovering")) or scanning,
                "address": a.get("address"),
                "enabled": self.enabled()}

    def diagnostics(self) -> dict:
        """Extra detail for ``/api/diagnostics`` (not part of the device contract)."""
        a = self.backend.adapter()
        dev = self.connected_audio_device()
        codec = None
        if dev:
            try:
                codec = self.backend.codec(dev["address"])
            except BluetoothError:
                codec = None
        return {"backend": self.backend.name, "adapter": a, "connected": dev, "codec": codec,
                "preferred": self.preferred_address(), "monitor_running": bool(
                    self._thread and self._thread.is_alive())}

    @staticmethod
    def _public(dev: dict, row: dict | None, pref: str | None, *, live: bool = True) -> dict:
        """Contract shape. ``live`` = ``dev`` comes from BlueZ (authoritative for flags)."""
        addr = dev["address"]
        src = dev if live or row is None else row
        return {
            "address": addr,
            "name": dev.get("name") or (row or {}).get("name") or addr,
            "paired": bool(src.get("paired")),
            "trusted": bool(src.get("trusted")),
            "connected": bool(dev.get("connected")) if live else False,
            "rssi": dev.get("rssi") if live else None,
            "icon": dev.get("icon") if live else None,
            "battery": dev.get("battery") if live else None,
            "preferred": addr == pref,
        }

    def devices(self) -> list[dict]:
        try:
            live = self.backend.devices()
        except BluetoothError as e:
            log.info("listing bluetooth devices failed: %s", e)
            live = []
        rows = self._db_rows()
        pref = self.preferred_address()
        out: dict[str, dict] = {}
        for d in live:
            addr = d["address"]
            known = addr in rows
            interesting = (d.get("paired") or known or d.get("audio_sink")
                           or (d.get("name") and d.get("icon") is None))
            if d.get("icon") in NON_AUDIO_ICONS and not (d.get("paired") or known):
                interesting = False
            if not interesting:
                continue
            out[addr] = self._public(d, rows.get(addr), pref)
        for addr, row in rows.items():
            if addr not in out:   # known to LYRA but BlueZ lost it (cache cleared / reflash)
                out[addr] = self._public({"address": addr, "name": row["name"]}, row, pref,
                                         live=False)
        return sorted(out.values(), key=lambda d: (not d["connected"], not d["preferred"],
                                                   not d["paired"], -(d["rssi"] or -999),
                                                   d["name"].lower()))

    def device(self, address: str) -> dict | None:
        addr = normalize_address(address)
        for d in self.devices():
            if d["address"] == addr:
                return d
        return None

    def scan(self, seconds: int) -> None:
        """Start discovery in the background for 5–30 s. Returns immediately."""
        if isinstance(seconds, bool) or not isinstance(seconds, int) or not (
                SCAN_MIN_S <= seconds <= SCAN_MAX_S):
            raise ValueError(f"seconds must be an integer between {SCAN_MIN_S} and {SCAN_MAX_S}")
        with self._lock:
            if self._scan_thread and self._scan_thread.is_alive():
                return
            self._scanning = True
            self._scan_thread = threading.Thread(target=self._scan_worker, args=(seconds,),
                                                 name="lyra-bt-scan", daemon=True)
            self._scan_thread.start()

    def _scan_worker(self, seconds: int) -> None:
        seen: set[str] = set()

        def found(d: dict) -> None:
            addr = d.get("address")
            if not addr or addr in seen:
                return
            seen.add(addr)
            self._emit("discovered", {"address": addr, "name": d.get("name") or ""})

        try:
            self.backend.ensure_powered()
            self.backend.scan(seconds, found)
        except BluetoothError as e:
            log.warning("bluetooth scan failed: %s", e)
        except Exception:  # noqa: BLE001
            log.exception("bluetooth scan crashed")
        finally:
            with self._lock:
                self._scanning = False

    def wait_scan(self, timeout: float | None = None) -> None:
        """Block until a running scan finishes (tests / CLI)."""
        t = self._scan_thread
        if t:
            t.join(timeout)

    def pair(self, address: str) -> dict:
        """Pair + trust + connect. Raises BluetoothError subclasses (``pair_failed`` emitted)."""
        addr = normalize_address(address)
        try:
            self.backend.ensure_powered()
            if self.backend.info(addr) is None:
                # Discovered devices expire from BlueZ quickly; look for it once more.
                self._find(addr, PAIR_DISCOVERY_S)
            with self._op_lock:
                self.backend.pair(addr)
                self.backend.trust(addr)
                info = self.backend.info(addr) or {"address": addr, "name": ""}
        except BluetoothError as e:
            self._emit("pair_failed", {"address": addr, "error": str(e), "code": e.code})
            raise
        self._upsert(addr, info, paired=True, trusted=True)
        try:
            return self.connect(addr)
        except DeviceBusy:
            raise                       # keep the actionable "speaker is busy" message/code
        except BluetoothError as e:
            raise ConnectionFailed(f"paired, but connecting failed: {e}", address=addr) from e

    def _find(self, addr: str, seconds: int) -> None:
        hit = threading.Event()

        def found(d: dict) -> None:
            if d.get("address") == addr:
                hit.set()

        try:
            self.backend.scan(seconds, found)
        except BluetoothError:
            pass
        if not hit.is_set() and self.backend.info(addr) is None:
            raise DeviceNotFound("device not found — switch it on, put it in pairing mode and "
                                 "scan again", address=addr)

    def connect(self, address: str) -> dict:
        """Connect, make preferred (setting ``audio.bt_address``) and return the device."""
        addr = normalize_address(address)
        self.backend.ensure_powered()
        dev = self._connect_backend(addr)
        # single sink: drop any other connected audio device
        try:
            others = [d for d in self.backend.connected_devices()
                      if d["address"] != addr and d.get("audio_sink")]
        except BluetoothError:
            others = []
        for d in others:
            try:
                self._disconnect_backend(d["address"])
                self._mark_disconnected(d["address"], expected=True)
            except BluetoothError as e:
                log.warning("could not disconnect %s: %s", d["address"], e)
        self._upsert(addr, dev, paired=True, trusted=True)   # connected A2DP ⇒ bonded; trusted above
        self._set_preferred(addr)
        self._mark_connected(addr, dev)
        return self.device(addr) or self._public({**dev, "connected": True}, None, addr)

    def disconnect(self, address: str) -> None:
        """User-initiated disconnect: no auto-reconnect until next boot / explicit connect."""
        addr = normalize_address(address)
        self._disconnect_backend(addr)
        self._mark_disconnected(addr, expected=True)

    def forget(self, address: str) -> None:
        """Remove the pairing from BlueZ and the device from ``bt_devices``."""
        addr = normalize_address(address)
        with self._lock:
            self._expected.add(addr)
        error: BluetoothError | None = None
        with self._op_lock:
            try:
                self.backend.disconnect(addr)
            except BluetoothError:
                pass
            try:
                self.backend.remove(addr)
            except DeviceNotFound:
                pass
            except BluetoothError as e:
                error = e
        self.db.execute("DELETE FROM bt_devices WHERE address=?", (addr,))
        if self.db.get_setting("audio.bt_address") == addr:
            self.db.set_setting("audio.bt_address", None)
        self._mark_disconnected(addr, expected=True)
        if error is not None:
            raise error

    def connected_audio_device(self) -> dict | None:
        """The connected audio sink (preferred one first) as a public device dict, or None."""
        try:
            live = self.backend.connected_devices()
        except BluetoothError:
            with self._lock:
                live = list(self._connected.values())
        known = self._db_addresses()
        sinks = [d for d in live if d.get("audio_sink") or d["address"] in known]
        if not sinks:
            return None
        pref = self.preferred_address()
        sinks.sort(key=lambda d: d["address"] != pref)
        rows = self._db_rows()
        d = sinks[0]
        return self._public({**d, "connected": True}, rows.get(d["address"]), pref)
