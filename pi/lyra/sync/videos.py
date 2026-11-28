"""Cloud videos in lyra-sync (stream C addition; music sync behaviour is untouched).

Change feed (docs/V04_CONTRACTS.md "Videos"): pages may carry ``videos:[{id,title,filename,
format,size_bytes,sha256,created_at,updated_at}]`` and ``deleted_video_ids:[]``. Older clouds
omit both keys; then nothing here runs (and a full snapshot never deletes videos).

Policy: videos are **mirrored** - a video deleted in the cloud is deleted on the device (files and
row), whatever ``sync.deletion_policy`` says for music. Exception, as for playlists: the first
full snapshot after the device was removed/re-claimed (safe mode) deletes nothing; videos of the
previous owner become local videos.

Downloads use the music downloader's machinery (resume with Range, SHA-256 + size verify, the
same storage-full reserve, backoff, 3 mismatches = failed) and run only when no music item is due.
A video download also stops (keeping its partial file) as soon as a new sync is requested, so
music is never stuck behind a large video. Finished downloads become ``processing`` rows and
lyra-video is poked (``kick`` on its control socket) to transcode them.
"""
from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from ..config import Paths
from ..db import Database
from ..video.store import EXT_FOR_FORMAT, VideoStore, StorageFull
from .client import (BadResponse, CloudClient, DownloadCancelled, Forbidden, HTTPError, NetworkError,
                     RangeNotSatisfiable, RateLimited, Unauthorized)
from .common import Clock, add_seconds, clip, iso, parse_iso, system_now, valid_entity_id, valid_sha256
from .downloader import MAX_MISMATCHES, STORAGE_RETRY_S, _fsync_dir, backoff_seconds, sha256_file

log = logging.getLogger("lyra.sync.videos")

VIDEO_FORMATS = tuple(EXT_FOR_FORMAT)          # mp4 mov mkv webm
MAX_VIDEO_BYTES = 64 * 1024 ** 3


@dataclass
class VideoStats:
    upserted: int = 0
    deleted: int = 0
    downloaded: int = 0
    bytes: int = 0
    errors: list[str] = field(default_factory=list)
    network_error: bool = False
    storage_full: bool = False
    auth_error: Any = None


