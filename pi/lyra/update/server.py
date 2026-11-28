"""lyra-update control socket ``/run/lyra-update/control.sock`` (root:lyra 0660), one JSON
request per line, one JSON response per line (same protocol as lyra-net)::

  -> {"op": "status", "args": {}}
  <- {"ok": true, "result": {...}}  |  {"ok": false, "error": {"code": "...", "message": "..."}}

Ops: ``status``, ``check``, ``install {source:"online"|"file", path?, now?, reboot?, downgrade?}``,
``rollback {now?}``, ``set_config {channel?, auto?}``, ``uploaded {path, origin?}``,
``auto_check`` (daily timer).

Besides the socket mode, the peer's credentials (``SO_PEERCRED``) are checked: only root and the
``lyra`` user (lyra-core) may talk to the updater, even though other accounts (e.g. ``mpd``) are
members of group ``lyra``. Only root may pass bundle paths outside the upload/USB directories.

This module is imported by lyra-core (:class:`UpdateClient`); it must stay free of heavy imports.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import socketserver
import struct
import threading
from pathlib import Path
from typing import Any, Callable

from . import DEFAULT_SOCKET, SOCKET_ENV

log = logging.getLogger("lyra.update.server")
MAX_REQUEST = 16 * 1024


class UpdateClientError(Exception):
    def __init__(self, message: str, code: str = "update_error"):
        super().__init__(message)
        self.code = code


def _peer_uid(sock: socket.socket) -> int | None:
    opt = getattr(socket, "SO_PEERCRED", None)
    if opt is None:
        return None
    try:
        data = sock.getsockopt(socket.SOL_SOCKET, opt, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", data)
        return uid
    except OSError:
        return None


def dispatch(handler: Callable[[str, dict, bool], Any], raw: bytes, privileged: bool) -> dict:
    from .util import UpdateError  # light module
    try:
        req = json.loads(raw.decode("utf-8"))
        if not isinstance(req, dict) or not isinstance(req.get("op"), str):
            raise UpdateError("request must be {op, args}", "bad_request")
        args = req.get("args") or {}
        if not isinstance(args, dict):
            raise UpdateError("args must be an object", "bad_request")
        return {"ok": True, "result": handler(req["op"], args, privileged)}
    except UpdateError as e:
        return {"ok": False, "error": {"code": e.code, "message": str(e)}}
    except (ValueError, UnicodeDecodeError):
        return {"ok": False, "error": {"code": "bad_request", "message": "invalid JSON"}}
    except TypeError as e:
        return {"ok": False, "error": {"code": "validation_failed", "message": str(e)}}
    except Exception:  # noqa: BLE001
        log.exception("lyra-update request failed")
        return {"ok": False, "error": {"code": "internal", "message": "internal error"}}


def make_handler(service: Any) -> Callable[[str, dict, bool], Any]:
    from .util import UpdateError

    def allowed(args: dict, keys: set[str]) -> dict:
        extra = set(args) - keys
        if extra:
            raise UpdateError(f"unknown argument(s): {', '.join(sorted(extra))}", "validation_failed")
        return args

    def handle(op: str, args: dict, privileged: bool) -> Any:
        if op == "status":
            allowed(args, set())
            return service.full_status()
        if op == "check":
            allowed(args, set())
            return service.check()
        if op == "install":
            a = allowed(args, {"source", "path", "now", "reboot", "downgrade"})
            return service.start_install(a.get("source", "online"), a.get("path"), now=a.get("now", False),
                                         reboot=a.get("reboot", False), downgrade=a.get("downgrade", False),
                                         privileged=privileged)
        if op == "rollback":
            a = allowed(args, {"now"})
            return service.start_rollback(now=bool(a.get("now", False)))
        if op == "set_config":
            a = allowed(args, {"channel", "auto"})
            return service.set_config(a.get("channel"), a.get("auto"))
        if op == "uploaded":
            a = allowed(args, {"path", "origin"})
            origin = a.get("origin", "upload")
            if origin in ("usb", "cli") and not privileged:
                raise UpdateError("origin not allowed", "forbidden")
            return service.uploaded(a.get("path"), origin, privileged)
        if op == "auto_check":
            allowed(args, set())
            return service.auto_check()
        raise UpdateError(f"unknown op {op!r}", "bad_request")

    return handle


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        srv = self.server
        self.connection.settimeout(300)
        uid = _peer_uid(self.connection)
        # Read the request line first even from a refused peer: closing a socket with unread data
        # makes Linux send RST, and the client would see "connection reset" instead of "forbidden".
        raw = self.rfile.readline(MAX_REQUEST + 1)
        if srv.allowed_uids is not None and uid not in srv.allowed_uids:  # type: ignore[attr-defined]
            resp = {"ok": False, "error": {"code": "forbidden", "message": "not allowed"}}
            self.wfile.write(json.dumps(resp).encode("utf-8") + b"\n")
            return
        if not raw:
            return
        if len(raw) > MAX_REQUEST:
            resp = {"ok": False, "error": {"code": "bad_request", "message": "request too large"}}
        else:
            resp = dispatch(srv.handler, raw, uid == 0)  # type: ignore[attr-defined]
        self.wfile.write(json.dumps(resp).encode("utf-8") + b"\n")


_UnixServer = getattr(socketserver, "UnixStreamServer", socketserver.TCPServer)


def allowed_uids_for(users: tuple[str, ...] = ("lyra",)) -> set[int] | None:
    try:
        import pwd
    except ImportError:
        return None
    uids = {0}
    for u in users:
        try:
            uids.add(pwd.getpwnam(u).pw_uid)
        except KeyError:
            pass
    return uids


class ControlServer(socketserver.ThreadingMixIn, _UnixServer):  # type: ignore[misc,valid-type]
    daemon_threads = True

    def __init__(self, path: str, handler: Callable[[str, dict, bool], Any], *,
                 allowed_uids: set[int] | None = None, group: str | None = "lyra"):
        self.handler = handler
        self.allowed_uids = allowed_uids
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() or p.is_socket():
            p.unlink()
        old = os.umask(0o117)                 # socket mode 0660
        try:
            super().__init__(str(p), _Handler)
        finally:
            os.umask(old)
        if group and os.name == "posix" and os.geteuid() == 0:
            try:
                import grp
                os.chown(str(p), 0, grp.getgrnam(group).gr_gid)
            except (KeyError, OSError) as e:
                log.warning("cannot give %s to group %s: %s", p, group, e)

    def start(self) -> "ControlServer":
        threading.Thread(target=self.serve_forever, name="lyra-update-socket", daemon=True).start()
        return self


class UpdateClient:
    """Used by lyra-core (routes_update) and ``lyra update`` (ctl) to talk to lyra-update."""

    def __init__(self, path: str | None = None, timeout: float = 15.0):
        self.path = path or os.environ.get(SOCKET_ENV, DEFAULT_SOCKET)
        self.timeout = timeout

    def call(self, op: str, timeout: float | None = None, **args: Any) -> Any:
        if not hasattr(socket, "AF_UNIX"):
            raise UpdateClientError("the updater is not available on this platform", "unavailable")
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
            raise UpdateClientError(f"updater (lyra-update) not reachable: {e}", "unavailable") from None
        finally:
            s.close()
        try:
            resp = json.loads(buf.decode("utf-8"))
        except ValueError:
            raise UpdateClientError("invalid response from lyra-update", "unavailable") from None
        if not resp.get("ok"):
            err = resp.get("error") or {}
            raise UpdateClientError(err.get("message", "update error"), err.get("code", "update_error"))
        return resp.get("result")
