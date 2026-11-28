"""Videos: storage/library (lyra.video.store), PIN (lyra.video.pin) and the transcoder worker with a
fake ffmpeg runner (the real ffmpeg is exercised in test_video_ffmpeg.py)."""
from __future__ import annotations

import inspect
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from lyra.config import Paths
from lyra.db import Database
from lyra.sync.downloader import Downloader
from lyra.video import pin as pinmod
from lyra.video import store as vstore
from lyra.video.store import VideoError, VideoStore
from lyra.video.transcode import (RunResult, Transcoder, output_fps, panel_filter, parse_probe,
                                  parse_progress_us, probe_cmd, thumb_cmd, transcode_cmd)

MP4_HEAD = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"
MKV_HEAD = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\xf7\x81\x01\x42\xf2\x81"


class Usage:
    def __init__(self, total, free):
        self.total, self.free, self.used = total, free, total - free


class StoreBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lyra-video-test-")
        self.paths = Paths(Path(self.tmp))
        self.paths.ensure()
        self.db = Database.open(self.paths)
        self.disk = {"total": 100 * 10**9, "free": 50 * 10**9}
        self.store = VideoStore(self.db, self.paths.root,
                                disk_usage=lambda _p: Usage(self.disk["total"], self.disk["free"]))

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def upload(self, data=MP4_HEAD + b"x" * 5000, name="Holiday clip.mp4", title=None):
        return self.store.ingest(io.BytesIO(data).read, len(data), name, title, chunk=1000)


class StoreTests(StoreBase):
    def test_layout_and_reserve_rule_matches_downloader(self):
        for d in ("originals", "ready", "thumbs", "tmp"):
            self.assertTrue((self.paths.root / "videos" / d).is_dir())
        sig = inspect.signature(Downloader.__init__).parameters
        self.assertEqual(sig["min_free_bytes"].default, vstore.MIN_FREE_BYTES)
        self.assertEqual(sig["min_free_ratio"].default, vstore.MIN_FREE_RATIO)

    def test_upload_stores_original_and_queues(self):
        v = self.upload()
        self.assertRegex(v["id"], vstore.LOCAL_ID_RE.pattern)
        self.assertEqual((v["title"], v["state"], v["format"], v["source"]), ("Holiday clip", "processing", "mp4", "local"))
        row = self.store.get(v["id"])
        self.assertTrue((self.store.dir / row["original_path"]).is_file())
        self.assertEqual([r["id"] for r in self.store.pending_transcodes()], [v["id"]])
        self.assertEqual(list(self.store.tmp.iterdir()), [])
        mkv = self.upload(MKV_HEAD + b"y" * 100, "b.webm", title="My  film")
        self.assertEqual((mkv["format"], mkv["title"]), ("webm", "My film"))

    def test_rejections_happen_before_writing(self):
        def boom(_n):
            raise AssertionError("body must not be read")
        with self.assertRaises(VideoError) as c:
            self.store.ingest(boom, 100, "notes.txt")
        self.assertEqual(c.exception.status, 415)
        self.store.set_setting("video.max_upload_bytes", 1000)
        with self.assertRaises(VideoError) as c:
            self.store.ingest(boom, 1001, "a.mp4")
        self.assertEqual((c.exception.status, c.exception.code), (413, "payload_too_large"))
        self.store.set_setting("video.max_upload_bytes", 10**12)
        self.disk["free"] = 5 * 10**9 + 100 * 1024 * 1024        # 5 % reserve = 5 GB
        with self.assertRaises(VideoError) as c:
            self.store.ingest(boom, 200 * 1024 * 1024, "a.mp4")
        self.assertEqual((c.exception.status, c.exception.code), (507, "storage_full"))
        self.disk.update(total=4 * 10**9, free=600 * 1024 * 1024)  # 500 MB minimum reserve
        with self.assertRaises(VideoError):
            self.store.ingest(boom, 150 * 1024 * 1024, "a.mp4")
        self.assertEqual(list(self.store.tmp.iterdir()), [])
        self.assertEqual(self.store.list(), [])

    def test_bad_content_and_abort_clean_up(self):
        with self.assertRaises(VideoError) as c:
            self.upload(b"<html>" + b"z" * 3000, "fake.mp4")
        self.assertEqual(c.exception.status, 415)

        def aborted():
            buf = io.BytesIO(MP4_HEAD + b"x" * 1500)

            def read(n):
                d = buf.read(n)
                if not d:
                    raise ConnectionResetError("client went away")
                return d
            return read
        with self.assertRaises(ConnectionResetError):
            self.store.ingest(aborted(), 10_000, "a.mp4", chunk=500)
        self.assertEqual(list(self.store.tmp.iterdir()), [])
        self.assertEqual(list(self.store.originals.iterdir()), [])
        self.assertEqual(self.store.list(), [])

    def test_rename_delete_and_cloud_rows(self):
        v = self.upload()
        self.assertEqual(self.store.rename(v["id"], "  New   name ")["title"], "New name")
        for bad in ("", "x" * 201, "a\x01b", 5):
            with self.assertRaises(VideoError):
                self.store.rename(v["id"], bad)
        row = self.store.get(v["id"])
        (self.store.ready / f"{v['id']}.mp4").write_bytes(b"r")
        (self.store.thumbs / f"{v['id']}.jpg").write_bytes(b"t")
        self.store.update(v["id"], ready_path=f"ready/{v['id']}.mp4", thumb_path=f"thumbs/{v['id']}.jpg")
        self.store.delete(v["id"])
        self.assertIsNone(self.store.get(v["id"]))
        for rel in (row["original_path"], f"ready/{v['id']}.mp4", f"thumbs/{v['id']}.jpg"):
            self.assertFalse((self.store.dir / rel).exists(), rel)
        self.store.insert(id="vid_cloud1", source="cloud", title="C", format="mp4", state="ready")
        with self.assertRaises(VideoError) as c:
            self.store.rename("vid_cloud1", "x")
        self.assertEqual(c.exception.status, 409)
        with self.assertRaises(VideoError):
            self.store.delete("vid_cloud1")
        with self.assertRaises(VideoError) as c:
            self.store.delete("../etc")
        self.assertEqual(c.exception.status, 404)

    def test_usage_and_settings_hidden_from_settings_api(self):
        u = self.store.usage()
        self.assertEqual(u["max_upload_bytes"], 2 * vstore.GIB)
        self.assertEqual(u["upload_limit_bytes"], 2 * vstore.GIB)
        self.disk["free"] = 5 * 10**9 + 1000
        self.assertEqual(self.store.usage()["upload_limit_bytes"], 1000)
        self.assertEqual(self.store.av_offset_ms("bluetooth"), 200)
        self.assertEqual(self.store.av_offset_ms("analog"), 0)
        self.store.set_setting("video.panel_fps", 12)
        self.assertEqual(self.store.panel_fps(), 12)
        from lyra.config import DEFAULT_SETTINGS
        self.assertFalse(any(k.startswith("video.") for k in DEFAULT_SETTINGS))

    def test_abs_refuses_escape(self):
        self.assertIsNone(self.store.abs("../database/lyra.db"))
        self.assertIsNone(self.store.abs(None))


