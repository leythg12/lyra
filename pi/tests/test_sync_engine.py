"""SyncEngine: incremental/full sync, playlist order, deletion policy, pagination, cursor safety,
untrusted server data, artwork."""
from __future__ import annotations

import sqlite3
import unittest

from lyra.sync.common import K

from tests.fake_cloud import SyncHarness, sha

JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-bytes" * 50


class IncrementalTest(SyncHarness):
    def setUp(self) -> None:
        super().setUp()
        self.claimed_agent()

    def test_add_then_metadata_only_update_does_not_redownload(self) -> None:
        a = self.cloud.add_track(b"A" * 5000, title="Alpha")
        b = self.cloud.add_track(b"B" * 7000, title="Beta", fmt="mp3", mime="audio/mpeg")
        res = self.sync()
        self.assertEqual((res.result, res.downloaded), ("ok", 2))
        ra, rb = self.track(a["id"]), self.track(b["id"])
        self.assertEqual(ra["rel_path"], f"cloud/{a['sha256'][:2]}/{a['sha256']}.flac")
        self.assertEqual(rb["rel_path"], f"cloud/{b['sha256'][:2]}/{b['sha256']}.mp3")
        self.assertEqual((ra["available"], ra["source"]), (1, "cloud"))
        self.assertEqual(self.cloud.served_bytes[a["id"]], 5000)
        self.assertEqual(self.db.get_state(K.CURSOR), self.cloud.seq)
        file_requests = len(self.cloud.requests_to("/file$"))

        self.cloud.update_track(a["id"], title="Alpha (Remaster)", year=1999)
        res = self.sync()
        self.assertEqual(res.tracks_upserted, 1)
        self.assertEqual(len(self.cloud.requests_to("/file$")), file_requests, "metadata change must not download")
        ra = self.track(a["id"])
        self.assertEqual((ra["title"], ra["year"], ra["available"]), ("Alpha (Remaster)", 1999, 1))
        self.assertGreaterEqual(self.core.library_changed, 2)

    def test_sha_change_redownloads_and_removes_old_file(self) -> None:
        a = self.cloud.add_track(b"old" * 1000)
        self.sync()
        old = self.paths.music / self.track(a["id"])["rel_path"]
        self.assertTrue(old.is_file())
        self.cloud.replace_content(a["id"], b"new" * 1200)
        self.sync()
        row = self.track(a["id"])
        self.assertEqual(row["sha256"], sha(b"new" * 1200))
        self.assertEqual(row["available"], 1)
        self.assertTrue((self.paths.music / row["rel_path"]).is_file())
        self.assertFalse(old.exists())

    def test_playlist_exact_order_with_duplicates_and_pending_tracks(self) -> None:
        t = [self.cloud.add_track(bytes([i]) * 100, title=f"T{i}")["id"] for i in range(3)]
        ghost = "trk_notyetdownloaded0"
        order = [t[0], t[1], t[0], ghost, t[2], t[0]]
        p = self.cloud.add_playlist("Mix", order, description="d")
        self.sync()
        self.assertEqual(self.entries(p["id"]), order)
        positions = [r["position"] for r in self.db.query(
            "SELECT position FROM playlist_tracks WHERE playlist_id=? ORDER BY position", (p["id"],))]
        self.assertEqual(positions, list(range(len(order))))
        new_order = [t[2], t[2], t[1], t[0]]
        self.cloud.set_playlist_tracks(p["id"], new_order)
        self.sync()
        self.assertEqual(self.entries(p["id"]), new_order)
        pl = self.db.one("SELECT * FROM playlists WHERE id=?", (p["id"],))
        self.assertEqual((pl["name"], pl["description"], pl["source"]), ("Mix", "d", "cloud"))

    def _local_playlist_with(self, tid: str) -> None:
        self.db.execute("INSERT INTO playlists(id, source, name, created_at, updated_at) "
                        "VALUES ('lpl_mine','local','Mine','x','x')")
        self.db.execute("INSERT INTO playlist_tracks VALUES ('lpl_mine', 0, ?)", (tid,))

    def test_delete_under_keep(self) -> None:
        a = self.cloud.add_track(b"keep" * 500, track_id="trk_keepkeepkeepkeepkeep")
        b = self.cloud.add_track(b"other" * 500)
        p = self.cloud.add_playlist("P", [a["id"], b["id"]])
        self.sync()
        self._local_playlist_with(a["id"])
        path = self.paths.music / self.track(a["id"])["rel_path"]
        self.cloud.delete_track(a["id"])
        res = self.sync()
        self.assertEqual(res.tracks_deleted, 1)
        row = self.track(a["id"])
        self.assertEqual((row["cloud_deleted"], row["available"]), (1, 1))
        self.assertTrue(path.is_file())
        self.assertEqual(self.entries(p["id"]), [b["id"]])       # cloud playlist follows the cloud
        self.assertEqual(self.entries("lpl_mine"), [a["id"]])    # local playlist untouched
        # the track reappears in the cloud -> flag reset
        self.cloud.add_track(b"keep" * 500, track_id=a["id"])
        self.sync()
        self.assertEqual(self.track(a["id"])["cloud_deleted"], 0)

    def test_delete_under_mirror(self) -> None:
        self.db.set_setting("sync.deletion_policy", "mirror")
        a = self.cloud.add_track(b"mirror" * 500)
        b = self.cloud.add_track(b"stay" * 500)
        p = self.cloud.add_playlist("P", [a["id"], b["id"], a["id"]])
        self.sync()
        self._local_playlist_with(a["id"])
        path = self.paths.music / self.track(a["id"])["rel_path"]
        # tombstone arrives without the playlist update (e.g. separate pages): engine itself must
        # remove the track from cloud playlists only
        self.cloud.tracks.pop(a["id"])
        self.cloud.blobs.pop(a["id"])
        self.cloud._log("track", a["id"])
        self.sync()
        self.assertIsNone(self.track(a["id"]))
        self.assertFalse(path.exists())
        self.assertEqual(self.entries(p["id"]), [b["id"]])
        self.assertEqual(self.entries("lpl_mine"), [a["id"]], "local playlist keeps the (now unavailable) entry")

    def test_mirror_keeps_file_shared_by_another_track(self) -> None:
        self.db.set_setting("sync.deletion_policy", "mirror")
        a = self.cloud.add_track(b"same" * 400, title="one")
        b = self.cloud.add_track(b"same" * 400, title="two")
        self.sync()
        path = self.paths.music / self.track(b["id"])["rel_path"]
        self.cloud.delete_track(a["id"])
        self.sync()
        self.assertTrue(path.is_file())
        self.assertEqual(self.track(b["id"])["available"], 1)

    def test_cloud_playlist_deleted(self) -> None:
        p = self.cloud.add_playlist("Gone", [])
        self.sync()
        self.cloud.delete_playlist(p["id"])
        res = self.sync()
        self.assertEqual(res.playlists_deleted, 1)
        self.assertIsNone(self.db.one("SELECT 1 FROM playlists WHERE id=?", (p["id"],)))

    def test_noop_sync_posts_no_report_and_no_notification(self) -> None:
        self.cloud.add_track(b"x" * 10)
        self.sync()
        reports, notes = len(self.cloud.reports), self.core.library_changed
        res = self.sync()
        self.assertEqual(res.result, "ok")
        self.assertEqual(len(self.cloud.reports), reports)
        self.assertEqual(self.core.library_changed, notes)
        report = self.cloud.reports[-1]
        self.assertEqual(set(report), {"started_at", "finished_at", "result", "downloaded", "deleted", "bytes",
                                       "errors", "cursor"})
        self.assertTrue((self.paths.logs / "sync-report.json").is_file())


