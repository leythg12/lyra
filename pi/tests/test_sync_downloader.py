"""Downloader: Range resume, restarts, hash verification, corrupt marking, dedupe, storage guard."""
from __future__ import annotations

import unittest

from lyra.sync.common import K, parse_iso
from lyra.sync.downloader import BACKOFF_MAX_S, backoff_seconds

from tests.fake_cloud import SyncHarness, sha

SONG = bytes(range(256)) * 2500          # 640 000 bytes -> 3 chunks of 256 KiB


class ResumeTest(SyncHarness):
    def setUp(self) -> None:
        super().setUp()
        self.claimed_agent()
        self.t = self.cloud.add_track(SONG)
        self.tid = self.t["id"]
        self.part = self.paths.cache / f"{self.tid}.part"

    def _file_requests(self):
        return self.cloud.requests_to(f"/device/tracks/{self.tid}/file$")

    def test_resume_after_connection_drop_uses_range(self) -> None:
        self.cloud.drop_after[self.tid] = [300_000]
        res = self.sync()
        self.assertTrue(res.network_error)
        self.assertEqual(self.track(self.tid)["available"], 0)
        self.assertEqual(self.part.stat().st_size, 300_000)
        self.assertEqual(self.cloud.reports, [], "no report while the cloud connection is failing")
        res = self.sync()
        self.assertEqual(res.result, "ok")
        reqs = self._file_requests()
        self.assertEqual(len(reqs), 2)
        self.assertNotIn("Range", reqs[0]["headers"])
        self.assertEqual(reqs[1]["headers"]["Range"], "bytes=300000-")
        self.assertEqual(self.cloud.served_bytes[self.tid], len(SONG), "bytes before the drop not re-downloaded")
        row = self.track(self.tid)
        self.assertEqual(row["available"], 1)
        self.assertEqual(sha((self.paths.music / row["rel_path"]).read_bytes()), self.t["sha256"])
        self.assertFalse(self.part.exists())
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM download_queue")["n"], 0)

    def test_resume_across_process_restart(self) -> None:
        self.cloud.drop_after[self.tid] = [400_000]
        self.sync()
        self.assertEqual(self.part.stat().st_size, 400_000)
        # "restart": brand-new agent/engine/downloader on the same DB + filesystem
        self.agent = self.make_agent()
        self.assertEqual(self.agent.downloader.cleanup_orphan_parts(), 0)   # queued part is kept
        self.assertTrue(self.part.exists())
        self.agent.heartbeat_once()
        self.assertTrue(self.agent.registered)
        self.agent.sync_once()
        self.assertEqual(self._file_requests()[-1]["headers"]["Range"], "bytes=400000-")
        self.assertEqual(self.track(self.tid)["available"], 1)
        self.assertEqual(self.cloud.served_bytes[self.tid], len(SONG))

    def test_server_ignoring_range_restarts_from_zero(self) -> None:
        self.cloud.drop_after[self.tid] = [100_000]
        self.sync()
        self.cloud.ignore_range = True
        self.sync()
        row = self.track(self.tid)
        self.assertEqual(row["available"], 1)
        self.assertEqual(sha((self.paths.music / row["rel_path"]).read_bytes()), self.t["sha256"])

    def test_orphan_parts_cleaned(self) -> None:
        self.agent.engine.run_once(download=False)      # queue the track, no download
        (self.paths.cache / "trk_orphan0000000000000.part").write_bytes(b"x")
        self.part.write_bytes(b"y")
        self.assertEqual(self.agent.downloader.cleanup_orphan_parts(), 1)
        self.assertTrue(self.part.exists())


