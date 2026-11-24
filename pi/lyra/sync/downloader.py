"""Download queue processor (audio + artwork), one item at a time, low priority.

Audio pipeline per item::

    dedupe? ──yes──► reuse existing verified file (link/copy into content-addressed path)
       │no
    free-space guard (keep >= 500 MB or 5 % free) ──fail──► "storage full", retry later
       │
    resume cache/<track_id>.part with Range (hash the existing prefix first)
       │ stream 256 KiB chunks, SHA-256 while writing, size cap
    verify size + sha256 ──mismatch──► delete .part, retry (30 s·2^n, ≤ 6 h); 3rd mismatch ⇒ corrupt
       │ok
    fsync ► os.replace ► music/cloud/<sha[0:2]>/<sha256>.<ext> ► tracks.available=1

A dropped connection (NetworkError) keeps the .part file and stops the run; the next run resumes
from the bytes already on disk — also after a process restart, because both the queue and the
partial file are persistent.
"""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from ..config import Paths
from ..db import Database
from .client import (BadResponse, CloudClient, CloudError, DownloadCancelled, Forbidden, HTTPError,
                     NetworkError, RangeNotSatisfiable, RateLimited, Unauthorized)
from .common import (ART_EXTS, AUDIO_EXTS, K, Clock, add_seconds, art_ext, artwork_relpath, audio_ext,
                     clip, cloud_audio_path, cloud_audio_relpath, iso, part_path, system_now,
                     valid_entity_id, valid_sha256)

log = logging.getLogger("lyra.sync.downloader")

BACKOFF_BASE_S = 30
BACKOFF_MAX_S = 6 * 3600
STORAGE_RETRY_S = 1800
MAX_MISMATCHES = 3
MAX_ART_BYTES = 10 * 1024 * 1024
HASH_CHUNK = 256 * 1024


class StorageFull(Exception):
    pass


def backoff_seconds(attempts: int) -> float:
    """30 s · 2^(attempts-1), capped at 6 h (attempts >= 1)."""
    n = max(0, attempts - 1)
    return float(min(BACKOFF_MAX_S, BACKOFF_BASE_S * (2 ** min(n, 20))))


def sha256_file(path: Path, hasher: Any = None) -> Any:
    h = hasher or hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(HASH_CHUNK)
            if not b:
                break
            h.update(b)
    return h


def _fsync_dir(path: Path) -> None:
    if os.name != "posix":
        return
    try:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


@dataclass
class DownloadStats:
    downloaded: int = 0
    deduped: int = 0
    artwork: int = 0
    bytes: int = 0
    errors: list[str] = field(default_factory=list)
    corrupt_track_ids: list[str] = field(default_factory=list)
    library_changed: bool = False
    storage_full: bool = False
    network_error: bool = False
    auth_error: Optional[CloudError] = None


