"""LYRA Player library: queries, play-context resolution, file verification, local folder scan,
m3u8 export, favorites and history.

Path safety: every path that comes from the database or from API input goes through
:meth:`Library.safe_music_path` / :meth:`Library.safe_root_path`, which reject absolute paths,
drive letters, backslashes, ``.``/``..`` segments and NUL bytes and finally check that the resolved
path is inside the expected directory (so symlinks cannot escape either).
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import secrets
import wave
from pathlib import Path
from typing import Any, Iterable

from ..config import Paths
from ..db import Database, utc_now
from . import artwork as _artwork

log = logging.getLogger("lyra.player.library")

try:  # optional, apt: python3-mutagen
    import mutagen  # type: ignore
    HAVE_MUTAGEN = True
except Exception:  # pragma: no cover - depends on environment
    mutagen = None  # type: ignore
    HAVE_MUTAGEN = False

AUDIO_EXTS = {".mp3": "mp3", ".flac": "flac", ".wav": "wav", ".m4a": "aac", ".aac": "aac",
              ".ogg": "ogg", ".oga": "ogg", ".opus": "ogg"}
MIME = {"mp3": "audio/mpeg", "flac": "audio/flac", "wav": "audio/wav", "aac": "audio/mp4",
        "ogg": "audio/ogg"}
IMAGE_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
SORTS = {
    "title": "t.title COLLATE NOCASE",
    "artist": "t.artist COLLATE NOCASE",
    "album": "t.album COLLATE NOCASE",
    "created_at": "t.added_at",
    "added_at": "t.added_at",
    "duration": "t.duration_ms",
    "year": "t.year",
    "size": "t.size_bytes",
}
TRACK_ORDER = ("COALESCE(t.disc_number, 1), COALESCE(t.track_number, 2147483647), "
               "t.title COLLATE NOCASE, t.id")
MAX_PLAYLIST_TRACKS = 5000


class LibraryError(Exception):
    code = "bad_request"
    status = 400


class NotFound(LibraryError):
    code = "not_found"
    status = 404


class ValidationFailed(LibraryError, ValueError):
    code = "validation_failed"
    status = 422


class Forbidden(LibraryError):
    code = "forbidden"
    status = 403


def _bool(v: Any) -> bool:
    return bool(v)


def _one_line(s: str) -> str:
    """Collapse CR/LF and other line breaks so a (cloud-supplied) name cannot inject m3u8 lines."""
    return re.sub(r"[\r\n\x0b\x0c\x85  ]+", " ", s)


def _new_local_playlist_id() -> str:
    return "lpl_" + base64.b32encode(secrets.token_bytes(15)).decode("ascii").lower().rstrip("=")[:20]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _clean_tag(v: Any, limit: int = 300) -> str | None:
    if v is None:
        return None
    if isinstance(v, (list, tuple)):
        v = v[0] if v else None
        if v is None:
            return None
    s = str(v).replace("\x00", "").strip()
    return s[:limit] or None


def _int_prefix(v: Any) -> int | None:
    s = _clean_tag(v)
    if not s:
        return None
    m = re.match(r"\d+", s)
    return int(m.group(0)) if m else None


def read_tags(path: Path) -> dict[str, Any]:
    """Tags for a local file. Uses mutagen when installed; otherwise parses the filename
    ("Artist - Title.ext", optional leading "NN " track number) and reads WAV duration."""
    tags: dict[str, Any] = {}
    stem = path.stem
    m = re.match(r"^\s*(\d{1,3})[\s.\-_]+(.*)$", stem)
    if m:
        tags["track_number"] = int(m.group(1))
        stem = m.group(2)
    if " - " in stem:
        artist, title = stem.split(" - ", 1)
        tags["artist"], tags["title"] = artist.strip() or None, title.strip() or None
    else:
        tags["title"] = stem.strip() or path.name
    if path.parent.name and path.parent.name.lower() != "local":
        tags.setdefault("album", path.parent.name)
    if path.suffix.lower() == ".wav":
        try:
            with wave.open(str(path), "rb") as w:
                if w.getframerate():
                    tags["duration_ms"] = int(w.getnframes() * 1000 / w.getframerate())
        except (wave.Error, EOFError, OSError):
            pass
    if HAVE_MUTAGEN:
        try:
            f = mutagen.File(str(path), easy=True)  # type: ignore[union-attr]
            if f is not None:
                if getattr(f, "info", None) is not None and getattr(f.info, "length", None):
                    tags["duration_ms"] = int(f.info.length * 1000)
                t = f.tags or {}
                for src, dst in (("title", "title"), ("artist", "artist"), ("album", "album"),
                                 ("albumartist", "album_artist"), ("genre", "genre")):
                    val = _clean_tag(t.get(src)) if hasattr(t, "get") else None
                    if val:
                        tags[dst] = val
                if hasattr(t, "get"):
                    for src, dst in (("tracknumber", "track_number"), ("discnumber", "disc_number"),
                                     ("date", "year")):
                        n = _int_prefix(t.get(src))
                        if n is not None:
                            tags[dst] = n
        except Exception as e:  # noqa: BLE001 - mutagen raises many types on bad files
            log.debug("mutagen failed on %s: %s", path.name, e)
    return tags


class Library:
    def __init__(self, db: Database, paths: Paths):
        self.db = db
        self.paths = paths
        self._art_tried: set[str] = set()  # local rel paths whose embedded artwork was looked at

    # ---- path safety ---------------------------------------------------------------------
    @staticmethod
    def _check_rel(rel: Any) -> list[str]:
        if not isinstance(rel, str) or not rel or len(rel) > 1024:
            raise ValidationFailed("invalid path")
        if "\\" in rel or "\x00" in rel or rel.startswith("/") or (os.name == "nt" and ":" in rel):
            raise ValidationFailed("invalid path")
        parts = rel.split("/")
        if any(p in ("", ".", "..") for p in parts):
            raise ValidationFailed("invalid path")
        return parts

    def _inside(self, base: Path, rel: str) -> Path:
        parts = self._check_rel(rel)
        base_r = base.resolve()
        p = base_r.joinpath(*parts).resolve()
        if p != base_r and base_r not in p.parents:
            raise ValidationFailed("path escapes its root")
        return p

    def safe_music_path(self, rel_path: Any) -> Path:
        """Absolute path for an MPD URI / ``tracks.rel_path`` (must stay inside music/)."""
        return self._inside(self.paths.music, rel_path)

    def safe_root_path(self, rel_path: Any, subdir: Path) -> Path:
        """Absolute path for a path relative to LYRA_ROOT that must live inside ``subdir``."""
        p = self._inside(self.paths.root, rel_path)
        sub = subdir.resolve()
        if sub not in p.parents:
            raise ValidationFailed("path escapes its root")
        return p

    # ---- row conversion ------------------------------------------------------------------
    def favorite_ids(self) -> set[str]:
        return {r["track_id"] for r in self.db.query("SELECT track_id FROM favorites")}

    def track_dict(self, row: Any, favorites: set[str] | None = None) -> dict:
        r = dict(row)
        fmt = r.get("format")
        fav = r.get("favorite")
        if fav is None:
            fav = r["id"] in (favorites if favorites is not None else self.favorite_ids())
        return {
            "id": r["id"], "title": r["title"], "artist": r["artist"], "album": r["album"],
            "album_artist": r.get("album_artist"), "track_number": r.get("track_number"),
            "disc_number": r.get("disc_number"), "year": r.get("year"), "genre": r.get("genre"),
            "duration_ms": r.get("duration_ms"), "format": fmt, "mime": MIME.get(fmt or "", None),
            "size_bytes": r.get("size_bytes"), "sha256": r.get("sha256"),
            "has_artwork": bool(r.get("artwork_path")),
            "status": "corrupt" if r.get("corrupt") else "ready",
            "created_at": r.get("added_at"), "updated_at": r.get("updated_at"),
            "source": r["source"], "available": _bool(r.get("available")), "missing": _bool(r.get("missing")),
            "corrupt": _bool(r.get("corrupt")), "cloud_deleted": _bool(r.get("cloud_deleted")),
            "favorite": bool(fav),
        }

    _SELECT = ("SELECT t.*, (SELECT 1 FROM favorites f WHERE f.track_id = t.id) AS favorite "
               "FROM tracks t")

    def get_track(self, track_id: str) -> dict | None:
        if not isinstance(track_id, str) or not ID_RE.match(track_id):
            return None
        row = self.db.one(self._SELECT + " WHERE t.id=?", (track_id,))
        return self.track_dict(row) if row else None

    def get_tracks(self, ids: Iterable[str]) -> dict[str, dict]:
        ids = list(dict.fromkeys(ids))
        out: dict[str, dict] = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            q = self._SELECT + " WHERE t.id IN (%s)" % ",".join("?" * len(chunk))
            for row in self.db.query(q, chunk):
                out[row["id"]] = self.track_dict(row)
        return out

    def rel_paths(self, ids: Iterable[str]) -> dict[str, str]:
        ids = list(dict.fromkeys(ids))
        out: dict[str, str] = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            for row in self.db.query("SELECT id, rel_path FROM tracks WHERE available=1 AND rel_path IS NOT NULL "
                                     "AND id IN (%s)" % ",".join("?" * len(chunk)), chunk):
                out[row["id"]] = row["rel_path"]
        return out

    def available_ids(self, ids: Iterable[str]) -> set[str]:
        return set(self.rel_paths(ids))

    # ---- queries -------------------------------------------------------------------------
    def tracks(self, q: str | None = None, artist: str | None = None, album: str | None = None,
               sort: str | None = None, order: str | None = None, limit: int = 100, offset: int = 0,
               include_unavailable: bool = False) -> tuple[list[dict], int]:
        where, params = [], []
        if not include_unavailable:
            where.append("t.available=1")
        if q:
            like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where.append("(t.title LIKE ? ESCAPE '\\' OR t.artist LIKE ? ESCAPE '\\' OR t.album LIKE ? ESCAPE '\\')")
            params += [like, like, like]
        if artist:
            where.append("(t.artist = ? OR t.album_artist = ?)")
            params += [artist, artist]
        if album:
            where.append("t.album = ?")
            params.append(album)
        if sort is not None and sort not in SORTS:
            raise ValidationFailed(f"sort must be one of {sorted(SORTS)}")
        if order is not None and order not in ("asc", "desc"):
            raise ValidationFailed("order must be asc or desc")
        direction = "DESC" if order == "desc" else "ASC"
        if sort:
            order_by = f"{SORTS[sort]} {direction}, t.id"
        elif album:
            order_by = TRACK_ORDER
        else:
            order_by = f"t.artist COLLATE NOCASE {direction}, t.album COLLATE NOCASE, {TRACK_ORDER}"
        wsql = (" WHERE " + " AND ".join(where)) if where else ""
        total = self.db.one("SELECT COUNT(*) AS n FROM tracks t" + wsql, params)["n"]
        rows = self.db.query(self._SELECT + wsql + f" ORDER BY {order_by} LIMIT ? OFFSET ?",
                             params + [int(limit), int(offset)])
        return [self.track_dict(r) for r in rows], int(total)

    def artists(self) -> list[dict]:
        return self.artists_page()[0]

    def albums(self, artist: str | None = None) -> list[dict]:
        return self.albums_page(artist)[0]

    @staticmethod
    def _prefix_clause(expr: str, prefix: str | None) -> tuple[str, list]:
        """``prefix``: a letter/digit string (case-insensitive) or ``#`` = not starting with A–Z."""
        if not prefix:
            return "", []
        if prefix == "#":
            return f" AND NOT (upper(substr({expr},1,1)) BETWEEN 'A' AND 'Z')", []
        esc = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f" AND {expr} LIKE ? ESCAPE '\\'", [esc + "%"]

    def artists_page(self, limit: int | None = None, offset: int = 0,
                     prefix: str | None = None) -> tuple[list[dict], int]:
        """Artists ordered by name; ``limit=None`` = all. Returns ``(items, total)``."""
        expr = "COALESCE(NULLIF(album_artist,''), artist)"
        extra, params = self._prefix_clause(expr, prefix)
        base = f"FROM tracks WHERE available=1{extra} GROUP BY a"
        total = self.db.one(f"SELECT COUNT(*) AS n FROM (SELECT {expr} AS a {base})", params)["n"]
        page = "" if limit is None else " LIMIT ? OFFSET ?"
        rows = self.db.query(f"SELECT {expr} AS a, COUNT(*) AS n {base} ORDER BY a COLLATE NOCASE{page}",
                             params + ([limit, offset] if limit is not None else []))
        return [{"artist": r["a"], "track_count": r["n"]} for r in rows], int(total)

    def albums_page(self, artist: str | None = None, limit: int | None = None, offset: int = 0,
                    prefix: str | None = None) -> tuple[list[dict], int]:
        params: list = []
        where = "WHERE available=1"
        if artist:
            where += " AND (artist=? OR album_artist=?)"
            params = [artist, artist]
        extra, pparams = self._prefix_clause("album", prefix)
        where += extra
        params += pparams
        total = self.db.one(f"SELECT COUNT(DISTINCT album) AS n FROM tracks {where}", params)["n"]
        page = "" if limit is None else " LIMIT ? OFFSET ?"
        rows = self.db.query(
            "SELECT album, COALESCE(NULLIF(MAX(album_artist),''), MIN(artist)) AS a, COUNT(*) AS n, "
            "MIN(id) AS any_id, MAX(CASE WHEN artwork_path IS NOT NULL THEN id END) AS art_id "
            f"FROM tracks {where} GROUP BY album ORDER BY album COLLATE NOCASE{page}",
            params + ([limit, offset] if limit is not None else []))
        return [{"album": r["album"], "artist": r["a"], "track_count": r["n"],
                 "artwork_track_id": r["art_id"]} for r in rows], int(total)

    # ---- playlists -----------------------------------------------------------------------
    def playlists(self) -> list[dict]:
        rows = self.db.query(
            "SELECT p.*, (SELECT COUNT(*) FROM playlist_tracks pt WHERE pt.playlist_id=p.id) AS n, "
            "(SELECT COUNT(*) FROM playlist_tracks pt JOIN tracks t ON t.id=pt.track_id "
            " WHERE pt.playlist_id=p.id AND t.available=1) AS a "
            "FROM playlists p ORDER BY p.name COLLATE NOCASE, p.id")
        return [{"id": r["id"], "name": r["name"], "description": r["description"],
                 "source": r["source"], "track_count": r["n"], "available_count": r["a"],
                 "has_artwork": bool(r["artwork_path"]), "created_at": r["created_at"],
                 "updated_at": r["updated_at"]} for r in rows]

    def playlist_track_ids(self, playlist_id: str) -> list[str]:
        return [r["track_id"] for r in self.db.query(
            "SELECT track_id FROM playlist_tracks WHERE playlist_id=? ORDER BY position", (playlist_id,))]

    def playlist(self, playlist_id: str) -> dict:
        if not isinstance(playlist_id, str) or not ID_RE.match(playlist_id):
            raise NotFound("playlist not found")
        p = self.db.one("SELECT * FROM playlists WHERE id=?", (playlist_id,))
        if p is None:
            raise NotFound("playlist not found")
        ids = self.playlist_track_ids(playlist_id)
        known = self.get_tracks(ids)
        tracks = []
        for tid in ids:
            t = known.get(tid)
            if t is None:  # referenced but not (yet) known locally
                t = {"id": tid, "title": "Unavailable track", "artist": "", "album": "",
                     "available": False, "missing": False, "corrupt": False, "source": p["source"],
                     "favorite": False, "duration_ms": None, "has_artwork": False}
            tracks.append(t)
        return {"id": p["id"], "name": p["name"], "description": p["description"], "source": p["source"],
                "has_artwork": bool(p["artwork_path"]), "created_at": p["created_at"],
                "updated_at": p["updated_at"], "track_count": len(ids),
                "available_count": sum(1 for t in tracks if t.get("available")),
                "duration_ms": sum((t.get("duration_ms") or 0) for t in tracks if t.get("available")),
                "track_ids": ids, "tracks": tracks}

    def create_playlist(self, name: Any, track_ids: Any, description: Any = "") -> dict:
        if not isinstance(name, str) or not name.strip() or len(name) > 120:
            raise ValidationFailed("name must be 1-120 characters")
        if not isinstance(description, str) or len(description) > 1000:
            raise ValidationFailed("description must be at most 1000 characters")
        if not isinstance(track_ids, list) or len(track_ids) > MAX_PLAYLIST_TRACKS:
            raise ValidationFailed(f"track_ids must be a list of at most {MAX_PLAYLIST_TRACKS} ids")
        if not all(isinstance(t, str) and ID_RE.match(t) for t in track_ids):
            raise ValidationFailed("track_ids must be track id strings")
        known = set(self.get_tracks(track_ids))
        unknown = [t for t in track_ids if t not in known]
        if unknown:
            raise ValidationFailed(f"unknown track ids: {', '.join(unknown[:5])}")
        pid = _new_local_playlist_id()
        now = utc_now()
        with self.db.transaction() as c:
            c.execute("INSERT INTO playlists(id,source,name,description,created_at,updated_at) "
                      "VALUES(?,?,?,?,?,?)", (pid, "local", name.strip(), description, now, now))
            c.executemany("INSERT INTO playlist_tracks(playlist_id,position,track_id) VALUES(?,?,?)",
                          [(pid, i, t) for i, t in enumerate(track_ids)])
        self.export_playlists()
        return self.playlist(pid)

    def delete_playlist(self, playlist_id: str) -> None:
        if not isinstance(playlist_id, str) or not ID_RE.match(playlist_id):
            raise NotFound("playlist not found")
        p = self.db.one("SELECT source FROM playlists WHERE id=?", (playlist_id,))
        if p is None:
            raise NotFound("playlist not found")
        if p["source"] != "local":
            raise Forbidden("cloud playlists are managed in LYRA Web")
        with self.db.transaction() as c:
            c.execute("DELETE FROM playlist_tracks WHERE playlist_id=?", (playlist_id,))
            c.execute("DELETE FROM playlists WHERE id=?", (playlist_id,))
        self.export_playlists()

    # ---- context resolution --------------------------------------------------------------
    def resolve_context(self, context: Any) -> list[str]:
        """Ordered list of *playable* track ids for a play context.

        ``playlist:<id>`` keeps the exact stored order (duplicates included) and skips
        unavailable entries; ``album:<name>`` is ordered disc/track/title; ``artist:<name>`` by
        album then disc/track/title; ``library`` by artist/album/disc/track; ``favorites`` by the
        time they were favorited.
        """
        return [t for _, t in self.resolve_context_positions(context)[0]]

    def resolve_context_positions(self, context: Any) -> tuple[list[tuple[int, str]], int]:
        """Like :meth:`resolve_context` but returns ``([(position_in_full_order, track_id)], total)``
        where ``total`` counts unavailable playlist entries too."""
        if not isinstance(context, str) or len(context) > 600:
            raise ValidationFailed("invalid context")
        kind, _, arg = context.partition(":")
        if kind == "playlist":
            if not ID_RE.match(arg):
                raise ValidationFailed("invalid playlist id")
            if self.db.one("SELECT 1 FROM playlists WHERE id=?", (arg,)) is None:
                raise NotFound("playlist not found")
            ids = self.playlist_track_ids(arg)
            ok = self.available_ids(ids)
            return [(i, t) for i, t in enumerate(ids) if t in ok], len(ids)
        if kind == "album" and arg:
            rows = self.db.query("SELECT t.id FROM tracks t WHERE t.available=1 AND t.album=? "
                                 f"ORDER BY {TRACK_ORDER}", (arg,))
        elif kind == "artist" and arg:
            rows = self.db.query("SELECT t.id FROM tracks t WHERE t.available=1 AND (t.artist=? OR t.album_artist=?) "
                                 f"ORDER BY t.album COLLATE NOCASE, {TRACK_ORDER}", (arg, arg))
        elif context == "library":
            rows = self.db.query("SELECT t.id FROM tracks t WHERE t.available=1 ORDER BY "
                                 f"t.artist COLLATE NOCASE, t.album COLLATE NOCASE, {TRACK_ORDER}")
        elif context == "favorites":
            rows = self.db.query("SELECT t.id FROM favorites f JOIN tracks t ON t.id=f.track_id "
                                 "WHERE t.available=1 ORDER BY f.added_at, f.rowid")
        else:
            raise ValidationFailed("context must be playlist:<id>, album:<name>, artist:<name>, library or favorites")
        ids = [r["id"] for r in rows]
        return list(enumerate(ids)), len(ids)

    # ---- verification --------------------------------------------------------------------
    def verify(self) -> dict[str, int]:
        """Startup check: every track with a file must exist (and match its recorded size).

        * file absent → ``missing=1, available=0``
        * file back again with the right size → ``missing=0``, ``available=1`` (unless corrupt)
        * size differs (cloud track) → ``corrupt=1, available=0`` (lyra-sync re-downloads)
        Local tracks whose size changed are left to :meth:`scan_local` (re-tagged there).
        """
        stats = {"checked": 0, "missing": 0, "restored": 0, "corrupt": 0}
        rows = self.db.query("SELECT id, source, rel_path, size_bytes, available, missing, corrupt "
                             "FROM tracks WHERE rel_path IS NOT NULL")
        now = utc_now()
        updates: list[tuple] = []
        for r in rows:
            stats["checked"] += 1
            try:
                p = self.safe_music_path(r["rel_path"])
                st = p.stat() if p.is_file() else None
            except (ValidationFailed, OSError):
                log.warning("track %s has an unsafe or unreadable path; marking missing", r["id"])
                st = None
            if st is None:
                if not r["missing"] or r["available"]:
                    updates.append((0, 1, r["corrupt"], now, r["id"]))
                    stats["missing"] += 1
                continue
            size_ok = r["size_bytes"] is None or int(r["size_bytes"]) == st.st_size
            if not size_ok and r["source"] == "cloud":
                if not r["corrupt"] or r["available"]:
                    updates.append((0, 0, 1, now, r["id"]))
                    stats["corrupt"] += 1
                continue
            if not size_ok:
                continue  # local file changed: scan_local re-reads it
            want_avail = 0 if r["corrupt"] else 1
            if r["missing"] or r["available"] != want_avail:
                updates.append((want_avail, 0, r["corrupt"], now, r["id"]))
                if r["missing"]:
                    stats["restored"] += 1
        if updates:
            with self.db.transaction() as c:
                c.executemany("UPDATE tracks SET available=?, missing=?, corrupt=?, updated_at=? WHERE id=?",
                              updates)
        if stats["missing"] or stats["restored"] or stats["corrupt"]:
            log.info("library verify: %s", stats)
        return stats

    def mark_corrupt(self, track_id: str) -> None:
        self.db.execute("UPDATE tracks SET corrupt=1, available=0, updated_at=? WHERE id=?",
                        (utc_now(), track_id))

    def mark_missing(self, track_id: str) -> None:
        self.db.execute("UPDATE tracks SET missing=1, available=0, updated_at=? WHERE id=?",
                        (utc_now(), track_id))

    def track_id_for_uri(self, uri: str) -> str | None:
        row = self.db.one("SELECT id FROM tracks WHERE rel_path=?", (uri,))
        return row["id"] if row else None

    # ---- local folder scan ---------------------------------------------------------------
    def scan_local(self) -> dict[str, int]:
        """Scan ``music/local/`` for audio files. New files get id ``loc_<sha256[:20]>``; changed
        files are re-hashed and re-tagged; local tracks whose file disappeared are removed."""
        root = self.paths.music_local
        root.mkdir(parents=True, exist_ok=True)
        root_r = root.resolve()
        existing = {r["rel_path"]: dict(r) for r in self.db.query(
            "SELECT id, rel_path, size_bytes, sha256, artwork_sha256, artwork_path FROM tracks "
            "WHERE source='local'")}
        seen: set[str] = set()
        added = removed = updated = 0
        now = utc_now()
        for dirpath, dirnames, filenames in os.walk(root_r, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for fn in sorted(filenames):
                if fn.startswith("."):
                    continue
                ext = os.path.splitext(fn)[1].lower()
                if ext not in AUDIO_EXTS:
                    continue
                full = Path(dirpath) / fn
                try:
                    if full.is_symlink():
                        continue
                    rel = "local/" + full.relative_to(root_r).as_posix()
                    self.safe_music_path(rel)
                    size = full.stat().st_size
                except (ValueError, OSError):
                    continue
                seen.add(rel)
                old = existing.get(rel)
                if old and old["size_bytes"] == size and old["sha256"]:
                    # unchanged file: backfill embedded artwork once per process (older scans
                    # did not extract it, or the artwork file was removed)
                    if (not old["artwork_sha256"] or self._art(old["artwork_path"]) is None)                             and rel not in self._art_tried:
                        art_sha, art_rel = self._local_artwork(full, rel)
                        if art_sha:
                            self.db.execute("UPDATE tracks SET artwork_sha256=?, artwork_path=?, updated_at=? "
                                            "WHERE id=? AND source='local'", (art_sha, art_rel, now, old["id"]))
                            updated += 1
                    continue
                try:
                    sha = sha256_file(full)
                except OSError as e:
                    log.warning("cannot read %s: %s", rel, e)
                    continue
                tags = read_tags(full)
                fields = {
                    "title": tags.get("title") or full.stem, "artist": tags.get("artist") or "Unknown Artist",
                    "album": tags.get("album") or "Unknown Album", "album_artist": tags.get("album_artist"),
                    "track_number": tags.get("track_number"), "disc_number": tags.get("disc_number"),
                    "year": tags.get("year"), "genre": tags.get("genre"), "duration_ms": tags.get("duration_ms"),
                }
                art_sha, art_rel = self._local_artwork(full, rel)
                if old:
                    self.db.execute(
                        "UPDATE tracks SET sha256=?, size_bytes=?, format=?, title=?, artist=?, album=?, "
                        "album_artist=?, track_number=?, disc_number=?, year=?, genre=?, duration_ms=?, "
                        "artwork_sha256=?, artwork_path=?, "
                        "available=1, missing=0, corrupt=0, updated_at=? WHERE id=?",
                        (sha, size, AUDIO_EXTS[ext], *fields.values(), art_sha, art_rel, now, old["id"]))
                    updated += 1
                    continue
                tid = "loc_" + sha[:20]
                dup = self.db.one("SELECT id, rel_path, available FROM tracks WHERE id=?", (tid,))
                if dup is not None:
                    # Same content already known under another path. Adopt this path if the old
                    # one is gone, otherwise ignore the duplicate copy.
                    if not dup["available"]:
                        self.db.execute("UPDATE tracks SET rel_path=?, size_bytes=?, available=1, missing=0, "
                                        "corrupt=0, artwork_sha256=COALESCE(?, artwork_sha256), "
                                        "artwork_path=COALESCE(?, artwork_path), updated_at=? WHERE id=?",
                                        (rel, size, art_sha, art_rel, now, tid))
                        existing.pop(dup["rel_path"], None)
                        updated += 1
                    continue
                self.db.execute(
                    "INSERT INTO tracks(id,source,sha256,rel_path,size_bytes,format,title,artist,album,"
                    "album_artist,track_number,disc_number,year,genre,duration_ms,artwork_sha256,artwork_path,"
                    "available,missing,corrupt,added_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,0,0,?,?)",
                    (tid, "local", sha, rel, size, AUDIO_EXTS[ext], *fields.values(), art_sha, art_rel, now, now))
                added += 1
        for rel, old in existing.items():
            if rel not in seen and old["rel_path"] is not None:
                p = None
                try:
                    p = self.safe_music_path(rel)
                except ValidationFailed:
                    pass
                if p is None or not p.is_file():
                    self.db.execute("DELETE FROM tracks WHERE id=? AND source='local'", (old["id"],))
                    removed += 1
        if added or removed or updated:
            log.info("local scan: added=%d updated=%d removed=%d", added, updated, removed)
            self.export_playlists()
        return {"added": added, "removed": removed, "updated": updated}

    def _local_artwork(self, full: Path, rel: str) -> tuple[str | None, str | None]:
        """Extract embedded cover art of a local file into ``artwork/<sha256>.<ext>``."""
        self._art_tried.add(rel)
        try:
            data = _artwork.extract_artwork(full, use_mutagen=HAVE_MUTAGEN)
            if not data:
                return None, None
            return _artwork.store_artwork(self.paths.artwork, data)
        except (OSError, ValueError) as e:
            log.warning("cannot store artwork of %s: %s", rel, e)
            return None, None

    # ---- m3u8 export ---------------------------------------------------------------------
    @staticmethod
    def _safe_filename(name: str) -> str:
        s = re.sub(r"[^\w\- ]+", "_", name, flags=re.UNICODE).strip(" ._")
        return (s or "playlist")[:60]

    def export_playlists(self) -> int:
        """(Re)write ``playlists/<name>--<id>.m3u8`` for every playlist; only files whose content
        changed are written. Exports of playlists that no longer exist are moved to
        ``playlists/deleted/`` when setting ``sync.deletion_policy`` is ``keep`` (default) and
        deleted when it is ``mirror`` (ARCHITECTURE §6, CR-SYNC-4)."""
        out_dir = self.paths.playlists
        out_dir.mkdir(parents=True, exist_ok=True)
        wanted: dict[str, str] = {}
        for p in self.db.query("SELECT id, name FROM playlists"):
            rows = self.db.query(
                "SELECT pt.track_id, t.rel_path, t.title, t.artist, t.duration_ms, t.available "
                "FROM playlist_tracks pt LEFT JOIN tracks t ON t.id=pt.track_id "
                "WHERE pt.playlist_id=? ORDER BY pt.position", (p["id"],))
            lines = ["#EXTM3U", _one_line(f"#PLAYLIST:{p['name']}")]
            for r in rows:
                if r["rel_path"] is None:
                    lines.append(f"# not downloaded: {r['track_id']}")
                    continue
                secs = -1 if r["duration_ms"] is None else int(round(r["duration_ms"] / 1000))
                label = _one_line(f"{r['artist']} - {r['title']}")
                lines.append(f"#EXTINF:{secs},{label}")
                lines.append("../music/" + r["rel_path"])
            fname = f"{self._safe_filename(p['name'])}--{p['id']}.m3u8"
            wanted[fname] = "\n".join(lines) + "\n"
        written = 0
        for fname, content in wanted.items():
            path = out_dir / fname
            try:
                if path.is_file() and path.read_text(encoding="utf-8") == content:
                    continue
                tmp = path.with_name(path.name + ".tmp")
                tmp.write_text(content, encoding="utf-8")
                os.replace(tmp, path)
                written += 1
            except OSError as e:
                log.warning("cannot write %s: %s", fname, e)
        policy = self.db.get_setting("sync.deletion_policy") or "keep"
        for f in out_dir.glob("*--*.m3u8"):
            if f.name in wanted:
                continue
            try:
                if policy != "mirror":  # CR-SYNC-4: keep a copy of every vanished playlist
                    (out_dir / "deleted").mkdir(exist_ok=True)
                    os.replace(f, out_dir / "deleted" / f.name)
                else:
                    f.unlink()
            except OSError as e:
                log.warning("cannot remove stale export %s: %s", f.name, e)
        return written

    # ---- artwork -------------------------------------------------------------------------
    def _art(self, rel: str | None) -> Path | None:
        if not rel:
            return None
        try:
            p = self.safe_root_path(rel, self.paths.artwork)
        except ValidationFailed:
            log.warning("ignoring unsafe artwork path %r", rel)
            return None
        if p.suffix.lower() not in IMAGE_MIME or not p.is_file():
            return None
        return p

    def artwork_file(self, track_id: str) -> Path | None:
        if not isinstance(track_id, str) or not ID_RE.match(track_id):
            return None
        row = self.db.one("SELECT artwork_path FROM tracks WHERE id=?", (track_id,))
        return self._art(row["artwork_path"]) if row else None

    def playlist_artwork_file(self, playlist_id: str) -> Path | None:
        if not isinstance(playlist_id, str) or not ID_RE.match(playlist_id):
            return None
        row = self.db.one("SELECT artwork_path FROM playlists WHERE id=?", (playlist_id,))
        return self._art(row["artwork_path"]) if row else None

    # ---- favorites & history -------------------------------------------------------------
    def add_favorite(self, track_id: str) -> None:
        if self.get_track(track_id) is None:
            raise NotFound("track not found")
        self.db.execute("INSERT OR IGNORE INTO favorites(track_id, added_at) VALUES(?,?)", (track_id, utc_now()))

    def remove_favorite(self, track_id: str) -> None:
        if not isinstance(track_id, str) or not ID_RE.match(track_id):
            raise NotFound("track not found")
        self.db.execute("DELETE FROM favorites WHERE track_id=?", (track_id,))

    def favorites(self) -> list[dict]:
        rows = self.db.query("SELECT t.*, 1 AS favorite FROM favorites f JOIN tracks t ON t.id=f.track_id "
                             "ORDER BY f.added_at, f.rowid")
        return [self.track_dict(r) for r in rows]

    def record_play(self, track_id: str, duration_played_ms: int, context: str | None,
                    played_at: str | None = None) -> int:
        cur = self.db.execute("INSERT INTO play_history(track_id, played_at, duration_played_ms, context) "
                              "VALUES(?,?,?,?)", (track_id, played_at or utc_now(), int(duration_played_ms), context))
        return int(cur.lastrowid)

    def update_play(self, history_id: int, duration_played_ms: int) -> None:
        self.db.execute("UPDATE play_history SET duration_played_ms=? WHERE id=?",
                        (int(duration_played_ms), history_id))

    def history(self, limit: int = 50) -> list[dict]:
        rows = self.db.query("SELECT id, track_id, played_at, duration_played_ms, context FROM play_history "
                             "ORDER BY played_at DESC, id DESC LIMIT ?", (int(limit),))
        tracks = self.get_tracks(r["track_id"] for r in rows)
        return [{"track": tracks.get(r["track_id"]) or {"id": r["track_id"], "title": "Unknown track",
                                                         "available": False},
                 "played_at": r["played_at"], "duration_played_ms": r["duration_played_ms"],
                 "context": r["context"]} for r in rows]

    def music_bytes(self) -> int:
        row = self.db.one("SELECT COALESCE(SUM(size_bytes),0) AS n FROM tracks WHERE rel_path IS NOT NULL "
                          "AND missing=0")
        return int(row["n"])
