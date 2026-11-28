"""lyra-video -> lyra-core (loopback, header ``X-Lyra-Local: 1``; loopback never needs a PIN)."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Optional

ANALOG_DEVICE = "plughw:CARD=Headphones,DEV=0"


class CoreUnavailable(Exception):
    pass


class CoreClient:
    def __init__(self, base_url: str = "http://127.0.0.1:80", timeout: float = 3.0):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _req(self, method: str, path: str, body: Optional[dict] = None) -> Any:
        headers = {"Accept": "application/json", "User-Agent": "lyra-video", "Host": "127.0.0.1"}
        data = None
        if method != "GET":
            headers["X-Lyra-Local"] = "1"
            headers["Content-Type"] = "application/json"
            data = json.dumps(body or {}).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with self._opener.open(req, timeout=self.timeout) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise CoreUnavailable(str(e)) from None

    def player(self) -> dict:
        return self._req("GET", "/api/player")

    def audio(self) -> dict:
        return self._req("GET", "/api/audio")

    def pause(self) -> dict:
        return self._req("POST", "/api/player/pause")

    def resume(self) -> dict:
        return self._req("POST", "/api/player/play", {})

    def music_playing(self) -> bool:
        return (self.player() or {}).get("state") == "playing"


def alsa_device_for(audio: Optional[dict]) -> tuple[str, str]:
    """(ALSA device, output kind) for lyra-core's AudioState (docs/AUDIO.md)."""
    a = audio or {}
    bt = a.get("bluetooth") or {}
    if a.get("output") == "bluetooth" and bt.get("connected") and isinstance(bt.get("address"), str):
        addr = bt["address"].upper()
        if len(addr) == 17 and all(c in "0123456789ABCDEF:" for c in addr):
            return f"bluealsa:DEV={addr},PROFILE=a2dp", "bluetooth"
    return ANALOG_DEVICE, "analog"