class PinTests(unittest.TestCase):
    def test_hash_verify(self):
        h = pinmod.hash_pin("1234", iterations=2000)
        self.assertTrue(h.startswith("pbkdf2_sha256$2000$"))
        self.assertNotIn("1234", h)
        self.assertTrue(pinmod.verify_pin("1234", h))
        self.assertFalse(pinmod.verify_pin("1235", h))
        self.assertFalse(pinmod.verify_pin("1234", "garbage"))
        self.assertNotEqual(h, pinmod.hash_pin("1234", iterations=2000))     # random salt
        for bad in ("123", "12a4", "123456789", None, 1234):
            self.assertFalse(pinmod.valid_pin(bad))
            if isinstance(bad, str):
                with self.assertRaises(ValueError):
                    pinmod.hash_pin(bad)

    def test_unlock_tokens_and_rate_limit(self):
        t = [1000.0]
        gate = pinmod.PinGate(clock=lambda: t[0])
        h = pinmod.hash_pin("4321", iterations=2000)
        tok = gate.unlock("4321", h, "10.0.0.5")
        self.assertTrue(gate.check(tok))
        self.assertFalse(gate.check("nope"))
        t[0] += pinmod.TOKEN_TTL_S - 1
        self.assertTrue(gate.check(tok))                    # sliding expiry
        t[0] += pinmod.TOKEN_TTL_S + 1
        self.assertFalse(gate.check(tok))
        for _ in range(pinmod.MAX_FAILURES - 1):
            with self.assertRaises(PermissionError):
                gate.unlock("0000", h, "10.0.0.5")
        with self.assertRaises(pinmod.Locked) as c:
            gate.unlock("0000", h, "10.0.0.5")
        self.assertGreater(c.exception.retry_after, 50)
        with self.assertRaises(pinmod.Locked):
            gate.unlock("4321", h, "10.0.0.5")              # even the right PIN waits
        self.assertTrue(gate.check(gate.unlock("4321", h, "10.0.0.6")))   # other client unaffected
        t[0] += pinmod.LOCKOUT_S + 1
        for _ in range(pinmod.MAX_FAILURES):
            with self.assertRaises((PermissionError, pinmod.Locked)):
                gate.unlock("0000", h, "10.0.0.5")
        self.assertGreater(gate.locked_for("10.0.0.5"), pinmod.LOCKOUT_S + 1)   # doubled
        gate.revoke_all()
        self.assertFalse(gate.check(tok))

    def test_global_lockout(self):
        t = [0.0]
        gate = pinmod.PinGate(clock=lambda: t[0])
        h = pinmod.hash_pin("4321", iterations=2000)
        for i in range(pinmod.GLOBAL_MAX):
            try:
                gate.unlock("0000", h, f"10.1.{i}.1")
            except (PermissionError, pinmod.Locked):
                pass
        with self.assertRaises(pinmod.Locked):
            gate.unlock("4321", h, "10.9.9.9")


