"""Audio output manager: exactly one of the MPD outputs ``analog`` / ``bluetooth`` is enabled.

* The user's choice is stored in setting ``audio.output`` ("preference"); the output actually
  enabled in MPD ("active") can differ temporarily: when the preferred Bluetooth device is not
  connected, LYRA plays through the jack and switches back once the device returns.
* Bluetooth link lost while active output is bluetooth:
    1. ``on_output_lost()`` is called FIRST (the player pauses; MPD is also paused here as a
       safety net),
    2. if ``audio.fallback_to_analog`` (default true) → analog is enabled, still paused,
       otherwise the bluetooth output stays enabled (paused) waiting for the device.
  The preference stays ``bluetooth``.
* Preferred device reconnects while the preference is bluetooth → pause if something is playing
  (``on_output_lost()`` again), then switch back to bluetooth, paused. LYRA never auto-plays and
  never moves sound to a speaker the user did not pick.
* An explicit :meth:`set_output` while playing keeps playing on the new output (user intent).

``mpd`` is any object with ``outputs()``, ``enableoutput(id)``, ``disableoutput(id)``,
``status()`` and ``pause(1)`` (Agent 3's MPDClient / FakeMPD).
``on_output_lost`` callbacks run with this manager's lock held: they may call back into the
manager from the same thread, but must not block on another thread that does.
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable

from ..bluetooth.errors import BluetoothError, normalize_address
from . import alsa

log = logging.getLogger("lyra.audio")

OUTPUTS = ("analog", "bluetooth")


class ConflictError(Exception):
    """The requested output cannot be used right now (local API maps it to ``409 conflict``)."""

    code = "conflict"


def _truthy(v: Any) -> bool:
    return v is True or str(v).strip().lower() in ("1", "true", "yes", "on")


class OutputManager:
    def __init__(self, db, mpd, bluetooth, on_output_lost: Callable[[], Any] | None = None, *,
                 mixer_init: Callable[[], Any] | None = alsa.init_analog_mixer):
        self.db = db
        self.mpd = mpd
        self.bluetooth = bluetooth
        self.on_output_lost = on_output_lost
        self.mixer_init = mixer_init
        self._lock = threading.RLock()
        self._active: str | None = None        # output currently enabled in MPD
        self._active_bt: str | None = None     # address in use when active == bluetooth
        self._switching = False                # inside set_output (ignore our own BT events)

    # ---- settings -----------------------------------------------------------------------
    def preference(self) -> str:
        v = self.db.get_setting("audio.output")
        return v if v in OUTPUTS else "analog"

    def _fallback_enabled(self) -> bool:
        return _truthy(self.db.get_setting("audio.fallback_to_analog"))

    def _preferred_bt(self) -> str | None:
        v = self.db.get_setting("audio.bt_address")
        try:
            return normalize_address(v) if v else None
        except BluetoothError:
            return None

    # ---- MPD ----------------------------------------------------------------------------
    def _mpd_outputs(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for o in self.mpd.outputs() or []:
            name = str(o.get("outputname", ""))
            out[name] = {"id": o.get("outputid"), "enabled": _truthy(o.get("outputenabled"))}
        return out

    def _apply(self, output: str) -> None:
        """Enable ``output`` then disable every other MPD output (never zero outputs)."""
        outs = self._mpd_outputs()
        if output not in outs:
            raise ConflictError(f"MPD has no '{output}' output (check /etc/mpd.conf)")
        target = outs[output]
        if not target["enabled"]:
            self.mpd.enableoutput(target["id"])
        for name, o in outs.items():
            if name != output and o["enabled"]:
                self.mpd.disableoutput(o["id"])
        self._active = output
        log.info("audio output → %s", output)

    def _is_playing(self) -> bool:
        try:
            return str((self.mpd.status() or {}).get("state")) == "play"
        except Exception:  # noqa: BLE001
            return False

    def _pause_player(self) -> None:
        if self.on_output_lost is not None:
            try:
                self.on_output_lost()
            except Exception:  # noqa: BLE001
                log.exception("on_output_lost callback failed")
        try:
            if self._is_playing():
                self.mpd.pause(1)
        except Exception:  # noqa: BLE001
            log.exception("could not pause MPD")

    # ---- public API ---------------------------------------------------------------------
    def restore(self) -> None:
        """Apply the saved preference at boot. Never raises (boot must continue)."""
        if self.mixer_init is not None:
            try:
                self.mixer_init()
            except Exception:  # noqa: BLE001
                log.exception("analog mixer init failed")
        with self._lock:
            try:
                if self.preference() == "bluetooth":
                    dev = self._connected_preferred()
                    if dev is not None:
                        self._apply("bluetooth")
                        self._active_bt = dev["address"]
                        return
                    log.info("bluetooth preferred but not connected; using analog until it is")
                self._apply("analog")
            except Exception:  # noqa: BLE001
                log.exception("restoring audio output failed")

    def _connected_preferred(self) -> dict | None:
        try:
            dev = self.bluetooth.connected_audio_device()
        except BluetoothError:
            return None
        if dev is None:
            return None
        pref = self._preferred_bt()
        if pref is not None and dev["address"] != pref:
            return None
        return dev

    def _derive_active(self) -> str | None:
        try:
            enabled = [n for n, o in self._mpd_outputs().items() if o["enabled"] and n in OUTPUTS]
        except Exception:  # noqa: BLE001
            return self._active
        if len(enabled) == 1:
            return enabled[0]
        return self._active

    def state(self) -> dict:
        with self._lock:
            active = self._derive_active() or self.preference()
            try:
                names = list(self._mpd_outputs())
                available = [o for o in OUTPUTS if o in names] or list(OUTPUTS)
            except Exception:  # noqa: BLE001
                available = list(OUTPUTS)
        bt = None
        try:
            dev = self.bluetooth.connected_audio_device()
        except BluetoothError:
            dev = None
        if dev is not None:
            bt = {"address": dev["address"], "name": dev["name"], "connected": True}
        else:
            pref = self._preferred_bt()
            if pref:
                row = self.db.one("SELECT name FROM bt_devices WHERE address=?", (pref,))
                bt = {"address": pref, "name": row["name"] if row else pref, "connected": False}
        return {"output": active, "bluetooth": bt, "available_outputs": available,
                "preferred_output": self.preference()}

    def set_output(self, output: str, address: str | None = None) -> dict:
        if output not in OUTPUTS:
            raise ValueError("output must be 'analog' or 'bluetooth'")
        addr = normalize_address(address) if address else None   # InvalidAddress ⊂ ValueError
        with self._lock:
            self._switching = True
            try:
                if output == "bluetooth":
                    if addr is None:
                        dev = None
                        try:
                            dev = self.bluetooth.connected_audio_device()
                        except BluetoothError:
                            pass
                        addr = (dev["address"] if dev else None) or self._preferred_bt()
                    if addr is None:
                        raise ConflictError("no Bluetooth audio device is connected or paired")
                    try:
                        dev = self.bluetooth.connect(addr)   # no-op if already connected
                    except BluetoothError as e:
                        raise ConflictError(f"Bluetooth device not available: {e}") from e
                    self._apply("bluetooth")
                    self._active_bt = dev.get("address", addr) if isinstance(dev, dict) else addr
                    self.db.set_setting("audio.bt_address", self._active_bt)
                else:
                    self._apply("analog")
                    self._active_bt = None
                self.db.set_setting("audio.output", output)
            finally:
                self._switching = False
        return self.state()

    def on_bluetooth_event(self, event: str, data: dict) -> None:
        with self._lock:
            if self._switching:
                return
            try:
                if event == "disconnected":
                    self._handle_disconnect(data or {})
                elif event == "connected":
                    self._handle_connect(data or {})
            except Exception:  # noqa: BLE001 — never propagate into the BT monitor
                log.exception("handling bluetooth event %s failed", event)

    def _handle_disconnect(self, data: dict) -> None:
        if (self._derive_active() or self._active) != "bluetooth":
            return
        addr = data.get("address")
        if addr and self._active_bt and addr != self._active_bt:
            return                                  # some other device went away
        self._pause_player()                        # 1. player pauses FIRST
        if self._fallback_enabled():                # 2. fall back to the jack, paused
            self._apply("analog")
            log.info("bluetooth sink lost; fell back to analog (paused)")
        else:
            log.info("bluetooth sink lost; staying on bluetooth output (paused)")

    def _handle_connect(self, data: dict) -> None:
        if self.preference() != "bluetooth":
            return
        addr = data.get("address")
        pref = self._preferred_bt()
        if pref and addr != pref:
            return                                  # not the speaker the user picked
        if (self._derive_active() or self._active) == "bluetooth" and self._active_bt == addr:
            return
        if self._is_playing():
            self._pause_player()
        self._apply("bluetooth")
        self._active_bt = addr
        log.info("preferred bluetooth sink %s is back; switched to bluetooth (paused)", addr)
