"""Video library: files under ``<LYRA_ROOT>/videos`` and the ``videos`` table in lyra.db.

Layout (``Paths.root`` = /var/lib/lyra on the device)::

    videos/originals/<id>.<ext>   uploaded / downloaded file, kept (HDMI playback, re-transcode)
    videos/ready/<id>.mp4         panel profile (480x320 letterboxed, fps-capped, H.264 + AAC)
    videos/thumbs/<id>.jpg        ~160 px wide JPEG at 10 % of the duration
    videos/tmp/                   partial uploads/downloads and transcoder output in progress

The table is created here with ``CREATE TABLE IF NOT EXISTS`` (lyra-core, lyra-sync and
lyra-video all call :func:`ensure_schema`), so ``schema.sql`` stays untouched. Ids are
``vid_<20 base32>`` for local uploads and the cloud's own ids for synced videos.

States: ``downloading`` (cloud copy not on the device yet) -> ``processing`` (original present,
waiting for / in the transcoder) -> ``ready`` | ``failed`` (``error`` says why).

The storage-full rule is the downloader's (docs/SYNC.md §4): after writing, at least
max(500 MB, 5 % of the filesystem) must stay free. Uploads additionally obey the setting
``video.max_upload_bytes`` (default 2 GiB). Both checks run *before* a single byte is written.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import sqlite3
from pathlib import Path
from typing import Any, Callable, Optional

from ..db import Database, utc_now

MIN_FREE_BYTES = 500 * 1024 * 1024           # same rule as lyra.sync.downloader.Downloader
MIN_FREE_RATIO = 0.05
GIB = 1024 ** 3

# Accepted containers (contract: mp4, mov, mkv, webm). Extension -> format.
FORMATS = {"mp4": "mp4", "m4v": "mp4", "mov": "mov", "mkv": "mkv", "webm": "webm"}
EXT_FOR_FORMAT = {"mp4": "mp4", "mov": "mov", "mkv": "mkv", "webm": "webm"}
STATES = ("downloading", "processing", "ready", "failed")
LOCAL_ID_RE = re.compile(r"^vid_[a-z2-7]{20}$")
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_B32 = "abcdefghijklmnopqrstuvwxyz234567"
MAX_TITLE = 200

# Video settings live in the settings table but are NOT keys of lyra.config.DEFAULT_SETTINGS, so
# GET /api/settings never lists them (the section stays unadvertised).
VIDEO_DEFAULTS: dict[str, Any] = {
    "video.max_upload_bytes": 2 * GIB,
    "video.panel_fps": 15,                                   # fps cap of the panel profile
    "video.av_offset_ms": {"analog": 0, "bluetooth": 200},   # >0: video waits for the audio
    "video.output": "panel",                                 # panel | hdmi
    "video.volume": 80,                                      # 0-100, ffmpeg volume filter
    "video.pin_hash": None,                                  # lyra.video.pin.hash_pin()
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
  id              TEXT PRIMARY KEY,
  source          TEXT NOT NULL CHECK (source IN ('local','cloud')),
  title           TEXT NOT NULL,
  filename        TEXT,
  format          TEXT NOT NULL,
  size_bytes      INTEGER,
  sha256          TEXT,
  state           TEXT NOT NULL CHECK (state IN ('downloading','processing','ready','failed')),
  error           TEXT,
  progress        INTEGER,
  duration_ms     INTEGER,
  width           INTEGER,
  height          INTEGER,
  fps             REAL,
  has_audio       INTEGER,
  original_path   TEXT,
  ready_path      TEXT,
  thumb_path      TEXT,
  ready_bytes     INTEGER,
  attempts        INTEGER NOT NULL DEFAULT 0,
  dl_attempts     INTEGER NOT NULL DEFAULT 0,
  dl_next_at      TEXT,
  dl_error        TEXT,
  cloud_updated_at TEXT,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS videos_state ON videos(state);
"""


class VideoError(Exception):
    """Error with an HTTP status + API error code (mapped 1:1 by routes_video)."""

    def __init__(self, status: int, code: str, message: str, headers: Optional[dict] = None):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.headers = headers or {}


