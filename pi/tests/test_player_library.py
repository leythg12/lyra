"""Library: queries, play contexts, verification, local scan, m3u8 export, path safety."""
from __future__ import annotations

import os
import unittest
import wave

from lyra.player.library import Forbidden, NotFound, ValidationFailed, read_tags

from tests.player_fixtures import Env


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.lib = self.env.library

    def tearDown(self):
        self.env.close()

    def test_playlist_context_keeps_order_duplicates_and_skips_unavailable(self):
        e = self.env
        for t in ("trk_a", "trk_b", "trk_c"):
            e.add_track(t)
        e.add_track("trk_x", available=False, create_file=False)
        e.add_playlist("pl_1", "Mix", ["trk_c", "trk_a", "trk_x", "trk_c", "trk_unknown", "trk_b"])
        self.assertEqual(self.lib.resolve_context("playlist:pl_1"), ["trk_c", "trk_a", "trk_c", "trk_b"])
        entries, total = self.lib.resolve_context_positions("playlist:pl_1")
        self.assertEqual(total, 6)
        self.assertEqual([p for p, _ in entries], [0, 1, 3, 5])
        pl = self.lib.playlist("pl_1")
        self.assertEqual(pl["track_ids"], ["trk_c", "trk_a", "trk_x", "trk_c", "trk_unknown", "trk_b"])
        self.assertEqual([t["available"] for t in pl["tracks"]], [True, True, False, True, False, True])
        self.assertEqual(pl["available_count"], 4)

    def test_invalid_contexts(self):
        for bad in ("", "playlist:", "playlist:../x", "album:", "nonsense", 5, None, "x" * 700):
            with self.assertRaises(ValidationFailed, msg=repr(bad)):
                self.lib.resolve_context(bad)
        with self.assertRaises(NotFound):
            self.lib.resolve_context("playlist:pl_nope")

    def test_album_artist_library_favorites_order(self):
        e = self.env
        e.add_track("t3", title="C", album="LP", track_number=1, disc_number=2)
        e.add_track("t1", title="Z", album="LP", track_number=1, disc_number=1)
        e.add_track("t2", title="A", album="LP", track_number=2, disc_number=1)
        e.add_track("t4", title="B", album="LP", track_number=None)
        e.add_track("o1", title="Other", artist="Someone", album="EP")
        self.assertEqual(self.lib.resolve_context("album:LP"), ["t1", "t2", "t4", "t3"])
        self.assertEqual(set(self.lib.resolve_context("artist:Artist")), {"t1", "t2", "t3", "t4"})
        self.assertEqual(self.lib.resolve_context("artist:Someone"), ["o1"])
        self.assertEqual(len(self.lib.resolve_context("library")), 5)
        self.lib.add_favorite("t2")
        self.lib.add_favorite("o1")
        self.assertEqual(self.lib.resolve_context("favorites"), ["t2", "o1"])
        self.assertTrue(self.lib.get_track("t2")["favorite"])
        self.lib.remove_favorite("t2")
        self.assertEqual([t["id"] for t in self.lib.favorites()], ["o1"])
        with self.assertRaises(NotFound):
            self.lib.add_favorite("trk_missing")

    def test_queries(self):
        e = self.env
        e.add_track("t1", title="Hello 100% World", artist="Adele")
        e.add_track("t2", title="Other", artist="Bob", album="Thing")
        e.add_track("t3", title="Gone", available=False, create_file=False)
        items, total = self.lib.tracks(q="100%")
        self.assertEqual((total, [t["id"] for t in items]), (1, ["t1"]))
        items, total = self.lib.tracks(q="_")  # LIKE wildcards are escaped
        self.assertEqual(total, 0)
        self.assertEqual(self.lib.tracks()[1], 2)
        self.assertEqual(self.lib.tracks(include_unavailable=True)[1], 3)
        self.assertEqual([t["id"] for t in self.lib.tracks(sort="title", order="desc")[0]], ["t2", "t1"])
        with self.assertRaises(ValidationFailed):
            self.lib.tracks(sort="id; DROP TABLE tracks")
        self.assertEqual({a["artist"] for a in self.lib.artists()}, {"Adele", "Bob"})
        self.assertEqual({a["album"] for a in self.lib.albums()}, {"Album", "Thing"})
        t = self.lib.get_track("t1")
        for k in ("id", "title", "artist", "album", "duration_ms", "format", "mime", "sha256", "has_artwork",
                  "status", "source", "available", "missing", "corrupt", "cloud_deleted", "favorite"):
            self.assertIn(k, t)
        self.assertNotIn("artwork_url", t)

    def test_verify_missing_restore_and_size_mismatch(self):
        e = self.env
        rel = e.add_track("t1")
        rel2 = e.add_track("t2")
        p = e.paths.music / rel
        data = p.read_bytes()
        p.unlink()
        s = self.lib.verify()
        self.assertEqual(s["missing"], 1)
        t = self.lib.get_track("t1")
        self.assertTrue(t["missing"])
        self.assertFalse(t["available"])
        p.write_bytes(data)
        s = self.lib.verify()
        self.assertEqual(s["restored"], 1)
        t = self.lib.get_track("t1")
        self.assertFalse(t["missing"])
        self.assertTrue(t["available"])
        (e.paths.music / rel2).write_bytes(b"truncated")
        self.assertEqual(self.lib.verify()["corrupt"], 1)
        self.assertTrue(self.lib.get_track("t2")["corrupt"])
        self.assertFalse(self.lib.get_track("t2")["available"])

    def test_path_safety(self):
        for bad in ("../etc/passwd", "/etc/passwd", "cloud/../../x", "a\\b", "", "a//b", "./a", "x\x00y", None, 1):
            with self.assertRaises(ValidationFailed, msg=repr(bad)):
                self.lib.safe_music_path(bad)
        self.assertTrue(str(self.lib.safe_music_path("cloud/ab/x.mp3")).endswith(os.path.join("cloud", "ab", "x.mp3")))
        # a DB row with a traversal path is treated as missing, never opened
        self.env.db.execute("UPDATE tracks SET rel_path='../../secret' WHERE 0")
        self.env.add_track("t1")
        self.env.db.execute("UPDATE tracks SET rel_path='../database/lyra.db' WHERE id='t1'")
        self.lib.verify()
        self.assertTrue(self.lib.get_track("t1")["missing"])
        # artwork outside artwork/ is refused
        (self.env.paths.root / "secret.png").write_bytes(b"x")
        self.env.db.execute("UPDATE tracks SET artwork_path='secret.png' WHERE id='t1'")
        self.assertIsNone(self.lib.artwork_file("t1"))
        self.env.db.execute("UPDATE tracks SET artwork_path='artwork/../secret.png' WHERE id='t1'")
        self.assertIsNone(self.lib.artwork_file("t1"))
        (self.env.paths.artwork / "ok.png").write_bytes(b"\x89PNG")
        self.env.db.execute("UPDATE tracks SET artwork_path='artwork/ok.png' WHERE id='t1'")
        self.assertIsNotNone(self.lib.artwork_file("t1"))

    def test_scan_local(self):
        loc = self.env.paths.music_local
        (loc / "Daft Punk - One More Time.mp3").write_bytes(b"\xff\xfb" + b"x" * 100)
        (loc / "Album Dir").mkdir()
        (loc / "Album Dir" / "03 Song Title.flac").write_bytes(b"fLaC" + b"y" * 50)
        (loc / "notes.txt").write_text("ignore me")
        (loc / ".hidden.mp3").write_bytes(b"z")
        w = loc / "Tone - Beep.wav"
        with wave.open(str(w), "wb") as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(8000)
            f.writeframes(b"\x00\x00" * 8000 * 2)
        r = self.lib.scan_local()
        self.assertEqual((r["added"], r["removed"]), (3, 0))
        items, _ = self.lib.tracks()
        by_title = {t["title"]: t for t in items}
        self.assertEqual(by_title["One More Time"]["artist"], "Daft Punk")
        self.assertTrue(by_title["One More Time"]["id"].startswith("loc_"))
        self.assertEqual(len(by_title["One More Time"]["id"]), 24)
        self.assertEqual(by_title["Song Title"]["album"], "Album Dir")
        self.assertEqual(by_title["Song Title"]["track_number"], 3)
        self.assertEqual(by_title["Beep"]["duration_ms"], 2000)
        self.assertEqual(self.lib.scan_local()["added"], 0)  # idempotent
        (loc / "Daft Punk - One More Time.mp3").unlink()
        r = self.lib.scan_local()
        self.assertEqual(r["removed"], 1)

    def test_read_tags_fallback(self):
        from pathlib import Path
        t = read_tags(Path("/x/local/Artist Name - Song.mp3"))
        self.assertEqual((t["artist"], t["title"]), ("Artist Name", "Song"))

    def test_local_playlists_and_m3u8_export(self):
        e = self.env
        e.add_track("t1", title="One", artist="A", duration_ms=61_000)
        e.add_track("t2", title="Two", artist="B")
        e.add_track("t9", available=False, create_file=False)
        e.db.execute("UPDATE tracks SET rel_path=NULL WHERE id='t9'")
        with self.assertRaises(ValidationFailed):
            self.lib.create_playlist("", ["t1"])
        with self.assertRaises(ValidationFailed):
            self.lib.create_playlist("x", ["t1", "nope"])
        with self.assertRaises(ValidationFailed):
            self.lib.create_playlist("x", "t1")
        pl = self.lib.create_playlist("My / Mix", ["t2", "t1", "t2", "t9"])
        self.assertTrue(pl["id"].startswith("lpl_"))
        self.assertEqual(pl["track_ids"], ["t2", "t1", "t2", "t9"])
        files = list(e.paths.playlists.glob("*.m3u8"))
        self.assertEqual(len(files), 1)
        text = files[0].read_text(encoding="utf-8")
        self.assertTrue(text.startswith("#EXTM3U\n#PLAYLIST:My / Mix\n"))
        self.assertIn("#EXTINF:61,A - One\n../music/" + e.rel("t1"), text)
        self.assertEqual(text.count("../music/" + e.rel("t2")), 2)
        self.assertIn("# not downloaded: t9", text)
        self.assertNotIn("/", files[0].name.replace(".m3u8", "").split("--")[0].replace("My _ Mix", ""))
        e.add_playlist("pl_cloud", "Cloud", ["t1"])
        self.lib.export_playlists()
        self.assertEqual(len(list(e.paths.playlists.glob("*.m3u8"))), 2)
        with self.assertRaises(Forbidden):
            self.lib.delete_playlist("pl_cloud")
        self.lib.delete_playlist(pl["id"])
        with self.assertRaises(NotFound):
            self.lib.playlist(pl["id"])
        # cloud playlist removed by sync under "keep": export moved to playlists/deleted/ (CR-SYNC-4)
        e.db.execute("DELETE FROM playlists WHERE id='pl_cloud'")
        self.lib.export_playlists()
        self.assertEqual(list(e.paths.playlists.glob("*.m3u8")), [])
        moved = sorted(f.name for f in (e.paths.playlists / "deleted").glob("*.m3u8"))
        self.assertEqual(len(moved), 2)
        self.assertTrue(any(n.endswith("--pl_cloud.m3u8") for n in moved))

    def test_m3u8_of_vanished_playlist_deleted_under_mirror(self):
        e = self.env
        e.add_track("t1")
        e.add_playlist("pl_gone", "Gone", ["t1"])
        self.lib.export_playlists()
        self.assertEqual(len(list(e.paths.playlists.glob("*--pl_gone.m3u8"))), 1)
        e.db.set_setting("sync.deletion_policy", "mirror")
        e.db.execute("DELETE FROM playlists WHERE id='pl_gone'")
        self.lib.export_playlists()
        self.assertEqual(list(e.paths.playlists.glob("*.m3u8")), [])
        self.assertEqual(list((e.paths.playlists / "deleted").glob("*.m3u8")), [])

    def test_history(self):
        self.env.add_track("t1")
        hid = self.lib.record_play("t1", 31_000, "library")
        self.lib.update_play(hid, 90_000)
        h = self.lib.history()
        self.assertEqual(len(h), 1)
        self.assertEqual((h[0]["track"]["id"], h[0]["duration_played_ms"], h[0]["context"]), ("t1", 90_000, "library"))


if __name__ == "__main__":
    unittest.main()
