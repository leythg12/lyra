"""Local API: videos (stream C). Registered by lyra.api.server via ``register(api, route, route_raw)``.

Endpoints (docs/VIDEO.md has the full table)::

    GET    /api/videos                      list + free_bytes, max_upload_bytes, pin_enabled
    POST   /api/videos/upload?filename=     raw body (Content-Length), size/space checked first
    PATCH  /api/videos/<id>                 {title}
    DELETE /api/videos/<id>                 (send a body, e.g. {}: raw route)
    GET    /api/videos/<id>/thumb           image/jpeg
    POST   /api/videos/<id>/play            {position_ms?}
    GET    /api/videos/player               {state, video_id, position_ms, duration_ms, music_was_playing, ...}
    POST   /api/videos/player/(pause|resume|stop|seek|volume|tap|music)
    POST   /api/videos/pin                  {pin:"1234"|null, current_pin?}
    POST   /api/videos/unlock               {pin} -> {token, expires_in}
    GET|PATCH /api/videos/settings          panel_fps, av_offset_ms, output, max_upload_bytes

PIN: when ``video.pin_hash`` is set, every endpoint except the player status/controls, ``pin``
and ``unlock`` needs the token from ``unlock`` - header ``X-Lyra-Videos-Token`` on POST/PATCH/
DELETE, or query ``t=`` on GET (JSON GET handlers receive no headers from the server). Missing or
expired: ``401 videos_locked``.

Every non-GET endpoint is a *raw* route (``route_raw``): the server hands raw handlers the
request headers, which plain JSON routes do not get. Small JSON bodies are parsed here with the
server's strict parser. Handlers also accept optional ``headers``/``client_ip`` keyword
arguments; when the server passes ``client_ip``, wrong PINs are throttled per client, otherwise
in one shared bucket (stricter).
"""
from __future__ import annotations

import logging
import os
from typing import Any, Optional

from ..video import pin as pinmod
from ..video.control import ControlClient, VideoServiceError
from ..video.store import VideoError, VideoStore
from .server import ApiError, Response, error_response, json_response, parse_json_body

log = logging.getLogger("lyra.api.videos")

TOKEN_HEADER = "X-Lyra-Videos-Token"
UPLOAD_HARD_MAX = 64 * 1024 ** 3          # real limit: setting video.max_upload_bytes (checked first)
JSON_MAX = 64 * 1024
IDENT = r"([A-Za-z0-9_\-]{1,64})"
SHARED_BUCKET = "*"