class StorageFull(VideoError):
    def __init__(self, message: str):
        super().__init__(507, "storage_full", message)


def ensure_schema(db: Database) -> None:
    with db.lock:
        db.conn.executescript(SCHEMA)


def new_local_id() -> str:
    return "vid_" + "".join(secrets.choice(_B32) for _ in range(20))


def valid_video_id(v: Any) -> bool:
    return isinstance(v, str) and bool(VIDEO_ID_RE.match(v))


def format_from_filename(name: str) -> Optional[str]:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return FORMATS.get(ext)


def clean_title(v: Any) -> str:
    if not isinstance(v, str):
        raise VideoError(422, "validation_failed", "title must be a string")
    t = " ".join(v.split())
    if not t or len(t) > MAX_TITLE or any(ord(c) < 32 or ord(c) == 0x7F for c in t):
        raise VideoError(422, "validation_failed", f"title must be 1-{MAX_TITLE} printable characters")
    return t


def title_from_filename(name: str) -> str:
    base = os.path.basename(name.replace("\\", "/"))
    stem = base.rsplit(".", 1)[0] if "." in base else base
    stem = " ".join(stem.replace("_", " ").split())
    stem = "".join(c for c in stem if ord(c) >= 32 and ord(c) != 0x7F)[:MAX_TITLE]
    return stem or "Video"