PROBE = json.dumps({"streams": [
    {"codec_type": "video", "width": 1920, "height": 1080, "avg_frame_rate": "30000/1001", "r_frame_rate": "30000/1001"},
    {"codec_type": "audio"}], "format": {"duration": "12.5"}})


class FakeFfmpeg:
    """Pretends to be ffprobe/ffmpeg: writes the output file named last on the command line."""

    def __init__(self, probe=PROBE, fail_transcode=False, missing=False):
        self.probe, self.fail, self.missing = probe, fail_transcode, missing
        self.calls: list[list[str]] = []

    def __call__(self, cmd, on_line=None, on_start=None, timeout=None):
        self.calls.append(cmd)
        if self.missing:
            raise FileNotFoundError("ffmpeg")
        if "ffprobe" in cmd[0] or "ffprobe" in " ".join(cmd[:4]):
            return RunResult(0, self.probe, "")
        if self.fail and "-progress" in cmd:
            return RunResult(1, "", "Invalid data found when processing input\n")
        Path(cmd[-1]).write_bytes(b"out:" + Path(cmd[cmd.index("-i") + 1]).name.encode())
        if on_line:
            for us in (2_000_000, 6_000_000, 12_000_000):
                on_line(f"out_time_us={us}")
            on_line("progress=end")
        return RunResult(0, "", "")


