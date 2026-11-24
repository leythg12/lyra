"""Client for lyra-core's internal local API (127.0.0.1 only).

lyra-core may be restarting or not yet up; every call here is best effort and never raises:
* :meth:`report` returns ``None`` when the core is unreachable (caller reports "stopped").
* :meth:`command` returns ``{"status":"failed","error":...}`` when the core is unreachable.
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Any, Optional

log = logging.getLogger("lyra.sync.local")

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never proxy localhost


class LocalCoreClient:
    def __init__(self, base_url: str, *, timeout: float = 3.0, command_timeout: float = 20.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.command_timeout = command_timeout

    def _call(self, method: str, path: str, body: Any = None, timeout: Optional[float] = None) -> Any:
        data = None
        headers = {"Accept": "application/json"}
        if method != "GET":
            headers["X-Lyra-Local"] = "1"
            headers["Content-Type"] = "application/json"
            data = json.dumps(body if body is not None else {}).encode("utf-8")
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        with _OPENER.open(req, timeout=timeout or self.timeout) as resp:
            raw = resp.read(4 * 1024 * 1024)
        return json.loads(raw.decode("utf-8")) if raw else None

    def report(self) -> Optional[dict]:
        try:
            r = self._call("GET", "/api/internal/report")
            return r if isinstance(r, dict) else None
        except (OSError, ValueError, urllib.error.URLError) as e:
            log.debug("lyra-core report unavailable: %s", e)
            return None

    def command(self, cmd: dict) -> dict:
        body = {"id": cmd.get("id"), "type": cmd.get("type"), "payload": cmd.get("payload") or {}}
        try:
            r = self._call("POST", "/api/internal/command", body, timeout=self.command_timeout)
        except urllib.error.HTTPError as e:
            msg = f"lyra-core rejected command (HTTP {e.code})"
            try:
                err = json.loads(e.read().decode("utf-8")).get("error", {})
                if err.get("message"):
                    msg += f": {err['message']}"
            except Exception:  # noqa: BLE001 - best effort error text
                pass
            return {"status": "failed", "error": msg}
        except (OSError, ValueError, urllib.error.URLError) as e:
            return {"status": "failed", "error": f"lyra-core unreachable: {e}"}
        if not isinstance(r, dict) or r.get("status") not in ("done", "failed"):
            return {"status": "failed", "error": "lyra-core returned an invalid command result"}
        out = {"status": r["status"]}
        if r["status"] == "failed":
            out["error"] = str(r.get("error") or "command failed")[:300]
        return out

    def library_changed(self) -> bool:
        try:
            self._call("POST", "/api/internal/library-changed", {})
            return True
        except (OSError, ValueError, urllib.error.URLError) as e:
            log.info("could not notify lyra-core of library change: %s", e)
            return False