def _int(v: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise ApiError(422, "validation_failed", f"{name} must be an integer between {lo} and {hi}")
    return v


def _fields(body: dict, allowed: set[str]) -> dict:
    unknown = set(body) - allowed
    if unknown:
        raise ApiError(422, "validation_failed", f"unknown field(s): {', '.join(sorted(unknown))}")
    return body


class VideoRoutes:
    def __init__(self, api: Any):
        self.api = api
        self.store = VideoStore(api.db, api.paths.root)
        self.control = ControlClient()
        self.gate = pinmod.PinGate()
        # a crash/restart of lyra-core during an upload leaves tmp/vid_*.part behind
        self.store.cleanup_tmp(keep=lambda n: not (n.startswith("vid_") and n.endswith(".part")))

    # ---- helpers --------------------------------------------------------------------------------
    def pin_enabled(self) -> bool:
        return bool(self.store.setting("video.pin_hash"))

    @staticmethod
    def _client(kw: dict) -> str:
        ip = kw.get("client_ip")
        return ip if isinstance(ip, str) and ip else SHARED_BUCKET

    def _token(self, query: dict, headers: Any) -> Optional[str]:
        if headers is not None:
            t = headers.get(TOKEN_HEADER)
            if t:
                return t.strip()
        t = query.get("t")
        return t.strip() if isinstance(t, str) and t else None

    def unlocked(self, query: dict, headers: Any = None) -> bool:
        return not self.pin_enabled() or self.gate.check(self._token(query, headers))

    def require(self, query: dict, headers: Any = None) -> None:
        if not self.unlocked(query, headers):
            raise ApiError(401, "videos_locked", "PIN required")

    @staticmethod
    def _body(stream: Any) -> dict:
        if stream.length > JSON_MAX:
            raise ApiError(413, "payload_too_large", "request body too large")
        raw = b""
        while stream.remaining > 0:
            raw += stream.read(65536)
        return parse_json_body(raw)

    def _call(self, op: str, timeout: float = 5.0, **args: Any) -> Any:
        try:
            return self.control.call(op, timeout=timeout, **args)
        except VideoServiceError as e:
            status = {"not_found": 404, "conflict": 409, "validation_failed": 422,
                      "bad_request": 400}.get(e.code, 503)
            raise ApiError(status, e.code if status != 503 else "unavailable", e.message) from None

    def _kick(self) -> None:
        try:
            self.control.call("kick", timeout=2)
        except VideoServiceError as e:
            log.info("lyra-video not reachable (transcoding starts when it runs): %s", e)

    @staticmethod
    def _locked(e: pinmod.Locked) -> Response:
        r = error_response(429, "rate_limited", str(e))
        r.headers["Retry-After"] = str(int(e.retry_after) + 1)
        return r

    @staticmethod
    def _video_error(e: VideoError) -> ApiError:
        return ApiError(e.status, e.code, e.message)

    # ---- library --------------------------------------------------------------------------------
    def h_list(self, body: dict, query: dict, **kw: Any) -> Response:
        self.require(query, kw.get("headers"))
        u = self.store.usage()
        return json_response({"items": self.store.list(), "pin_enabled": self.pin_enabled(), **u})

    def h_upload(self, stream: Any, query: dict, headers: Any, **kw: Any) -> Response:
        self.require(query, headers)
        filename = query.get("filename") or ""
        title = query.get("title") or None
        try:
            # size, type and free space are checked before a single byte is read or written
            self.store.check_upload(filename, stream.length)
            video = self.store.ingest(stream.read, stream.length, filename, title)
        except VideoError as e:
            raise self._video_error(e) from None
        log.info("video upload %s (%d bytes) stored", video["id"], video["size_bytes"])
        self._kick()
        return json_response(video, 201)

    def h_rename(self, vid: str, stream: Any, query: dict, headers: Any, **kw: Any) -> Response:
        self.require(query, headers)
        body = _fields(self._body(stream), {"title"})
        if "title" not in body:
            raise ApiError(422, "validation_failed", "missing field(s): title")
        try:
            return json_response(self.store.rename(vid, body["title"]))
        except VideoError as e:
            raise self._video_error(e) from None

    def h_delete(self, vid: str, stream: Any, query: dict, headers: Any, **kw: Any) -> Response:
        self.require(query, headers)
        stream.drain()
        try:
            self.store.require(vid)
            try:
                st = self.control.call("status", timeout=2)
                if st.get("video_id") == vid and st.get("state") in ("playing", "paused"):
                    self.control.call("stop", timeout=5)
            except VideoServiceError:
                pass
            self.store.delete(vid)
        except VideoError as e:
            raise self._video_error(e) from None
        return json_response({"id": vid, "deleted": True})

    def h_thumb(self, vid: str, body: dict, query: dict, **kw: Any) -> Response:
        self.require(query, kw.get("headers"))
        row = self.store.get(vid)
        p = self.store.abs(row["thumb_path"]) if row is not None else None
        if p is None or not p.is_file():
            raise ApiError(404, "not_found", "no thumbnail")
        return Response(200, headers={"Content-Type": "image/jpeg", "Cache-Control": "private, max-age=300"},
                        file=p)

    # ---- player ---------------------------------------------------------------------------------
    def h_player(self, body: dict, query: dict, **kw: Any) -> Response:
        try:
            st = self.control.call("status", timeout=3)
            st["available"] = True
        except VideoServiceError:
            st = {"state": "idle", "video_id": None, "position_ms": 0, "duration_ms": None,
                  "music_was_playing": False, "available": False}
        if not self.unlocked(query, kw.get("headers")):
            st.pop("title", None)
        return json_response(st)

    def h_play(self, vid: str, stream: Any, query: dict, headers: Any, **kw: Any) -> Response:
        self.require(query, headers)
        body = _fields(self._body(stream), {"position_ms"})
        pos = _int(body.get("position_ms", 0), "position_ms", 0, 10**9)
        row = self.store.get(vid)
        if row is None:
            raise ApiError(404, "not_found", "no such video")
        if row["state"] != "ready":
            raise ApiError(409, "conflict", "video is not ready yet" if row["state"] != "failed"
                           else f"video could not be processed: {row['error']}")
        return json_response(self._call("play", timeout=10, video_id=vid, position_ms=pos))

    def h_player_action(self, action: str, stream: Any, query: dict, headers: Any, **kw: Any) -> Response:
        body = self._body(stream)
        if action in ("pause", "resume", "stop"):
            _fields(body, set())
            return json_response(self._call(action, timeout=10))
        if action == "seek":
            _fields(body, {"position_ms", "delta_ms"})
            if ("position_ms" in body) == ("delta_ms" in body):
                raise ApiError(422, "validation_failed", "give position_ms or delta_ms")
            args = {"position_ms": _int(body["position_ms"], "position_ms", 0, 10**9)} if "position_ms" in body \
                else {"delta_ms": _int(body["delta_ms"], "delta_ms", -10**8, 10**8)}
            return json_response(self._call("seek", timeout=10, **args))
        if action == "volume":
            _fields(body, {"volume", "delta"})
            if ("volume" in body) == ("delta" in body):
                raise ApiError(422, "validation_failed", "give volume or delta")
            args = {"volume": _int(body["volume"], "volume", 0, 100)} if "volume" in body \
                else {"delta": _int(body["delta"], "delta", -100, 100)}
            return json_response(self._call("volume", timeout=10, **args))
        if action == "tap":
            _fields(body, {"x", "y"})
            x = _int(body.get("x"), "x", 0, 4096)
            y = _int(body.get("y"), "y", 0, 4096)
            return json_response(self._call("tap", timeout=10, x=x, y=y))
        # music: answer to "Resume music?"
        _fields(body, {"resume"})
        if not isinstance(body.get("resume"), bool):
            raise ApiError(422, "validation_failed", "resume must be a boolean")
        return json_response(self._call("music", timeout=10, resume=body["resume"]))

    # ---- PIN ------------------------------------------------------------------------------------
    def h_pin(self, stream: Any, query: dict, headers: Any, **kw: Any) -> Response:
        body = _fields(self._body(stream), {"pin", "current_pin"})
        if "pin" not in body:
            raise ApiError(422, "validation_failed", "missing field(s): pin")
        new = body["pin"]
        if new is not None and not pinmod.valid_pin(new):
            raise ApiError(422, "validation_failed", "PIN must be 4-8 digits")
        stored = self.store.setting("video.pin_hash")
        client = self._client(kw)
        if stored:
            try:
                self.gate.check_current_pin(body.get("current_pin"), stored, client)
            except pinmod.Locked as e:
                return self._locked(e)
            except PermissionError:
                raise ApiError(401, "wrong_pin", "wrong current PIN") from None
        self.store.set_setting("video.pin_hash", pinmod.hash_pin(new) if new is not None else None)
        self.gate.revoke_all()
        out: dict[str, Any] = {"pin_enabled": new is not None}
        if new is not None:
            out.update(token=self.gate.issue(), expires_in=pinmod.TOKEN_TTL_S)
        log.info("video PIN %s", "set" if new is not None else "removed")
        return json_response(out)

    def h_unlock(self, stream: Any, query: dict, headers: Any, **kw: Any) -> Response:
        body = _fields(self._body(stream), {"pin"})
        stored = self.store.setting("video.pin_hash")
        if not stored:
            return json_response({"pin_enabled": False, "token": None, "expires_in": None})
        try:
            tok = self.gate.unlock(body.get("pin"), stored, self._client(kw))
        except pinmod.Locked as e:
            return self._locked(e)
        except PermissionError:
            raise ApiError(401, "wrong_pin", "wrong PIN") from None
        return json_response({"pin_enabled": True, "token": tok, "expires_in": pinmod.TOKEN_TTL_S})

    # ---- settings -------------------------------------------------------------------------------
    def settings(self) -> dict:
        s = self.store
        off = s.setting("video.av_offset_ms")
        return {"panel_fps": s.panel_fps(), "output": s.setting("video.output"),
                "av_offset_ms": {"analog": s.av_offset_ms("analog"), "bluetooth": s.av_offset_ms("bluetooth")}
                if isinstance(off, dict) or off is None else off,
                "max_upload_bytes": s.max_upload_bytes(), "volume": s.setting("video.volume")}

    def h_settings(self, body: dict, query: dict, **kw: Any) -> Response:
        self.require(query, kw.get("headers"))
        return json_response(self.settings())

    def h_settings_patch(self, stream: Any, query: dict, headers: Any, **kw: Any) -> Response:
        self.require(query, headers)
        body = _fields(self._body(stream), {"panel_fps", "output", "av_offset_ms", "max_upload_bytes"})
        if not body:
            raise ApiError(422, "validation_failed", "no settings given")
        s = self.store
        if "panel_fps" in body:
            s.set_setting("video.panel_fps", _int(body["panel_fps"], "panel_fps", 1, 30))
        if "output" in body:
            if body["output"] not in ("panel", "hdmi"):
                raise ApiError(422, "validation_failed", "output must be panel or hdmi")
            s.set_setting("video.output", body["output"])
        if "av_offset_ms" in body:
            v = body["av_offset_ms"]
            if not isinstance(v, dict) or not v or set(v) - {"analog", "bluetooth"}:
                raise ApiError(422, "validation_failed", "av_offset_ms must be {analog?, bluetooth?}")
            cur = {"analog": s.av_offset_ms("analog"), "bluetooth": s.av_offset_ms("bluetooth")}
            for k, ms in v.items():
                cur[k] = _int(ms, f"av_offset_ms.{k}", -2000, 2000)
            s.set_setting("video.av_offset_ms", cur)
        if "max_upload_bytes" in body:
            s.set_setting("video.max_upload_bytes",
                          _int(body["max_upload_bytes"], "max_upload_bytes", 1024 * 1024, UPLOAD_HARD_MAX))
        return json_response(self.settings())


def register(api: Any, route: Any, route_raw: Any) -> None:
    vr = VideoRoutes(api)
    api.videos = vr
    route("GET", "/api/videos", vr.h_list)
    route_raw("POST", "/api/videos/upload", vr.h_upload, UPLOAD_HARD_MAX)
    route("GET", "/api/videos/settings", vr.h_settings)
    route_raw("PATCH", "/api/videos/settings", vr.h_settings_patch, JSON_MAX)
    route("GET", "/api/videos/player", vr.h_player)
    route_raw("POST", "/api/videos/player/(pause|resume|stop|seek|volume|tap|music)", vr.h_player_action,
              JSON_MAX)
    route_raw("POST", "/api/videos/pin", vr.h_pin, JSON_MAX)
    route_raw("POST", "/api/videos/unlock", vr.h_unlock, JSON_MAX)
    route_raw("PATCH", "/api/videos/" + IDENT, vr.h_rename, JSON_MAX)
    route_raw("DELETE", "/api/videos/" + IDENT, vr.h_delete, JSON_MAX)
    route("GET", "/api/videos/" + IDENT + "/thumb", vr.h_thumb)
    route_raw("POST", "/api/videos/" + IDENT + "/play", vr.h_play, JSON_MAX)
    if os.environ.get("LYRA_VIDEO_SOCKET"):
        vr.control = ControlClient(os.environ["LYRA_VIDEO_SOCKET"])
