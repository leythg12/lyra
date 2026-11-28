"""LYRA OS local HTTP API + static local web UI (lyra-core), stdlib ``ThreadingHTTPServer``.

Normative contract: ``docs/LOCAL_API.md``. Security rules implemented here:

* every non-GET/HEAD request must carry ``X-Lyra-Local: 1`` (forces a CORS preflight in
  browsers, which is never approved: no ``Access-Control-*`` header is ever sent);
* ``Host`` must be an IP literal, ``localhost``, ``lyra``, the device hostname or a ``*.local``
  name (DNS-rebinding defence: a rebinding attack arrives with the attacker's hostname);
* optional PIN (``local_api_pin`` in lyra.conf / ``LYRA_LOCAL_API_PIN``): requests need
  ``X-Lyra-Pin`` except ``GET /api/status``, static files and requests from loopback;
* ``/api/internal/*`` only from 127.0.0.1 / ::1;
* request bodies ≤ 64 KiB, ``application/json`` only, strict JSON (no NaN, no duplicate keys,
  object at top level), unknown fields rejected;
* static files: no ``..``/hidden segments, resolved path must stay inside ``static/``, fixed
  MIME map, ``nosniff``, CSP.
"""
from __future__ import annotations

import configparser
import hmac
import ipaddress
import json
import logging
import os
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

from .. import qr
from ..config import DEFAULT_SETTINGS, VERSION, Config, Paths
from ..db import Database
from ..player.engine import PlayerEngine, PlayerError
from ..player.library import ID_RE, IMAGE_MIME, Library, LibraryError
from ..player.mpd_client import MPDError

log = logging.getLogger("lyra.api")

try:
    from ..device import system as _system  # Agent 2
except Exception:  # pragma: no cover - fallback keeps the API usable
    _system = None

try:
    from ..bluetooth.errors import BluetoothError, normalize_address
except Exception:  # pragma: no cover
    class BluetoothError(Exception):  # type: ignore[no-redef]
        code = "bluetooth_error"

    _ADDR = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")

    def normalize_address(address: object) -> str:  # type: ignore[no-redef]
        if not isinstance(address, str) or not _ADDR.match(address.strip().upper()):
            raise ValueError("invalid bluetooth address (expected AA:BB:CC:DD:EE:FF)")
        return address.strip().upper()

try:
    from ..audio.outputs import ConflictError as OutputConflict
except Exception:  # pragma: no cover
    class OutputConflict(Exception):  # type: ignore[no-redef]
        code = "conflict"

MAX_BODY = 64 * 1024
# PIN brute-force throttle (per client IP): after PIN_MAX_FAILURES wrong PINs the client is locked
# out for PIN_LOCKOUT_S seconds. A 4-digit PIN would otherwise fall in seconds over the LAN.
PIN_MAX_FAILURES = 5
PIN_LOCKOUT_S = 60.0
PIN_TRACKED_CLIENTS = 1024
STATIC_DIR = Path(__file__).with_name("static")
STATIC_MIME = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
    ".ico": "image/x-icon", ".json": "application/json", ".webmanifest": "application/manifest+json",
    ".txt": "text/plain; charset=utf-8", ".woff2": "font/woff2",
}
CSP_HTML = ("default-src 'self'; img-src 'self' blob: data:; style-src 'self'; script-src 'self'; "
            "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; "
            "frame-ancestors 'none'")
CSP_SVG = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"
ROUTE_MODULES = ("routes_update", "routes_video", "routes_system")


_CTX_CACHE: dict = {}


def _wants_context(fn) -> bool:
    """JSON handlers that accept ``**kw`` also get ``client_ip`` and ``headers`` (v0.4 modules)."""
    key = getattr(fn, "__func__", fn)
    if key not in _CTX_CACHE:
        import inspect
        try:
            params = inspect.signature(fn).parameters.values()
            _CTX_CACHE[key] = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params)
        except (TypeError, ValueError):
            _CTX_CACHE[key] = False
    return _CTX_CACHE[key]


class BodyStream:
    """Request body for streaming routes: ``read(n)`` returns at most the remaining bytes;
    ``length`` is the declared Content-Length (already checked against the route's limit)."""

    def __init__(self, rfile: Any, length: int):
        self._f = rfile
        self.length = length
        self.remaining = length

    def read(self, n: int = 65536) -> bytes:
        if self.remaining <= 0:
            return b""
        data = self._f.read(min(n, self.remaining))
        if not data:
            raise ApiError(400, "bad_request", "incomplete request body")
        self.remaining -= len(data)
        return data

    def drain(self) -> None:
        while self.remaining > 0:
            self.read()


BT_STATUS = {"invalid_address": 422, "device_not_found": 404, "adapter_unavailable": 503,
             "pairing_failed": 409, "connection_failed": 409, "device_busy": 409}
# Hotspot address (NetworkManager shared mode, lyra.net.nm.HOTSPOT_IP) and the OS connectivity
# checks a phone/laptop makes after joining a Wi-Fi network. Anything other than the "real"
# answer makes the OS show the captive-portal sheet, which then loads the LYRA UI.
HOTSPOT_IP = "10.42.0.1"
CAPTIVE_PROBE_PATHS = frozenset({
    "/hotspot-detect.html", "/library/test/success.html",            # Apple (iOS / macOS)
    "/generate_204", "/gen_204",                                       # Android / ChromeOS
    "/connecttest.txt", "/ncsi.txt", "/redirect",                      # Windows
    "/canonical.html", "/success.txt",                                 # Firefox
    "/check_network_status.txt", "/nm-check.txt",                      # Linux desktops
})
SETTING_KEYS = tuple(DEFAULT_SETTINGS)


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class Response:
    __slots__ = ("status", "headers", "body", "file")

    def __init__(self, status: int = 200, body: bytes = b"", headers: dict[str, str] | None = None,
                 file: Path | None = None):
        self.status = status
        self.body = body
        self.headers = headers or {}
        self.file = file


def json_response(obj: Any, status: int = 200) -> Response:
    body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return Response(status, body, {"Content-Type": "application/json; charset=utf-8",
                                   "Cache-Control": "no-store"})


def error_response(status: int, code: str, message: str) -> Response:
    return json_response({"error": {"code": code, "message": message}}, status)


def _reject_constant(name: str) -> Any:
    raise ValueError(f"invalid JSON constant {name}")


def _no_dupes(pairs: list[tuple[str, Any]]) -> dict:
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key {k!r}")
        out[k] = v
    return out


def parse_json_body(raw: bytes) -> dict:
    if not raw.strip():
        return {}
    try:
        obj = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant, object_pairs_hook=_no_dupes)
    except (UnicodeDecodeError, ValueError) as e:
        raise ApiError(400, "bad_request", f"invalid JSON body: {e}") from e
    if not isinstance(obj, dict):
        raise ApiError(400, "bad_request", "JSON body must be an object")
    return obj


