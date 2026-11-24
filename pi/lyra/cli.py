"""``python3 -m lyra.cli`` — command-line control of lyra-core through the local API (loopback).

Examples::

    lyra status                  lyra play playlist:pl_abc   lyra play album:"Kind of Blue"
    lyra pause | toggle | stop | next | previous
    lyra seek 90                 lyra volume 40              lyra shuffle on
    lyra repeat all              lyra crossfade 4            lyra sleep 30
    lyra output bluetooth [AA:BB:CC:DD:EE:FF]                lyra bt devices|scan|connect ADDR
    lyra tracks [query]          lyra playlists              lyra rescan
    lyra diagnostics             lyra json GET /api/settings
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any

from .config import load_config

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class CliError(Exception):
    pass


def base_url() -> str:
    env = os.environ.get("LYRA_API_URL")
    if env:
        return env.rstrip("/")
    return load_config().local_api_url


def call(method: str, path: str, body: Any = None, timeout: float = 25.0) -> Any:
    headers = {"Accept": "application/json"}
    data = None
    if method != "GET":
        headers["X-Lyra-Local"] = "1"
        headers["Content-Type"] = "application/json"
        data = json.dumps(body if body is not None else {}).encode("utf-8")
    pin = os.environ.get("LYRA_LOCAL_API_PIN")
    if pin:
        headers["X-Lyra-Pin"] = pin
    req = urllib.request.Request(base_url() + path, data=data, headers=headers, method=method)
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode("utf-8")).get("error", {})
            msg = f"{err.get('code')}: {err.get('message')}"
        except Exception:  # noqa: BLE001
            msg = f"HTTP {e.code}"
        raise CliError(msg) from e
    except (urllib.error.URLError, OSError) as e:
        raise CliError(f"lyra-core is not reachable at {base_url()} ({e})") from e
    return json.loads(raw.decode("utf-8")) if raw else None


def _fmt_ms(ms: Any) -> str:
    if not isinstance(ms, int):
        return "--:--"
    s = ms // 1000
    return f"{s // 60}:{s % 60:02d}"


def print_player(p: dict) -> None:
    t = p.get("track")
    if t:
        print(f"{p['state']:>8}  {t.get('artist')} - {t.get('title')}  [{t.get('album')}]")
    else:
        print(f"{p['state']:>8}  (nothing queued)")
    print(f"          {_fmt_ms(p.get('position_ms'))} / {_fmt_ms(p.get('duration_ms'))}   "
          f"vol {p.get('volume')}  shuffle {'on' if p.get('shuffle') else 'off'}  repeat {p.get('repeat')}  "
          f"queue {(p.get('queue_index') or 0) + 1 if p.get('queue_length') else 0}/{p.get('queue_length')}"
          + (f"  sleep until {p['sleep_timer_ends_at']}" if p.get("sleep_timer_ends_at") else ""))


def _onoff(v: str) -> bool:
    if v.lower() in ("on", "1", "true", "yes"):
        return True
    if v.lower() in ("off", "0", "false", "no"):
        return False
    raise CliError("expected on|off")


def run(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="lyra", description="Control LYRA (lyra-core local API).")
    ap.add_argument("command")
    ap.add_argument("args", nargs="*")
    ap.add_argument("--json", action="store_true", help="print raw JSON")
    a = ap.parse_args(argv)
    cmd, args = a.command, a.args
    out: Any
    if cmd == "status":
        out = call("GET", "/api/status")
        if not a.json:
            d = out["device"]
            print(f"LYRA {d.get('short_id')}  v{d.get('version')}  "
                  + (f"linked to {d.get('owner_name') or 'owner'}" if d.get("claimed")
                     else f"awaiting registration (code {d.get('claim_code') or '-'})"))
            print_player(out["player"])
            au = out["audio"]
            bt = au.get("bluetooth")
            print(f"  output  {au.get('output')}" + (f"  bt {bt.get('name')} ({'connected' if bt.get('connected') else 'not connected'})" if bt else ""))
            s = out["storage"]
            print(f"  storage {(s.get('free_bytes') or 0) // 2**20} MiB free, music {(s.get('music_bytes') or 0) // 2**20} MiB")
            return 0
    elif cmd == "play":
        body: dict = {}
        if args:
            body["context"] = args[0]
        if len(args) > 1:
            body["start_index"] = int(args[1])
        out = call("POST", "/api/player/play", body)
    elif cmd in ("pause", "toggle", "stop", "next", "previous", "prev"):
        out = call("POST", f"/api/player/{'previous' if cmd == 'prev' else cmd}", {})
    elif cmd == "seek" and args:
        out = call("POST", "/api/player/seek", {"position_ms": int(float(args[0]) * 1000)})
    elif cmd in ("volume", "vol") and args:
        out = call("POST", "/api/player/volume", {"volume": int(args[0])})
    elif cmd == "shuffle" and args:
        out = call("POST", "/api/player/shuffle", {"shuffle": _onoff(args[0])})
    elif cmd == "repeat" and args:
        out = call("POST", "/api/player/repeat", {"repeat": args[0]})
    elif cmd == "crossfade" and args:
        out = call("POST", "/api/player/crossfade", {"seconds": int(args[0])})
    elif cmd == "sleep" and args:
        out = call("POST", "/api/player/sleep", {"minutes": int(args[0])})
    elif cmd == "output" and args:
        body = {"output": args[0]}
        if len(args) > 1:
            body["address"] = args[1]
        out = call("POST", "/api/audio/output", body)
    elif cmd == "bt" and args:
        sub = args[0]
        if sub == "devices":
            out = call("GET", "/api/bluetooth/devices")
            if not a.json:
                for d in out["items"]:
                    flags = [f for f in ("connected", "paired", "preferred") if d.get(f)]
                    print(f"{d['address']}  {d['name']}  {' '.join(flags)}")
                return 0
        elif sub == "scan":
            out = call("POST", "/api/bluetooth/scan", {"seconds": int(args[1]) if len(args) > 1 else 10})
        elif sub in ("pair", "connect", "disconnect", "forget") and len(args) > 1:
            out = call("POST", f"/api/bluetooth/{sub}", {"address": args[1]})
        else:
            raise CliError("usage: lyra bt devices|scan [s]|pair|connect|disconnect|forget ADDR")
    elif cmd == "tracks":
        from urllib.parse import urlencode
        q = urlencode({"q": " ".join(args), "limit": 100}) if args else "limit=100"
        out = call("GET", "/api/tracks?" + q)
        if not a.json:
            for t in out["items"]:
                print(f"{t['id']}  {t['artist']} - {t['title']}  [{t['album']}]")
            print(f"({out['total']} total)")
            return 0
    elif cmd == "playlists":
        out = call("GET", "/api/playlists")
        if not a.json:
            for p in out["items"]:
                print(f"{p['id']}  {p['name']}  ({p['available_count']}/{p['track_count']} available, {p['source']})")
            return 0
    elif cmd == "rescan":
        out = call("POST", "/api/library/rescan", {})
    elif cmd == "diagnostics":
        out = call("GET", "/api/diagnostics")
        if not a.json:
            for c in out["checks"]:
                print(f"[{'ok' if c['ok'] else '!!'}] {c['name']:<18} {c['detail']}")
            return 0
    elif cmd == "json" and len(args) >= 2:
        out = call(args[0].upper(), args[1], json.loads(args[2]) if len(args) > 2 else None)
    else:
        ap.print_help()
        return 2
    if not a.json and isinstance(out, dict) and "state" in out and "queue_length" in out:
        print_player(out)
    else:
        print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return run(sys.argv[1:] if argv is None else argv)
    except CliError as e:
        print(f"lyra: {e}", file=sys.stderr)
        return 1
    except ValueError as e:
        print(f"lyra: invalid argument: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
