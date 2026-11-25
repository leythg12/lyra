"""lyra-net daemon: ``python3 -m lyra.net`` (systemd: lyra-net.service, user lyra-net)."""
from __future__ import annotations

import logging
import os
import signal
import sys
import threading
from pathlib import Path

from .controller import NetController, Store, read_mac
from .nm import NM
from .server import DEFAULT_SOCKET, ControlServer

TICK_S = 5.0


def main() -> int:
    logging.basicConfig(level=os.environ.get("LYRA_LOG_LEVEL", "INFO"),
                        format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    log = logging.getLogger("lyra.net")
    state_dir = Path((os.environ.get("STATE_DIRECTORY") or "/var/lib/lyra-net").split(":")[0])
    sock = os.environ.get("LYRA_NET_SOCKET", DEFAULT_SOCKET)
    controller = NetController(NM(), Store(state_dir), mac=read_mac(os.environ.get("LYRA_WIFI_IFACE", "wlan0")))
    server = ControlServer(sock, controller).start()
    log.info("lyra-net ready (mode %s, hotspot %s) on %s", controller.mode, controller.creds["ssid"], sock)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    while not stop.is_set():
        try:
            controller.tick()
        except Exception:  # noqa: BLE001 - the watchdog must survive anything
            log.exception("network watchdog tick failed")
        stop.wait(TICK_S)
    server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