def sniff_container(head: bytes) -> Optional[str]:
    """'isobmff' (mp4/mov/m4v), 'matroska' (mkv/webm) or None."""
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "matroska"
    if len(head) >= 8 and head[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot"):
        return "isobmff"
    return None


def reserve_bytes(total: int) -> int:
    return max(MIN_FREE_BYTES, int(total * MIN_FREE_RATIO))


class VideoStore:
    def __init__(self, db: Database, root: Path, *,
                 disk_usage: Callable[[str], Any] = shutil.disk_usage,
                 now: Callable[[], str] = utc_now):
        self.db = db
        self.root = Path(root)
        self.dir = self.root / "videos"
        self.disk_usage = disk_usage
        self.now = now
        self.ensure()

    # ---- layout -----------------------------------------------------------------------------
    @property
    def originals(self) -> Path: return self.dir / "originals"
    @property
    def ready(self) -> Path: return self.dir / "ready"
    @property
    def thumbs(self) -> Path: return self.dir / "thumbs"
    @property
    def tmp(self) -> Path: return self.dir / "tmp"

    def ensure(self) -> None:
        for d in (self.originals, self.ready, self.thumbs, self.tmp):
            d.mkdir(parents=True, exist_ok=True)
        ensure_schema(self.db)

    def abs(self, rel: Optional[str]) -> Optional[Path]:
        """Absolute path of a stored relative path, refusing anything outside videos/."""
        if not rel:
            return None
        p = (self.dir / rel)
        try:
            base = self.dir.resolve()
            if base not in p.resolve().parents:
                return None
        except OSError:
            return None
        return p

    # ---- settings -----------------------------------------------------------------------------
    def setting(self, key: str) -> Any:
        default = VIDEO_DEFAULTS[key]
        row = self.db.one("SELECT value FROM settings WHERE key=?", (key,))
        if row is None:
            return json.loads(json.dumps(default))
        try:
            return json.loads(row["value"])
        except ValueError:
            return default

    def set_setting(self, key: str, value: Any) -> None:
        if key not in VIDEO_DEFAULTS:
            raise KeyError(key)
        self.db.set_setting(key, value)

    def max_upload_bytes(self) -> int:
        v = self.setting("video.max_upload_bytes")
        return int(v) if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 2 * GIB

    def panel_fps(self) -> int:
        v = self.setting("video.panel_fps")
        return int(v) if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 60 else 15

    def av_offset_ms(self, output: str) -> int:
        v = self.setting("video.av_offset_ms")
        base = VIDEO_DEFAULTS["video.av_offset_ms"]
        if isinstance(v, dict) and isinstance(v.get(output), int):
            return max(-2000, min(2000, int(v[output])))
        return int(base.get(output, 0))

    # ---- storage --------------------------------------------------------------------------------
    def usage(self) -> dict:
        u = self.disk_usage(str(self.dir))
        reserve = reserve_bytes(int(u.total))
        free = int(u.free)
        return {"total_bytes": int(u.total), "free_bytes": free, "reserve_bytes": reserve,
                "video_bytes": self.video_bytes(),
                "max_upload_bytes": self.max_upload_bytes(),
                "upload_limit_bytes": max(0, min(self.max_upload_bytes(), free - reserve))}

    def video_bytes(self) -> int:
        row = self.db.one("SELECT COALESCE(SUM(COALESCE(size_bytes,0) + COALESCE(ready_bytes,0)),0) AS n "
                          "FROM videos WHERE state<>'downloading'")
        return int(row["n"]) if row else 0

    def check_space(self, needed: int) -> None:
        u = self.disk_usage(str(self.dir))
        reserve = reserve_bytes(int(u.total))
        if int(u.free) - max(0, int(needed)) < reserve:
            raise StorageFull(f"storage full: need {max(0, needed)} bytes, free {u.free}, reserve {reserve}")

    @staticmethod
    def transcode_headroom(size: int) -> int:
        """Space kept for the panel copy + thumbnail next to an original of ``size`` bytes."""
        return min(max(size // 4, 16 * 1024 * 1024), 512 * 1024 * 1024)

    # ---- rows -----------------------------------------------------------------------------------
    def get(self, vid: str) -> Optional[sqlite3.Row]:
        if not valid_video_id(vid):
            return None
        return self.db.one("SELECT * FROM videos WHERE id=?", (vid,))

    def require(self, vid: str) -> sqlite3.Row:
        row = self.get(vid)
        if row is None:
            raise VideoError(404, "not_found", "no such video")
        return row

    def list(self) -> list[dict]:
        return [self.public(r) for r in self.db.query("SELECT * FROM videos ORDER BY created_at DESC, id")]

    def public(self, r: Any) -> dict:
        thumb = self.abs(r["thumb_path"])
        return {"id": r["id"], "title": r["title"], "source": r["source"], "format": r["format"],
                "state": r["state"], "error": r["error"],
                "progress": r["progress"] if r["state"] == "processing" else None,
                "duration_ms": r["duration_ms"], "size_bytes": r["size_bytes"],
                "width": r["width"], "height": r["height"],
                "has_thumb": bool(thumb and thumb.is_file()),
                "created_at": r["created_at"], "updated_at": r["updated_at"]}

    def insert(self, **cols: Any) -> None:
        now = self.now()
        cols.setdefault("created_at", now)
        cols.setdefault("updated_at", now)
        keys = list(cols)
        self.db.execute(f"INSERT INTO videos({','.join(keys)}) VALUES ({','.join('?' * len(keys))})",
                        [cols[k] for k in keys])

    def update(self, vid: str, **cols: Any) -> None:
        cols["updated_at"] = self.now()
        sets = ", ".join(f"{k}=?" for k in cols)
        self.db.execute(f"UPDATE videos SET {sets} WHERE id=?", list(cols.values()) + [vid])

    def rename(self, vid: str, title: Any) -> dict:
        row = self.require(vid)
        if row["source"] != "local":
            raise VideoError(409, "conflict", "this video comes from LYRA Web: rename it there")
        self.update(vid, title=clean_title(title))
        return self.public(self.require(vid))

    def delete(self, vid: str, *, allow_cloud: bool = False) -> None:
        row = self.require(vid)
        if row["source"] != "local" and not allow_cloud:
            raise VideoError(409, "conflict", "this video comes from LYRA Web: delete it there "
                                              "(it is then removed here on the next sync)")
        self.db.execute("DELETE FROM videos WHERE id=?", (vid,))
        self.delete_files(row)

    def delete_files(self, row: Any) -> None:
        for rel in (row["original_path"], row["ready_path"], row["thumb_path"]):
            p = self.abs(rel)
            if p is not None:
                try:
                    p.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    pass
        for p in (self.tmp / f"{row['id']}.part", self.tmp / f"{row['id']}.ready.mp4",
                  self.tmp / f"{row['id']}.jpg"):
            try:
                p.unlink()
            except OSError:
                pass

    # ---- transcoder hand-off ----------------------------------------------------------------
    def pending_transcodes(self) -> list[sqlite3.Row]:
        return self.db.query("SELECT * FROM videos WHERE state='processing' ORDER BY created_at, id")

    def mark_processing(self, vid: str, original_rel: str, size: int, sha256: Optional[str] = None) -> None:
        self.update(vid, state="processing", original_path=original_rel, size_bytes=size,
                    sha256=sha256, error=None, progress=0, attempts=0, ready_path=None,
                    ready_bytes=None, thumb_path=None)

    def mark_ready(self, vid: str, *, ready_rel: str, thumb_rel: Optional[str], duration_ms: Optional[int],
                   width: Optional[int], height: Optional[int], fps: Optional[float],
                   has_audio: bool, ready_bytes: int) -> None:
        self.update(vid, state="ready", ready_path=ready_rel, thumb_path=thumb_rel, duration_ms=duration_ms,
                    width=width, height=height, fps=fps, has_audio=1 if has_audio else 0,
                    ready_bytes=ready_bytes, error=None, progress=100)

    def mark_failed(self, vid: str, reason: str) -> None:
        self.update(vid, state="failed", error=reason[:300], progress=None)

    # ---- local uploads ----------------------------------------------------------------------
    def check_upload(self, filename: str, length: int) -> str:
        """Validate an upload *before* reading the body. Returns the format."""
        fmt = format_from_filename(filename or "")
        if fmt is None:
            raise VideoError(415, "unsupported_media_type",
                             "unsupported file type (mp4, mov, mkv or webm)")
        if length <= 0:
            raise VideoError(400, "bad_request", "empty upload")
        limit = self.max_upload_bytes()
        if length > limit:
            raise VideoError(413, "payload_too_large", f"video larger than the limit of {limit} bytes")
        self.check_space(length + self.transcode_headroom(length))
        return fmt

    def ingest(self, read: Callable[[int], bytes], length: int, filename: str,
               title: Optional[str] = None, chunk: int = 256 * 1024) -> dict:
        """Stream an upload into originals/ (via tmp/<id>.part) and queue it for transcoding.
        Any failure (client abort, bad content, disk error) removes the partial file."""
        fmt = self.check_upload(filename, length)
        name = title_from_filename(filename) if title is None else clean_title(title)
        vid = new_local_id()
        part = self.tmp / f"{vid}.part"
        got = 0
        head = b""
        try:
            with open(part, "xb") as f:
                while got < length:
                    data = read(min(chunk, length - got))
                    if not data:
                        raise VideoError(400, "bad_request", "incomplete upload")
                    if len(head) < 16:
                        head += data[:16 - len(head)]
                        if len(head) >= 16 or got + len(data) >= length:
                            if sniff_container(head) is None:
                                raise VideoError(415, "unsupported_media_type",
                                                 "the file is not an mp4/mov/mkv/webm video")
                    f.write(data)
                    got += len(data)
                f.flush()
                os.fsync(f.fileno())
            rel = f"originals/{vid}.{EXT_FOR_FORMAT[fmt]}"
            os.replace(part, self.dir / rel)
        except BaseException:
            try:
                part.unlink()
            except OSError:
                pass
            raise
        self.insert(id=vid, source="local", title=name, filename=os.path.basename(filename)[:255],
                    format=fmt, size_bytes=got, state="processing", progress=0, original_path=rel)
        return self.public(self.require(vid))

    def cleanup_tmp(self, keep: Callable[[str], bool] = lambda _n: False) -> int:
        """Remove leftovers in tmp/ (crash during an upload or a transcode)."""
        n = 0
        for p in self.tmp.iterdir() if self.tmp.is_dir() else ():
            if keep(p.name):
                continue
            try:
                p.unlink()
                n += 1
            except OSError:
                pass
        return n