def _fields(body: dict, allowed: set[str], required: set[str] = frozenset()) -> dict:  # type: ignore[assignment]
    unknown = set(body) - allowed
    if unknown:
        raise ApiError(422, "validation_failed", f"unknown field(s): {', '.join(sorted(unknown))}")
    missing = required - set(body)
    if missing:
        raise ApiError(422, "validation_failed", f"missing field(s): {', '.join(sorted(missing))}")
    return body


def _int(v: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise ApiError(422, "validation_failed", f"{name} must be an integer between {lo} and {hi}")
    return v


def _bool(v: Any, name: str) -> bool:
    if not isinstance(v, bool):
        raise ApiError(422, "validation_failed", f"{name} must be a boolean")
    return v


def _str(v: Any, name: str, max_len: int = 600) -> str:
    if not isinstance(v, str) or not v or len(v) > max_len:
        raise ApiError(422, "validation_failed", f"{name} must be a non-empty string")
    return v


def _qint(q: dict, name: str, default: int, lo: int, hi: int) -> int:
    raw = q.get(name)
    if raw is None or raw == "":
        return default
    if not re.fullmatch(r"\d{1,9}", raw):
        raise ApiError(422, "validation_failed", f"{name} must be an integer")
    return _int(int(raw), name, lo, hi)


def is_loopback(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    return addr.is_loopback or bool(mapped and mapped.is_loopback)


def load_pin(config: Config | None) -> str | None:
    """``Config.local_api_pin`` (lyra.conf / ``LYRA_LOCAL_API_PIN``, CR-PL-2). Backward compatible
    fallbacks for configs built without it: ``config.extra``, the env var, then ``[lyra]`` in lyra.conf."""
    pin = None
    if config is not None:
        pin = getattr(config, "local_api_pin", None) or (config.extra or {}).get("local_api_pin")
    if not pin:
        pin = os.environ.get("LYRA_LOCAL_API_PIN")
    if not pin:
        path = Path(os.environ.get("LYRA_CONFIG", "/etc/lyra/lyra.conf"))
        try:
            if path.is_file():
                cp = configparser.ConfigParser()
                cp.read(path, encoding="utf-8")
                pin = cp.get("lyra", "local_api_pin", fallback=None)
        except (OSError, configparser.Error):
            pin = None
    pin = (pin or "").strip()
    return pin or None


class _TTLCache:
    def __init__(self) -> None:
        self._data: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: str, ttl: float, fn: Callable[[], Any]) -> Any:
        now = time.monotonic()
        with self._lock:
            hit = self._data.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1]
        val = fn()
        with self._lock:
            self._data[key] = (now, val)
        return val

    def clear(self, key: str | None = None) -> None:
        with self._lock:
            if key is None:
                self._data.clear()
            elif key.endswith(":"):                      # prefix, e.g. "net:"
                for k in [k for k in self._data if k.startswith(key)]:
                    self._data.pop(k, None)
            else:
                self._data.pop(key, None)


