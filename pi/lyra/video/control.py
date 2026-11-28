"""lyra-video control socket: one JSON object per line, ``{"op","args"}`` ->
``{"ok":true,"result"}`` | ``{"ok":false,"error":{"code","message"}}`` (same protocol as lyra-net).

Address: ``/run/lyra-video/control.sock`` (mode 0660, group lyra; the directory comes from
``RuntimeDirectory=lyra-video``). ``LYRA_VIDEO_SOCKET`` overrides it; ``tcp:127.0.0.1:<port>``
selects a loopback TCP socket (tests / platforms without AF_UNIX).
"""
from __future__ import annotations

import json
import logging
import os
import socket
import socketserver
import threading
from typing import Any, Callable

log = logging.getLogger("lyra.video.control")

DEFAULT_SOCKET = "/run/lyra-video/control.sock"
MAX_LINE = 64 * 1024


def socket_address() -> str:
    return os.environ.get("LYRA_VIDEO_SOCKET") or DEFAULT_SOCKET


class VideoServiceError(Exception):
    def __init__(self, message: str, code: str = "unavailable"):
        super().__init__(message)
        self.code = code
        self.message = message


def _parse(address: str) -> tuple[str, Any]:
    if address.startswith("tcp:"):
        host, _, port = address[4:].rpartition(":")
        return "tcp", (host or "127.0.0.1", int(port))
    return "unix", address


class ControlClient:
    def __init__(self, address: str | None = None, timeout: float = 5.0):
        self.address = address or socket_address()
        self.timeout = timeout

    def call(self, op: str, timeout: float | None = None, **args: Any) -> Any:
        kind, addr = _parse(self.address)
        if kind == "unix" and not hasattr(socket, "AF_UNIX"):
            raise VideoServiceError("video service not available on this platform")
        s = socket.socket(socket.AF_UNIX if kind == "unix" else socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout or self.timeout)
        buf = b""
        try:
            s.connect(addr)
            s.sendall(json.dumps({"op": op, "args": args}).encode("utf-8") + b"\n")
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > 4 * MAX_LINE:
                    break
        except (OSError, socket.timeout) as e:
            raise VideoServiceError(f"video service (lyra-video) not reachable: {e}") from None
        finally:
            s.close()
        try:
            resp = json.loads(buf.decode("utf-8"))
        except ValueError:
            raise VideoServiceError("invalid response from lyra-video") from None
        if not resp.get("ok"):
            err = resp.get("error") or {}
            raise VideoServiceError(err.get("message", "video service error"), err.get("code", "video_error"))
        return resp.get("result")


Handler = Callable[[str, dict], Any]


class ControlServer:
    """Threaded server; ``handler(op, args)`` returns the result or raises VideoServiceError."""

    def __init__(self, address: str, handler: Handler, group: str | None = "lyra"):
        self.address = address
        self.handler = handler
        kind, addr = _parse(address)
        outer = self

        class H(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                self.request.settimeout(10)
                try:
                    line = self.rfile.readline(MAX_LINE + 1)
                except OSError:
                    return
                resp = outer.dispatch(line)
                try:
                    self.wfile.write(json.dumps(resp).encode("utf-8") + b"\n")
                except OSError:
                    pass

        if kind == "unix":
            if not hasattr(socketserver, "ThreadingUnixStreamServer"):
                raise VideoServiceError("AF_UNIX sockets are not available on this platform")
            try:
                os.unlink(addr)
            except FileNotFoundError:
                pass
            srv_cls = type("S", (socketserver.ThreadingUnixStreamServer,), {"daemon_threads": True})
            self.server = srv_cls(addr, H)
            os.chmod(addr, 0o660)
            if group:
                try:
                    import grp
                    os.chown(addr, -1, grp.getgrnam(group).gr_gid)
                except (KeyError, ImportError, PermissionError, OSError):
                    pass   # socket keeps the process' group (lyra under systemd)
            self.bound = addr
        else:
            srv_cls = type("S", (socketserver.ThreadingTCPServer,),
                           {"daemon_threads": True, "allow_reuse_address": True})
            self.server = srv_cls(addr, H)
            self.bound = f"tcp:{self.server.server_address[0]}:{self.server.server_address[1]}"
        self._thread: threading.Thread | None = None

    def dispatch(self, line: bytes) -> dict:
        if len(line) > MAX_LINE:
            return {"ok": False, "error": {"code": "bad_request", "message": "request too long"}}
        try:
            req = json.loads(line.decode("utf-8"))
            op = req.get("op")
            args = req.get("args") or {}
            if not isinstance(op, str) or not isinstance(args, dict):
                raise ValueError("bad request")
        except (ValueError, UnicodeDecodeError, AttributeError):
            return {"ok": False, "error": {"code": "bad_request", "message": "invalid request"}}
        try:
            return {"ok": True, "result": self.handler(op, args)}
        except VideoServiceError as e:
            return {"ok": False, "error": {"code": e.code, "message": e.message}}
        except Exception as e:  # noqa: BLE001
            log.exception("control op %s failed", op)
            return {"ok": False, "error": {"code": "internal", "message": str(e) or "internal error"}}

    def start(self) -> "ControlServer":
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.2},
                                        name="lyra-video-control", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        kind, addr = _parse(self.address)
        if kind == "unix":
            try:
                os.unlink(addr)
            except OSError:
                pass
