"""Integration: the exact ffmpeg/ffprobe command lines of lyra.video with a REAL ffmpeg.

Skipped when ffmpeg/ffprobe are not on PATH. Verified in Debian trixie (ffmpeg 7.1)::

    docker run --rm -v "$PWD:/src" -w /src/pi debian:trixie bash -c \
      "apt-get update -qq && apt-get install -y -qq ffmpeg python3 >/dev/null && \
       python3 -m unittest -v tests.test_video_ffmpeg"

Generates a 640x360 30 fps test video with a sine tone (lavfi testsrc), runs the transcoder
worker on it (panel profile, thumbnail, duration), decodes the result to raw RGB565 frames with
the player's decoder command, plays it through the Player into a framebuffer *file* with the real
monotonic clock, and runs the audio command with the ALSA output swapped for ``-f null``.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from lyra.config import Paths
from lyra.db import Database
from lyra.screen.display import FbInfo
from lyra.video import player as vp
from lyra.video.store import VideoStore
from lyra.video.transcode import Transcoder, run_process

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def make_source(path: Path, seconds: int = 4, size: str = "640x360", rate: int = 30) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", f"testsrc=size={size}:rate={rate}:duration={seconds}",
                    "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)], check=True)


def probe(path: Path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format",
                          str(path)], check=True, capture_output=True, text=True).stdout
    return json.loads(out)


class NullAudio:
    def start(self, *a, **k):
        pass

    def stop(self):
        pass

    def error(self):
        return None


class Core:
    def music_playing(self):
        return False

    def pause(self):
        pass

    def audio(self):
        return {"output": "analog"}


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg/ffprobe not installed (apt install ffmpeg); see the docker command above")
class RealFfmpegTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lyra-ffmpeg-")
        self.paths = Paths(Path(self.tmp))
        self.paths.ensure()
        self.db = Database.open(self.paths)
        self.store = VideoStore(self.db, self.paths.root)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def ingest(self, src: Path, name: str):
        with open(src, "rb") as f:
            return self.store.ingest(f.read, src.stat().st_size, name)

    def test_transcode_decode_play(self):
        src = Path(self.tmp) / "src.mp4"
        make_source(src, seconds=4)
        v = self.ingest(src, "Test pattern.mp4")
        tc = Transcoder(self.store, runner=run_process)
        t0 = time.monotonic()
        self.assertEqual(tc.process(self.store.get(v["id"])), "ready")
        elapsed = time.monotonic() - t0
        row = self.store.get(v["id"])
        self.assertEqual(row["state"], "ready", row["error"])
        self.assertAlmostEqual(row["duration_ms"], 4000, delta=150)
        self.assertEqual((row["width"], row["height"], row["fps"], row["has_audio"]), (640, 360, 15.0, 1))
        ready = self.store.dir / row["ready_path"]
        info = probe(ready)
        vs = next(s for s in info["streams"] if s["codec_type"] == "video")
        au = next(s for s in info["streams"] if s["codec_type"] == "audio")
        self.assertEqual((vs["codec_name"], vs["width"], vs["height"], vs["r_frame_rate"], vs["profile"]),
                         ("h264", 480, 320, "15/1", "Main"))
        self.assertEqual((au["codec_name"], au["channels"], au["sample_rate"]), ("aac", 2, "48000"))
        self.assertEqual(ready.read_bytes()[4:8], b"ftyp")
        with open(ready, "rb") as f:                       # faststart: moov before mdat
            head = f.read(4096)
        self.assertLess(head.find(b"moov"), head.find(b"mdat") if b"mdat" in head else 10**9)
        thumb = self.store.dir / row["thumb_path"]
        t = next(s for s in probe(thumb)["streams"])
        self.assertEqual((t["codec_name"], t["width"]), ("mjpeg", 160))
        # letterbox: 640x360 (16:9) in 480x320 -> 480x270 picture, black bars top and bottom
        frames = vp.FfmpegFrameSource(vp.video_decode_cmd(str(ready), 1000, 480, 320, 15, 16), 480 * 320 * 2)
        n, first = 0, None
        while True:
            fr = frames.read()
            if fr is None:
                break
            first = first or fr
            n += 1
        frames.close()
        self.assertAlmostEqual(n, 45, delta=2)             # 3 s left at 15 fps
        self.assertEqual(first[:480 * 2 * 20], bytes(480 * 2 * 20))           # top bar black
        self.assertNotEqual(first[480 * 2 * 160:480 * 2 * 161], bytes(480 * 2))  # picture in the middle
        print(f"\n[measured, this machine] transcode of a 4 s 640x360 30 fps clip: {elapsed:.2f} s "
              f"({4 / elapsed:.1f}x realtime)")

        fb = Path(self.tmp) / "fb"
        fb.write_bytes(bytes(480 * 320 * 2))
        p = vp.Player(self.store, Core(), panel=FbInfo(str(fb), "fb_test", 480, 320, 16, 960),
                      hdmi_finder=lambda: None, audio=NullAudio(), overlay=None, threaded=False)
        t0 = time.monotonic()
        st = p.play(v["id"], 2000)
        wall = time.monotonic() - t0
        p.close()
        self.assertEqual(st["state"], "ended")
        self.assertAlmostEqual(st["frames_written"] + st["frames_dropped"], 30, delta=2)
        self.assertGreater(wall, 1.7)                      # paced in real time (2 s of video)
        self.assertLess(wall, 4.0)

    def test_audio_command_and_bad_input(self):
        src = Path(self.tmp) / "src.mkv"
        make_source(src, seconds=2, size="320x240", rate=10)
        cmd = vp.audio_play_cmd(str(src), 500, "plughw:CARD=Headphones,DEV=0", 60, 100)
        cmd = cmd[:-3] + ["-f", "null", "-"]               # no sound card in CI: same chain, null sink
        self.assertEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
        v = self.ingest(src, "low fps.mkv")
        Transcoder(self.store, runner=run_process).process(self.store.get(v["id"]))
        row = self.store.get(v["id"])
        self.assertEqual((row["state"], row["fps"]), ("ready", 10.0))   # never raised to 15
        bad = Path(self.tmp) / "bad.mp4"
        bad.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 5000)
        b = self.ingest(bad, "bad.mp4")
        Transcoder(self.store, runner=run_process).process(self.store.get(b["id"]))
        row = self.store.get(b["id"])
        self.assertEqual(row["state"], "failed")
        self.assertTrue(row["error"])


if __name__ == "__main__":
    unittest.main()
