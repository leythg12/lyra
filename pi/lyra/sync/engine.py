"""Incremental sync engine: cloud change feed -> local SQLite (source=cloud rows only).

``SyncEngine.run_once()``:
1. Pages through ``GET /device/sync/changes?since=<cursor>``. Each page is applied in ONE SQLite
   transaction; the cursor is written in that same transaction, so it only ever advances after
   the page's changes are durable. For a full snapshot the (non-final) intermediate cursor is not
   stored; the final cursor is stored together with the reconcile step.
2. Runs the downloader (audio + artwork) unless told not to.
3. Posts ``POST /device/sync/report`` (with ``corrupt_track_ids``) when something happened.
4. Notifies lyra-core (``/api/internal/library-changed``) when the library changed.

Rows with ``source='local'`` are never read for modification, updated or deleted here.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from ..config import Paths
from ..db import Database
from .client import (BadResponse, CloudClient, CloudError, Forbidden, NetworkError, RateLimited,
                     Unauthorized)
from .common import (ART_EXTS, AUDIO_FORMATS, K, Clock, artwork_relpath, audio_ext, clip, iso,
                     part_path, system_now, valid_entity_id, valid_sha256)
from .downloader import Downloader

log = logging.getLogger("lyra.sync.engine")

MAX_PAGES = 100_000
MAX_REPORT_ERRORS = 20
_ART_VERSION_RE = re.compile(r"[?&]v=([0-9a-f]{4,64})")


@dataclass
class SyncResult:
    started_at: str
    finished_at: str = ""
    result: str = "ok"                 # ok | partial | failed
    full: bool = False
    pages: int = 0
    cursor: int = 0
    tracks_upserted: int = 0
    tracks_deleted: int = 0
    playlists_upserted: int = 0
    playlists_deleted: int = 0
    downloaded: int = 0
    bytes: int = 0
    pending_downloads: int = 0
    changed: bool = False
    errors: list[str] = field(default_factory=list)
    corrupt_track_ids: list[str] = field(default_factory=list)
    auth_error: Optional[CloudError] = None
    network_error: bool = False
    storage_full: bool = False
    # videos (lyra.sync.videos; not part of the cloud sync report body)
    videos_upserted: int = 0
    videos_deleted: int = 0
    videos_downloaded: int = 0
    videos_pending: int = 0

    @property
    def deleted(self) -> int:
        return self.tracks_deleted + self.playlists_deleted

    def as_dict(self) -> dict:
        d = {k: v for k, v in self.__dict__.items() if k != "auth_error"}
        d["auth_error"] = str(self.auth_error) if self.auth_error else None
        d["deleted"] = self.deleted
        return d


class _Page:
    """Mutable per-run context for applying pages."""

    def __init__(self, policy: str, safe: bool):
        self.policy = policy
        self.safe = safe
        self.seen_tracks: set[str] = set()
        self.seen_playlists: set[str] = set()
        self.file_deletes: list[Path] = []
        self.art_gc = False
        self.video_feed = False            # some page carried videos / deleted_video_ids
        self.seen_videos: set[str] = set()


class SyncEngine:
    def __init__(self, db: Database, client: CloudClient, paths: Paths, *,
                 downloader: Optional[Downloader] = None, local_core: Any = None,
                 now: Clock = system_now, page_limit: int = 500, videos: Any = None):
        self.db = db
        self.client = client
        self.paths = paths
        self.now = now
        self.page_limit = max(1, min(500, page_limit))
        self.downloader = downloader or Downloader(db, client, paths, now=now)
        self.local_core = local_core
        self.videos = videos
        if videos is None:
            try:
                from .videos import VideoSync
                self.videos = VideoSync(db, client, paths, now=now,
                                        disk_usage=getattr(self.downloader, "disk_usage", None))
            except Exception:  # noqa: BLE001 - videos must never break music sync
                log.exception("video sync disabled")

    # ---- public ------------------------------------------------------------------------------
    def cursor(self) -> int:
        try:
            return int(self.db.get_state(K.CURSOR, 0) or 0)
        except (TypeError, ValueError):
            return 0

    def policy(self) -> str:
        p = self.db.get_setting("sync.deletion_policy", "keep")
        return p if p in ("keep", "mirror") else "keep"

    def run_once(self, should_stop: Callable[[], bool] = lambda: False, *,
                 download: bool = True,
                 should_yield: Optional[Callable[[], bool]] = None) -> SyncResult:
        res = SyncResult(started_at=iso(self.now()), cursor=self.cursor())
        pulled = False
        try:
            self._pull(res, should_stop)
            pulled = True
        except (Unauthorized, Forbidden) as e:
            res.auth_error = e
            res.errors.append(clip(f"sync not allowed: {e}"))
        except NetworkError as e:
            res.network_error = True
            res.errors.append(clip(f"cloud unreachable: {e}"))
        except RateLimited as e:
            res.errors.append(clip(f"rate limited (retry after {e.retry_after:.0f}s)"))
        except (CloudError, ValueError) as e:
            res.errors.append(clip(f"changes feed failed: {e}"))
        except sqlite3.Error as e:
            res.errors.append(clip(f"database error while applying changes: {e}"))
            log.exception("applying sync page failed")

        if download and res.auth_error is None and not res.network_error and not should_stop():
            stats = self.downloader.run(should_stop, should_yield=should_yield)
            res.downloaded = stats.downloaded + stats.deduped
            res.bytes = stats.bytes
            res.errors.extend(stats.errors)
            res.corrupt_track_ids.extend(stats.corrupt_track_ids)
            res.network_error = res.network_error or stats.network_error
            res.storage_full = stats.storage_full
            if stats.auth_error is not None:
                res.auth_error = stats.auth_error
            if stats.library_changed:
                res.changed = True
            self._download_videos(res, should_stop, should_yield)
        res.pending_downloads = self.downloader.pending_count()
        res.cursor = self.cursor()
        if not pulled:
            res.result = "failed"
        elif res.errors:
            res.result = "partial"
        res.finished_at = iso(self.now())

        if res.auth_error is None and not res.network_error:
            self._post_report(res)
        if res.changed and self.local_core is not None:
            try:
                self.local_core.library_changed()
            except Exception as e:  # noqa: BLE001 - never let the core break sync
                log.info("library-changed notification failed: %s", e)
        self.db.set_state(K.LAST_RESULT, res.result)
        if pulled:
            self.db.set_state(K.LAST_SYNC_AT, res.finished_at)
        self.db.set_state(K.LAST_ERRORS, [clip(e) for e in res.errors[-10:]])
        self._write_log(res)
        log.info("sync %s: cursor=%d pages=%d +%d/-%d tracks, +%d/-%d playlists, %d downloaded, "
                 "%d pending, %d errors", res.result, res.cursor, res.pages, res.tracks_upserted,
                 res.tracks_deleted, res.playlists_upserted, res.playlists_deleted, res.downloaded,
                 res.pending_downloads, len(res.errors))
        return res

    # ---- pulling pages ---------------------------------------------------------------------
    def _pull(self, res: SyncResult, should_stop: Callable[[], bool]) -> None:
        since = self.cursor()
        ctx = _Page(self.policy(), bool(self.db.get_state(K.SAFE_RECONCILE, False)))
        full: Optional[bool] = None
        snapshot_complete = True
        token: Optional[str] = None
        for _ in range(MAX_PAGES):
            if should_stop():
                return
            params: dict[str, Any] = {"since": since, "limit": self.page_limit}
            if token:
                params["cursor"] = token
            page = self.client.get_json("/device/sync/changes", params)
            if not isinstance(page, dict) or not isinstance(page.get("cursor"), int) \
                    or isinstance(page.get("cursor"), bool):
                raise BadResponse("changes page without integer cursor")
            has_more = bool(page.get("has_more"))
            page_full = bool(page.get("full"))
            if full is None:
                full = page_full
                res.full = full
            elif full and not page_full:
                snapshot_complete = False  # server gave no snapshot continuation: never reconcile
            ctx.file_deletes = []
            with self.db.transaction() as c:
                self._apply_page(c, page, ctx, res)
                if not has_more:
                    if full and snapshot_complete:
                        self._reconcile(c, ctx, res)
                    if full and not snapshot_complete:
                        res.errors.append("full snapshot was not paginated consistently; "
                                          "cursor not advanced")
                    else:
                        self._set_state(c, K.CURSOR, page["cursor"])
                        if ctx.safe:
                            self._set_state(c, K.SAFE_RECONCILE, False)
                elif not full:
                    self._set_state(c, K.CURSOR, page["cursor"])
            self._after_commit(ctx)
            res.pages += 1
            if not has_more:
                return
            nxt = page.get("next_cursor")
            new_token = nxt if isinstance(nxt, str) and nxt else None
            if new_token is None and page["cursor"] == since and token is None:
                raise BadResponse("changes feed did not advance (has_more without progress)")
            token = new_token
            if token is None:
                since = page["cursor"]
        raise BadResponse("too many change pages")

    def _download_videos(self, res: SyncResult, should_stop: Callable[[], bool],
                         should_yield: Optional[Callable[[], bool]]) -> None:
        """Videos are fetched only when no music item is due (music first, always)."""
        if self.videos is None or res.auth_error is not None or res.network_error or should_stop():
            return
        try:
            if self.downloader.next_due() is None:
                vs = self.videos.download(should_stop, should_yield)
                res.videos_downloaded = vs.downloaded
                res.errors.extend(vs.errors)
                res.network_error = res.network_error or vs.network_error
                if vs.auth_error is not None:
                    res.auth_error = vs.auth_error
            res.videos_pending = self.videos.pending()
        except sqlite3.Error as e:
            res.errors.append(clip(f"database error in video downloads: {e}"))

    def _apply_page(self, c: sqlite3.Connection, page: dict, ctx: _Page, res: SyncResult) -> None:
        for t in _list(page.get("tracks")):
            if self._upsert_track(c, t, ctx, res):
                res.tracks_upserted += 1
                res.changed = True
        for tid in _list(page.get("deleted_track_ids")):
            if self._delete_track(c, tid, ctx):
                res.tracks_deleted += 1
                res.changed = True
        for p in _list(page.get("playlists")):
            if self._upsert_playlist(c, p, ctx, res):
                res.playlists_upserted += 1
                res.changed = True
        for pid in _list(page.get("deleted_playlist_ids")):
            if self._delete_playlist(c, pid, ctx):
                res.playlists_deleted += 1
                res.changed = True
        if self.videos is not None:
            up, dl = self.videos.apply_page(c, page, ctx, res.errors)
            res.videos_upserted += up
            res.videos_deleted += dl

    def _reconcile(self, c: sqlite3.Connection, ctx: _Page, res: SyncResult) -> None:
        """Full snapshot: every cloud-sourced entity absent from it was deleted in the cloud."""
        for (tid,) in c.execute("SELECT id FROM tracks WHERE source='cloud' AND cloud_deleted=0").fetchall():
            if tid not in ctx.seen_tracks and self._delete_track(c, tid, ctx):
                res.tracks_deleted += 1
                res.changed = True
        for (pid,) in c.execute("SELECT id FROM playlists WHERE source='cloud'").fetchall():
            if pid in ctx.seen_playlists:
                continue
            if ctx.safe:
                # first snapshot after the device was removed/re-claimed: nothing is deleted;
                # playlists of the previous owner become local playlists.
                c.execute("UPDATE playlists SET source='local', updated_at=? WHERE id=?",
                          (iso(self.now()), pid))
                res.changed = True
            elif self._delete_playlist(c, pid, ctx):
                res.playlists_deleted += 1
                res.changed = True
        if self.videos is not None:
            res.videos_deleted += self.videos.reconcile(c, ctx)

    def _after_commit(self, ctx: _Page) -> None:
        for p in ctx.file_deletes:
            try:
                if p.is_file():
                    p.unlink()
                    log.info("deleted file %s", p)
            except OSError as e:
                log.warning("could not delete %s: %s", p, e)
        ctx.file_deletes = []
        if ctx.art_gc:
            ctx.art_gc = False
            self._gc_artwork()

    # ---- tracks ------------------------------------------------------------------------------
    def _upsert_track(self, c: sqlite3.Connection, t: Any, ctx: _Page, res: SyncResult) -> bool:
        if not isinstance(t, dict) or not valid_entity_id(t.get("id")):
            res.errors.append(clip(f"rejected track with invalid id: {_short(t)}"))
            return False
        tid = t["id"]
        sha = t.get("sha256").lower() if isinstance(t.get("sha256"), str) else None
        fmt = t.get("format")
        if not valid_sha256(sha):
            res.errors.append(clip(f"rejected track {tid}: invalid sha256"))
            return False
        if fmt not in AUDIO_FORMATS or audio_ext(fmt, t.get("mime")) is None:
            res.errors.append(clip(f"rejected track {tid}: unsupported format {fmt!r}"))
            return False
        existing = c.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
        if existing is not None and existing["source"] != "cloud":
            log.warning("cloud track id %s collides with a local track; ignored", tid)
            return False
        ctx.seen_tracks.add(tid)
        now = iso(self.now())
        meta = {
            "title": _text(t.get("title"), "Untitled", 500),
            "artist": _text(t.get("artist"), "Unknown Artist", 500),
            "album": _text(t.get("album"), "Unknown Album", 500),
            "album_artist": _opt_text(t.get("album_artist"), 500),
            "track_number": _opt_int(t.get("track_number")),
            "disc_number": _opt_int(t.get("disc_number")),
            "year": _opt_int(t.get("year")),
            "genre": _opt_text(t.get("genre"), 200),
            "duration_ms": _opt_int(t.get("duration_ms")),
            "format": fmt,
            "size_bytes": _opt_int(t.get("size_bytes")),
            "cloud_updated_at": _opt_text(t.get("updated_at"), 40),
        }
        cloud_corrupt = t.get("status") == "corrupt"
        changed = False
        need_download = False
        if existing is None:
            cols = ["id", "source", "sha256", "available", "corrupt", "cloud_deleted", "added_at",
                    "updated_at"] + list(meta)
            vals = [tid, "cloud", sha, 0, 1 if cloud_corrupt else 0, 0, now, now] + list(meta.values())
            c.execute(f"INSERT INTO tracks({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)
            changed = True
            need_download = not cloud_corrupt
        else:
            sha_changed = existing["sha256"] != sha
            meta_changed = any(existing[k] != v for k, v in meta.items()) or bool(existing["cloud_deleted"])
            if sha_changed:
                old_rel = existing["rel_path"]
                c.execute("UPDATE tracks SET sha256=?, available=0, rel_path=NULL, corrupt=0, missing=0 "
                          "WHERE id=?", (sha, tid))
                c.execute("DELETE FROM download_queue WHERE item_id=?", (f"audio:{tid}",))
                self._maybe_delete_file(c, ctx, old_rel, existing["sha256"])
                try:
                    ctx.file_deletes.append(part_path(self.paths.cache, tid))
                except ValueError:
                    pass
                mism = self.db.get_state(K.MISMATCHES, {}) or {}
                if tid in mism:
                    mism.pop(tid)
                    self._set_state(c, K.MISMATCHES, mism)
                need_download = not cloud_corrupt
            if meta_changed or sha_changed:
                sets = ", ".join(f"{k}=?" for k in meta)
                c.execute(f"UPDATE tracks SET {sets}, cloud_deleted=0, updated_at=? WHERE id=?",
                          list(meta.values()) + [now, tid])
                changed = True
            if not sha_changed and not cloud_corrupt:
                if not existing["available"] and not existing["corrupt"]:
                    need_download = True
                elif existing["available"] and (not existing["rel_path"] or
                                                not (self.paths.music / existing["rel_path"]).is_file()):
                    need_download = True   # file vanished (e.g. SD card trouble): fetch again
        if need_download:
            c.execute("INSERT OR IGNORE INTO download_queue(item_id, kind, ref_id, sha256, size_bytes, "
                      "attempts, next_attempt_at, created_at) VALUES (?,?,?,?,?,0,?,?)",
                      (f"audio:{tid}", "audio", tid, sha, meta["size_bytes"], now, now))
        if self._track_artwork(c, tid, t, existing, now):
            changed = True
        return changed

    def _track_artwork(self, c: sqlite3.Connection, tid: str, t: dict, existing: Any, now: str) -> bool:
        cur_sha = existing["artwork_sha256"] if existing is not None else None
        cur_path = existing["artwork_path"] if existing is not None else None
        bogus = t.get("artwork_sha256") is not None and not valid_sha256(
            t["artwork_sha256"].lower() if isinstance(t["artwork_sha256"], str) else None)
        if bogus:
            log.warning("track %s: ignoring invalid artwork_sha256 from server", tid)
        if not t.get("has_artwork") or bogus:
            if cur_sha or cur_path:
                c.execute("UPDATE tracks SET artwork_sha256=NULL, artwork_path=NULL WHERE id=?", (tid,))
                c.execute("DELETE FROM download_queue WHERE item_id=?", (f"art:track:{tid}",))
                return True
            return False
        art_sha = t.get("artwork_sha256")
        art_sha = art_sha.lower() if isinstance(art_sha, str) else None
        if valid_sha256(art_sha):
            if cur_sha == art_sha and cur_path and (self.paths.root / cur_path).is_file():
                return False
            rel = self._existing_art(art_sha)
            c.execute("UPDATE tracks SET artwork_sha256=?, artwork_path=? WHERE id=?", (art_sha, rel, tid))
            if rel is None:
                c.execute("INSERT OR IGNORE INTO download_queue(item_id, kind, ref_id, sha256, size_bytes, "
                          "attempts, next_attempt_at, created_at) VALUES (?,?,?,?,NULL,0,?,?)",
                          (f"art:{art_sha}", "track_art", tid, art_sha, now, now))
            return cur_sha != art_sha or cur_path != rel
        # Cloud did not send the full artwork hash: use the artwork_url version prefix to detect changes.
        m = _ART_VERSION_RE.search(t.get("artwork_url") or "")
        version = m.group(1) if m else None
        stale = cur_path is None or not (self.paths.root / cur_path).is_file() or \
            (version is not None and not (cur_sha or "").startswith(version))
        if stale:
            c.execute("INSERT OR IGNORE INTO download_queue(item_id, kind, ref_id, sha256, size_bytes, "
                      "attempts, next_attempt_at, created_at) VALUES (?,?,?,NULL,NULL,0,?,?)",
                      (f"art:track:{tid}", "track_art", tid, now, now))
        return False

    def _existing_art(self, sha: str) -> Optional[str]:
        for ext in sorted(ART_EXTS):
            rel = artwork_relpath(sha, ext)
            if (self.paths.root / rel).is_file():
                return rel
        return None

    def _maybe_delete_file(self, c: sqlite3.Connection, ctx: _Page, rel: Optional[str],
                           sha: Optional[str]) -> None:
        """Queue a cloud file for deletion if no remaining track row references it."""
        if not rel or not rel.startswith("cloud/"):
            return  # never delete files outside music/cloud (local imports belong to lyra-core)
        n = c.execute("SELECT COUNT(*) FROM tracks WHERE rel_path=? OR (sha256 IS NOT NULL AND sha256=?)",
                      (rel, sha)).fetchone()[0]
        if n:
            return
        p = self.paths.music / rel
        try:
            music = self.paths.music_cloud.resolve()
            if music in p.resolve().parents:
                ctx.file_deletes.append(p)
        except OSError:
            pass

    def _delete_track(self, c: sqlite3.Connection, tid: Any, ctx: _Page) -> bool:
        if not valid_entity_id(tid):
            return False
        row = c.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
        if row is None or row["source"] != "cloud":
            return False
        c.execute("DELETE FROM download_queue WHERE kind IN ('audio','track_art') AND ref_id=?", (tid,))
        try:
            ctx.file_deletes.append(part_path(self.paths.cache, tid))
        except ValueError:
            pass
        policy = "keep" if ctx.safe else ctx.policy
        has_file = bool(row["available"] and row["rel_path"])
        if policy == "keep" and has_file:
            if row["cloud_deleted"]:
                return False
            c.execute("UPDATE tracks SET cloud_deleted=1, updated_at=? WHERE id=?", (iso(self.now()), tid))
            return True
        # mirror (or nothing downloaded yet): remove the row, its file and its cloud-playlist entries
        c.execute("DELETE FROM tracks WHERE id=?", (tid,))
        self._maybe_delete_file(c, ctx, row["rel_path"], row["sha256"])
        for (pid,) in c.execute("SELECT DISTINCT pt.playlist_id FROM playlist_tracks pt JOIN playlists p "
                                "ON p.id=pt.playlist_id WHERE p.source='cloud' AND pt.track_id=?",
                                (tid,)).fetchall():
            ids = [r[0] for r in c.execute("SELECT track_id FROM playlist_tracks WHERE playlist_id=? "
                                           "ORDER BY position", (pid,)).fetchall()]
            self._replace_entries(c, pid, [x for x in ids if x != tid])
        ctx.art_gc = True
        return True

    # ---- playlists -----------------------------------------------------------------------------
    @staticmethod
    def _replace_entries(c: sqlite3.Connection, pid: str, track_ids: list[str]) -> None:
        c.execute("DELETE FROM playlist_tracks WHERE playlist_id=?", (pid,))
        c.executemany("INSERT INTO playlist_tracks(playlist_id, position, track_id) VALUES (?,?,?)",
                      [(pid, i, tid) for i, tid in enumerate(track_ids)])

    def _upsert_playlist(self, c: sqlite3.Connection, p: Any, ctx: _Page, res: SyncResult) -> bool:
        if not isinstance(p, dict) or not valid_entity_id(p.get("id")):
            res.errors.append(clip(f"rejected playlist with invalid id: {_short(p)}"))
            return False
        pid = p["id"]
        existing = c.execute("SELECT * FROM playlists WHERE id=?", (pid,)).fetchone()
        if existing is not None and existing["source"] != "cloud":
            log.warning("cloud playlist id %s collides with a local playlist; ignored", pid)
            return False
        ctx.seen_playlists.add(pid)
        raw_ids = p.get("track_ids") if isinstance(p.get("track_ids"), list) else []
        track_ids = [x for x in raw_ids if valid_entity_id(x)]
        if len(track_ids) != len(raw_ids):
            res.errors.append(clip(f"playlist {pid}: {len(raw_ids) - len(track_ids)} invalid track ids dropped"))
        now = iso(self.now())
        name = _text(p.get("name"), "Playlist", 120)
        desc = _text(p.get("description"), "", 1000)
        created = _text(p.get("created_at"), now, 40)
        updated = _text(p.get("updated_at"), now, 40)
        art_sha = p.get("artwork_sha256").lower() if isinstance(p.get("artwork_sha256"), str) else None
        if not valid_sha256(art_sha):
            art_sha = None
        art_rel = self._existing_art(art_sha) if art_sha else None
        changed = False
        if existing is None:
            c.execute("INSERT INTO playlists(id, source, name, description, artwork_sha256, artwork_path, "
                      "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                      (pid, "cloud", name, desc, art_sha, art_rel, created, updated))
            changed = True
        else:
            if (existing["name"], existing["description"], existing["artwork_sha256"], existing["artwork_path"],
                    existing["created_at"], existing["updated_at"]) != (name, desc, art_sha, art_rel, created, updated):
                c.execute("UPDATE playlists SET name=?, description=?, artwork_sha256=?, artwork_path=?, "
                          "created_at=?, updated_at=? WHERE id=?",
                          (name, desc, art_sha, art_rel, created, updated, pid))
                changed = True
                if existing["artwork_sha256"] and existing["artwork_sha256"] != art_sha:
                    ctx.art_gc = True
        old = [r[0] for r in c.execute("SELECT track_id FROM playlist_tracks WHERE playlist_id=? "
                                       "ORDER BY position", (pid,)).fetchall()]
        if old != track_ids:
            self._replace_entries(c, pid, track_ids)
            changed = True
        if art_sha and art_rel is None:
            c.execute("INSERT OR IGNORE INTO download_queue(item_id, kind, ref_id, sha256, size_bytes, "
                      "attempts, next_attempt_at, created_at) VALUES (?,?,?,?,NULL,0,?,?)",
                      (f"art:{art_sha}", "playlist_art", pid, art_sha, now, now))
        return changed

    def _delete_playlist(self, c: sqlite3.Connection, pid: Any, ctx: _Page) -> bool:
        if not valid_entity_id(pid):
            return False
        row = c.execute("SELECT source, artwork_sha256 FROM playlists WHERE id=?", (pid,)).fetchone()
        if row is None or row["source"] != "cloud":
            return False
        c.execute("DELETE FROM playlist_tracks WHERE playlist_id=?", (pid,))
        c.execute("DELETE FROM playlists WHERE id=?", (pid,))
        c.execute("DELETE FROM download_queue WHERE kind='playlist_art' AND ref_id=?", (pid,))
        if row["artwork_sha256"]:
            ctx.art_gc = True
        return True

    # ---- housekeeping ------------------------------------------------------------------------
    def _gc_artwork(self) -> None:
        """Delete content-addressed artwork files no track or playlist references any more."""
        if not self.paths.artwork.is_dir():
            return
        used = {r[0] for r in self.db.query(
            "SELECT artwork_sha256 FROM tracks WHERE artwork_sha256 IS NOT NULL "
            "UNION SELECT artwork_sha256 FROM playlists WHERE artwork_sha256 IS NOT NULL")}
        used |= {r[0] for r in self.db.query("SELECT sha256 FROM download_queue WHERE sha256 IS NOT NULL")}
        for f in self.paths.artwork.iterdir():
            stem, _, ext = f.name.partition(".")
            if valid_sha256(stem) and ext in ART_EXTS and stem not in used:
                try:
                    f.unlink()
                except OSError:
                    pass

    @staticmethod
    def _set_state(c: sqlite3.Connection, key: str, value: Any) -> None:
        c.execute("INSERT INTO sync_state(key,value) VALUES(?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))

    def _post_report(self, res: SyncResult) -> None:
        pending = [t for t in (self.db.get_state(K.PENDING_CORRUPT, []) or []) if valid_entity_id(t)]
        noteworthy = (res.changed or res.downloaded or res.deleted or res.errors or pending
                      or res.result != "ok")
        if not noteworthy:
            return
        body: dict[str, Any] = {
            "started_at": res.started_at, "finished_at": res.finished_at, "result": res.result,
            "downloaded": res.downloaded, "deleted": res.deleted, "bytes": res.bytes,
            "errors": [clip(e) for e in res.errors[:MAX_REPORT_ERRORS]], "cursor": res.cursor,
        }
        if pending:
            body["corrupt_track_ids"] = pending
        try:
            self.client.post_json("/device/sync/report", body)
        except CloudError as e:
            log.info("sync report not delivered (will retry corrupt ids next time): %s", e)
            return
        if pending:
            left = [t for t in (self.db.get_state(K.PENDING_CORRUPT, []) or []) if t not in pending]
            self.db.set_state(K.PENDING_CORRUPT, left)

    def _write_log(self, res: SyncResult) -> None:
        """logs/sync-report.json (latest) + logs/sync-history.jsonl (rotated at 256 KiB)."""
        try:
            self.paths.logs.mkdir(parents=True, exist_ok=True)
            data = json.dumps(res.as_dict(), indent=2)
            fd, tmp = tempfile.mkstemp(dir=str(self.paths.logs), prefix=".sync-")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(data)
            os.replace(tmp, self.paths.logs / "sync-report.json")
            hist = self.paths.logs / "sync-history.jsonl"
            if hist.exists() and hist.stat().st_size > 256 * 1024:
                os.replace(hist, self.paths.logs / "sync-history.jsonl.1")
            with open(hist, "a", encoding="utf-8") as f:
                f.write(json.dumps(res.as_dict(), separators=(",", ":")) + "\n")
        except OSError as e:
            log.warning("could not write sync report: %s", e)


# ---- small sanitizers ----------------------------------------------------------------------
def _list(v: Any) -> list:
    return v if isinstance(v, list) else []


def _text(v: Any, default: str, n: int) -> str:
    if not isinstance(v, str) or not v.strip():
        return default
    return v[:n]


def _opt_text(v: Any, n: int) -> Optional[str]:
    return v[:n] if isinstance(v, str) and v != "" else None


def _opt_int(v: Any) -> Optional[int]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return int(v)


def _short(v: Any) -> str:
    try:
        return json.dumps(v)[:120]
    except (TypeError, ValueError):
        return repr(v)[:120]