class FullSnapshotTest(SyncHarness):
    def setUp(self) -> None:
        super().setUp()
        self.claimed_agent()
        self.a = self.cloud.add_track(b"a" * 300)
        self.b = self.cloud.add_track(b"b" * 300)
        self.p = self.cloud.add_playlist("P", [self.a["id"]])
        self.db.execute("INSERT INTO tracks(id, source, sha256, rel_path, title, available, added_at, updated_at) "
                        "VALUES ('loc_mine','local',?, 'local/mine.flac','Mine',1,'x','x')", (sha(b"mine"),))
        self.db.execute("INSERT INTO playlists(id, source, name, created_at, updated_at) "
                        "VALUES ('lpl_x','local','Mine','x','x')")
        self.assertTrue(self.sync().full)

    def _drop_silently(self) -> None:
        """Delete b and P in the cloud, then prune history so no tombstone is delivered."""
        self.cloud.delete_track(self.b["id"])
        self.cloud.delete_playlist(self.p["id"])
        self.cloud.prune_changes(self.cloud.seq)
        self.cloud.add_track(b"c" * 300, title="C")

    def test_reconcile_keep(self) -> None:
        self._drop_silently()
        res = self.sync()
        self.assertTrue(res.full)
        self.assertEqual(self.track(self.b["id"])["cloud_deleted"], 1)
        self.assertEqual(self.track(self.a["id"])["cloud_deleted"], 0)
        self.assertIsNone(self.db.one("SELECT 1 FROM playlists WHERE id=?", (self.p["id"],)))
        self.assertIsNotNone(self.track("loc_mine"))
        self.assertIsNotNone(self.db.one("SELECT 1 FROM playlists WHERE id='lpl_x'"))
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM tracks WHERE title='C'")["n"], 1)
        self.assertEqual(self.db.get_state(K.CURSOR), self.cloud.seq)

    def test_reconcile_mirror(self) -> None:
        self.db.set_setting("sync.deletion_policy", "mirror")
        path = self.paths.music / self.track(self.b["id"])["rel_path"]
        self._drop_silently()
        self.sync()
        self.assertIsNone(self.track(self.b["id"]))
        self.assertFalse(path.exists())
        self.assertIsNotNone(self.track("loc_mine"), "local tracks are never touched")

    def test_cloud_id_colliding_with_local_row_is_ignored(self) -> None:
        self.cloud.add_track(b"evil" * 10, track_id="loc_mine", title="Hijack")
        self.sync()
        row = self.track("loc_mine")
        self.assertEqual((row["source"], row["title"]), ("local", "Mine"))


