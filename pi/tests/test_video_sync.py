"""lyra-sync videos: change feed -> videos table, download with resume/verify/storage guard after
music, hand-off to the transcoder, cloud deletes remove the local copy (mirror), old clouds."""
from __future__ import annotations

import os

from lyra.sync.common import iso
from tests.fake_cloud import SyncHarness

CLIP = b"\x00\x00\x00\x18ftypisom" + os.urandom(300_000)


class VideoSyncTests(SyncHarness):
    def setUp(self):
        super().setUp()
        self.kicks = 0
        self.videos = self.agent.engine.videos
        self.videos.kick = self._kick

    def _kick(self):
        self.kicks += 1

    def video(self, vid):
        return self.videos.store.get(vid)

    def test_add_download_handoff_then_cloud_delete(self):
        self.claimed_agent()
        t = self.cloud.add_track(b"music-bytes" * 100)
        v = self.cloud.add_video(CLIP, title="Birthday")
        res = self.sync()
        self.assertEqual((res.videos_upserted, res.videos_downloaded, res.downloaded), (1, 1, 1))
        row = self.video(v["id"])
        self.assertEqual((row["state"], row["source"], row["title"], row["sha256"]), ("processing", "cloud", "Birthday", v["sha256"]))
        orig = self.videos.store.dir / row["original_path"]
        self.assertEqual(orig.read_bytes(), CLIP)
        self.assertEqual(self.kicks, 1)
        self.assertTrue(self.track(t["id"])["available"])
        # music first: the track request came before the video request
        paths = [r["path"] for r in self.cloud.requests if "/file" in r["path"]]
        self.assertLess(paths.index(f"/api/v1/device/tracks/{t['id']}/file"),
                        paths.index(f"/api/v1/device/videos/{v['id']}/file"))
        # the sync report body is unchanged (music contract)
        self.assertNotIn("videos", self.cloud.reports[-1])
        # metadata change: no re-download
        self.cloud.update_video(v["id"], title="Birthday 2026")
        n = len(self.cloud.requests_to("/videos/"))
        self.sync()
        self.assertEqual(self.video(v["id"])["title"], "Birthday 2026")
        self.assertEqual(len(self.cloud.requests_to("/videos/")), n)
        # pretend the transcoder finished, then the cloud deletes it -> mirrored locally
        store = self.videos.store
        (store.ready / f"{v['id']}.mp4").write_bytes(b"r")
        store.mark_ready(v["id"], ready_rel=f"ready/{v['id']}.mp4", thumb_rel=None, duration_ms=1000,
                         width=480, height=320, fps=15.0, has_audio=True, ready_bytes=1)
        self.cloud.delete_video(v["id"])
        res = self.sync()
        self.assertEqual(res.videos_deleted, 1)
        self.assertIsNone(self.video(v["id"]))
        self.assertFalse(orig.exists())
        self.assertFalse((store.ready / f"{v['id']}.mp4").exists())
        self.assertTrue(self.track(t["id"])["available"])      # music untouched

    def test_full_snapshot_reconciles_and_old_cloud_never_deletes(self):
        self.claimed_agent()
        a = self.cloud.add_video(CLIP, title="A")
        b = self.cloud.add_video(CLIP[:1000] + b"b", title="B")
        self.sync()
        self.assertEqual(self.video(a["id"])["state"], "processing")
        # an old cloud (no video keys) sends a full snapshot: nothing is deleted
        self.cloud.send_video_feed = False
        self.db.set_state("cursor", 0)
        self.sync()
        self.assertIsNotNone(self.video(a["id"]))
        self.assertIsNotNone(self.video(b["id"]))
        # a new cloud: b vanished while the change log was pruned -> full snapshot removes it
        self.cloud.send_video_feed = True
        with self.cloud.lock:
            self.cloud.videos.pop(b["id"])
            self.cloud.video_blobs.pop(b["id"])
        self.db.set_state("cursor", 0)
        res = self.sync()
        self.assertEqual(res.videos_deleted, 1)
        self.assertIsNone(self.video(b["id"]))
        self.assertIsNotNone(self.video(a["id"]))

    def test_safe_mode_keeps_previous_owners_videos_as_local(self):
        self.claimed_agent()
        a = self.cloud.add_video(CLIP, title="A")
        self.sync()
        self.cloud.delete_video(a["id"])
        self.db.set_state("safe_reconcile", True)
        self.db.set_state("cursor", 0)
        self.sync()
        self.assertEqual(self.video(a["id"])["source"], "local")

    def test_resume_after_drop_and_verify(self):
        self.claimed_agent()
        v = self.cloud.add_video(CLIP, title="Long")
        self.cloud.drop_after[v["id"]] = [100_000]
        res = self.sync()
        self.assertTrue(res.network_error or res.errors)
        part = self.videos.part_path(v["id"])
        self.assertTrue(part.exists())
        self.assertEqual(self.video(v["id"])["state"], "downloading")
        self.sync()
        self.assertEqual(self.video(v["id"])["state"], "processing")
        self.assertFalse(part.exists())
        rng = [r["headers"].get("Range") for r in self.cloud.requests_to(f"/videos/{v['id']}/file")]
        self.assertTrue(any(h and h.startswith("bytes=") for h in rng), rng)
        self.assertEqual((self.videos.store.dir / self.video(v["id"])["original_path"]).read_bytes(), CLIP)

    def test_wrong_bytes_three_times_fails(self):
        self.claimed_agent()
        v = self.cloud.add_video(CLIP, title="Bad")
        self.cloud.wrong_bytes[v["id"]] = None              # always corrupt
        for _ in range(3):
            self.sync()
            self.db.execute("UPDATE videos SET dl_next_at=? WHERE id=?", (iso(self.clock.now()), v["id"]))
        row = self.video(v["id"])
        self.assertEqual(row["state"], "failed")
        self.assertIn("verification", row["error"])

    def test_storage_full_guard(self):
        self.claimed_agent()
        v = self.cloud.add_video(CLIP, title="Big")
        self.disk.update(total=100 * 10**9, free=5 * 10**9 + 1000)   # below 5 % reserve after download
        res = self.sync()
        self.assertEqual(self.video(v["id"])["state"], "downloading")
        self.assertTrue(any("storage full" in e for e in res.errors), res.errors)
        self.assertEqual(self.cloud.requests_to(f"/videos/{v['id']}/file"), [])
        self.assertGreater(self.agent.next_sync_delay(), 5)

    def test_invalid_server_data_rejected(self):
        self.claimed_agent()
        with self.cloud.lock:
            for vid, fields in (("../x", {}), ("vid_badsha", {"sha256": "nope"}), ("vid_badfmt", {"format": "avi"}),
                                ("vid_badsize", {"size_bytes": -1})):
                self.cloud.videos[vid] = {"id": vid, "title": "t", "filename": "t.mp4", "format": "mp4",
                                          "size_bytes": 10, "sha256": "a" * 64, "created_at": "", "updated_at": "",
                                          **fields}
                self.cloud.video_blobs[vid] = b"x" * 10
                self.cloud._log("video", vid)
        res = self.sync()
        self.assertEqual(self.videos.store.list(), [])
        self.assertGreaterEqual(sum("rejected video" in e for e in res.errors), 4)

    def test_local_upload_not_touched_by_sync(self):
        self.claimed_agent()
        store = self.videos.store
        store.insert(id="vid_localaaaaaaaaaaaaaaaa", source="local", title="Mine", format="mp4", state="ready")
        self.db.set_state("cursor", 0)
        self.sync()
        self.assertEqual(store.get("vid_localaaaaaaaaaaaaaaaa")["title"], "Mine")