class TranscodeTests(StoreBase):
    def test_command_lines(self):
        cmd = transcode_cmd("in.mov", "out.mp4", src_fps=29.97, fps_cap=15, threads=1, has_audio=True, prefix=[])
        s = " ".join(cmd)
        self.assertEqual(cmd[0], "ffmpeg")
        for part in ("-threads 1", "-c:v libx264", "-preset veryfast", "-crf 26", "-profile:v main",
                     "-pix_fmt yuv420p", "-c:a aac", "-b:a 128k", "-ac 2", "-movflags +faststart",
                     "-map 0:a:0?", "-g 30", "-progress pipe:1"):
            self.assertIn(part, s)
        self.assertIn("pad=480:320:(ow-iw)/2:(oh-ih)/2", panel_filter(480, 320, 29.97, 15))
        self.assertTrue(panel_filter(480, 320, 29.97, 15).endswith(",fps=15"))
        self.assertNotIn("fps=", panel_filter(480, 320, 12.0, 15))            # never raise the frame rate
        self.assertEqual(output_fps(12.0, 15), 12.0)
        self.assertEqual(output_fps(None, 15), 15.0)
        silent = transcode_cmd("a", "b", src_fps=None, fps_cap=15, threads=2, has_audio=False, prefix=["nice"])
        self.assertIn("-an", silent)
        self.assertEqual(silent[0], "nice")
        self.assertIn("scale=160:-2", " ".join(thumb_cmd("i", "o.jpg", 1.25, prefix=[])))
        self.assertEqual(probe_cmd("x")[:2], ["ffprobe", "-v"])
        self.assertEqual(parse_progress_us("out_time_us=1500000"), 1500000)
        self.assertIsNone(parse_progress_us("out_time_us=N/A"))

    def test_parse_probe(self):
        p = parse_probe(PROBE)
        self.assertEqual((p.duration_ms, p.width, p.height, p.has_video, p.has_audio), (12500, 1920, 1080, True, True))
        self.assertAlmostEqual(p.fps, 29.97, places=2)
        rot = parse_probe(json.dumps({"streams": [{"codec_type": "video", "width": 1920, "height": 1080,
                                                   "side_data_list": [{"rotation": -90}], "r_frame_rate": "25/1",
                                                   "avg_frame_rate": "0/0"}]}))
        self.assertEqual((rot.width, rot.height, rot.fps, rot.has_audio, rot.duration_ms), (1080, 1920, 25.0, False, None))
        self.assertFalse(parse_probe("not json").has_video)

    def test_worker_transcodes_and_uses_one_thread_while_music_plays(self):
        v = self.upload()
        ff = FakeFfmpeg()
        music = [True]
        tc = Transcoder(self.store, runner=ff, music_playing=lambda: music[0], prefix=[])
        self.assertTrue(tc.process_next())
        row = self.store.get(v["id"])
        self.assertEqual((row["state"], row["duration_ms"], row["fps"], row["progress"]), ("ready", 12500, 15.0, 100))
        self.assertTrue((self.store.dir / row["ready_path"]).is_file())
        self.assertTrue((self.store.dir / row["thumb_path"]).is_file())
        enc = next(c for c in ff.calls if "-progress" in c)
        self.assertEqual(enc[enc.index("-threads") + 1], "1")
        thumb = ff.calls[-1]
        self.assertEqual(thumb[thumb.index("-ss") + 1], "1.250")       # 10 % of 12.5 s
        self.assertFalse(tc.process_next())
        self.assertEqual(list(self.store.tmp.iterdir()), [])
        music[0] = False
        self.upload(name="b.mp4")
        tc.process_next()
        enc = [c for c in ff.calls if "-progress" in c][-1]
        self.assertEqual(enc[enc.index("-threads") + 1], "2")
        self.assertTrue(self.store.public(self.store.get(v["id"]))["has_thumb"])

    def test_failures_are_marked_with_reason(self):
        a = self.upload()
        Transcoder(self.store, runner=FakeFfmpeg(fail_transcode=True), prefix=[]).process_next()
        row = self.store.get(a["id"])
        self.assertEqual(row["state"], "failed")
        self.assertIn("Invalid data", row["error"])
        b = self.upload(name="b.mp4")
        Transcoder(self.store, runner=FakeFfmpeg(probe=json.dumps({"streams": [{"codec_type": "audio"}]})),
                   prefix=[]).process_next()
        self.assertIn("no video stream", self.store.get(b["id"])["error"])
        c = self.upload(name="c.mp4")
        Transcoder(self.store, runner=FakeFfmpeg(missing=True), prefix=[]).process_next()
        self.assertIn("not installed", self.store.get(c["id"])["error"])

    def test_resume_after_restart_and_attempt_cap(self):
        v = self.upload()
        self.store.update(v["id"], attempts=1)       # a run was interrupted (power loss)
        (self.store.tmp / f"{v['id']}.ready.mp4").write_bytes(b"half")
        tc = Transcoder(self.store, runner=FakeFfmpeg(), prefix=[])
        import threading
        stop = threading.Event()
        tc.wake.set()
        t = threading.Thread(target=tc.run_forever, args=(stop, 0.05))
        t.start()
        try:
            for _ in range(100):
                if self.store.get(v["id"])["state"] == "ready":
                    break
                stop.wait(0.05)
        finally:
            stop.set()
            tc.wake.set()
            t.join(5)
        self.assertEqual(self.store.get(v["id"])["state"], "ready")
        w = self.upload(name="w.mp4")
        self.store.update(w["id"], attempts=3)
        tc.process_next()
        self.assertEqual(self.store.get(w["id"])["state"], "failed")
        self.assertIn("interrupted", self.store.get(w["id"])["error"])

    def test_deleted_while_transcoding_is_discarded(self):
        v = self.upload()
        ff = FakeFfmpeg()
        store = self.store

        def runner(cmd, **kw):
            res = ff(cmd, **kw)
            if "-progress" in cmd:
                store.delete(v["id"])
            return res
        self.assertEqual(Transcoder(store, runner=runner, prefix=[]).process(store.get(v["id"])), "discarded")
        self.assertEqual(list(store.ready.iterdir()), [])
        self.assertEqual(list(store.tmp.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
