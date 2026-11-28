"""lyra-net daemon: ``python3 -m lyra.net`` (systemd: lyra-net.service, user lyra-net)."""
from __future__ import annotations

import configparser
import logging
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

from .controller import DEFAULT_COUNTRY, NetController, Store, read_mac, valid_country
from .nm import NM
from .server import DEFAULT_SOCKET, ControlServer

TICK_S = 5.0


def _default_country() -> str:
    """``[network] wifi_country`` in /etc/lyra/lyra.conf, else SA."""
    parser = configparser.ConfigParser()
    try:
        parser.read(os.environ.get("LYRA_CONFIG", "/etc/lyra/lyra.conf"), encoding="utf-8")
    except (OSError, configparser.Error):
        pass
    cc = parser.get("network", "wifi_country", fallback=DEFAULT_COUNTRY).strip().upper()
    return cc if valid_country(cc) else DEFAULT_COUNTRY


def _systemctl(argv: list[str]) -> None:
    res = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise RuntimeError((res.stderr or res.stdout).strip() or f"{argv[0]} failed")


def main() -> int:
    logging.basicConfig(level=os.environ.get("LYRA_LOG_LEVEL", "INFO"),
                        format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    log = logging.getLogger("lyra.net")
    state_dir = Path((os.environ.get("STATE_DIRECTORY") or "/var/lib/lyra-net").split(":")[0])
    runtime_dir = Path((os.environ.get("RUNTIME_DIRECTORY") or "/run/lyra-net").split(":")[0])
    sock = os.environ.get("LYRA_NET_SOCKET", str(runtime_dir / "control.sock") if "RUNTIME_DIRECTORY" in os.environ
                          else DEFAULT_SOCKET)
    controller = NetController(NM(), Store(state_dir), mac=read_mac(os.environ.get("LYRA_WIFI_IFACE", "wlan0")),
                               default_country=_default_country(), system=_systemctl, public_dir=runtime_dir)
    server = ControlServer(sock, controller).start()
    controller.tick()
    if controller.radio_problem:
        # Never claim "ready" with a dead radio (field bug 1): the API/UI show the reason and the
        # watchdog keeps requesting the privileged fix until the radio works.
        log.error("lyra-net started but Wi-Fi does not work: %s", controller.radio_problem)
    else:
        log.info("lyra-net ready (mode %s, country %s, hotspot %s) on %s", controller.mode, controller.country,
                 controller.creds["ssid"], sock)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    while not stop.wait(TICK_S):
        try:
            controller.tick()
        except Exception:  # noqa: BLE001 - the watchdog must survive anything
            log.exception("network watchdog tick failed")
    # Stopping lyra-net freezes the current Wi-Fi state on purpose (docs/NETWORK.md): a running
    # hotspot stays up so the device remains reachable (e.g. during an OTA restart).
    server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
