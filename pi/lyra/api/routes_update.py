"""Local API for OTA updates (lyra-core -> lyra-update control socket). docs/V04_CONTRACTS.md:

* ``GET  /api/update``           status + config + current/previous version + last result
* ``POST /api/update/check``     online check
* ``POST /api/update/install``   ``{source?:"online"|"file", now?, reboot?, downgrade?}``
* ``POST /api/update/rollback``  ``{now?}``
* ``POST /api/update/config``    ``{channel?, auto?}``
* ``POST /api/update/upload``    raw bundle (<= 200 MB) -> ``{verified, version, changelog, ...}``

The upload is streamed to ``/var/lib/lyra/updates-incoming/`` (never held in memory), after a
free-space check, and handed to lyra-update, which copies it to its own directory, verifies the
signature and offers it. Same Host / X-Lyra-Local / PIN rules as every other route.
"""
from __future__ import annotations

import os
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from ..update.server import UpdateClient
from .server import ApiError, _bool, _fields, json_response

MAX_UPLOAD = 200 * 1024 * 1024
# The bundle exists up to three times while it is processed (upload, updater copy, unpacked
# release), plus a reserve so the music library never fills the card.
SPACE_FACTOR = 3
SPACE_RESERVE = 256 * 1024 * 1024
STALE_PART_S = 3600
STATUS_MAP = {"busy": 409, "validation_failed": 422, "bad_request": 400, "not_found": 404,
              "verify_failed": 422, "incompatible": 409, "downgrade": 409, "up_to_date": 409,
              "offline": 503, "unavailable": 503, "not_claimed": 409, "cloud_error": 502, "forbidden": 403,
              "no_space": 507, "too_large": 413}


def register(api: Any, route: Any, route_raw: Any) -> None:
    if getattr(api, "update_client", None) is None:
        api.update_client = UpdateClient()
    if getattr(api, "update_incoming", None) is None:
        root = getattr(getattr(api, "paths", None), "root", None)
        api.update_incoming = Path(root) / "updates-incoming" if root else None
    upload_lock = threading.Lock()

    def call(op: str, timeout: float = 15, **args: Any) -> Any:
        try:
            return api.update_client.call(op, timeout=timeout, **args)
        except Exception as e:  # noqa: BLE001
            code = getattr(e, "code", "unavailable")
            raise ApiError(STATUS_MAP.get(code, 502), code, str(e)) from None

    def h_status(body: dict, query: dict):
        return json_response(call("status"))

    def h_check(body: dict, query: dict):
        _fields(body, set())
        return json_response(call("check", timeout=90))

    def h_install(body: dict, query: dict):
        _fields(body, {"source", "now", "reboot", "downgrade"})
        args: dict[str, Any] = {"source": body.get("source", "online")}
        if args["source"] not in ("online", "file"):
            raise ApiError(422, "validation_failed", "source must be online or file")
        for k in ("now", "reboot", "downgrade"):
            if k in body:
                args[k] = _bool(body[k], k)
        return json_response(call("install", timeout=120, **args), 202)

    def h_rollback(body: dict, query: dict):
        _fields(body, {"now"})
        args = {"now": _bool(body["now"], "now")} if "now" in body else {}
        return json_response(call("rollback", **args), 202)

    def h_config(body: dict, query: dict):
        _fields(body, {"channel", "auto"})
        args: dict[str, Any] = {}
        if "channel" in body:
            if body["channel"] not in ("stable", "beta"):
                raise ApiError(422, "validation_failed", "channel must be stable or beta")
            args["channel"] = body["channel"]
        if "auto" in body:
            args["auto"] = _bool(body["auto"], "auto")
        if not args:
            raise ApiError(422, "validation_failed", "channel and/or auto required")
        return json_response(call("set_config", **args))

    def h_upload(stream: Any, query: dict, headers: Any):
        incoming: Path | None = api.update_incoming
        if incoming is None:
            raise ApiError(503, "unavailable", "update uploads are not available")
        if stream.length <= 0:
            raise ApiError(400, "bad_request", "empty upload")
        if not upload_lock.acquire(blocking=False):
            raise ApiError(409, "busy", "another update upload is in progress")
        part = None
        try:
            incoming.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(incoming, 0o750)
            except OSError:
                pass
            for old in incoming.glob(".upload-*.part"):
                try:
                    if time.time() - old.stat().st_mtime > STALE_PART_S:
                        old.unlink()
                except OSError:
                    pass
            free = shutil.disk_usage(str(incoming)).free
            if free < stream.length * SPACE_FACTOR + SPACE_RESERVE:
                raise ApiError(507, "no_space", f"not enough free space for a {stream.length // (1024 * 1024)} MB "
                               f"update (needs {(stream.length * SPACE_FACTOR + SPACE_RESERVE) // (1024 * 1024)} MB)")
            name = f"upload-{int(time.time())}-{secrets.token_hex(4)}"
            part = incoming / f".{name}.part"
            fd = os.open(str(part), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o640)
            with os.fdopen(fd, "wb") as f:
                first = True
                while True:
                    chunk = stream.read(256 * 1024)
                    if not chunk:
                        break
                    if first:
                        first = False
                        if chunk[:2] != b"\x1f\x8b":
                            raise ApiError(415, "unsupported_media_type", "not a LYRA update bundle (.tar.gz)")
                    f.write(chunk)
                f.flush()
                os.fsync(f.fileno())
            final = incoming / f"lyra-{name}.tar.gz"
            os.replace(part, final)
            part = final
            result = call("uploaded", timeout=300, path=str(final))
            return json_response(result)
        finally:
            if part is not None:
                try:
                    part.unlink()  # lyra-update moved its own copy away; never leave uploads behind
                except OSError:
                    pass
            upload_lock.release()

    route("GET", "/api/update", h_status)
    route("POST", "/api/update/check", h_check)
    route("POST", "/api/update/install", h_install)
    route("POST", "/api/update/rollback", h_rollback)
    route("POST", "/api/update/config", h_config)
    route_raw("POST", "/api/update/upload", h_upload, MAX_UPLOAD)
