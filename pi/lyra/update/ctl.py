"""``python3 -m lyra.update.ctl <command>`` - command line client for lyra-update (``lyra update``).

  status                      JSON status
  check                       ask the cloud for a newer release
  install [--now] [--reboot]  install the available online release
  install FILE [--downgrade]  verify + install a bundle file (root only for arbitrary paths)
  rollback [--now]            go back to the previous release
  config [--channel stable|beta] [--auto on|off]
  auto-check                  daily timer entry point (does nothing unless auto updates are on)
  wait                        follow progress until the job finishes
"""
from __future__ import annotations

import argparse
import json
import sys
import time

from .server import UpdateClient, UpdateClientError


def _wait(c: UpdateClient) -> int:
    last = None
    while True:
        st = c.call("status")
        s = st["status"]
        line = f"{s['phase']} {s['progress']}% {s.get('message', '')}"
        if line != last:
            print(line, flush=True)
            last = line
        if not st["busy"]:
            r = st.get("last_result") or {}
            return 0 if r.get("ok", True) else 1
        time.sleep(2)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lyra update")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("check")
    i = sub.add_parser("install")
    i.add_argument("file", nargs="?")
    i.add_argument("--now", action="store_true", help="do not wait for playback to stop")
    i.add_argument("--reboot", action="store_true", help="reboot afterwards if the release needs it")
    i.add_argument("--downgrade", action="store_true", help="allow installing an older bundle")
    i.add_argument("--no-wait", action="store_true")
    r = sub.add_parser("rollback")
    r.add_argument("--now", action="store_true")
    r.add_argument("--no-wait", action="store_true")
    cf = sub.add_parser("config")
    cf.add_argument("--channel", choices=("stable", "beta"))
    cf.add_argument("--auto", choices=("on", "off"))
    sub.add_parser("auto-check")
    sub.add_parser("wait")
    a = ap.parse_args(argv)
    c = UpdateClient(timeout=60)
    try:
        if a.cmd == "status":
            print(json.dumps(c.call("status"), indent=2))
        elif a.cmd == "check":
            print(json.dumps(c.call("check", timeout=90), indent=2))
        elif a.cmd == "install":
            args = {"now": a.now, "reboot": a.reboot, "downgrade": a.downgrade}
            if a.file:
                import os
                args.update(source="file", path=os.path.abspath(a.file))
            else:
                args["source"] = "online"
            print(json.dumps(c.call("install", timeout=600, **args)))
            return 0 if a.no_wait else _wait(c)
        elif a.cmd == "rollback":
            print(json.dumps(c.call("rollback", now=a.now)))
            return 0 if a.no_wait else _wait(c)
        elif a.cmd == "config":
            args = {}
            if a.channel:
                args["channel"] = a.channel
            if a.auto:
                args["auto"] = a.auto == "on"
            print(json.dumps(c.call("set_config", **args)))
        elif a.cmd == "auto-check":
            try:
                print(json.dumps(c.call("auto_check", timeout=120)))
            except UpdateClientError as e:
                if e.code in ("offline", "not_claimed", "cloud_error", "busy", "up_to_date"):
                    print(f"lyra update: automatic check skipped: {e}")
                    return 0   # expected conditions for a daily timer, not a unit failure
                raise
        else:
            return _wait(c)
    except UpdateClientError as e:
        print(f"lyra update: {e} ({e.code})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
