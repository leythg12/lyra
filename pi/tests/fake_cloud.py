"""In-process fake of the LYRA cloud *device API* (docs/API.md "Device API") for lyra-sync tests.

Stdlib only (``http.server``), binds 127.0.0.1 on an ephemeral port. Faithful to the contract:
register (201/200/409), claim codes, heartbeat (commands pending→delivered, expiry after 60 s),
command acks, paginated change feed (incremental + full snapshot, dedup to current state,
tombstones, pruned-history ⇒ full), file download with ``Range: bytes=N-`` (206) and ETag,
artwork, sync reports, bearer auth (401 unknown device / bad secret, 403 unclaimed).

Failure injection:
* ``fail(pattern, status, times=1, method=None, retry_after=None)`` – canned error responses.
* ``offline = True`` – every connection is closed without a response.
* ``drop_after[track_id] = [n, ...]`` – per attempt, send only n body bytes then close.
* ``wrong_bytes[track_id] = k`` – serve corrupted content k times (``None`` = forever).
* ``ignore_range = True`` – answer 200 with the full body even when a Range was requested.
* ``delay = seconds`` – sleep before answering.

Also provides :class:`FakeCore` (lyra-core internal API) and :class:`SyncHarness` used by the
``test_sync_*`` modules.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

DEVICE_ID_RE = re.compile(r"^LYRA-[0-9A-F]{8}-[0-9A-F]{4}-4[0-9A-F]{3}-[89AB][0-9A-F]{3}-[0-9A-F]{12}$")
_B32 = "abcdefghijklmnopqrstuvwxyz234567"
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _iso(dt: Optional[datetime] = None) -> str:
    dt = dt or datetime.now(timezone.utc)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _rid(prefix: str) -> str:
    return prefix + "".join(secrets.choice(_B32) for _ in range(20))


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeCloud:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.devices: dict[str, dict] = {}
        self.tracks: dict[str, dict] = {}
        self.blobs: dict[str, bytes] = {}
        self.track_art: dict[str, tuple[bytes, str]] = {}
        self.playlists: dict[str, dict] = {}
        self.playlist_art: dict[str, tuple[bytes, str]] = {}
        self.videos: dict[str, dict] = {}            # video feed (stream C)
        self.video_blobs: dict[str, bytes] = {}
        self.send_video_feed = True                  # False = an old cloud without video keys
        self.changes: list[tuple[int, str, str]] = []
        self.seq = 0
        self.min_retained_seq = 0
        self.commands: dict[str, list[dict]] = {}
        self.reports: list[dict] = []
        self.heartbeats: list[dict] = []
        self.requests: list[dict] = []
        self.rules: list[dict] = []
        self.offline = False
        self.drop_after: dict[str, list[int]] = {}
        self.wrong_bytes: dict[str, Optional[int]] = {}
        self.ignore_range = False
        self.delay = 0.0
        self.served_bytes: dict[str, int] = {}
        self.include_artwork_sha = True   # proposed contract addition (docs/CONTRACT_REQUESTS.md)
        self.heartbeat_interval_s = 15
        self.sync_interval_s = 300
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self))
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05},
                                       daemon=True)

    # ---- lifecycle ------------------------------------------------------------------------
    def start(self) -> "FakeCloud":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    @property
    def api_base(self) -> str:
        return self.base_url + "/api/v1"

    # ---- library manipulation (what the web UI would do) ---------------------------------
    def _log(self, entity: str, eid: str) -> int:
        self.seq += 1
        self.changes.append((self.seq, entity, eid))
        return self.seq

    def add_track(self, content: bytes, *, title: str = "Song", artist: str = "Artist", album: str = "Album",
                  fmt: str = "flac", mime: str = "audio/flac", artwork: Optional[tuple[bytes, str]] = None,
                  track_id: Optional[str] = None, **extra: Any) -> dict:
        with self.lock:
            tid = track_id or _rid("trk_")
            now = _iso()
            t = {"id": tid, "title": title, "artist": artist, "album": album, "album_artist": None,
                 "track_number": None, "disc_number": None, "year": None, "genre": None,
                 "duration_ms": 180000, "format": fmt, "mime": mime, "size_bytes": len(content),
                 "sha256": sha(content), "has_artwork": False, "artwork_url": None, "status": "ready",
                 "created_at": now, "updated_at": now}
            t.update(extra)
            self.tracks[tid] = t
            self.blobs[tid] = content
            if artwork:
                self._set_art(tid, artwork)
            self._log("track", tid)
            return dict(t)

    def _set_art(self, tid: str, artwork: tuple[bytes, str]) -> None:
        self.track_art[tid] = artwork
        s = sha(artwork[0])
        self.tracks[tid]["has_artwork"] = True
        self.tracks[tid]["artwork_url"] = f"/api/v1/tracks/{tid}/artwork?v={s[:8]}"
        self.tracks[tid]["_artwork_sha256"] = s

    def update_track(self, tid: str, **fields: Any) -> dict:
        with self.lock:
            self.tracks[tid].update(fields)
            self.tracks[tid]["updated_at"] = _iso()
            self._log("track", tid)
            return dict(self.tracks[tid])

    def replace_content(self, tid: str, content: bytes) -> None:
        with self.lock:
            self.blobs[tid] = content
            self.tracks[tid].update(sha256=sha(content), size_bytes=len(content), updated_at=_iso())
            self._log("track", tid)

    def delete_track(self, tid: str) -> None:
        with self.lock:
            self.tracks.pop(tid, None)
            self.blobs.pop(tid, None)
            self.track_art.pop(tid, None)
            for p in self.playlists.values():
                if tid in p["track_ids"]:
                    p["track_ids"] = [x for x in p["track_ids"] if x != tid]
                    p["updated_at"] = _iso()
                    self._log("playlist", p["id"])
            self._log("track", tid)

    def add_playlist(self, name: str, track_ids: list[str], *, description: str = "",
                     artwork: Optional[tuple[bytes, str]] = None) -> dict:
        with self.lock:
            pid = _rid("pl_")
            now = _iso()
            self.playlists[pid] = {"id": pid, "name": name, "description": description,
                                   "artwork_sha256": sha(artwork[0]) if artwork else None,
                                   "created_at": now, "updated_at": now, "track_ids": list(track_ids)}
            if artwork:
                self.playlist_art[pid] = artwork
            self._log("playlist", pid)
            return dict(self.playlists[pid])

    def set_playlist_tracks(self, pid: str, track_ids: list[str]) -> None:
        with self.lock:
            self.playlists[pid]["track_ids"] = list(track_ids)
            self.playlists[pid]["updated_at"] = _iso()
            self._log("playlist", pid)

    def delete_playlist(self, pid: str) -> None:
        with self.lock:
            self.playlists.pop(pid, None)
            self.playlist_art.pop(pid, None)
            self._log("playlist", pid)

    # ---- videos (stream C) ----------------------------------------------------------------
    def add_video(self, content: bytes, *, title: str = "Clip", fmt: str = "mp4",
                  filename: Optional[str] = None, video_id: Optional[str] = None) -> dict:
        with self.lock:
            vid = video_id or _rid("vid_")
            now = _iso()
            v = {"id": vid, "title": title, "filename": filename or f"{title}.{fmt}", "format": fmt,
                 "size_bytes": len(content), "sha256": sha(content), "created_at": now, "updated_at": now}
            self.videos[vid] = v
            self.video_blobs[vid] = content
            self._log("video", vid)
            return dict(v)

    def update_video(self, vid: str, **fields: Any) -> dict:
        with self.lock:
            self.videos[vid].update(fields, updated_at=_iso())
            self._log("video", vid)
            return dict(self.videos[vid])

    def delete_video(self, vid: str) -> None:
        with self.lock:
            self.videos.pop(vid, None)
            self.video_blobs.pop(vid, None)
            self._log("video", vid)

    def prune_changes(self, upto_seq: int) -> None:
        with self.lock:
            self.changes = [c for c in self.changes if c[0] > upto_seq]
            self.min_retained_seq = upto_seq + 1

    # ---- device management (what the owner would do) --------------------------------------
    def _new_code(self, dev: dict) -> None:
        raw = "".join(secrets.choice(_CROCKFORD) for _ in range(8))
        dev["claim_code"] = raw
        dev["claim_expires_at"] = _iso(datetime.now(timezone.utc) + timedelta(minutes=30))

    def claim(self, device_id: str, owner: str = "Alice", name: str = "Living room") -> None:
        with self.lock:
            d = self.devices[device_id]
            d.update(claimed=True, owner=owner, name=name, claim_code=None, claim_expires_at=None)

    def delete_device(self, device_id: str) -> None:
        with self.lock:
            self.devices.pop(device_id, None)
            self.commands.pop(device_id, None)

    def expire_claim_code(self, device_id: str) -> None:
        with self.lock:
            self.devices[device_id]["claim_expires_at"] = _iso(datetime.now(timezone.utc) - timedelta(minutes=1))

    def set_device(self, device_id: str, **fields: Any) -> None:
        with self.lock:
            self.devices[device_id].update(fields)

    def add_command(self, device_id: str, ctype: str, payload: Optional[dict] = None) -> str:
        with self.lock:
            cid = _rid("cmd_")
            now = _iso()
            self.commands.setdefault(device_id, []).append(
                {"id": cid, "type": ctype, "payload": payload or {}, "status": "pending", "error": None,
                 "created_at": now, "updated_at": now, "_t": time.time()})
            return cid

    def command(self, device_id: str, cid: str) -> dict:
        with self.lock:
            return next(c for c in self.commands.get(device_id, []) if c["id"] == cid)

    def fail(self, pattern: str, status: int, *, times: int = 1, method: Optional[str] = None,
             retry_after: Optional[int] = None) -> None:
        with self.lock:
            self.rules.append({"re": re.compile(pattern), "status": status, "times": times,
                               "method": method, "retry_after": retry_after})

    def requests_to(self, pattern: str) -> list[dict]:
        rx = re.compile(pattern)
        with self.lock:
            return [r for r in self.requests if rx.search(r["path"])]

    # ---- API ------------------------------------------------------------------------------
    def public_track(self, t: dict) -> dict:
        out = {k: v for k, v in t.items() if not k.startswith("_")}
        if self.include_artwork_sha:
            out["artwork_sha256"] = t.get("_artwork_sha256")
        return out

    def changes_page(self, since: int, limit: int, token: Optional[str]) -> dict:
        head = self.seq
        snapshot = since == 0 or since > head or (self.min_retained_seq and since < self.min_retained_seq - 1)
        if token and token.startswith("snap:"):
            snapshot = True
        if snapshot:
            offset, snap_head = 0, head
            if token and token.startswith("snap:"):
                _, off, h = token.split(":")
                offset, snap_head = int(off), int(h)
            items = [("track", k) for k in sorted(self.tracks)] + [("playlist", k) for k in sorted(self.playlists)]
            if self.send_video_feed:
                items += [("video", k) for k in sorted(self.videos)]
            page = items[offset:offset + limit]
            has_more = offset + limit < len(items)
            body = self._body(page, full=True)
            body.update(cursor=snap_head, has_more=has_more,
                        next_cursor=f"snap:{offset + limit}:{snap_head}" if has_more else None)
            return body
        last: dict[tuple[str, str], int] = {}
        for s, ent, eid in self.changes:
            if s > since:
                last[(ent, eid)] = s
        ordered = sorted(last.items(), key=lambda kv: kv[1])
        page = ordered[:limit]
        has_more = len(ordered) > limit
        body = self._body([k for k, _ in page], full=False)
        body.update(cursor=page[-1][1] if has_more else max(head, since), has_more=has_more, next_cursor=None)
        return body

    def _body(self, entities: list[tuple[str, str]], full: bool) -> dict:
        b: dict[str, Any] = {"full": full, "tracks": [], "deleted_track_ids": [], "playlists": [],
                             "deleted_playlist_ids": []}
        if self.send_video_feed:
            b["videos"], b["deleted_video_ids"] = [], []
        for ent, eid in entities:
            if ent == "video":
                if not self.send_video_feed:
                    continue
                if eid in self.videos:
                    b["videos"].append(dict(self.videos[eid]))
                else:
                    b["deleted_video_ids"].append(eid)
            elif ent == "track":
                if eid in self.tracks:
                    b["tracks"].append(self.public_track(self.tracks[eid]))
                else:
                    b["deleted_track_ids"].append(eid)
            else:
                if eid in self.playlists:
                    b["playlists"].append(dict(self.playlists[eid]))
                else:
                    b["deleted_playlist_ids"].append(eid)
        return b


def _make_handler(cloud: FakeCloud):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a: Any) -> None:  # silence
            pass

        # ---- plumbing -------------------------------------------------------------------
        def _json(self, status: int, body: Any = None, headers: Optional[dict] = None) -> None:
            data = b"" if body is None else json.dumps(body).encode()
            self.send_response(status)
            if body is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)
            self.close_connection = True

        def _err(self, status: int, code: str, msg: str = "", headers: Optional[dict] = None) -> None:
            self._json(status, {"error": {"code": code, "message": msg or code}}, headers)

        def _auth(self) -> Optional[dict]:
            h = self.headers.get("Authorization", "")
            if not h.startswith("Bearer ") or "." not in h[7:]:
                self._err(401, "unauthorized")
                return None
            did, secret = h[7:].split(".", 1)
            d = cloud.devices.get(did)
            if d is None or d["secret_hash"] != sha(secret.encode()):
                self._err(401, "unauthorized")
                return None
            d["id"] = did
            return d

        def _body_json(self) -> Any:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            return json.loads(raw) if raw else None

        def _dispatch(self, method: str) -> None:
            if cloud.delay:
                time.sleep(cloud.delay)
            body = self._body_json() if method == "POST" else None
            with cloud.lock:
                cloud.requests.append({"method": method, "path": self.path, "headers": dict(self.headers),
                                       "body": body})
                if cloud.offline:
                    self.close_connection = True
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    return
                for rule in cloud.rules:
                    if rule["times"] > 0 and rule["re"].search(self.path) and \
                            (rule["method"] in (None, method)):
                        rule["times"] -= 1
                        hdr = {"Retry-After": str(rule["retry_after"])} if rule["retry_after"] else None
                        code = {401: "unauthorized", 403: "forbidden", 404: "not_found", 409: "conflict",
                                429: "rate_limited"}.get(rule["status"], "internal")
                        return self._err(rule["status"], code, "injected", hdr)
                path = urlsplit(self.path).path
                q = parse_qs(urlsplit(self.path).query)
                if not path.startswith("/api/v1/"):
                    return self._err(404, "not_found")
                route = path[len("/api/v1"):]
                return self._route(method, route, q, body)

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        # ---- routes -----------------------------------------------------------------------
        def _route(self, method: str, route: str, q: dict, body: Any) -> None:
            if method == "POST" and route == "/device/register":
                return self._register(body)
            dev = self._auth()
            if dev is None:
                return
            if method == "POST" and route == "/device/claim-code":
                if dev["claimed"]:
                    return self._err(409, "conflict", "already claimed")
                cloud._new_code(dev)
                return self._json(200, {"claim_code": dev["claim_code"], "claim_expires_at": dev["claim_expires_at"],
                                        "claim_url": f"https://music.leyth.dev/devices/claim?code={dev['claim_code']}"})
            if method == "POST" and route == "/device/heartbeat":
                return self._heartbeat(dev, body)
            m = re.fullmatch(r"/device/commands/([^/]+)/ack", route)
            if method == "POST" and m:
                for c in cloud.commands.get(dev["id"], []):
                    if c["id"] == m.group(1):
                        c["status"] = body.get("status")
                        c["error"] = body.get("error")
                        return self._json(204)
                return self._err(404, "not_found")
            if method == "POST" and route == "/device/sync/report":
                cloud.reports.append(body)
                return self._json(204)
            if not dev["claimed"]:
                return self._err(403, "forbidden", "device not claimed")
            if method == "GET" and route == "/device/sync/changes":
                since = int(q.get("since", ["0"])[0])
                limit = max(1, min(500, int(q.get("limit", ["100"])[0])))
                token = q.get("cursor", [None])[0]
                return self._json(200, cloud.changes_page(since, limit, token))
            m = re.fullmatch(r"/device/tracks/([^/]+)/file", route)
            if method == "GET" and m:
                return self._file(m.group(1))
            m = re.fullmatch(r"/device/videos/([^/]+)/file", route)
            if method == "GET" and m:
                v = cloud.videos.get(m.group(1))
                if v is None:
                    return self._err(404, "not_found")
                return self._serve(m.group(1), cloud.video_blobs[m.group(1)], "video/mp4", v["sha256"])
            m = re.fullmatch(r"/device/(tracks|playlists)/([^/]+)/artwork", route)
            if method == "GET" and m:
                store = cloud.track_art if m.group(1) == "tracks" else cloud.playlist_art
                art = store.get(m.group(2))
                if art is None:
                    return self._err(404, "not_found")
                data, mime = art
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("X-Artwork-Sha256", sha(data))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)
                self.close_connection = True
                return
            return self._err(404, "not_found")

        def _register(self, body: Any) -> None:
            if not isinstance(body, dict) or not DEVICE_ID_RE.match(str(body.get("device_id", ""))) \
                    or len(str(body.get("device_secret", ""))) < 32:
                return self._err(422, "validation_failed")
            did, h = body["device_id"], sha(body["device_secret"].encode())
            d = cloud.devices.get(did)
            status = 200
            if d is not None and d["secret_hash"] != h:
                return self._err(409, "conflict", "device id registered with another secret")
            if d is None:
                d = {"secret_hash": h, "claimed": False, "owner": None, "name": "LYRA", "claim_code": None,
                     "claim_expires_at": None, "deletion_policy": "keep", "state": None, "plays": [],
                     "info": body.get("info")}
                cloud.devices[did] = d
                status = 201
            if d["claimed"]:
                return self._json(status, {"status": "claimed"})
            if not d["claim_code"] or d["claim_expires_at"] < _iso():
                cloud._new_code(d)
            return self._json(status, {"status": "unclaimed", "claim_code": d["claim_code"],
                                       "claim_expires_at": d["claim_expires_at"],
                                       "claim_url": f"https://music.leyth.dev/devices/claim?code={d['claim_code']}"})

        def _heartbeat(self, dev: dict, body: Any) -> None:
            if not isinstance(body, dict) or not isinstance(body.get("state"), dict):
                return self._err(400, "bad_request")
            dev["state"] = body["state"]
            dev["plays"].extend(body.get("recent_plays") or [])
            cloud.heartbeats.append(body)
            out_cmds = []
            now = time.time()
            for c in cloud.commands.get(dev["id"], []):
                if c["status"] == "pending":
                    if now - c["_t"] > 60:
                        c["status"] = "expired"
                        continue
                    c["status"] = "delivered"
                    out_cmds.append({k: v for k, v in c.items() if not k.startswith("_")})
            return self._json(200, {
                "claimed": dev["claimed"], "owner_name": dev["owner"] if dev["claimed"] else None,
                "claim_code": None if dev["claimed"] else dev["claim_code"],
                "claim_expires_at": None if dev["claimed"] else dev["claim_expires_at"],
                "library_revision": cloud.seq if dev["claimed"] else 0, "commands": out_cmds,
                "settings": {"deletion_policy": dev["deletion_policy"], "device_name": dev["name"]},
                "heartbeat_interval_s": cloud.heartbeat_interval_s, "sync_interval_s": cloud.sync_interval_s})

        def _file(self, tid: str) -> None:
            data = cloud.blobs.get(tid)
            if data is None:
                return self._err(404, "not_found")
            return self._serve(tid, data, cloud.tracks[tid].get("mime", "application/octet-stream"),
                               cloud.tracks[tid]["sha256"])

        def _serve(self, tid: str, data: bytes, mime: str, etag: str) -> None:
            wrong = cloud.wrong_bytes.get(tid, 0)
            if tid in cloud.wrong_bytes and (wrong is None or wrong > 0):
                data = bytes([data[0] ^ 0xFF]) + data[1:]
                if wrong is not None:
                    cloud.wrong_bytes[tid] = wrong - 1
            size = len(data)
            start = 0
            rng = self.headers.get("Range")
            m = re.fullmatch(r"bytes=(\d+)-", rng or "")
            status = 200
            if m and not cloud.ignore_range:
                start = int(m.group(1))
                if start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    return
                status = 206
            chunk = data[start:]
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(chunk)))
            self.send_header("ETag", f"\"{etag}\"")
            self.send_header("Accept-Ranges", "bytes")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{size - 1}/{size}")
            self.send_header("Connection", "close")
            self.end_headers()
            drops = cloud.drop_after.get(tid)
            if drops:
                n = drops.pop(0)
                self.wfile.write(chunk[:n])
                self.wfile.flush()
                cloud.served_bytes[tid] = cloud.served_bytes.get(tid, 0) + min(n, len(chunk))
                self.close_connection = True
                try:
                    self.connection.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                return
            self.wfile.write(chunk)
            cloud.served_bytes[tid] = cloud.served_bytes.get(tid, 0) + len(chunk)
            self.close_connection = True

    return H


# ---- fake lyra-core internal API ----------------------------------------------------------------
class FakeCore:
    def __init__(self) -> None:
        self.report = {
            "playback": {"state": "playing", "track_id": "trk_aaaaaaaaaaaaaaaaaaaa", "position_ms": 1234,
                         "duration_ms": 200000, "volume": 55, "shuffle": True, "repeat": "all",
                         "context": "playlist:pl_bbbbbbbbbbbbbbbbbbbb"},
            "audio": {"output": "bluetooth",
                      "bluetooth": {"address": "AA:BB:CC:DD:EE:FF", "name": "Speaker", "connected": True}},
        }
        self.commands: list[dict] = []
        self.library_changed = 0
        self.command_result: dict = {"status": "done"}
        self.missing_header = 0
        core = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def _send(self, status: int, body: Any) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                if self.path == "/api/internal/report":
                    return self._send(200, core.report)
                self._send(404, {"error": {"code": "not_found", "message": "nf"}})

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                if self.headers.get("X-Lyra-Local") != "1":
                    core.missing_header += 1
                    return self._send(403, {"error": {"code": "forbidden", "message": "header"}})
                if self.path == "/api/internal/command":
                    core.commands.append(body)
                    return self._send(200, core.command_result)
                if self.path == "/api/internal/library-changed":
                    core.library_changed += 1
                    return self._send(200, {})
                self._send(404, {"error": {"code": "not_found", "message": "nf"}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05},
                                       daemon=True)

    def start(self) -> "FakeCore":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"


def free_port_url() -> str:
    """URL of a localhost port where nothing listens (simulates 'cloud down')."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}"