class VideoSync:
    def __init__(self, db: Database, client: CloudClient, paths: Paths, *, now: Clock = system_now,
                 disk_usage: Optional[Callable[[str], Any]] = None, kick: Optional[Callable[[], None]] = None):
        self.db = db
        self.client = client
        self.paths = paths
        self.now = now
        kw = {"disk_usage": disk_usage} if disk_usage is not None else {}
        self.store = VideoStore(db, paths.root, **kw)
        self.kick = kick if kick is not None else _kick_lyra_video

    # ---- change feed (inside the engine's page transaction) ------------------------------------
    @staticmethod
    def page_has_videos(page: dict) -> bool:
        return isinstance(page.get("videos"), list) or isinstance(page.get("deleted_video_ids"), list)

    def apply_page(self, c: sqlite3.Connection, page: dict, ctx: Any, errors: list[str]) -> tuple[int, int]:
        if not self.page_has_videos(page):
            return 0, 0
        ctx.video_feed = True
        seen = ctx.__dict__.setdefault("seen_videos", set())
        up = dl = 0
        for v in page.get("videos") if isinstance(page.get("videos"), list) else []:
            if self._upsert(c, v, ctx, errors, seen):
                up += 1
        for vid in page.get("deleted_video_ids") if isinstance(page.get("deleted_video_ids"), list) else []:
            if self._delete(c, vid, ctx):
                dl += 1
        return up, dl

    def reconcile(self, c: sqlite3.Connection, ctx: Any) -> int:
        """Full snapshot: cloud videos absent from it were deleted in the cloud."""
        if not getattr(ctx, "video_feed", False):
            return 0
        seen = ctx.__dict__.get("seen_videos", set())
        n = 0
        for (vid,) in c.execute("SELECT id FROM videos WHERE source='cloud'").fetchall():
            if vid not in seen and self._delete(c, vid, ctx):
                n += 1
        return n

    def _upsert(self, c: sqlite3.Connection, v: Any, ctx: Any, errors: list[str], seen: set) -> bool:
        if not isinstance(v, dict) or not valid_entity_id(v.get("id")):
            errors.append(clip(f"rejected video with invalid id: {str(v)[:80]}"))
            return False
        vid = v["id"]
        sha = v.get("sha256").lower() if isinstance(v.get("sha256"), str) else None
        fmt = v.get("format")
        size = v.get("size_bytes")
        if not valid_sha256(sha):
            errors.append(clip(f"rejected video {vid}: invalid sha256"))
            return False
        if fmt not in VIDEO_FORMATS:
            errors.append(clip(f"rejected video {vid}: unsupported format {fmt!r}"))
            return False
        if isinstance(size, bool) or not isinstance(size, int) or not 0 < size <= MAX_VIDEO_BYTES:
            errors.append(clip(f"rejected video {vid}: invalid size_bytes"))
            return False
        existing = c.execute("SELECT * FROM videos WHERE id=?", (vid,)).fetchone()
        if existing is not None and existing["source"] != "cloud":
            log.warning("cloud video id %s collides with a local video; ignored", vid)
            return False
        seen.add(vid)
        raw_title = v.get("title") if isinstance(v.get("title"), str) and v["title"].strip() else (
            v.get("filename") if isinstance(v.get("filename"), str) and v["filename"].strip() else "Video")
        title = "".join(ch for ch in " ".join(raw_title.split()) if ord(ch) >= 32)[:200] or "Video"
        filename = v.get("filename")[:255] if isinstance(v.get("filename"), str) else None
        updated = v.get("updated_at")[:40] if isinstance(v.get("updated_at"), str) else None
        created = v.get("created_at")[:40] if isinstance(v.get("created_at"), str) else iso(self.now())
        now = iso(self.now())
        if existing is None:
            c.execute("INSERT INTO videos(id, source, title, filename, format, size_bytes, sha256, state, "
                      "dl_next_at, cloud_updated_at, created_at, updated_at) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                      (vid, "cloud", title, filename, fmt, size, sha, "downloading", now, updated, created, now))
            return True
        if existing["sha256"] != sha or existing["format"] != fmt:
            self._queue_file_deletes(existing, ctx)
            c.execute("UPDATE videos SET sha256=?, format=?, size_bytes=?, state='downloading', error=NULL, "
                      "progress=NULL, original_path=NULL, ready_path=NULL, thumb_path=NULL, ready_bytes=NULL, "
                      "attempts=0, dl_attempts=0, dl_next_at=?, dl_error=NULL, title=?, filename=?, "
                      "cloud_updated_at=?, updated_at=? WHERE id=?",
                      (sha, fmt, size, now, title, filename, updated, now, vid))
            return True
        changed = False
        if (existing["title"], existing["filename"]) != (title, filename):
            c.execute("UPDATE videos SET title=?, filename=?, cloud_updated_at=?, updated_at=? WHERE id=?",
                      (title, filename, updated, now, vid))
            changed = True
        orig = self.store.abs(existing["original_path"])
        if existing["state"] in ("processing", "ready") and (orig is None or not orig.is_file()):
            # original vanished (SD trouble): fetch again
            c.execute("UPDATE videos SET state='downloading', original_path=NULL, dl_attempts=0, "
                      "dl_next_at=?, updated_at=? WHERE id=?", (now, now, vid))
            changed = True
        return changed

    def _queue_file_deletes(self, row: Any, ctx: Any) -> None:
        for rel in (row["original_path"], row["ready_path"], row["thumb_path"]):
            p = self.store.abs(rel)
            if p is not None:
                ctx.file_deletes.append(p)
        ctx.file_deletes.append(self.part_path(row["id"]))

    def _delete(self, c: sqlite3.Connection, vid: Any, ctx: Any) -> bool:
        if not valid_entity_id(vid):
            return False
        row = c.execute("SELECT * FROM videos WHERE id=?", (vid,)).fetchone()
        if row is None or row["source"] != "cloud":
            return False
        has_file = row["state"] in ("processing", "ready", "failed") and bool(row["original_path"])
        if getattr(ctx, "safe", False) and has_file:
            c.execute("UPDATE videos SET source='local', updated_at=? WHERE id=?", (iso(self.now()), vid))
            return True
        c.execute("DELETE FROM videos WHERE id=?", (vid,))
        self._queue_file_deletes(row, ctx)
        return True

    # ---- downloads --------------------------------------------------------------------------------
    def part_path(self, vid: str) -> Path:
        if not valid_entity_id(vid):
            raise ValueError("invalid video id")
        return self.store.tmp / f"dl-{vid}.part"

    def pending(self) -> int:
        row = self.db.one("SELECT COUNT(*) AS n FROM videos WHERE source='cloud' AND state='downloading'")
        return int(row["n"]) if row else 0

    def next_due_at(self) -> Optional[Any]:
        row = self.db.one("SELECT MIN(dl_next_at) AS t FROM videos WHERE source='cloud' AND state='downloading'")
        return parse_iso(row["t"]) if row and row["t"] else None

    def _next(self) -> Optional[sqlite3.Row]:
        return self.db.one("SELECT * FROM videos WHERE source='cloud' AND state='downloading' "
                           "AND (dl_next_at IS NULL OR dl_next_at <= ?) ORDER BY created_at, id LIMIT 1",
                           (iso(self.now()),))

    def _reschedule(self, row: Any, error: str, delay: Optional[float] = None, count: bool = True) -> int:
        n = int(row["dl_attempts"] or 0) + (1 if count else 0)
        d = delay if delay is not None else backoff_seconds(max(1, n))
        self.db.execute("UPDATE videos SET dl_attempts=?, dl_next_at=?, dl_error=? WHERE id=?",
                        (n, iso(add_seconds(self.now(), d)), clip(error), row["id"]))
        return n

    def cleanup_orphan_parts(self) -> int:
        keep = {r["id"] for r in self.db.query("SELECT id FROM videos WHERE state='downloading'")}
        n = 0
        for p in self.store.tmp.glob("dl-*.part"):
            if p.name[3:-5] not in keep:
                try:
                    p.unlink()
                    n += 1
                except OSError:
                    pass
        return n

    def download(self, should_stop: Callable[[], bool] = lambda: False,
                 should_yield: Optional[Callable[[], bool]] = None) -> VideoStats:
        stats = VideoStats()
        stop = (lambda: should_stop() or bool(should_yield and should_yield()))
        while not stop():
            row = self._next()
            if row is None:
                break
            try:
                self._one(row, stats, stop)
            except DownloadCancelled:
                break
            except NetworkError as e:
                stats.network_error = True
                stats.errors.append(clip(f"video download interrupted: {e}"))
                self.db.execute("UPDATE videos SET dl_error=? WHERE id=?", (clip(str(e)), row["id"]))
                break
            except StorageFull as e:
                stats.storage_full = True
                stats.errors.append(clip(f"video {row['id']}: {e}"))
                self._reschedule(row, str(e), delay=STORAGE_RETRY_S, count=False)
                break
            except RateLimited as e:
                self._reschedule(row, str(e), delay=e.retry_after, count=False)
                stats.errors.append(clip(str(e)))
                break
            except (Unauthorized, Forbidden) as e:
                stats.auth_error = e
                self._reschedule(row, str(e), delay=60, count=False)
                break
            except (HTTPError, BadResponse, OSError, ValueError) as e:
                n = self._reschedule(row, str(e))
                stats.errors.append(clip(f"video {row['id']}: {e} (attempt {n})"))
                log.warning("video download %s failed: %s (attempt %d)", row["id"], e, n)
        if stats.downloaded:
            try:
                self.kick()
            except Exception as e:  # noqa: BLE001
                log.info("could not notify lyra-video: %s", e)
        return stats

    def _one(self, row: Any, stats: VideoStats, stop: Callable[[], bool]) -> None:
        vid, sha, size = row["id"], row["sha256"], int(row["size_bytes"])
        part = self.part_path(vid)
        have = part.stat().st_size if part.exists() else 0
        if have > size:
            part.unlink()
            have = 0
        self.store.check_space(size - have + self.store.transcode_headroom(size))
        hasher = sha256_file(part) if have else hashlib.sha256()
        if have < size:
            box: dict[str, Any] = {"h": hasher, "n": 0}

            def reset() -> None:
                box["h"] = hashlib.sha256()

            def on_chunk(b: bytes) -> None:
                box["h"].update(b)
                box["n"] += len(b)
            try:
                with open(part, "ab") as f:
                    try:
                        self.client.download(f"/device/videos/{vid}/file", f, offset=have, on_chunk=on_chunk,
                                             on_restart=reset, should_stop=stop, max_bytes=size)
                    finally:
                        f.flush()
                        os.fsync(f.fileno())
                        stats.bytes += box["n"]
            except RangeNotSatisfiable:
                part.unlink(missing_ok=True)
                raise
            except BadResponse as e:
                self._mismatch(row, part, stats, f"bad response: {e}")
                return
            hasher = box["h"]
        actual = part.stat().st_size
        digest = hasher.hexdigest()
        if actual != size or digest != sha:
            self._mismatch(row, part, stats, f"sha256 mismatch (got {digest[:12]}…, {actual} bytes)")
            return
        cur = self.store.get(vid)
        if cur is None or cur["sha256"] != sha or cur["state"] != "downloading":
            part.unlink(missing_ok=True)           # deleted or replaced while downloading
            return
        rel = f"originals/{vid}.{EXT_FOR_FORMAT[row['format']]}"
        os.replace(part, self.store.dir / rel)
        _fsync_dir(self.store.originals)
        self.store.mark_processing(vid, rel, actual, sha)
        self.db.execute("UPDATE videos SET dl_attempts=0, dl_next_at=NULL, dl_error=NULL WHERE id=?", (vid,))
        stats.downloaded += 1
        log.info("downloaded video %s (%d bytes) -> %s", vid, actual, rel)

    def _mismatch(self, row: Any, part: Path, stats: VideoStats, why: str) -> None:
        part.unlink(missing_ok=True)
        n = self._reschedule(row, why)
        if n >= MAX_MISMATCHES:
            self.store.mark_failed(row["id"], f"download failed verification {n} times")
            stats.errors.append(clip(f"video {row['id']}: corrupt after {n} failed verifications ({why})"))
        else:
            stats.errors.append(clip(f"video {row['id']}: {why} (attempt {n})"))


def _kick_lyra_video() -> None:
    from ..video.control import ControlClient, VideoServiceError
    try:
        ControlClient(timeout=2).call("kick")
    except VideoServiceError as e:
        log.info("lyra-video not reachable (it transcodes on its next poll): %s", e)
