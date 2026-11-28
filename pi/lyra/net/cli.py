"""``lyra-wifi``: Wi-Fi and hotspot from the console (HDMI + keyboard, or SSH).

  lyra-wifi status            current mode, network/hotspot, IP, country, radio state
  lyra-wifi scan              nearby networks (signal, security, band)
  lyra-wifi join <ssid>       join a network (password is prompted, never on the command line)
  lyra-wifi forget <ssid>     forget a saved network
  lyra-wifi mode auto|wifi|hotspot
  lyra-wifi hotspot show      hotspot name, password, URL and a QR code in the terminal
  lyra-wifi hotspot on|off
  lyra-wifi country <CC>      Wi-Fi country (two letters, e.g. SA, FR, US)

It talks to lyra-net's control socket (the single owner of Wi-Fi state) - it never runs nmcli
itself. The socket is restricted to the lyra-net group: run with sudo from the admin account.
"""
from __future__ import annotations

import getpass
import os
import sys
import time

from .controller import NetError
from .server import DEFAULT_SOCKET, NetClient


def qr_ascii(text: str) -> str:
    """QR code drawn with half-block characters (two modules per character row), quiet zone 2."""
    from .. import qr
    code = qr.encode(text)
    n = code.size + 4

    def dark(r: int, c: int) -> bool:
        r, c = r - 2, c - 2
        return 0 <= r < code.size and 0 <= c < code.size and code.modules[r][c]

    lines = []
    for r in range(0, n, 2):
        row = []
        for c in range(n):
            top, bottom = dark(r, c), dark(r + 1, c)
            # dark modules are printed as spaces on a light background (scanners need dark-on-light)
            row.append(" " if top and bottom else "▀" if bottom else "▄" if top else "█")
        lines.append("".join(row))
    return "\n".join(lines)


def _client() -> NetClient:
    return NetClient(os.environ.get("LYRA_NET_SOCKET", DEFAULT_SOCKET), timeout=90)


def _status_text(s: dict) -> str:
    if not s.get("available", True):
        return f"Network service unavailable: {s.get('error')}"
    hs = s.get("hotspot") or {}
    lines = [f"Mode:     {s.get('mode')}", f"State:    {s.get('state')}"]
    if s.get("radio_problem"):
        lines.append(f"Radio:    {s['radio_problem']}")
    if s.get("state") == "client":
        lines.append(f"Network:  {s.get('ssid')}  ({s.get('signal') or '?'}%)")
    lines.append(f"IP:       {s.get('ip') or '-'}")
    lines.append(f"Hotspot:  {hs.get('ssid')} ({'on' if hs.get('active') else 'off'})")
    c = s.get("country") or {}
    lines.append(f"Country:  {c.get('configured')} (kernel: {c.get('kernel') or 'world'})")
    lj = s.get("last_join")
    if lj and not lj.get("ok"):
        lines.append(f"Last join: {lj.get('ssid')} failed: {lj.get('error')}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__.split("\n\n", 1)[1].split("\n\nIt talks")[0])
        return 0
    try:
        c = _client()
        cmd, args = argv[0], argv[1:]
        if cmd == "status":
            print(_status_text(c.call("status")))
        elif cmd == "scan":
            r = c.call("scan", timeout=60)
            if r.get("cached"):
                print(f"({r.get('reason')}; last scan {r.get('at') or 'never'})")
            for n in r.get("networks", []):
                sec = n.get("security") or "open"
                bands = "+".join(n.get("bands") or []) or "?"
                mark = "*" if n.get("in_use") else " "
                print(f"{mark} {n['signal']:3d}%  {bands:>5} GHz  {sec:<12} {n['ssid']}{'  (saved)' if n.get('saved') else ''}")
        elif cmd == "join" and len(args) == 1:
            ssid = args[0]
            pw = getpass.getpass(f"Password for {ssid} (empty for an open network): ")
            r = c.call("join", ssid=ssid, **({"password": pw} if pw else {}))
            if r.get("drops_connection"):
                print("The hotspot is turned off while LYRA joins; it comes back if joining fails.")
            print(f"Connecting to {ssid}…")
            for _ in range(45):
                time.sleep(2)
                s = c.call("status")
                if not s.get("joining"):
                    lj = s.get("last_join") or {}
                    if s.get("state") == "client" and s.get("ssid") == ssid:
                        print(f"Connected to {ssid}, IP {s.get('ip')}")
                        return 0
                    print(f"Could not join {ssid}: {lj.get('error') or s.get('state')}")
                    return 1
            print("Still connecting - check `lyra-wifi status`.")
        elif cmd == "forget" and len(args) == 1:
            saved = [p for p in c.call("status").get("saved", []) if p["ssid"] == args[0]]
            if not saved:
                print(f"No saved network named {args[0]!r}")
                return 1
            for p in saved:
                c.call("forget", uuid=p["uuid"])
            print(f"Forgot {args[0]}")
        elif cmd == "mode" and len(args) == 1:
            mode = {"auto": "auto", "wifi": "client", "client": "client", "hotspot": "hotspot"}.get(args[0])
            if not mode:
                print("mode must be auto, wifi or hotspot", file=sys.stderr)
                return 2
            print(_status_text(c.call("set_mode", mode=mode)))
        elif cmd == "hotspot" and args[:1] == ["show"]:
            r = c.call("hotspot_reveal")
            print(f"Hotspot:  {r['ssid']}\nPassword: {r['password']}\nOpen:     {r['urls'][0]}  or http://lyra.local/\n")
            print(qr_ascii(r["qr_payload"]))
            print("\nScan with a phone camera to join.")
        elif cmd == "hotspot" and args[:1] in (["on"], ["off"]):
            print(_status_text(c.call("hotspot_start" if args[0] == "on" else "hotspot_stop", timeout=60)))
        elif cmd == "country" and len(args) == 1:
            print(_status_text(c.call("set_country", country=args[0])))
        else:
            print(f"unknown command: {' '.join(argv)} (try: lyra-wifi help)", file=sys.stderr)
            return 2
    except NetError as e:
        msg = str(e)
        if e.code == "unavailable" and ("Permission" in msg or "denied" in msg.lower()):
            msg += "\nRun it with sudo (the lyra-net socket is restricted)."
        elif e.code == "unavailable":
            msg += "\nIs lyra-net running?  sudo systemctl start lyra-net"
        print(f"lyra-wifi: {msg}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
