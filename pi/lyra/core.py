"""lyra-core daemon: ``python3 -m lyra.core``.

Wiring (ARCHITECTURE.md §4.3): config → ``Paths.ensure()`` → database (integrity check / restore)
→ identity → MPD client → library verify → Bluetooth + output manager (restore output preference,
BT auto-reconnect runs in the background) → player engine restore → local API server →
``sd_notify(READY=1)``. A local folder scan runs in the background after start-up.

Startup never blocks on MPD, Bluetooth or the network: if MPD is down the API still serves and the
engine/monitor reconnects with backoff; the output preference is re-applied whenever MPD comes
(back) up. lyra-core opens no network connection except its own listening socket, the local MPD
socket and the systemd notify socket.
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import sys
import threading
import time
from typing import Any

from .config import Config, load_config
from .db import Database
from .device.identity import load_identity, load_or_create_identity
from .player.engine import PlayerEngine
from .player.library import Library
from .player.mpd_client import MPDClient, MPDError

log = logging.getLogger("lyra.core")

_SYSLOG_PRIO = {logging.DEBUG: 7, logging.INFO: 6, logging.WARNING: 4, logging.ERROR: 3, logging.CRITICAL: 2}


class _JournalFormatter(logging.Formatter):
    """``<prio>logger: message`` — journald maps the prefix to the entry's priority."""

    def format(self, record: logging.LogRecord) -> str:
        prio = _SYSLOG_PRIO.get(record.levelno, 6)
        msg = super().format(record).replace("\n", " | ")
        return f"<{prio}>{msg}"


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stderr)
    if os.environ.get("JOURNAL_STREAM"):
        handler.setFormatter(_JournalFormatter("%(name)s: %(message)s"))
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(getattr(logging, level.upper(), logging.INFO))