class Downloader:
    def __init__(self, db: Database, client: CloudClient, paths: Paths, *,
                 now: Clock = system_now,
                 disk_usage: Callable[[str], Any] = shutil.disk_usage,
                 min_free_bytes: int = 500 * 1024 * 1024,
                 min_free_ratio: float = 0.05):
        self.db = db
        self.client = client
        self.paths = paths
        self.now = now
        self.disk_usage = disk_usage
        self.min_free_bytes = min_free_bytes
        self.min_free_ratio = min_free_ratio

    # ---- queue helpers -------------------------------------------------------------------
    def pending_count(self) -> int:
        row = self.db.one("SELECT COUNT(*) AS n FROM download_queue")
        return int(row["n"]) if row else 0

    def next_due(self) -> Optional[Any]:
        # artwork first (tiny, makes the UI nicer), then audio in FIFO order
        return self.db.one(
            "SELECT * FROM download_queue WHERE next_attempt_at <= ? "
            "ORDER BY CASE kind WHEN 'audio' THEN 1 ELSE 0 END, created_at, item_id LIMIT 1",
            (iso(self.now()),))

    def _drop(self, item_id: str) -> None:
        self.db.execute("DELETE FROM download_queue WHERE item_id=?", (item_id,))

    def _reschedule(self, row: Any, error: str, *, delay: Optional[float] = None,
                    count_attempt: bool = True) -> int:
        attempts = int(row["attempts"]) + (1 if count_attempt else 0)
        d = delay if delay is not None else backoff_seconds(max(1, attempts))
        self.db.execute("UPDATE download_queue SET attempts=?, next_attempt_at=?, last_error=? "
                        "WHERE item_id=?",
                        (attempts, iso(add_seconds(self.now(), d)), clip(error), row["item_id"]))
        return attempts

    def cleanup_orphan_parts(self) -> int:
        """Remove .part files that no queued audio item will resume (housekeeping at start)."""
        removed = 0
        if not self.paths.cache.is_dir():
            return 0
        queued = {r["ref_id"] for r in self.db.query(
            "SELECT ref_id FROM download_queue WHERE kind='audio'")}
        for p in self.paths.cache.glob("*.part"):
            if p.stem in queued:
                continue
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
        return removed

    # ---- main loop ---------------------------------------------------------------------------
    def run(self, should_stop: Callable[[], bool] = lambda: False,
            max_items: Optional[int] = None,
            should_yield: Optional[Callable[[], bool]] = None) -> DownloadStats:
        """Process due items one at a time. ``should_stop`` is checked per chunk (the .part file
        is kept); ``should_yield`` only between items (e.g. a newer sync was requested)."""
        stats = DownloadStats()
        done = 0
        while not should_stop():
            if max_items is not None and done >= max_items:
                break
            if should_yield is not None and done and should_yield():
                break
            row = self.next_due()
            if row is None:
                break
            done += 1
            try:
                if row["kind"] == "audio":
                    self._process_audio(row, stats, should_stop)
                else:
                    self._process_art(row, stats)
            except DownloadCancelled:
                break
            except NetworkError as e:
                # Cloud unreachable: keep the .part and the queue entry as they are; resume later.
                stats.network_error = True
                stats.errors.append(clip(f"download interrupted: {e}"))
                self.db.execute("UPDATE download_queue SET last_error=? WHERE item_id=?",
                                (clip(str(e)), row["item_id"]))
                break
            except StorageFull as e:
                stats.storage_full = True
                stats.errors.append(clip(str(e)))
                self._reschedule(row, str(e), delay=STORAGE_RETRY_S, count_attempt=False)
                self.db.set_state(K.STORAGE_FULL, True)
                break
            except RateLimited as e:
                self._reschedule(row, str(e), delay=e.retry_after, count_attempt=False)
                stats.errors.append(clip(str(e)))
                break
            except (Unauthorized, Forbidden) as e:
                stats.auth_error = e
                self._reschedule(row, str(e), delay=60, count_attempt=False)
                break
            except (HTTPError, BadResponse, OSError, ValueError) as e:
                attempts = self._reschedule(row, str(e))
                stats.errors.append(clip(f"{row['item_id']}: {e} (attempt {attempts})"))
                log.warning("download %s failed: %s (attempt %d)", row["item_id"], e, attempts)
        if not stats.storage_full and stats.downloaded:
            self.db.set_state(K.STORAGE_FULL, False)
        return stats

    # ---- audio -------------------------------------------------------------------------------
    def _check_space(self, needed: int) -> None:
        self.paths.music.mkdir(parents=True, exist_ok=True)
        u = self.disk_usage(str(self.paths.music))
        reserve = max(self.min_free_bytes, int(u.total * self.min_free_ratio))
        if u.free - max(0, needed) < reserve:
            raise StorageFull(f"storage full: need {max(0, needed)} bytes, free {u.free}, "
                              f"reserve {reserve}")

    def _find_existing(self, sha: str, exclude_id: str) -> Optional[Path]:
        music = self.paths.music.resolve()
        for r in self.db.query("SELECT id, rel_path FROM tracks WHERE sha256=? AND available=1 "
                               "AND rel_path IS NOT NULL AND id<>?", (sha, exclude_id)):
            p = (self.paths.music / r["rel_path"])
            try:
                pr = p.resolve()
            except OSError:
                continue
            if music in pr.parents and pr.is_file():
                return p
        # a content-addressed file left over on disk (e.g. a row deleted under 'keep' semantics)
        for ext in sorted(AUDIO_EXTS):
            p = cloud_audio_path(self.paths.music, sha, ext)
            if p.is_file() and sha256_file(p).hexdigest() == sha:
                return p
        return None

    def _adopt(self, track: Any, src: Path) -> str:
        sha = track["sha256"]
        cloud_root = self.paths.music_cloud.resolve()
        src_r = src.resolve()
        if cloud_root in src_r.parents and src.stem == sha and src.suffix[1:] in AUDIO_EXTS:
            return cloud_audio_relpath(sha, src.suffix[1:])
        ext = src.suffix[1:].lower()
        if ext not in AUDIO_EXTS:
            ext = audio_ext(track["format"]) or "bin"
        rel = cloud_audio_relpath(sha, ext)
        target = self.paths.music / rel
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = part_path(self.paths.cache, track["id"])
            self.paths.cache.mkdir(parents=True, exist_ok=True)
            if tmp.exists():
                tmp.unlink()
            try:
                os.link(src, tmp)
            except OSError:
                shutil.copyfile(src, tmp)
            os.replace(tmp, target)
            _fsync_dir(target.parent)
        return rel

    def _mark_available(self, sha: str, rel: str, size: Optional[int]) -> None:
        with self.db.transaction() as c:
            ids = [r[0] for r in c.execute(
                "SELECT id FROM tracks WHERE source='cloud' AND sha256=?", (sha,)).fetchall()]
            c.execute("UPDATE tracks SET available=1, rel_path=?, missing=0, corrupt=0, "
                      "size_bytes=COALESCE(?, size_bytes), updated_at=? "
                      "WHERE source='cloud' AND sha256=?", (rel, size, iso(self.now()), sha))
            for tid in ids:
                c.execute("DELETE FROM download_queue WHERE item_id=?", (f"audio:{tid}",))
        mism = self.db.get_state(K.MISMATCHES, {}) or {}
        if any(t in mism for t in ids):
            for t in ids:
                mism.pop(t, None)
            self.db.set_state(K.MISMATCHES, mism)

    def _process_audio(self, row: Any, stats: DownloadStats, should_stop: Callable[[], bool]) -> None:
        tid = row["ref_id"]
        track = self.db.one("SELECT * FROM tracks WHERE id=?", (tid,))
        if (track is None or track["source"] != "cloud" or track["cloud_deleted"]
                or not valid_entity_id(tid)):
            self._drop(row["item_id"])
            return
        sha = track["sha256"]
        if not valid_sha256(sha):
            self._drop(row["item_id"])
            stats.errors.append(clip(f"{tid}: invalid sha256, not downloaded"))
            return
        if track["available"] and track["rel_path"] and (self.paths.music / track["rel_path"]).is_file():
            self._drop(row["item_id"])
            return

        # 1. dedupe: same content already on disk (cloud or local source)
        src = self._find_existing(sha, tid)
        if src is not None:
            rel = self._adopt(track, src)
            self._mark_available(sha, rel, track["size_bytes"])
            stats.deduped += 1
            stats.library_changed = True
            log.info("dedupe: %s reuses %s", tid, rel)
            return

        size = track["size_bytes"] if isinstance(track["size_bytes"], int) and track["size_bytes"] > 0 else None
        part = part_path(self.paths.cache, tid)
        self.paths.cache.mkdir(parents=True, exist_ok=True)
        have = part.stat().st_size if part.exists() else 0
        if size is not None and have > size:
            part.unlink()
            have = 0

        # 2. free-space guard (remaining bytes only)
        self._check_space((size or 0) - have)

        # 3. resume: hash the prefix already on disk
        hasher = sha256_file(part) if have else hashlib.sha256()
        content_type = None
        if size is None or have < size:
            box: dict[str, Any] = {"h": hasher, "n": 0}

            def reset() -> None:
                box["h"] = hashlib.sha256()

            def on_chunk(b: bytes) -> None:
                box["h"].update(b)
                box["n"] += len(b)

            try:
                with open(part, "ab") as f:
                    try:
                        res = self.client.download(
                            f"/device/tracks/{tid}/file", f, offset=have,
                            on_chunk=on_chunk, on_restart=reset,
                            should_stop=should_stop, max_bytes=size)
                    finally:
                        f.flush()
                        os.fsync(f.fileno())
                        stats.bytes += box["n"]
            except RangeNotSatisfiable:
                part.unlink(missing_ok=True)
                raise
            except BadResponse as e:
                self._mismatch(row, track, stats, part, f"bad response: {e}")
                return
            hasher = box["h"]
            content_type = res.content_type
        actual = part.stat().st_size
        digest = hasher.hexdigest()
        if (size is not None and actual != size) or digest != sha:
            self._mismatch(row, track, stats, part,
                           f"sha256 mismatch (got {digest[:12]}…, {actual} bytes)")
            return

        # 4. verified -> atomic move into content-addressed place
        ext = audio_ext(track["format"], content_type) or audio_ext(track["format"])
        if ext is None:
            self._drop(row["item_id"])
            part.unlink(missing_ok=True)
            stats.errors.append(clip(f"{tid}: unsupported format {track['format']!r}"))
            return
        rel = cloud_audio_relpath(sha, ext)
        final = self.paths.music / rel
        final.parent.mkdir(parents=True, exist_ok=True)
        os.replace(part, final)
        _fsync_dir(final.parent)
        self._mark_available(sha, rel, actual)
        stats.downloaded += 1
        stats.library_changed = True
        log.info("downloaded %s (%d bytes) -> %s", tid, actual, rel)

    def _mismatch(self, row: Any, track: Any, stats: DownloadStats, part: Path, why: str) -> None:
        tid = track["id"]
        part.unlink(missing_ok=True)
        mism = self.db.get_state(K.MISMATCHES, {}) or {}
        n = int(mism.get(tid, 0)) + 1
        mism[tid] = n
        self.db.set_state(K.MISMATCHES, mism)
        if n >= MAX_MISMATCHES:
            with self.db.transaction() as c:
                c.execute("UPDATE tracks SET corrupt=1, available=0, updated_at=? WHERE id=?",
                          (iso(self.now()), tid))
                c.execute("DELETE FROM download_queue WHERE item_id=?", (row["item_id"],))
            pending = self.db.get_state(K.PENDING_CORRUPT, []) or []
            if tid not in pending:
                pending.append(tid)
                self.db.set_state(K.PENDING_CORRUPT, pending)
            stats.corrupt_track_ids.append(tid)
            stats.errors.append(clip(f"{tid}: corrupt after {n} failed verifications ({why})"))
            log.error("track %s marked corrupt: %s", tid, why)
        else:
            attempts = self._reschedule(row, why)
            stats.errors.append(clip(f"{tid}: {why} (attempt {attempts})"))
            log.warning("track %s verification failed: %s", tid, why)

    # ---- artwork -----------------------------------------------------------------------------
    def _existing_art(self, sha: str) -> Optional[str]:
        for ext in sorted(ART_EXTS):
            rel = artwork_relpath(sha, ext)
            if (self.paths.root / rel).is_file():
                return rel
        return None

    def _link_art(self, sha: str, rel: str, kind: str, ref: str, by_ref: bool) -> None:
        with self.db.transaction() as c:
            if by_ref:
                table = "tracks" if kind == "track_art" else "playlists"
                c.execute(f"UPDATE {table} SET artwork_sha256=?, artwork_path=? WHERE id=? "
                          "AND source='cloud'", (sha, rel, ref))
            c.execute("UPDATE tracks SET artwork_path=? WHERE artwork_sha256=? AND source='cloud'", (rel, sha))
            c.execute("UPDATE playlists SET artwork_path=? WHERE artwork_sha256=? AND source='cloud'", (rel, sha))

    def _process_art(self, row: Any, stats: DownloadStats) -> None:
        kind, ref, expected = row["kind"], row["ref_id"], row["sha256"]
        if not valid_entity_id(ref) or (expected is not None and not valid_sha256(expected)):
            self._drop(row["item_id"])
            return
        if expected:
            rel = self._existing_art(expected)
            if rel:
                self._link_art(expected, rel, kind, ref, by_ref=False)
                self._drop(row["item_id"])
                stats.library_changed = True
                return
        url = (f"/device/tracks/{ref}/artwork" if kind == "track_art"
               else f"/device/playlists/{ref}/artwork")
        self._check_space(MAX_ART_BYTES)
        self.paths.cache.mkdir(parents=True, exist_ok=True)
        part = part_path(self.paths.cache, f"art-{(expected or ref)[:40]}")
        h = hashlib.sha256()
        try:
            with open(part, "wb") as f:
                res = self.client.download(url, f, on_chunk=h.update, max_bytes=MAX_ART_BYTES)
            digest = h.hexdigest()
            header_sha = (res.headers.get("x-artwork-sha256") or "").lower()
            ext = art_ext(res.content_type)
            problem = None
            if expected and digest != expected:
                problem = f"artwork sha256 mismatch for {ref}"
            elif valid_sha256(header_sha) and header_sha != digest:
                problem = f"artwork sha256 header mismatch for {ref}"
            elif ext is None:
                problem = f"artwork for {ref} has unsupported type {res.content_type!r}"
            if problem:
                part.unlink(missing_ok=True)
                attempts = self._reschedule(row, problem)
                if attempts >= MAX_MISMATCHES:
                    self._drop(row["item_id"])
                stats.errors.append(clip(problem))
                return
            rel = artwork_relpath(digest, ext)  # type: ignore[arg-type]
            final = self.paths.root / rel
            final.parent.mkdir(parents=True, exist_ok=True)
            os.replace(part, final)
        except BadResponse as e:
            part.unlink(missing_ok=True)
            attempts = self._reschedule(row, str(e))
            if attempts >= MAX_MISMATCHES:
                self._drop(row["item_id"])
            stats.errors.append(clip(str(e)))
            return
        finally:
            if part.exists():
                try:
                    part.unlink()
                except OSError:
                    pass
        self._link_art(digest, rel, kind, ref, by_ref=expected is None)
        self._drop(row["item_id"])
        stats.artwork += 1
        stats.library_changed = True