class PaginationTest(SyncHarness):
    def setUp(self) -> None:
        super().setUp()
        self.claimed_agent()
        self.agent = self.make_agent(page_limit=2)
        self.ids = [self.cloud.add_track(bytes([65 + i]) * 50)["id"] for i in range(5)]
        self.pls = [self.cloud.add_playlist(f"P{i}", self.ids[:i + 1])["id"] for i in range(2)]

    def test_full_snapshot_pages_then_incremental_pages(self) -> None:
        res = self.sync()
        self.assertEqual((res.full, res.pages), (True, 4))   # 7 entities / 2 per page
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM tracks")["n"], 5)
        self.assertEqual(self.entries(self.pls[1]), self.ids[:2])
        self.assertEqual(self.db.get_state(K.CURSOR), self.cloud.seq)
        snap = self.cloud.requests_to("/sync/changes")
        self.assertTrue(all("since=0" in r["path"] for r in snap))
        self.assertTrue(any("cursor=snap" in r["path"] for r in snap))

        start = self.cloud.seq
        for i in range(5):
            self.cloud.update_track(self.ids[i], title=f"renamed {i}")
        before = len(self.cloud.requests_to("/sync/changes"))
        res = self.sync()
        self.assertEqual((res.full, res.pages, res.tracks_upserted), (False, 3, 5))
        paths = [r["path"] for r in self.cloud.requests_to("/sync/changes")[before:]]
        self.assertEqual([p.split("since=")[1].split("&")[0] for p in paths],
                         [str(start), str(start + 2), str(start + 4)])
        self.assertEqual(self.db.get_state(K.CURSOR), self.cloud.seq)

    def test_cursor_not_advanced_past_failed_page(self) -> None:
        self.sync()
        c0 = self.cloud.seq
        new = [self.cloud.add_track(bytes([97 + i]) * 60)["id"] for i in range(4)]
        self.cloud.fail(f"since={c0 + 2}&", 500)
        res = self.sync()
        self.assertEqual(res.result, "failed")
        self.assertEqual(self.db.get_state(K.CURSOR), c0 + 2, "first page durable, second not")
        self.assertIsNotNone(self.track(new[1]))
        self.assertIsNone(self.track(new[2]))
        res = self.sync()
        self.assertEqual(res.result, "ok")
        self.assertEqual(self.db.get_state(K.CURSOR), self.cloud.seq)
        self.assertIsNotNone(self.track(new[3]))

    def test_apply_error_rolls_back_whole_page(self) -> None:
        self.sync()
        c0 = self.cloud.seq
        t = self.cloud.add_track(b"rollback" * 10)
        self.cloud.add_playlist("Boom", [t["id"]])
        engine = self.agent.engine
        orig = engine._upsert_playlist

        def boom(*a, **kw):
            raise sqlite3.OperationalError("disk I/O error (simulated)")
        engine._upsert_playlist = boom
        res = self.sync()
        self.assertEqual(res.result, "failed")
        self.assertIsNone(self.track(t["id"]), "page rolled back atomically")
        self.assertEqual(self.db.get_state(K.CURSOR), c0)
        engine._upsert_playlist = orig
        self.assertEqual(self.sync().result, "ok")
        self.assertIsNotNone(self.track(t["id"]))