class VerifyTest(SyncHarness):
    def setUp(self) -> None:
        super().setUp()
        self.claimed_agent()

    def test_backoff_schedule(self) -> None:
        self.assertEqual([backoff_seconds(n) for n in (1, 2, 3, 4)], [30, 60, 120, 240])
        self.assertEqual(backoff_seconds(30), BACKOFF_MAX_S)
        self.assertEqual(BACKOFF_MAX_S, 6 * 3600)

    def _queue(self, tid: str):
        return self.db.one("SELECT * FROM download_queue WHERE item_id=?", (f"audio:{tid}",))

    def test_hash_mismatch_retries_then_corrupt_after_three(self) -> None:
        t = self.cloud.add_track(b"music" * 3000)
        self.cloud.wrong_bytes[t["id"]] = None              # always wrong
        res = self.sync()
        q = self._queue(t["id"])
        self.assertEqual(q["attempts"], 1)
        self.assertIn("mismatch", q["last_error"])
        self.assertEqual((parse_iso(q["next_attempt_at"]) - self.clock.now()).total_seconds(), 30)
        self.assertEqual(res.result, "partial")
        self.assertFalse((self.paths.cache / f"{t['id']}.part").exists(), "bad part deleted")

        self.sync()                                          # not due yet: no new request
        self.assertEqual(len(self.cloud.requests_to("/file$")), 1)
        self.clock.advance(31)
        self.sync()
        q = self._queue(t["id"])
        self.assertEqual(q["attempts"], 2)
        self.assertEqual((parse_iso(q["next_attempt_at"]) - self.clock.now()).total_seconds(), 60)
        self.cloud.fail("/device/sync/report", 503)          # first corrupt report gets lost
        self.clock.advance(61)
        res = self.sync()
        self.assertEqual(res.corrupt_track_ids, [t["id"]])
        row = self.track(t["id"])
        self.assertEqual((row["corrupt"], row["available"]), (1, 0))
        self.assertIsNone(self._queue(t["id"]))
        self.assertEqual(self.db.get_state(K.PENDING_CORRUPT), [t["id"]])
        self.cloud.update_track(self.cloud.add_track(b"other")["id"], title="poke")
        self.sync()
        self.assertEqual(self.cloud.reports[-1]["corrupt_track_ids"], [t["id"]])
        self.assertEqual(self.db.get_state(K.PENDING_CORRUPT), [])
        self.assertEqual(len(self.cloud.requests_to(f"/{t['id']}/file$")), 3)

    def test_single_mismatch_then_success(self) -> None:
        t = self.cloud.add_track(b"flaky" * 3000)
        self.cloud.wrong_bytes[t["id"]] = 1
        self.sync()
        self.clock.advance(31)
        self.sync()
        self.assertEqual(self.track(t["id"])["available"], 1)
        self.assertEqual(self.db.get_state(K.MISMATCHES), {})

    def test_http_error_backoff(self) -> None:
        t = self.cloud.add_track(b"e" * 100)
        self.cloud.fail("/file$", 500, times=2)
        self.sync()
        self.assertEqual(self._queue(t["id"])["attempts"], 1)
        self.clock.advance(31)
        self.sync()
        q = self._queue(t["id"])
        self.assertEqual(q["attempts"], 2)
        self.assertEqual((parse_iso(q["next_attempt_at"]) - self.clock.now()).total_seconds(), 60)
        self.clock.advance(61)
        self.sync()
        self.assertEqual(self.track(t["id"])["available"], 1)

    def test_dedupe_two_tracks_same_sha_one_download(self) -> None:
        a = self.cloud.add_track(b"dup" * 2000, title="one")
        b = self.cloud.add_track(b"dup" * 2000, title="two")
        self.sync()
        self.assertEqual(len(self.cloud.requests_to("/file$")), 1)
        ra, rb = self.track(a["id"]), self.track(b["id"])
        self.assertEqual((ra["available"], rb["available"]), (1, 1))
        self.assertEqual(ra["rel_path"], rb["rel_path"])

    def test_dedupe_against_local_file(self) -> None:
        data = b"local-file" * 1000
        lf = self.paths.music_local / "mine.flac"
        lf.write_bytes(data)
        self.db.execute("INSERT INTO tracks(id, source, sha256, rel_path, title, available, added_at, updated_at) "
                        "VALUES ('loc_mine','local',?,'local/mine.flac','Mine',1,'x','x')", (sha(data),))
        t = self.cloud.add_track(data)
        self.sync()
        self.assertEqual(self.cloud.requests_to("/file$"), [])
        row = self.track(t["id"])
        self.assertEqual(row["rel_path"], f"cloud/{sha(data)[:2]}/{sha(data)}.flac")
        self.assertEqual((self.paths.music / row["rel_path"]).read_bytes(), data)
        self.assertTrue(lf.is_file())
        self.assertEqual(self.track("loc_mine")["rel_path"], "local/mine.flac")


class StorageGuardTest(SyncHarness):
    def setUp(self) -> None:
        super().setUp()
        self.claimed_agent()

    def test_storage_full_absolute_reserve(self) -> None:
        self.disk.update(total=8 * 10**9, free=450 * 1024 * 1024)        # < 500 MB free
        t = self.cloud.add_track(b"big" * 1000)
        res = self.sync()
        self.assertTrue(res.storage_full)
        self.assertTrue(any("storage full" in e for e in res.errors))
        self.assertEqual(self.cloud.requests_to("/file$"), [])
        self.assertTrue(self.db.get_state(K.STORAGE_FULL))
        q = self.db.one("SELECT attempts FROM download_queue WHERE ref_id=?", (t["id"],))
        self.assertEqual(q["attempts"], 0)
        self.assertIn("storage full", self.cloud.reports[-1]["errors"][-1])
        self.disk.update(free=5 * 10**9)
        self.clock.advance(1801)
        self.sync()
        self.assertEqual(self.track(t["id"])["available"], 1)
        self.assertFalse(self.db.get_state(K.STORAGE_FULL))

    def test_storage_full_percentage_reserve(self) -> None:
        self.disk.update(total=100 * 10**9, free=4 * 10**9)              # 4 % free < 5 %
        self.cloud.add_track(b"x" * 100)
        self.assertTrue(self.sync().storage_full)


if __name__ == "__main__":
    unittest.main()