# ---- shared test harness ---------------------------------------------------------------------------
class ManualClock:
    def __init__(self) -> None:
        # anchored to real time: the fake cloud issues claim-code expiries from the real clock
        self.wall = datetime.now(timezone.utc).replace(microsecond=0)
        self.mono = 1000.0

    def now(self) -> datetime:
        return self.wall

    def monotonic(self) -> float:
        return self.mono

    def advance(self, seconds: float) -> None:
        self.wall += timedelta(seconds=seconds)
        self.mono += seconds


class SyncHarness(unittest.TestCase):
    """Temp LYRA_ROOT + FakeCloud + FakeCore + a wired SyncAgent with a manual clock."""

    def setUp(self) -> None:
        from lyra.config import Config, Paths
        from lyra.db import Database
        from lyra.device.identity import load_or_create_identity
        self._tmp = tempfile.TemporaryDirectory(prefix="lyra-sync-test-")
        self.root = Path(self._tmp.name)
        self.paths = Paths(self.root)
        self.paths.ensure()
        self.cloud = FakeCloud().start()
        self.core = FakeCore().start()
        self.clock = ManualClock()
        self.db = Database.open(self.paths)
        self.identity = load_or_create_identity(self.paths)
        self.config = Config(paths=self.paths, cloud_url=self.cloud.base_url)
        self.disk = {"total": 100 * 10**9, "free": 50 * 10**9}
        self.agent = self.make_agent()

    def make_agent(self, api_base: Optional[str] = None, **kw: Any):
        from lyra.sync.agent import SyncAgent
        from lyra.sync.client import CloudClient
        from lyra.sync.downloader import Downloader
        from lyra.sync.engine import SyncEngine
        from lyra.sync.local import LocalCoreClient
        client = CloudClient(api_base or self.cloud.api_base, self.identity.token,
                             connect_timeout=kw.pop("connect_timeout", 2), read_timeout=5)
        local = LocalCoreClient(self.core.url, timeout=2)

        class _Usage:
            def __init__(s, total: int, free: int) -> None:
                s.total, s.free, s.used = total, free, total - free

        dl = Downloader(self.db, client, self.paths, now=self.clock.now,
                        disk_usage=lambda _p: _Usage(self.disk["total"], self.disk["free"]))
        engine = SyncEngine(self.db, client, self.paths, downloader=dl, local_core=local, now=self.clock.now,
                            page_limit=kw.pop("page_limit", 500))
        return SyncAgent(self.config, self.db, self.identity, client=client, local_core=local,
                         system_metrics=lambda: {"cpu_temp_c": 48.5, "mem_used_bytes": 300_000_000,
                                                 "mem_total_bytes": 1_000_000_000, "uptime_s": 3600,
                                                 "load_1m": 0.25},
                         storage_metrics=lambda _p: {"total_bytes": self.disk["total"],
                                                     "free_bytes": self.disk["free"], "music_bytes": 0},
                         now=self.clock.now, monotonic=self.clock.monotonic, rand=lambda: 0.5,
                         engine=engine, downloader=dl, **kw)

    def tearDown(self) -> None:
        self.cloud.stop()
        self.core.stop()
        self.db.close()
        self._tmp.cleanup()

    # convenience
    def claimed_agent(self):
        self.assertTrue(self.agent.heartbeat_once())
        self.cloud.claim(self.identity.device_id)
        self.assertTrue(self.agent.heartbeat_once())
        self.assertTrue(self.agent.claimed)
        return self.agent

    def sync(self):
        return self.agent.engine.run_once()

    def track(self, tid: str):
        return self.db.one("SELECT * FROM tracks WHERE id=?", (tid,))

    def entries(self, pid: str) -> list[str]:
        return [r["track_id"] for r in self.db.query(
            "SELECT track_id FROM playlist_tracks WHERE playlist_id=? ORDER BY position", (pid,))]
