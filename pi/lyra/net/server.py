"""lyra-net control socket: one JSON request per line, one JSON response per line.

  -> {"op": "status", "args": {}}
  <- {"ok": true, "result": {...}}  |  {"ok": false, "error": {"code": "...", "message": "..."}}

The socket lives in /run/lyra-net (systemd RuntimeDirectory, group lyra-net, mode 0660); only
the ``lyra`` user (lyra-core) is a member of that group. Nothing else can change networking.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import socketserver
import threading
from pathlib import Path
from typing import Any

from .controller import NetController, NetError
from .nm import NmError

log = logging.getLogger("lyra.net.server")
MAX_REQUEST = 16 * 1024
DEFAULT_SOCKET = "/run/lyra-net/control.sock"


def dispatch(controller: NetController, raw: bytes) -> dict:
    try:
        req = json.loads(raw.decode("utf-8"))
        if not isinstance(req, dict) or not isinstance(req.get("op"), str):
            raise NetError("request must be {op, args}", "bad_request")
        args = req.get("args") or {}
        if not isinstance(args, dict):
            raise NetError("args must be an object", "bad_request")
        return {"ok": True, "result": controller.handle(req["op"], args)}
    except (NetError, NmError) as e:
        return {"ok": False, "error": {"code": e.code, "message": str(e)}}
    except (ValueError, UnicodeDecodeError):
        return {"ok": False, "error": {"code": "bad_request", "message": "invalid JSON"}}
    except TypeError as e:
        return {"ok": False, "error": {"code": "validation_failed", "message": str(e)}}
    except Exception:  # noqa: BLE001
        log.exception("lyra-net request failed")
        return {"ok": False, "error": {"code": "internal", "message": "internal error"}}


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.connection.settimeout(120)
        raw = self.rfile.readline(MAX_REQUEST + 1)
        if not raw:
            return
        if len(raw) > MAX_REQUEST:
            resp = {"ok": False, "error": {"code": "bad_request", "message": "request too large"}}
        else:
            resp = dispatch(self.server.controller, raw)  # type: ignore[attr-defined]
        self.wfile.write(json.dumps(resp).encode("utf-8") + b"\n")


# UnixStreamServer does not exist on Windows (development machines); lyra-net only runs on Linux.
_UnixServer = getattr(socketserver, "UnixStreamServer", socketserver.TCPServer)


class ControlServer(socketserver.ThreadingMixIn, _UnixServer):  # type: ignore[misc,valid-type]
    daemon_threads = True

    def __init__(self, path: str, controller: NetController):
        self.controller = controller
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() or p.is_socket():
            p.unlink()
        old = os.umask(0o117)                 # socket mode 0660
        try:
            super().__init__(str(p), _Handler)
        finally:
            os.umask(old)

    def start(self) -> "ControlServer":
        threading.Thread(target=self.serve_forever, name="lyra-net-socket", daemon=True).start()
        return self


class NetClient:
    """Used by lyra-core to talk to lyra-net."""

    def __init__(self, path: str = DEFAULT_SOCKET, timeout: float = 10.0):
        self.path = path
        self.timeout = timeout

    def call(self, op: str, timeout: float | None = None, **args: Any) -> Any:
        if not hasattr(socket, "AF_UNIX"):
            raise NetError("network service not available on this platform", "unavailable")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout or self.timeout)
        try:
            s.connect(self.path)
            s.sendall(json.dumps({"op": op, "args": args}).encode("utf-8") + b"\n")
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        except (OSError, socket.timeout) as e:
            raise NetError(f"network service (lyra-net) not reachable: {e}", "unavailable") from None
        finally:
            s.close()
        try:
            resp = json.loads(buf.decode("utf-8"))
        except ValueError:
            raise NetError("invalid response from lyra-net", "unavailable") from None
        if not resp.get("ok"):
            err = resp.get("error") or {}
            raise NetError(err.get("message", "network error"), err.get("code", "network_error"))
        return resp.get("result")