class UntrustedDataTest(SyncHarness):
    def setUp(self) -> None:
        super().setUp()
        self.claimed_agent()

    def _inject_track(self, **fields) -> str:
        good = self.cloud.add_track(b"payload" * 20)
        tid = fields.pop("id", good["id"])
        t = dict(self.cloud.tracks.pop(good["id"]))
        t.update(id=tid, **fields)
        self.cloud.tracks[tid] = t
        self.cloud.blobs[tid] = self.cloud.blobs.pop(good["id"])
        self.cloud._log("track", tid)
        return tid

    def test_path_traversal_and_bad_ext_rejected(self) -> None:
        bad_sha = self._inject_track(sha256="../../x")
        bad_fmt = self._inject_track(id="trk_badformat00000000", format="sh", mime="application/x-sh")
        bad_id = self._inject_track(id="../../etc/passwd")
        bad_art = self._inject_track(id="trk_badartwork0000000", has_artwork=True,
                                     _artwork_sha256="../../../evil")
        p = self.cloud.add_playlist("P", ["../../x", bad_art])
        self.cloud.playlists[p["id"]]["artwork_sha256"] = "../../../../tmp/x"
        res = self.sync()
        self.assertEqual(res.result, "partial")
        for tid in (bad_sha, bad_fmt, bad_id):
            self.assertIsNone(self.track(tid))
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM download_queue")["n"], 0)
        row = self.track(bad_art)
        self.assertEqual(row["available"], 1)
        self.assertIsNone(row["artwork_sha256"])
        self.assertEqual(self.entries(p["id"]), [bad_art])
        self.assertIsNone(self.db.one("SELECT artwork_sha256 FROM playlists WHERE id=?", (p["id"],))[0])
        self.assertTrue(any("invalid sha256" in e for e in res.errors))
        self.assertTrue(any("unsupported format" in e for e in res.errors))
        # nothing was written outside music/cloud
        files = [p for p in self.root.rglob("*") if p.is_file()]
        for f in files:
            rel = f.relative_to(self.root).as_posix()
            self.assertTrue(rel.startswith(("music/cloud/", "database/", "device/", "logs/")), rel)
        self.assertFalse((self.root.parent / "x").exists())

    def test_queue_row_with_unsafe_ref_is_dropped(self) -> None:
        self.db.execute("INSERT INTO download_queue(item_id, kind, ref_id, sha256, attempts, next_attempt_at, "
                        "created_at) VALUES ('audio:../../x','audio','../../x',NULL,0,'2000','2000')")
        self.db.execute("INSERT INTO download_queue(item_id, kind, ref_id, sha256, attempts, next_attempt_at, "
                        "created_at) VALUES ('art:x','track_art','../../y','../zz',0,'2000','2000')")
        self.sync()
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM download_queue")["n"], 0)
        self.assertEqual(self.cloud.requests_to("/file$|/artwork$"), [])


class ArtworkTest(SyncHarness):
    def setUp(self) -> None:
        super().setUp()
        self.claimed_agent()

    def test_artwork_content_addressed_and_deduped(self) -> None:
        a = self.cloud.add_track(b"1" * 100, artwork=(JPEG, "image/jpeg"))
        b = self.cloud.add_track(b"2" * 100, artwork=(JPEG, "image/jpeg"))
        p = self.cloud.add_playlist("P", [a["id"]], artwork=(JPEG, "image/jpeg"))
        self.sync()
        rel = f"artwork/{sha(JPEG)}.jpg"
        self.assertTrue((self.root / rel).is_file())
        self.assertEqual(len(self.cloud.requests_to("/artwork$")), 1, "same artwork downloaded once")
        self.assertEqual(self.track(a["id"])["artwork_path"], rel)
        self.assertEqual(self.track(b["id"])["artwork_path"], rel)
        self.assertEqual(self.db.one("SELECT artwork_path FROM playlists WHERE id=?", (p["id"],))[0], rel)

    def test_artwork_without_full_hash_uses_header(self) -> None:
        self.cloud.include_artwork_sha = False
        png = b"\x89PNG\r\n\x1a\n" + b"png" * 30
        a = self.cloud.add_track(b"3" * 100, artwork=(png, "image/png"))
        self.sync()
        row = self.track(a["id"])
        self.assertEqual(row["artwork_sha256"], sha(png))
        self.assertEqual(row["artwork_path"], f"artwork/{sha(png)}.png")
        n = len(self.cloud.requests_to("/artwork$"))
        self.cloud.update_track(a["id"], title="x")
        self.sync()
        self.assertEqual(len(self.cloud.requests_to("/artwork$")), n, "unchanged version not re-fetched")


if __name__ == "__main__":
    unittest.main()