class LocalApi:
    """Request routing and handlers, independent of the HTTP plumbing."""

    def __init__(self, *, config: Config | None, db: Database, paths: Paths, engine: PlayerEngine,
                 library: Library, outputs: Any = None, bluetooth: Any = None, identity: Any = None,
                 mpd: Any = None, static_dir: Path | None = None, pin: str | None = None,
                 hostname: str | None = None, net: Any = None):
        # net: lyra.net.server.NetClient (or anything with .call(op, **args)); None = no lyra-net
        self.net = net
        self.config = config
        self.db = db
        self.paths = paths
        self.engine = engine
        self.library = library
        self.outputs = outputs
        self.bluetooth = bluetooth
        self.identity = identity
        self.mpd = mpd if mpd is not None else engine.mpd
        self.static_dir = (static_dir or STATIC_DIR).resolve()
        self.pin = pin
        self._pin_failures: dict[str, tuple[int, float]] = {}  # ip -> (failures, locked_until)
        self._pin_lock = threading.Lock()
        self._clock: Callable[[], float] = time.monotonic
        self.hostname = (hostname or socket.gethostname() or "lyra").lower()
        self.cache = _TTLCache()
        self.started_at = time.monotonic()
        R = self._routes = []  # (method, compiled regex, handler)

        def route(method: str, pattern: str, fn: Callable) -> None:
            R.append((method, re.compile("^" + pattern + "$"), fn))

        ident = r"([A-Za-z0-9_\-]{1,64})"
        route("GET", "/api/status", self.h_status)
        route("GET", "/api/device/qr.svg", self.h_qr)
        route("GET", "/api/diagnostics", self.h_diagnostics)
        route("GET", "/api/tracks", self.h_tracks)
        route("GET", "/api/artists", self.h_artists)
        route("GET", "/api/albums", self.h_albums)
        route("GET", "/api/artwork/" + ident, self.h_artwork)
        route("GET", "/api/playlist-artwork/" + ident, self.h_playlist_artwork)
        route("GET", "/api/playlists", self.h_playlists)
        route("POST", "/api/playlists", self.h_playlist_create)
        route("GET", "/api/playlists/" + ident, self.h_playlist)
        route("DELETE", "/api/playlists/" + ident, self.h_playlist_delete)
        route("GET", "/api/history", self.h_history)
        route("GET", "/api/favorites", self.h_favorites)
        route("POST", "/api/favorites/" + ident, self.h_favorite_add)
        route("DELETE", "/api/favorites/" + ident, self.h_favorite_remove)
        route("POST", "/api/library/rescan", self.h_rescan)
        route("GET", "/api/player", self.h_player)
        route("GET", "/api/player/queue", self.h_queue)
        route("POST", "/api/player/(play|pause|toggle|stop|next|previous|seek|volume|shuffle|repeat|crossfade|sleep)",
              self.h_player_action)
        route("GET", "/api/audio", self.h_audio)
        route("POST", "/api/audio/output", self.h_audio_output)
        route("GET", "/api/bluetooth/devices", self.h_bt_devices)
        route("POST", "/api/bluetooth/(scan|pair|connect|disconnect|forget|power)", self.h_bt_action)
        route("GET", "/api/network", self.h_network)
        route("POST", "/api/network/(scan|connect|forget|mode|radio|country)", self.h_network_action)
        route("POST", "/api/network/hotspot/(start|stop|config|reveal)", self.h_hotspot_action)
        route("GET", "/api/settings", self.h_settings)
        route("PATCH", "/api/settings", self.h_settings_patch)
        route("POST", "/api/internal/library-changed", self.h_internal_library_changed)
        route("POST", "/api/internal/command", self.h_internal_command)
        route("GET", "/api/internal/report", self.h_internal_report)

        # Streaming routes (large uploads: videos, update bundles). The handler gets
        # ``stream=BodyStream`` (file-like, exact Content-Length, max_bytes enforced) instead of a
        # parsed JSON body. Same Host / X-Lyra-Local / PIN rules as every other route.
        self._raw_limits: dict[Callable, int] = {}

        def route_raw(method: str, pattern: str, fn: Callable, max_bytes: int) -> None:
            R.append((method, re.compile("^" + pattern + "$"), fn))
            self._raw_limits[fn] = int(max_bytes)

        # Feature modules register their own endpoints (lyra.api.routes_update,
        # lyra.api.routes_video, ...): register(api, route, route_raw).
        import importlib
        for modname in ROUTE_MODULES:
            try:
                mod = importlib.import_module(f"{__package__}.{modname}")
            except ModuleNotFoundError as e:
                if e.name and e.name.endswith(modname):
                    continue
                raise
            mod.register(self, route, route_raw)

    # ---- dispatch ------------------------------------------------------------------------
    def host_allowed(self, host_header: str | None) -> bool:
        if not host_header:
            return False
        h = host_header.strip().lower()
        if h.startswith("["):
            h = h[1:h.find("]")] if "]" in h else h
        elif h.count(":") == 1:
            h = h.split(":", 1)[0]
        h = h.rstrip(".")
        try:
            ipaddress.ip_address(h)
            return True
        except ValueError:
            pass
        return h in ("localhost", "lyra", self.hostname) or h.endswith(".local") or h == f"{self.hostname}.local"

    def handle(self, method: str, raw_path: str, headers: Any, client_ip: str,
               read_body: Callable[[], bytes], local_ip: str | None = None,
               open_stream: Callable[[int], "BodyStream"] | None = None) -> Response:
        try:
            captive = self.captive_redirect(method, raw_path, headers, local_ip)
            if captive is not None:
                return captive
            return self._handle(method, raw_path, headers, client_ip, read_body, open_stream)
        except ApiError as e:
            return error_response(e.status, e.code, e.message)
        except Exception as e:  # noqa: BLE001
            mapped = self.map_exception(e)
            if mapped is not None:
                return mapped
            log.exception("unhandled error for %s %s", method, raw_path.split("?")[0])
            return error_response(500, "internal", "internal error")

    # ---- captive portal (hotspot only) ------------------------------------------------------
    def hotspot_active(self) -> bool:
        if self.net is None:
            return False
        def fetch() -> bool:
            try:
                return bool(((self.net.call("status", timeout=3) or {}).get("hotspot") or {}).get("active"))
            except Exception:  # noqa: BLE001 - lyra-net down: fall back to the address check alone
                return True
        return self.cache.get("net:hotspot", 5.0, fetch)

    def captive_redirect(self, method: str, raw_path: str, headers: Any, local_ip: str | None) -> Response | None:
        """When a phone joins LYRA's hotspot, answer its connectivity checks (and any request for a
        foreign host name - NetworkManager's dnsmasq resolves every name to us) with a redirect to
        the LYRA UI, so the OS opens it as a captive portal. Only for connections that arrived on
        the hotspot address; on a normal network nothing changes."""
        if not local_ip or local_ip.removeprefix("::ffff:") != HOTSPOT_IP:
            return None
        if not self.hotspot_active():
            return None
        path = urlsplit(raw_path).path or "/"
        host = (headers.get("Host") or "").strip().lower().split(":")[0].rstrip(".")
        ours = host in (HOTSPOT_IP, "lyra", "lyra.local", self.hostname, f"{self.hostname}.local")
        if ours and path.lower() not in CAPTIVE_PROBE_PATHS:
            return None
        if method not in ("GET", "HEAD"):
            return None if ours else error_response(403, "forbidden", "not a LYRA address")
        target = f"http://{HOTSPOT_IP}/"
        body = (f'<!doctype html><meta charset="utf-8"><title>LYRA</title>'
                f'<meta http-equiv="refresh" content="0;url={target}"><a href="{target}">Open LYRA</a>').encode()
        return Response(302, body, {"Location": target, "Content-Type": "text/html; charset=utf-8",
                                    "Cache-Control": "no-store"})

    # ---- network (lyra-net) ----------------------------------------------------------------
    def _net(self, op: str, timeout: float = 10, **args: Any) -> Any:
        if self.net is None:
            raise ApiError(503, "unavailable", "network management is not available")
        try:
            return self.net.call(op, timeout=timeout, **args)
        except Exception as e:  # noqa: BLE001
            code = getattr(e, "code", "network_error")
            status = {"validation_failed": 422, "conflict": 409, "unavailable": 503, "bad_request": 400,
                      "timeout": 504}.get(code, 502)
            raise ApiError(status, code, str(e)) from None

    def network_status(self) -> dict | None:
        if self.net is None:
            return None
        def fetch():
            try:
                return self._net("status", timeout=4)
            except ApiError as e:
                return {"available": False, "error": e.message, "state": "unavailable"}
        return self.cache.get("net:status", 2.0, fetch)

    def h_network(self, body: dict, query: dict) -> Response:
        self.cache.clear("net:status")
        st = self.network_status()
        if st is None:
            raise ApiError(503, "unavailable", "network management is not available")
        return json_response(st)

    def h_network_action(self, action: str, body: dict, query: dict) -> Response:
        self.cache.clear("net:")
        if action == "scan":
            _fields(body, set())
            return json_response(self._net("scan", timeout=40))
        if action == "connect":
            _fields(body, {"ssid", "password", "uuid"})
            if not body.get("ssid") and not body.get("uuid"):
                raise ApiError(422, "validation_failed", "ssid or uuid required")
            args = {k: body[k] for k in ("ssid", "password", "uuid") if body.get(k) is not None}
            for k, v in args.items():
                _str(v, k, 128)
            return json_response(self._net("join", **args), 202)
        if action == "forget":
            _fields(body, {"uuid"}, {"uuid"})
            return json_response(self._net("forget", uuid=_str(body["uuid"], "uuid", 64)))
        if action == "mode":
            _fields(body, {"mode"}, {"mode"})
            return json_response(self._net("set_mode", mode=_str(body["mode"], "mode", 16)))
        if action == "country":
            _fields(body, {"country"}, {"country"})
            return json_response(self._net("set_country", timeout=20, country=_str(body["country"], "country", 2)))
        _fields(body, {"on"}, {"on"})
        if not isinstance(body["on"], bool):
            raise ApiError(422, "validation_failed", "on must be a boolean")
        return json_response(self._net("radio", timeout=20, on=body["on"]))

    def h_hotspot_action(self, action: str, body: dict, query: dict) -> Response:
        self.cache.clear("net:")
        if action == "start":
            _fields(body, set())
            return json_response(self._net("hotspot_start", timeout=45))
        if action == "stop":
            _fields(body, set())
            return json_response(self._net("hotspot_stop", timeout=30))
        if action == "config":
            _fields(body, {"ssid", "password"})
            args = {k: _str(body[k], k, 128) for k in ("ssid", "password") if body.get(k) is not None}
            if not args:
                raise ApiError(422, "validation_failed", "ssid and/or password required")
            return json_response(self._net("hotspot_config", timeout=45, **args))
        # reveal: the password is only ever returned by a POST, i.e. behind X-Lyra-Local + PIN
        _fields(body, set())
        info = self._net("hotspot_reveal")
        info["qr_wifi_svg"] = qr.svg(info["qr_payload"])
        info["qr_url_svg"] = qr.svg(info["urls"][0])
        return json_response(info)

    @staticmethod
    def map_exception(e: Exception) -> Response | None:
        if isinstance(e, (PlayerError, LibraryError)):
            return error_response(e.status, e.code, str(e))
        if isinstance(e, OutputConflict):
            return error_response(409, "conflict", str(e))
        if isinstance(e, BluetoothError):
            code = getattr(e, "code", "bluetooth_error")
            return error_response(BT_STATUS.get(code, 409), code, str(e))
        if isinstance(e, MPDError):
            return error_response(503, "mpd_unavailable", f"MPD error: {e}")
        if isinstance(e, ValueError):
            return error_response(422, "validation_failed", str(e))
        if isinstance(e, LookupError):
            return error_response(404, "not_found", str(e) or "not found")
        return None

    def _handle(self, method: str, raw_path: str, headers: Any, client_ip: str,
                read_body: Callable[[], bytes],
                open_stream: Callable[[int], "BodyStream"] | None = None) -> Response:
        if len(raw_path) > 4096:
            raise ApiError(414, "bad_request", "URI too long")
        parts = urlsplit(raw_path)
        path = parts.path or "/"
        if not self.host_allowed(headers.get("Host")):
            raise ApiError(421, "forbidden", "unexpected Host header")
        if method not in ("GET", "HEAD") and headers.get("X-Lyra-Local") != "1":
            raise ApiError(403, "forbidden", "missing X-Lyra-Local: 1 header")
        loop = is_loopback(client_ip)
        if path.startswith("/api/internal/") and not loop:
            raise ApiError(403, "forbidden", "internal endpoints are only available on 127.0.0.1")
        if not path.startswith("/api/"):
            if path == "/api":
                raise ApiError(404, "not_found", "no such endpoint")
            if method not in ("GET", "HEAD"):
                raise ApiError(405, "bad_request", "method not allowed")
            return self.static(path)
        if self.pin and not loop and not (method in ("GET", "HEAD") and path == "/api/status"):
            locked = self._pin_locked_for(client_ip)
            if locked > 0:
                resp = error_response(429, "rate_limited", "too many wrong PINs, try again later")
                resp.headers["Retry-After"] = str(int(locked) + 1)
                return resp
            given = headers.get("X-Lyra-Pin") or ""
            if not hmac.compare_digest(given.encode("utf-8"), self.pin.encode("utf-8")):
                if given:  # a missing PIN (first page load) is not a guess
                    self._pin_failed(client_ip)
                raise ApiError(401, "unauthorized", "PIN required (X-Lyra-Pin)")
            self._pin_ok(client_ip)
        match_method = "GET" if method == "HEAD" else method
        path_matched = False
        for m, rx, fn in self._routes:
            mo = rx.match(path)
            if not mo:
                continue
            path_matched = True
            if m != match_method:
                continue
            query = {k: v[-1] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
            if fn in self._raw_limits:
                if open_stream is None:
                    raise ApiError(400, "bad_request", "streaming body not available")
                stream = open_stream(self._raw_limits[fn])
                return fn(*mo.groups(), stream=stream, query=query, headers=headers)
            body: dict = {}
            if method in ("POST", "PUT", "PATCH", "DELETE"):
                ctype = (headers.get("Content-Type") or "").split(";")[0].strip().lower()
                raw = read_body()
                if raw.strip() and ctype != "application/json":
                    raise ApiError(415, "unsupported_media_type", "Content-Type must be application/json")
                body = parse_json_body(raw)
            extra = {"client_ip": client_ip, "headers": headers} if _wants_context(fn) else {}
            return fn(*mo.groups(), body=body, query=query, **extra)
        if path_matched:
            raise ApiError(405, "bad_request", "method not allowed")
        raise ApiError(404, "not_found", "no such endpoint")

    # ---- PIN throttle --------------------------------------------------------------------
    def _pin_locked_for(self, ip: str) -> float:
        with self._pin_lock:
            rec = self._pin_failures.get(ip)
            return max(0.0, rec[1] - self._clock()) if rec else 0.0

    def _pin_failed(self, ip: str) -> None:
        with self._pin_lock:
            n, _ = self._pin_failures.get(ip, (0, 0.0))
            n += 1
            until = self._clock() + PIN_LOCKOUT_S if n >= PIN_MAX_FAILURES else 0.0
            self._pin_failures[ip] = (0 if until else n, until)
            if len(self._pin_failures) > PIN_TRACKED_CLIENTS:  # bounded memory
                oldest = min(self._pin_failures, key=lambda k: self._pin_failures[k][1])
                self._pin_failures.pop(oldest, None)
        if until:
            log.warning("local API: %d wrong PINs from %s, locked for %ds", n, ip, PIN_LOCKOUT_S)

    def _pin_ok(self, ip: str) -> None:
        if ip in self._pin_failures:
            with self._pin_lock:
                rec = self._pin_failures.get(ip)
                if rec and rec[1] <= self._clock():
                    self._pin_failures.pop(ip, None)

    # ---- static files --------------------------------------------------------------------
    def static(self, path: str) -> Response:
        rel = unquote(path).lstrip("/") or "index.html"
        if rel.endswith("/"):
            rel += "index.html"
        segs = rel.split("/")
        if ("\\" in rel or "\x00" in rel or ":" in rel
                or any(s in ("", ".", "..") or s.startswith(".") for s in segs)):
            raise ApiError(404, "not_found", "not found")
        p = self.static_dir.joinpath(*segs).resolve()
        if self.static_dir not in p.parents or not p.is_file():
            raise ApiError(404, "not_found", "not found")
        mime = STATIC_MIME.get(p.suffix.lower())
        if mime is None:
            raise ApiError(404, "not_found", "not found")
        headers = {"Content-Type": mime, "Cache-Control": "no-cache"}
        if p.suffix.lower() == ".html":
            headers["Content-Security-Policy"] = CSP_HTML
        elif p.suffix.lower() == ".svg":
            headers["Content-Security-Policy"] = CSP_SVG
        return Response(200, headers=headers, file=p)

    def _image(self, p: Path | None) -> Response:
        if p is None:
            raise ApiError(404, "not_found", "no artwork")
        return Response(200, headers={"Content-Type": IMAGE_MIME[p.suffix.lower()],
                                      "Cache-Control": "private, max-age=86400",
                                      "Content-Security-Policy": "default-src 'none'"}, file=p)

    # ---- status / device -----------------------------------------------------------------
    def device_info(self) -> dict:
        ident = self.identity
        st = self.db.get_state
        claimed = bool(st("claimed", False))
        name = st("device_name", None) or self.db.get_setting("device.name") or "LYRA"
        return {
            "id": getattr(ident, "device_id", None), "short_id": getattr(ident, "short_id", None),
            "name": name, "version": VERSION, "claimed": claimed,
            "claim_code": None if claimed else st("claim_code", None),
            "claim_url": None if claimed else st("claim_url", None),
            "claim_expires_at": None if claimed else st("claim_expires_at", None),
            "owner_name": st("owner_name", None) if claimed else None,
            "cloud_online": bool(st("cloud_online", False)), "last_sync_at": st("last_sync_at", None),
            "last_sync_result": st("last_result", "never"), "registered": bool(st("registered", False)),
            "registration_error": st("registration_error", None),
        }

    def storage(self) -> dict:
        def compute() -> dict:
            if _system is not None:
                try:
                    return _system.storage_metrics(self.paths)
                except Exception as e:  # noqa: BLE001
                    log.debug("storage_metrics failed: %s", e)
            import shutil
            try:
                u = shutil.disk_usage(self.paths.root)
                total, free = int(u.total), int(u.free)
            except OSError:
                total = free = 0
            return {"total_bytes": total, "free_bytes": free, "music_bytes": self.library.music_bytes()}
        return self.cache.get("storage", 10.0, compute)

    def system(self) -> dict:
        def compute() -> dict:
            if _system is not None:
                try:
                    return _system.system_metrics()
                except Exception as e:  # noqa: BLE001
                    log.debug("system_metrics failed: %s", e)
            return {"cpu_temp_c": None, "mem_used_bytes": None, "mem_total_bytes": None,
                    "uptime_s": round(time.monotonic() - self.started_at, 2), "load_1m": None}
        return self.cache.get("system", 3.0, compute)

    def audio_state(self) -> dict:
        if self.outputs is None:
            return {"output": "analog", "bluetooth": None, "available_outputs": ["analog"]}
        return self.cache.get("audio", 1.5, self.outputs.state)

    def h_status(self, body: dict, query: dict) -> Response:
        try:
            audio = self.audio_state()
        except Exception as e:  # noqa: BLE001 - status must always answer
            log.warning("audio state unavailable: %s", e)
            audio = {"output": self.db.get_setting("audio.output") or "analog", "bluetooth": None,
                     "available_outputs": ["analog", "bluetooth"]}
        return json_response({
            "device": self.device_info(), "player": self.engine.state(), "audio": audio,
            "storage": self.storage(), "system": self.system(),
            "network": self.network_status(),
            "local_api": {"pin_required": bool(self.pin)},
        })

    def h_qr(self, body: dict, query: dict) -> Response:
        info = self.device_info()
        url = info.get("claim_url")
        if not isinstance(url, str) or not re.match(r"^https?://[^\s]{1,300}$", url):
            raise ApiError(404, "not_found", "no claim code available")
        svg = self.cache.get("qr:" + url, 3600.0, lambda: qr.svg(url))
        return Response(200, svg.encode("utf-8"), {"Content-Type": "image/svg+xml",
                                                   "Cache-Control": "no-store",
                                                   "Content-Security-Policy": CSP_SVG})

    def h_diagnostics(self, body: dict, query: dict) -> Response:
        checks: list[dict] = []

        def check(name: str, fn: Callable[[], tuple[bool, str]]) -> None:
            try:
                ok, detail = fn()
            except Exception as e:  # noqa: BLE001
                ok, detail = False, f"{type(e).__name__}: {e}"
            checks.append({"name": name, "ok": bool(ok), "detail": str(detail)[:300]})

        def mpd_check() -> tuple[bool, str]:
            self.mpd.ping()
            names = [o.get("outputname") for o in self.mpd.outputs()]
            return True, "reachable; outputs: " + ", ".join(str(n) for n in names)

        def bt_check() -> tuple[bool, str]:
            if self.bluetooth is None:
                return False, "bluetooth manager not running"
            a = self.bluetooth.adapter()
            return bool(a.get("powered")), f"address {a.get('address')}, powered={a.get('powered')}"

        def bluealsa_check() -> tuple[bool, str]:
            proc = Path("/proc")
            if not proc.is_dir():
                return False, "not checked (no /proc on this OS)"
            for d in proc.iterdir():
                if d.name.isdigit():
                    try:
                        comm = (d / "comm").read_text().strip()
                    except OSError:
                        continue
                    if comm.startswith("bluealsa"):
                        return True, f"running (pid {d.name})"
            return False, "bluealsa daemon not running"

        def disk_check() -> tuple[bool, str]:
            s = self.storage()
            free = s.get("free_bytes") or 0
            return free > 500 * 1024 * 1024, f"{free // (1024 * 1024)} MiB free of {(s.get('total_bytes') or 0) // (1024 * 1024)} MiB"

        def db_check() -> tuple[bool, str]:
            r = self.db.one("PRAGMA quick_check")
            return (r is not None and r[0] == "ok"), (r[0] if r else "no result")

        def library_check() -> tuple[bool, str]:
            r = self.db.one("SELECT COUNT(*) AS n, SUM(available) AS a, SUM(missing) AS m, SUM(corrupt) AS c FROM tracks")
            return (not (r["m"] or 0) and not (r["c"] or 0)), \
                f"{r['n']} tracks, {r['a'] or 0} available, {r['m'] or 0} missing, {r['c'] or 0} corrupt"

        def network_check() -> tuple[bool, str]:
            net = Path("/sys/class/net")
            if not net.is_dir():
                return False, "not checked (no /sys/class/net on this OS)"
            up = []
            for d in net.iterdir():
                if d.name == "lo":
                    continue
                try:
                    if (d / "operstate").read_text().strip() == "up":
                        up.append(d.name)
                except OSError:
                    continue
            return bool(up), ("interfaces up: " + ", ".join(sorted(up))) if up else "no network interface is up (offline playback still works)"

        def cloud_check() -> tuple[bool, str]:
            info = self.device_info()
            hb = self.db.get_state("last_heartbeat_at", None)
            err = info.get("registration_error")
            detail = f"online={info['cloud_online']}, last heartbeat {hb or 'never'}, last sync {info['last_sync_at'] or 'never'}"
            if err:
                detail += f", registration error: {err}"
            return bool(info["cloud_online"]), detail + " (cached state from lyra-sync)"

        def player_check() -> tuple[bool, str]:
            return self.engine.monitor_alive, "monitor thread running" if self.engine.monitor_alive else "monitor thread not running"

        check("mpd", mpd_check)
        check("player", player_check)
        check("bluetooth_adapter", bt_check)
        check("bluealsa", bluealsa_check)
        check("disk", disk_check)
        check("database", db_check)
        check("library", library_check)
        check("network", network_check)
        check("cloud", cloud_check)
        out: dict = {"checks": checks}
        if self.bluetooth is not None and hasattr(self.bluetooth, "diagnostics"):
            try:
                out["bluetooth"] = self.bluetooth.diagnostics()
            except Exception as e:  # noqa: BLE001
                out["bluetooth"] = {"error": str(e)}
        if _system is not None and hasattr(_system, "system_details"):
            try:
                out["system"] = _system.system_details()
            except Exception:  # noqa: BLE001
                pass
        return json_response(out)

    # ---- library -------------------------------------------------------------------------
    def h_tracks(self, body: dict, query: dict) -> Response:
        allowed = {"q", "artist", "album", "sort", "order", "limit", "offset", "include_unavailable"}
        if set(query) - allowed:
            raise ApiError(422, "validation_failed", "unknown query parameter")
        for k in ("q", "artist", "album"):
            if len(query.get(k, "")) > 300:
                raise ApiError(422, "validation_failed", f"{k} too long")
        items, total = self.library.tracks(
            q=query.get("q") or None, artist=query.get("artist") or None, album=query.get("album") or None,
            sort=query.get("sort") or None, order=query.get("order") or None,
            limit=_qint(query, "limit", 100, 1, 500), offset=_qint(query, "offset", 0, 0, 10**9),
            include_unavailable=query.get("include_unavailable") in ("1", "true"))
        return json_response({"items": items, "total": total})

    @staticmethod
    def _page_args(query: dict) -> dict:
        """Optional paging for artists/albums (touchscreen): ``limit``/``offset``/``prefix``.
        Without ``limit`` the full list is returned (backward compatible)."""
        prefix = query.get("prefix") or None
        if prefix is not None and len(prefix) > 50:
            raise ApiError(422, "validation_failed", "prefix too long")
        return {"limit": _qint(query, "limit", 0, 1, 500) if "limit" in query else None,
                "offset": _qint(query, "offset", 0, 0, 10**9), "prefix": prefix}

    def h_artists(self, body: dict, query: dict) -> Response:
        items, total = self.library.artists_page(**self._page_args(query))
        return json_response({"items": items, "total": total})

    def h_albums(self, body: dict, query: dict) -> Response:
        artist = query.get("artist") or None
        if artist and len(artist) > 300:
            raise ApiError(422, "validation_failed", "artist too long")
        items, total = self.library.albums_page(artist, **self._page_args(query))
        return json_response({"items": items, "total": total})

    def h_artwork(self, track_id: str, body: dict, query: dict) -> Response:
        return self._image(self.library.artwork_file(track_id))

    def h_playlist_artwork(self, playlist_id: str, body: dict, query: dict) -> Response:
        return self._image(self.library.playlist_artwork_file(playlist_id))

    def h_playlists(self, body: dict, query: dict) -> Response:
        return json_response({"items": self.library.playlists()})

    def h_playlist(self, playlist_id: str, body: dict, query: dict) -> Response:
        return json_response(self.library.playlist(playlist_id))

    def h_playlist_create(self, body: dict, query: dict) -> Response:
        _fields(body, {"name", "track_ids", "description"}, {"name"})
        pl = self.library.create_playlist(body["name"], body.get("track_ids", []), body.get("description", ""))
        return json_response(pl, 201)

    def h_playlist_delete(self, playlist_id: str, body: dict, query: dict) -> Response:
        _fields(body, set())
        self.library.delete_playlist(playlist_id)
        return Response(204)

    def h_history(self, body: dict, query: dict) -> Response:
        return json_response({"items": self.library.history(_qint(query, "limit", 50, 1, 500))})

    def h_favorites(self, body: dict, query: dict) -> Response:
        return json_response({"items": self.library.favorites()})

    def h_favorite_add(self, track_id: str, body: dict, query: dict) -> Response:
        _fields(body, set())
        self.library.add_favorite(track_id)
        return json_response({"track_id": track_id, "favorite": True})

    def h_favorite_remove(self, track_id: str, body: dict, query: dict) -> Response:
        _fields(body, set())
        self.library.remove_favorite(track_id)
        return json_response({"track_id": track_id, "favorite": False})

    def h_rescan(self, body: dict, query: dict) -> Response:
        _fields(body, set())
        res = self.library.scan_local()
        self.engine.on_library_changed()
        return json_response({"added": res["added"], "removed": res["removed"]})

    # ---- player --------------------------------------------------------------------------
    def h_player(self, body: dict, query: dict) -> Response:
        return json_response(self.engine.state())

    def h_queue(self, body: dict, query: dict) -> Response:
        return json_response(self.engine.queue_info())

    def h_player_action(self, action: str, body: dict, query: dict) -> Response:
        e = self.engine
        if action == "play":
            _fields(body, {"context", "start_index", "track_id", "shuffle"})
            ctx = body.get("context")
            if ctx is not None:
                _str(ctx, "context")
            if "start_index" in body:
                _int(body["start_index"], "start_index", 0, 100000)
            if "track_id" in body:
                _str(body["track_id"], "track_id", 64)
            if "shuffle" in body:
                _bool(body["shuffle"], "shuffle")
            if ctx is None and "track_id" not in body and "start_index" not in body:
                st = e.play(shuffle=body.get("shuffle"))
            else:
                st = e.play(context=ctx, start_index=body.get("start_index"), track_id=body.get("track_id"),
                            shuffle=body.get("shuffle"))
        elif action in ("pause", "toggle", "stop", "next", "previous"):
            _fields(body, set())
            st = {"pause": e.pause, "toggle": e.toggle, "stop": e.stop_playback, "next": e.next,
                  "previous": e.previous}[action]()
        elif action == "seek":
            _fields(body, {"position_ms"}, {"position_ms"})
            st = e.seek(_int(body["position_ms"], "position_ms", 0, 24 * 3600 * 1000))
        elif action == "volume":
            _fields(body, {"volume"}, {"volume"})
            st = e.set_volume(_int(body["volume"], "volume", 0, 100))
        elif action == "shuffle":
            _fields(body, {"shuffle"}, {"shuffle"})
            st = e.set_shuffle(_bool(body["shuffle"], "shuffle"))
        elif action == "repeat":
            _fields(body, {"repeat"}, {"repeat"})
            if body["repeat"] not in ("off", "all", "one"):
                raise ApiError(422, "validation_failed", "repeat must be off, all or one")
            st = e.set_repeat(body["repeat"])
        elif action == "crossfade":
            _fields(body, {"seconds"}, {"seconds"})
            st = e.set_crossfade(_int(body["seconds"], "seconds", 0, 12))
        else:  # sleep
            _fields(body, {"minutes"}, {"minutes"})
            st = e.set_sleep_timer(_int(body["minutes"], "minutes", 0, 720))
        return json_response(st)

    # ---- audio & bluetooth ---------------------------------------------------------------
    def _need_outputs(self) -> Any:
        if self.outputs is None:
            raise ApiError(503, "unavailable", "audio output manager not available")
        return self.outputs

    def _need_bt(self) -> Any:
        if self.bluetooth is None:
            raise ApiError(503, "adapter_unavailable", "bluetooth is not available")
        return self.bluetooth

    def h_audio(self, body: dict, query: dict) -> Response:
        self.cache.clear("audio")
        return json_response(self.audio_state())

    def h_audio_output(self, body: dict, query: dict) -> Response:
        _fields(body, {"output", "address"}, {"output"})
        if body["output"] not in ("analog", "bluetooth"):
            raise ApiError(422, "validation_failed", "output must be analog or bluetooth")
        addr = body.get("address")
        if addr is not None:
            addr = normalize_address(addr)
        res = self._need_outputs().set_output(body["output"], addr)
        self.cache.clear("audio")
        return json_response(res)

    def h_bt_devices(self, body: dict, query: dict) -> Response:
        bt = self._need_bt()
        try:
            adapter = bt.adapter()
        except BluetoothError as e:
            adapter = {"powered": False, "discovering": False, "address": None, "error": str(e)}
        return json_response({"adapter": adapter, "items": bt.devices()})

    def _switch_to_bt(self, addr: str) -> None:
        if self.outputs is None:
            return
        try:
            self.outputs.set_output("bluetooth", addr)
        except Exception as e:  # noqa: BLE001 - device is connected; output switch is best effort
            log.warning("connected %s but switching output failed: %s", addr, e)
        self.cache.clear("audio")

    def h_bt_action(self, action: str, body: dict, query: dict) -> Response:
        bt = self._need_bt()
        if action == "scan":
            _fields(body, {"seconds"})
            seconds = _int(body.get("seconds", 10), "seconds", 5, 30)
            bt.scan(seconds)
            return json_response({"scanning": True, "seconds": seconds}, 202)
        if action == "power":
            _fields(body, {"on"}, {"on"})
            if not isinstance(body["on"], bool):
                raise ApiError(422, "validation_failed", "on must be a boolean")
            if not hasattr(bt, "set_power"):
                raise ApiError(503, "unavailable", "bluetooth power control not available")
            adapter = bt.set_power(body["on"])
            self.cache.clear("audio")
            return json_response({"adapter": adapter})
        _fields(body, {"address"}, {"address"})
        addr = normalize_address(body["address"])
        if action == "pair":
            dev = bt.pair(addr)
            self._switch_to_bt(addr)
            return json_response(dev)
        if action == "connect":
            dev = bt.connect(addr)
            self._switch_to_bt(addr)
            return json_response(bt.device(addr) or dev if hasattr(bt, "device") else dev)
        if action == "disconnect":
            bt.disconnect(addr)
        else:
            bt.forget(addr)
        self.cache.clear("audio")
        return json_response({"address": addr, "ok": True})

    # ---- settings ------------------------------------------------------------------------
    def settings(self) -> dict:
        allv = self.db.all_settings()
        return {k: allv.get(k, DEFAULT_SETTINGS[k]) for k in SETTING_KEYS}

    def h_settings(self, body: dict, query: dict) -> Response:
        return json_response(self.settings())

    def h_settings_patch(self, body: dict, query: dict) -> Response:
        if not body:
            raise ApiError(422, "validation_failed", "no settings given")
        _fields(body, set(SETTING_KEYS))
        clean: dict[str, Any] = {}
        for k, v in body.items():
            if k == "audio.output":
                if v not in ("analog", "bluetooth"):
                    raise ApiError(422, "validation_failed", "audio.output must be analog or bluetooth")
            elif k == "audio.bt_address":
                v = None if v is None else normalize_address(v)
            elif k in ("audio.fallback_to_analog", "player.shuffle", "player.resume_autoplay"):
                _bool(v, k)
            elif k == "player.volume":
                _int(v, k, 0, 100)
            elif k == "player.repeat":
                if v not in ("off", "all", "one"):
                    raise ApiError(422, "validation_failed", "player.repeat must be off, all or one")
            elif k == "player.crossfade_s":
                _int(v, k, 0, 12)
            elif k == "sync.deletion_policy":
                if v not in ("keep", "mirror"):
                    raise ApiError(422, "validation_failed", "sync.deletion_policy must be keep or mirror")
            elif k == "device.name":
                if not isinstance(v, str) or not v.strip() or len(v) > 64 or any(ord(c) < 32 for c in v):
                    raise ApiError(422, "validation_failed", "device.name must be 1-64 printable characters")
                v = v.strip()
            clean[k] = v
        for k, v in clean.items():
            if k == "player.volume":
                self.engine.set_volume(v)
            elif k == "player.shuffle":
                self.engine.set_shuffle(v)
            elif k == "player.repeat":
                self.engine.set_repeat(v)
            elif k == "player.crossfade_s":
                self.engine.set_crossfade(v)
            else:
                # audio.output is the *preference*: the output manager follows it when the
                # device (re)connects; use POST /api/audio/output to switch immediately.
                self.db.set_setting(k, v)
        self.cache.clear("audio")
        return json_response(self.settings())

    # ---- internal (loopback only) --------------------------------------------------------
    def h_internal_library_changed(self, body: dict, query: dict) -> Response:
        res = self.engine.on_library_changed()
        self.cache.clear("storage")
        return json_response({"ok": True, **res})

    def h_internal_report(self, body: dict, query: dict) -> Response:
        try:
            audio = dict(self.audio_state())
        except Exception as e:  # noqa: BLE001
            log.warning("audio state unavailable: %s", e)
            audio = {"output": self.db.get_setting("audio.output") or "analog", "bluetooth": None}
        audio_out = {"output": audio.get("output") or "analog", "bluetooth": audio.get("bluetooth")}
        return json_response({"playback": self.engine.report(), "audio": audio_out})

    def h_internal_command(self, body: dict, query: dict) -> Response:
        ctype = body.get("type")
        payload = body.get("payload", {})
        if payload is None:
            payload = {}
        if not isinstance(ctype, str):
            raise ApiError(400, "bad_request", "command type missing")
        if not isinstance(payload, dict):
            raise ApiError(400, "bad_request", "command payload must be an object")
        if ctype == "sync_now":
            raise ApiError(400, "bad_request", "sync_now is handled by lyra-sync")
        e = self.engine

        def need(key: str) -> Any:
            if key not in payload:
                raise ValueError(f"payload.{key} is required")
            return payload[key]

        def set_output() -> Any:
            if self.outputs is None:
                raise OutputConflict("audio output manager not available")
            out = need("output")
            if out not in ("analog", "bluetooth"):
                raise ValueError("output must be analog or bluetooth")
            addr = payload.get("address")
            r = self.outputs.set_output(out, normalize_address(addr) if addr else None)
            self.cache.clear("audio")
            return r

        def play_playlist() -> Any:
            pid = need("playlist_id")
            if not isinstance(pid, str) or not ID_RE.match(pid):
                raise ValueError("invalid playlist_id")
            sh = payload.get("shuffle")
            if sh is not None and not isinstance(sh, bool):
                raise ValueError("shuffle must be a boolean")
            si = payload.get("start_index")
            if si is not None and (isinstance(si, bool) or not isinstance(si, int) or si < 0):
                raise ValueError("start_index must be a non-negative integer")
            return e.play(context=f"playlist:{pid}", start_index=si, shuffle=sh)

        handlers: dict[str, Callable[[], Any]] = {
            "play": lambda: e.play(),
            "pause": e.pause, "toggle": e.toggle, "stop": e.stop_playback, "next": e.next,
            "previous": e.previous,
            "set_volume": lambda: e.set_volume(need("volume")),
            "seek": lambda: e.seek(need("position_ms")),
            "play_playlist": play_playlist,
            "set_shuffle": lambda: e.set_shuffle(need("shuffle")),
            "set_repeat": lambda: e.set_repeat(need("repeat")),
            "set_output": set_output,
        }
        fn = handlers.get(ctype)
        if fn is None:
            raise ApiError(400, "bad_request", f"unknown command type {ctype[:40]!r}")
        try:
            fn()
        except (PlayerError, LibraryError, OutputConflict, BluetoothError, MPDError, ValueError, LookupError) as ex:
            log.info("command %s (%s) failed: %s", body.get("id"), ctype, ex)
            return json_response({"status": "failed", "error": str(ex)[:300]})
        log.info("command %s (%s) done", body.get("id"), ctype)
        return json_response({"status": "done"})


class _Handler(BaseHTTPRequestHandler):
    server_version = "LYRA"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 30

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        log.debug("%s %s", self.client_address[0], format % args)

    def _dispatch(self) -> None:
        api: LocalApi = self.server.api  # type: ignore[attr-defined]
        self._body_consumed = self.command in ("GET", "HEAD", "OPTIONS")

        def read_body() -> bytes:
            if self.headers.get("Transfer-Encoding"):
                raise ApiError(411, "bad_request", "chunked request bodies are not supported")
            raw_len = self.headers.get("Content-Length")
            if raw_len is None or raw_len.strip() == "":
                self._body_consumed = True
                return b""
            if not raw_len.strip().isdigit():
                raise ApiError(400, "bad_request", "invalid Content-Length")
            n = int(raw_len)
            if n > MAX_BODY:
                raise ApiError(413, "payload_too_large", f"request body larger than {MAX_BODY} bytes")
            data = self.rfile.read(n) if n else b""
            if len(data) != n:
                raise ApiError(400, "bad_request", "incomplete request body")
            self._body_consumed = True
            return data

        try:
            local_ip = self.connection.getsockname()[0]
        except (OSError, IndexError):
            local_ip = None
        streams: list[BodyStream] = []

        def open_stream(max_bytes: int) -> BodyStream:
            if self.headers.get("Transfer-Encoding"):
                raise ApiError(411, "bad_request", "chunked request bodies are not supported")
            raw_len = (self.headers.get("Content-Length") or "").strip() or "0"   # no header = no body
            if not raw_len.isdigit():
                raise ApiError(400, "bad_request", "invalid Content-Length")
            n = int(raw_len)
            if n > max_bytes:
                raise ApiError(413, "payload_too_large", f"upload larger than {max_bytes} bytes")
            s = BodyStream(self.rfile, n)
            streams.append(s)
            return s

        resp = api.handle(self.command, self.path, self.headers, self.client_address[0], read_body,
                          local_ip=local_ip, open_stream=open_stream)
        if streams:
            self._body_consumed = all(s.remaining == 0 for s in streams)
        if not self._body_consumed:
            self.close_connection = True  # unread body left on the socket: do not reuse it
        self._send(resp)

    def _send(self, resp: Response) -> None:
        body = resp.body
        size = len(body)
        if resp.file is not None:
            try:
                size = resp.file.stat().st_size
            except OSError:
                resp = error_response(404, "not_found", "not found")
                body, size = resp.body, len(resp.body)
        self.send_response(resp.status)
        headers = {"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
                   "Referrer-Policy": "no-referrer", **resp.headers}
        for k, v in headers.items():
            self.send_header(k, v)
        if resp.status != 204 and resp.status != 304:
            self.send_header("Content-Length", str(size))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command == "HEAD" or resp.status in (204, 304):
            return
        if resp.file is not None:
            try:
                with open(resp.file, "rb") as f:
                    while True:
                        chunk = f.read(64 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except OSError as e:
                log.warning("error streaming %s: %s", resp.file.name, e)
                self.close_connection = True
        else:
            self.wfile.write(body)

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _dispatch


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32

    def server_bind(self) -> None:
        # HTTPServer.server_bind() calls socket.getfqdn(), a (reverse) name lookup that can
        # stall for seconds without network. We never need the FQDN.
        import socketserver
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = port

    def handle_error(self, request: Any, client_address: Any) -> None:
        log.debug("connection error from %s", client_address[0] if client_address else "?", exc_info=True)


class ApiServer:
    """Owns the HTTP server thread. ``port=0`` picks an ephemeral port (tests)."""

    def __init__(self, api: LocalApi, host: str = "0.0.0.0", port: int = 80):
        self.api = api
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        _Server.address_family = family
        self.httpd = _Server((host, port), _Handler)
        self.httpd.api = api  # type: ignore[attr-defined]
        self.host = host
        self.port = self.httpd.server_address[1]
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        h = "127.0.0.1" if self.host in ("0.0.0.0", "") else ("[::1]" if self.host == "::" else self.host)
        return f"http://{h}:{self.port}"

    def start(self) -> "ApiServer":
        self._thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.2},
                                        name="local-api", daemon=True)
        self._thread.start()
        log.info("local API listening on %s:%d", self.host, self.port)
        return self

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def stop(self) -> None:
        try:
            self.httpd.shutdown()
        finally:
            self.httpd.server_close()
