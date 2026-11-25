"""Small blocking client for the lyra-core local API (docs/LOCAL_API.md), loopback only.

Everything the touchscreen shows or changes goes through here; lyra-screen never opens the
database or talks to MPD/BlueZ for playback state. Library lists are always fetched page by page
(``limit``/``offset``) so the UI never holds the whole library in memory.
"""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_TIMEOUT = 3.0
PAGE_SIZE = 40


class ApiError(Exception):
    """HTTP error returned by lyra-core (``status`` + ``code`` from the JSON error body)."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


class Unreachable(Exception):
    """lyra-core is not answering (not started yet, restarting, crashed)."""


class LocalApi:
    def __init__(self, base_url: str = "http://127.0.0.1:80", timeout: float = DEFAULT_TIMEOUT,
                 opener: Any = None):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        # No proxies: loopback must never be routed through an environment proxy.
        self._opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # ---- transport ------------------------------------------------------------------------
    def request(self, method: str, path: str, body: dict | None = None, query: dict | None = None,
                timeout: float | None = None, raw: bool = False) -> Any:
        url = self.base + path
        if query:
            q = {k: v for k, v in query.items() if v is not None}
            if q:
                url += "?" + urllib.parse.urlencode(q)
        data = None
        headers = {"Accept": "application/json", "User-Agent": "lyra-screen"}
        if method != "GET":
            headers["X-Lyra-Local"] = "1"
            headers["Content-Type"] = "application/json"
            data = json.dumps(body or {}).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                payload = resp.read()
                if raw:
                    return payload
                return json.loads(payload) if payload else {}
        except urllib.error.HTTPError as e:
            code, message = "http_error", f"HTTP {e.code}"
            try:
                err = json.loads(e.read() or b"{}").get("error") or {}
                code, message = err.get("code", code), err.get("message", message)
            except (ValueError, AttributeError, OSError):
                pass
            raise ApiError(e.code, code, message) from None
        except (urllib.error.URLError, ConnectionError, socket.timeout, TimeoutError, OSError) as e:
            raise Unreachable(str(e)) from None

    def get(self, path: str, **query: Any) -> Any:
        return self.request("GET", path, query=query)

    def post(self, path: str, body: dict | None = None, timeout: float | None = None) -> Any:
        return self.request("POST", path, body=body, timeout=timeout)

    # ---- status / player ------------------------------------------------------------------
    def status(self) -> dict:
        return self.get("/api/status")

    def player(self) -> dict:
        return self.get("/api/player")

    def audio(self) -> dict:
        return self.get("/api/audio")

    def toggle(self) -> dict:
        return self.post("/api/player/toggle")

    def next(self) -> dict:
        return self.post("/api/player/next")

    def previous(self) -> dict:
        return self.post("/api/player/previous")

    def seek(self, position_ms: int) -> dict:
        return self.post("/api/player/seek", {"position_ms": max(0, int(position_ms))})

    def set_volume(self, volume: int) -> dict:
        return self.post("/api/player/volume", {"volume": max(0, min(100, int(volume)))})

    def set_shuffle(self, on: bool) -> dict:
        return self.post("/api/player/shuffle", {"shuffle": bool(on)})

    def set_repeat(self, mode: str) -> dict:
        return self.post("/api/player/repeat", {"repeat": mode})

    def play(self, context: str | None = None, track_id: str | None = None,
             start_index: int | None = None, shuffle: bool | None = None) -> dict:
        body: dict[str, Any] = {}
        if context is not None:
            body["context"] = context
        if track_id is not None:
            body["track_id"] = track_id
        if start_index is not None:
            body["start_index"] = int(start_index)
        if shuffle is not None:
            body["shuffle"] = bool(shuffle)
        return self.post("/api/player/play", body)

    def set_output(self, output: str, address: str | None = None) -> dict:
        body: dict[str, Any] = {"output": output}
        if address:
            body["address"] = address
        return self.post("/api/audio/output", body, timeout=15)

    def artwork(self, track_id: str) -> bytes | None:
        try:
            return self.request("GET", "/api/artwork/" + urllib.parse.quote(track_id, safe=""),
                                raw=True, timeout=5)
        except ApiError as e:
            if e.status == 404:
                return None
            raise

    # ---- library (paged) ------------------------------------------------------------------
    def artists(self, offset: int = 0, limit: int = PAGE_SIZE, prefix: str | None = None) -> dict:
        return self.get("/api/artists", limit=limit, offset=offset, prefix=prefix)

    def albums(self, artist: str | None = None, offset: int = 0, limit: int = PAGE_SIZE,
               prefix: str | None = None) -> dict:
        return self.get("/api/albums", artist=artist, limit=limit, offset=offset, prefix=prefix)

    def tracks(self, offset: int = 0, limit: int = PAGE_SIZE, q: str | None = None,
               artist: str | None = None, album: str | None = None) -> dict:
        return self.get("/api/tracks", limit=limit, offset=offset, q=q, artist=artist, album=album)

    def playlists(self) -> dict:
        return self.get("/api/playlists")

    def playlist(self, playlist_id: str) -> dict:
        return self.get("/api/playlists/" + urllib.parse.quote(playlist_id, safe=""))

    # ---- network (lyra-net owns Wi-Fi/hotspot; lyra-core proxies it) -----------------------
    def network(self) -> dict:
        return self.get("/api/network")

    def network_action(self, action: str, timeout: float = 30, **body: Any) -> dict:
        """action: scan | connect | forget | mode | radio"""
        return self.post("/api/network/" + action, body, timeout=timeout)

    def hotspot_action(self, action: str, timeout: float = 45, **body: Any) -> dict:
        """action: start | stop | config | reveal"""
        return self.post("/api/network/hotspot/" + action, body, timeout=timeout)

    # ---- bluetooth (lyra-core owns BlueZ; see lyra.screen.bluetooth) ----------------------
    def bt_devices(self) -> dict:
        return self.get("/api/bluetooth/devices")

    def bt_action(self, action: str, address: str | None = None, timeout: float = 60, **extra: Any) -> dict:
        body: dict[str, Any] = dict(extra)
        if address is not None:
            body["address"] = address
        return self.post("/api/bluetooth/" + action, body, timeout=timeout)
