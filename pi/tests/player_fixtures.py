"""Shared helpers for the player / API tests (temp LYRA_ROOT, fake MPD, injected clock)."""
from __future__ import annotations

import hashlib
import shutil
import tempfile
from pathlib import Path

from lyra.config import Paths
from lyra.db import Database, utc_now
from lyra.player.engine import PlayerEngine
from lyra.player.fake_mpd import FakeMPD
from lyra.player.library import Library


class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


class Env:
    """A temp LYRA root with DB, library, FakeMPD (sharing the injected clock) and engine."""

    def __init__(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="lyra-test-")
        self.paths = Paths(Path(self.tmp))
        self.paths.ensure()
        self.db = Database.open(self.paths)
        self.library = Library(self.db, self.paths)
        self.clock = Clock()
        self.mpd = FakeMPD(clock=self.clock, music_root=self.paths.music)
        self.engines: list[PlayerEngine] = []

    def engine(self, start: bool = True, mpd: FakeMPD | None = None) -> PlayerEngine:
        e = PlayerEngine(self.db, mpd or self.mpd, self.library, self.paths, clock=self.clock)
        if start:
            e.start(monitor=False)
        self.engines.append(e)
        return e

    def add_track(self, tid: str, title: str | None = None, artist: str = "Artist", album: str = "Album",
                  track_number: int | None = None, disc_number: int | None = None,
                  duration_ms: int | None = 180_000, available: bool = True, create_file: bool = True,
                  source: str = "cloud", content: bytes | None = None) -> str:
        data = content if content is not None else (b"audio:" + tid.encode()) * 10
        sha = hashlib.sha256(data).hexdigest()
        rel = f"cloud/{sha[:2]}/{sha}.mp3" if source == "cloud" else f"local/{tid}.mp3"
        if create_file:
            p = self.paths.music / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        now = utc_now()
        self.db.execute(
            "INSERT INTO tracks(id,source,sha256,rel_path,size_bytes,format,title,artist,album,track_number,"
            "disc_number,duration_ms,available,added_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, source, sha, rel, len(data), "mp3", title or tid, artist, album, track_number, disc_number,
             duration_ms, 1 if available else 0, now, now))
        if duration_ms:
            self.mpd.durations[rel] = duration_ms / 1000.0
        return rel

    def add_playlist(self, pid: str, name: str, track_ids: list[str], source: str = "cloud") -> None:
        now = utc_now()
        self.db.execute("INSERT INTO playlists(id,source,name,created_at,updated_at) VALUES(?,?,?,?,?)",
                        (pid, source, name, now, now))
        for i, t in enumerate(track_ids):
            self.db.execute("INSERT INTO playlist_tracks(playlist_id,position,track_id) VALUES(?,?,?)", (pid, i, t))

    def rel(self, tid: str) -> str:
        return self.db.one("SELECT rel_path FROM tracks WHERE id=?", (tid,))["rel_path"]

    def close(self) -> None:
        for e in self.engines:
            e._stop_evt.set()
        self.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)