def sd_notify(message: str) -> bool:
    """Send a datagram to systemd's ``NOTIFY_SOCKET`` (no-op if not running under systemd)."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr or not hasattr(socket, "AF_UNIX"):
        return False
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:  # type: ignore[attr-defined]
            s.connect(addr)
            s.sendall(message.encode("utf-8"))
        return True
    except OSError as e:
        log.debug("sd_notify failed: %s", e)
        return False


class _NoBluetooth:
    """Stand-in when the Bluetooth stack cannot be loaded: analog output still works."""

    def connected_audio_device(self) -> None:
        return None

    def connect(self, address: str) -> dict:
        from .bluetooth.errors import AdapterUnavailable
        raise AdapterUnavailable("bluetooth is not available")


class _AnalogOnlyOutputs:
    """Fallback output manager if ``lyra.audio.outputs`` cannot be imported."""

    def __init__(self, mpd: Any):
        self.mpd = mpd

    def restore(self) -> None:
        try:
            for o in self.mpd.outputs():
                if o.get("outputname") == "analog":
                    self.mpd.enableoutput(int(o["outputid"]))
                elif o.get("outputenabled") == "1":
                    self.mpd.disableoutput(int(o["outputid"]))
        except MPDError as e:
            log.warning("output restore failed: %s", e)

    def state(self) -> dict:
        return {"output": "analog", "bluetooth": None, "available_outputs": ["analog"]}

    def set_output(self, output: str, address: str | None = None) -> dict:
        if output != "analog":
            raise ValueError("only the analog output is available")
        self.restore()
        return self.state()

    def on_bluetooth_event(self, event: str, data: dict) -> None:
        pass


class Core:
    def __init__(self, config: Config, *, mpd: Any = None, bt_backend: Any = None,
                 api_host: str | None = None, api_port: int | None = None, monitor: bool = True,
                 background_scan: bool = True):
        self.config = config
        self.paths = config.paths
        self._mpd_override = mpd
        self._bt_backend = bt_backend
        self.api_host = api_host if api_host is not None else config.local_api_host
        self.api_port = api_port if api_port is not None else config.local_api_port
        self.monitor = monitor
        self.background_scan = background_scan
        self.stop_event = threading.Event()
        self.db: Database | None = None
        self.mpd: Any = None
        self.library: Library | None = None
        self.engine: PlayerEngine | None = None
        self.bluetooth: Any = None
        self.outputs: Any = None
        self.api_server: Any = None
        self.identity: Any = None
        self._threads: list[threading.Thread] = []

    # ---- construction --------------------------------------------------------------------
    def _make_mpd(self) -> Any:
        if self._mpd_override is not None:
            return self._mpd_override
        if self.config.mpd_backend == "fake":
            from .player.fake_mpd import FakeMPD
            log.warning("using the in-process fake MPD (mpd_backend=fake): no audio output")
            return FakeMPD(music_root=self.paths.music)
        return MPDClient(self.config.mpd_host, self.config.mpd_port, timeout=5.0)

    def _make_bluetooth(self) -> Any:
        try:
            from .bluetooth.manager import BluetoothManager, create_backend
            backend = self._bt_backend if self._bt_backend is not None else create_backend(self.config)
            return BluetoothManager(self.db, backend)
        except Exception as e:  # noqa: BLE001 - BT must never prevent playback
            log.error("bluetooth unavailable: %s", e)
            return None

    def _make_outputs(self) -> Any:
        assert self.engine is not None
        try:
            from .audio.outputs import OutputManager
            mgr = OutputManager(self.db, self.mpd, self.bluetooth or _NoBluetooth(),
                                on_output_lost=self.engine.pause_for_output_loss)
        except Exception as e:  # noqa: BLE001
            log.error("output manager unavailable (%s); analog only", e)
            return _AnalogOnlyOutputs(self.mpd)
        if self.bluetooth is not None and hasattr(self.bluetooth, "add_listener"):
            self.bluetooth.add_listener(mgr.on_bluetooth_event)
        return mgr

    # ---- lifecycle -----------------------------------------------------------------------
    def start(self) -> None:
        t0 = time.monotonic()
        self.paths.ensure()
        self.db = Database.open(self.paths)
        try:
            self.identity = load_identity(self.paths) or load_or_create_identity(self.paths)
        except OSError as e:
            log.error("device identity unavailable: %s", e)
        self.mpd = self._make_mpd()
        self.library = Library(self.db, self.paths)
        try:
            self.library.verify()
        except Exception:  # noqa: BLE001
            log.exception("library verification failed")
        self.engine = PlayerEngine(self.db, self.mpd, self.library, self.paths)
        self.bluetooth = self._make_bluetooth()
        self.outputs = self._make_outputs()
        mpd_up = self._mpd_reachable()
        if mpd_up:
            self.outputs.restore()
        self.engine.start(monitor=self.monitor)
        from .api.server import ApiServer, LocalApi, load_pin
        from .net.server import DEFAULT_SOCKET, NetClient
        net_socket = os.environ.get("LYRA_NET_SOCKET", DEFAULT_SOCKET)
        # lyra-net owns Wi-Fi/hotspot; lyra-core only proxies /api/network/* to its socket.
        net = NetClient(net_socket) if os.environ.get("LYRA_NET_DISABLED") != "1" else None
        api = LocalApi(config=self.config, db=self.db, paths=self.paths, engine=self.engine,
                       library=self.library, outputs=self.outputs, bluetooth=self.bluetooth,
                       identity=self.identity, mpd=self.mpd, pin=load_pin(self.config), net=net)
        self.api_server = ApiServer(api, self.api_host, self.api_port).start()
        if self.bluetooth is not None:
            try:
                self.bluetooth.start()  # non-blocking: monitor + boot reconnect in its thread
            except Exception:  # noqa: BLE001
                log.exception("bluetooth manager failed to start")
        self._spawn(self._output_watch, "output-watch", mpd_up)
        if self.background_scan:
            self._spawn(self._initial_scan, "local-scan")
        if os.environ.get("WATCHDOG_USEC"):
            self._spawn(self._watchdog, "watchdog")
        sd_notify("READY=1\nSTATUS=ready")
        log.info("lyra-core ready in %.2fs (api %s:%d, mpd %s)", time.monotonic() - t0, self.api_host,
                 self.api_server.port, "up" if mpd_up else "down - retrying in background")

    def _spawn(self, fn: Any, name: str, *args: Any) -> None:
        t = threading.Thread(target=fn, args=args, name=name, daemon=True)
        t.start()
        self._threads.append(t)

    def _mpd_reachable(self) -> bool:
        try:
            self.mpd.outputs()
            return True
        except MPDError:
            return False
        except Exception:  # noqa: BLE001
            return False

    def _output_watch(self, was_up: bool) -> None:
        """Re-apply the output preference whenever MPD (re)appears."""
        up = was_up
        while not self.stop_event.wait(5.0):
            now_up = self._mpd_reachable()
            if now_up and not up:
                log.info("MPD reachable again: restoring audio output")
                try:
                    self.outputs.restore()
                except Exception:  # noqa: BLE001
                    log.exception("output restore failed")
            up = now_up

    def _initial_scan(self) -> None:
        try:
            assert self.library is not None and self.engine is not None
            res = self.library.scan_local()
            self.library.export_playlists()
            if res["added"] or res["removed"] or res.get("updated"):
                self.engine.on_library_changed()
        except Exception:  # noqa: BLE001
            log.exception("local library scan failed")

    def healthy(self) -> bool:
        return bool(self.api_server and self.api_server.alive and
                    (not self.monitor or (self.engine and self.engine.monitor_alive)))

    def _watchdog(self) -> None:
        try:
            interval = max(1.0, int(os.environ["WATCHDOG_USEC"]) / 1e6 / 2)
        except ValueError:
            return
        while not self.stop_event.wait(interval):
            if self.healthy():
                sd_notify("WATCHDOG=1")
            else:
                log.error("unhealthy: not pinging the systemd watchdog")

    def stop(self) -> None:
        sd_notify("STOPPING=1")
        self.stop_event.set()
        log.info("lyra-core shutting down")
        for step, fn in (("api", lambda: self.api_server and self.api_server.stop()),
                         ("bluetooth", lambda: self.bluetooth and self.bluetooth.stop()),
                         ("engine", lambda: self.engine and self.engine.stop()),
                         ("mpd", lambda: self.mpd and self.mpd.close()),
                         ("db", lambda: self.db and self.db.close())):
            try:
                fn()
            except Exception:  # noqa: BLE001
                log.exception("error stopping %s", step)

    def run(self) -> None:
        self.start()
        try:
            while not self.stop_event.wait(1.0):
                pass
        finally:
            self.stop()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lyra.core", description="LYRA OS core daemon")
    ap.add_argument("--config", help="path to lyra.conf (default /etc/lyra/lyra.conf or $LYRA_CONFIG)")
    ap.add_argument("--host", help="override local_api_host")
    ap.add_argument("--port", type=int, help="override local_api_port")
    ap.add_argument("--log-level", default=os.environ.get("LYRA_LOG_LEVEL", "INFO"))
    args = ap.parse_args(argv)
    setup_logging(args.log_level)
    config = load_config(args.config)
    core = Core(config, api_host=args.host, api_port=args.port)

    def on_signal(signum: int, _frame: Any) -> None:
        log.info("received signal %d", signum)
        core.stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, on_signal)
        except (ValueError, OSError):
            pass
    try:
        core.run()
    except OSError as e:
        log.critical("cannot start lyra-core: %s", e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
