"""Video player: frames to a fake framebuffer file, frame pacing / dropping with an injected clock,
fake audio sink, music pause + "resume music", controls (tap hit-testing), control socket.
The overlay rendering test needs pygame (skipped without it)."""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from lyra.config import Paths
from lyra.db import Database
from lyra.screen.display import FbInfo
from lyra.video import player as vp
from lyra.video.control import ControlClient, ControlServer, VideoServiceError
from lyra.video.store import VideoStore

try:
    import pygame  # noqa: F401
    HAVE_PYGAME = True
except ImportError:
    HAVE_PYGAME = False

W, H = 480, 320
FRAME = W * H * 2


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t

    def sleep(self, s, ev):
        self.t += max(0.0, s)


class FakeSource:
    def __init__(self, n, start_byte=1):
        self.frames = [bytes([(start_byte + i) % 256]) * FRAME for i in range(n)]
        self.closed = False

    def read(self):
        return self.frames.pop(0) if self.frames else None

    def close(self):
        self.closed = True


class CostSink(vp.FramebufferSink):
    """Real file-backed framebuffer sink; each write costs ``cost`` seconds of the fake clock
    (models the SPI transfer that fsync waits for)."""
    clock: Clock = None
    cost = 0.0
    log: list = None

    def write(self, frame):
        super().write(frame)
        CostSink.log.append((self.clock.t, frame[len(frame) // 2]))
        self.clock.t += self.cost


class FakeAudio:
    def __init__(self):
        self.starts, self.stops = [], 0

    def start(self, path, position_ms, device, volume, delay_ms=0):
        self.starts.append({"path": path, "pos": position_ms, "device": device, "volume": volume, "delay": delay_ms})

    def stop(self):
        self.stops += 1

    def error(self):
        return None


class FakeCore:
    def __init__(self, playing=True, audio=None):
        self.playing = playing
        self.paused = self.resumed = 0
        self._audio = audio or {"output": "analog", "bluetooth": None}

    def music_playing(self):
        return self.playing

    def pause(self):
        self.paused += 1
        self.playing = False

    def resume(self):
        self.resumed += 1
        self.playing = True

    def audio(self):
        return self._audio


class FakeTranscoder:
    def __init__(self):
        self.events = []

    def pause(self):
        self.events.append("pause")

    def resume(self):
        self.events.append("resume")


class PlayerBase(unittest.TestCase):
    frames = 30

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lyra-video-player-")
        self.paths = Paths(Path(self.tmp))
        self.paths.ensure()
        self.db = Database.open(self.paths)
        self.store = VideoStore(self.db, self.paths.root)
        (self.store.ready / "vid_a.mp4").write_bytes(b"ready")
        (self.store.originals / "vid_a.mp4").write_bytes(b"orig")
        self.store.insert(id="vid_a", source="local", title="Clip A", format="mp4", state="ready",
                          ready_path="ready/vid_a.mp4", original_path="originals/vid_a.mp4",
                          fps=15.0, duration_ms=2000, has_audio=1)
        self.fb = Path(self.tmp) / "fb1"
        self.fb.write_bytes(b"\0" * FRAME)
        self.info = FbInfo(str(self.fb), "fb_ili9486", W, H, 16, W * 2)
        self.clock = Clock()
        CostSink.clock, CostSink.cost, CostSink.log = self.clock, 0.0, []
        self.audio = FakeAudio()
        self.core = FakeCore()
        self.tc = FakeTranscoder()
        self.sources = []

        def source(path, pos, w, h, fps, bpp):
            self.sources.append({"path": path, "pos": pos, "w": w, "h": h, "fps": fps, "bpp": bpp})
            return FakeSource(self.frames)
        self.player = vp.Player(self.store, self.core, panel=self.info, sink_factory=CostSink,
                                hdmi_finder=lambda: None, source_factory=source, audio=self.audio,
                                overlay=None, transcoder=self.tc, clock=self.clock, sleep=self.clock.sleep,
                                threaded=False)

    def tearDown(self):
        self.player.close()
        self.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)


class PacingTests(PlayerBase):
    def test_all_frames_written_at_file_rate_and_music_paused(self):
        st = self.player.play("vid_a")
        self.assertEqual(st["state"], "ended")                 # ran inline (threaded=False)
        self.assertEqual(self.core.paused, 1)
        self.assertTrue(st["music_was_playing"])
        self.assertEqual((st["frames_written"], st["frames_dropped"]), (30, 0))
        times = [t for t, _ in CostSink.log[:30]]
        gaps = {round(b - a, 4) for a, b in zip(times, times[1:])}
        self.assertEqual(gaps, {round(1 / 15, 4)})             # paced against the clock
        self.assertAlmostEqual(st["fps_actual"], 15.0, places=1)
        self.assertEqual(self.sources[0], {"path": str(self.store.ready / "vid_a.mp4"), "pos": 0, "w": 480,
                                           "h": 320, "fps": 15.0, "bpp": 16})
        a = self.audio.starts[0]
        self.assertEqual((a["device"], a["pos"], a["volume"], a["delay"]), ("plughw:CARD=Headphones,DEV=0", 0, 80, 0))
        self.assertEqual(self.tc.events, ["pause", "resume"])  # transcoder yields the CPU while playing
        self.assertEqual(self.fb.read_bytes(), b"\0" * FRAME)  # blanked at the end
        self.assertEqual(len(CostSink.log), 31)                # 30 frames + the blank

    def test_slow_panel_drops_frames_but_keeps_time(self):
        CostSink.cost = 0.154                                    # 480x320x16 bit over 16 MHz SPI
        st = self.player.play("vid_a")
        written, dropped = st["frames_written"], st["frames_dropped"]
        self.assertEqual(written + dropped, 30)
        self.assertGreater(dropped, 10)
        self.assertLess(written, 16)
        # playback still lasts ~2 s (the file duration), not 30 * 0.154 s
        last_write = CostSink.log[written - 1][0]
        self.assertLess(last_write - CostSink.log[0][0], 2.1)
        self.assertGreater(last_write - CostSink.log[0][0], 1.6)
        self.assertLess(st["fps_actual"], 7.0)

    def test_pacer_unit(self):
        c = Clock()
        p = vp.FramePacer(10, c, offset_s=0.2)
        p.start()
        self.assertEqual(p.plan(0)[0], "wait")
        self.assertAlmostEqual(p.plan(0)[1], 0.2)
        c.t += 0.25
        self.assertEqual(p.plan(0), ("write", 0.0))
        c.t += 0.2
        self.assertEqual(p.plan(1)[0], "drop")                 # 0.15 s late > 1 frame (0.1 s)

    def test_bluetooth_offset_and_device(self):
        self.core._audio = {"output": "bluetooth", "bluetooth": {"address": "4c:87:5d:12:34:56", "connected": True}}
        st = self.player.play("vid_a")
        self.assertEqual(self.audio.starts[0]["device"], "bluealsa:DEV=4C:87:5D:12:34:56,PROFILE=a2dp")
        self.assertEqual((st["audio_output"], st["av_offset_ms"]), ("bluetooth", 200))
        self.assertAlmostEqual(CostSink.log[0][0] - 100.0, 0.2, places=3)    # picture waits 200 ms
        self.store.set_setting("video.av_offset_ms", {"analog": -150, "bluetooth": 200})
        self.core._audio = {"output": "analog"}
        self.player.play("vid_a")
        self.assertEqual(self.audio.starts[-1]["delay"], 150)              # negative: sound waits

    def test_music_was_playing_is_sticky_until_answered(self):
        self.player.play("vid_a")
        self.assertTrue(self.player.status()["music_was_playing"])
        self.player.play("vid_a")                              # second video: music already paused
        self.assertTrue(self.player.status()["music_was_playing"])
        st = self.player.music(True)
        self.assertEqual((self.core.resumed, st["music_was_playing"]), (1, False))
        self.core.playing = False
        self.player.play("vid_a")
        self.assertFalse(self.player.status()["music_was_playing"])
        self.player.music(True)
        self.assertEqual(self.core.resumed, 1)                 # nothing to resume

    def test_not_ready_and_no_display(self):
        self.store.update("vid_a", state="processing")
        with self.assertRaises(ValueError):
            self.player.play("vid_a")
        self.store.update("vid_a", state="ready")
        self.player.panel = None
        with self.assertRaises(RuntimeError):
            self.player.play("vid_a")


class ControlTests(PlayerBase):
    frames = 3

    def test_pause_resume_seek_volume_stop(self):
        p = self.player
        p.state, p.video_id, p.duration_ms, p.position_ms = "playing", "vid_a", 60_000, 20_000
        p.title = "Clip A"
        st = p.pause()
        self.assertEqual((st["state"], st["position_ms"]), ("paused", 20_000))
        st = p.seek(delta_ms=-10_000)
        self.assertEqual((st["state"], st["position_ms"], self.sources[-1]["pos"]), ("paused", 10_000, 10_000))
        st = p.seek(position_ms=10**9)
        self.assertEqual(st["position_ms"], 59_500)            # clamped before the end
        st = p.set_volume(delta=5)
        self.assertEqual(st["volume"], 85)
        self.assertEqual(self.store.setting("video.volume"), 85)
        st = p.resume()                                        # restarts both at the position
        self.assertEqual(self.sources[-1]["pos"], 59_500)
        self.assertEqual(self.audio.starts[-1]["pos"], 59_500)
        self.assertEqual(self.audio.starts[-1]["volume"], 85)
        st = p.stop()
        self.assertEqual(st["state"], "idle")
        self.assertGreater(self.audio.stops, 0)

    def test_volume_change_restarts_audio_at_position(self):
        p = self.player
        p.state, p.video_id, p.duration_ms, p.position_ms = "playing", "vid_a", 60_000, 12_345
        p._session = vp._Session(self.store.get("vid_a"), 0)
        n = len(self.audio.starts)
        p.set_volume(volume=40)
        self.assertEqual(len(self.audio.starts), n + 1)
        self.assertEqual((self.audio.starts[-1]["pos"], self.audio.starts[-1]["volume"]), (12_345, 40))

    def test_tap_toggles_controls_and_hits_buttons(self):
        p = self.player
        L = p.layout
        p.state, p.video_id, p.duration_ms, p.position_ms = "paused", "vid_a", 60_000, 30_000
        p.controls_visible = False
        self.assertEqual(p.tap(240, 120)["action"], "show")
        self.assertTrue(p.status()["controls_visible"])
        r = L.buttons["forward"]
        self.assertEqual(p.tap(r.x + 5, r.y + 5)["action"], "forward")
        self.assertEqual(p.status()["position_ms"], 40_000)
        r = L.buttons["vol_down"]
        p.tap(r.x + 5, r.y + 5)
        self.assertEqual(self.store.setting("video.volume"), 75)
        st = p.tap(L.bar_x0 + (L.bar_x1 - L.bar_x0) // 2, L.bar_y)       # middle of the seek bar
        self.assertEqual((st["action"], st["position_ms"]), ("seek", 30_000))
        r = L.buttons["back"]
        st = p.tap(r.x + 5, r.y + 5)
        self.assertEqual((st["action"], st["state"]), ("back", "idle"))
        for name, rect in L.buttons.items():
            self.assertGreaterEqual(min(rect.w, rect.h), 44, name)

    def test_controls_hide_after_4_s_while_playing(self):
        p = self.player
        p.state, p.video_id, p.controls_visible = "playing", "vid_a", True
        p.controls_until = self.clock() + vp.CONTROLS_HIDE_S
        self.clock.t += 3.9
        self.assertTrue(p.status()["controls_visible"])
        self.clock.t += 0.2
        self.assertFalse(p.status()["controls_visible"])

    def test_overlay_bands_replace_rows(self):
        class Ov:
            def bands(self, st):
                return b"\x01" * (W * 2 * 44), b"\x02" * (W * 2 * 96)
        p = self.player
        p._overlay_cfg = Ov()
        p.controls_visible, p.controls_until = True, self.clock() + 10
        out = p._compose(b"\x07" * FRAME)
        self.assertEqual(len(out), FRAME)
        self.assertEqual(out[:W * 2 * 44], b"\x01" * (W * 2 * 44))
        self.assertEqual(out[W * 2 * 44:W * 2 * 45], b"\x07" * (W * 2))
        self.assertEqual(out[-W * 2:], b"\x02" * (W * 2))

    def test_framebuffer_sink_stride_padding(self):
        fb = Path(self.tmp) / "fb_pad"
        fb.write_bytes(b"\0" * (4 * 3 * 2 + 3 * 4))          # 4x3, stride 12 (8 used + 4 pad)
        sink = vp.FramebufferSink(FbInfo(str(fb), "BCM2708 FB", 4, 3, 16, 12), sync=True)
        sink.write(b"\x11" * 24)
        sink.close()
        raw = fb.read_bytes()
        self.assertEqual(raw[:8], b"\x11" * 8)
        self.assertEqual(raw[8:12], b"\0" * 4)
        self.assertEqual(raw[12:20], b"\x11" * 8)

    def test_bench_and_hdmi_discovery(self):
        r = vp.bench(self.info, frames=10, sync=False)
        self.assertEqual((r["frames"], r["width"], r["bpp"]), (10, 480, 16))
        self.assertGreater(r["fps"], 0)
        with tempfile.TemporaryDirectory() as d:
            for fb, name, size, bpp in (("fb0", "vc4drmfb", "1920,1080", 32), ("fb1", "fb_ili9486", "480,320", 16)):
                n = Path(d) / fb
                n.mkdir()
                (n / "name").write_text(name)
                (n / "virtual_size").write_text(size)
                (n / "bits_per_pixel").write_text(str(bpp))
            info = vp.find_hdmi_framebuffer(d, "/dev")
            self.assertEqual((os.path.basename(info.path), info.width, info.bpp), ("fb0", 1920, 32))

    def test_hdmi_output_uses_original(self):
        hdmi_fb = Path(self.tmp) / "fb0"
        hdmi_fb.write_bytes(b"\0" * (64 * 48 * 4))
        self.player.hdmi_finder = lambda: FbInfo(str(hdmi_fb), "vc4drmfb", 64, 48, 32, 256)
        self.store.set_setting("video.output", "hdmi")
        st = self.player.play("vid_a")
        self.assertEqual(st["output"], "hdmi")
        self.assertEqual(self.sources[-1]["path"], str(self.store.originals / "vid_a.mp4"))
        self.assertEqual((self.sources[-1]["w"], self.sources[-1]["bpp"]), (64, 32))

    def test_decoder_and_audio_command_lines(self):
        cmd = vp.video_decode_cmd("r.mp4", 12_500, 480, 320, 15, 16)
        s = " ".join(cmd)
        self.assertIn("-ss 12.500", s)
        self.assertIn("-pix_fmt rgb565le -f rawvideo pipe:1", s)
        self.assertIn("fps=15", s)
        self.assertIn("-pix_fmt bgr0", " ".join(vp.video_decode_cmd("r", 0, 1920, 1080, 30, 32)))
        a = " ".join(vp.audio_play_cmd("r.mp4", 1000, "plughw:CARD=Headphones,DEV=0", 50, 120))
        self.assertIn("-af adelay=120:all=1,volume=0.50", a)
        self.assertTrue(a.endswith("-f alsa plughw:CARD=Headphones,DEV=0"))


class SocketTests(PlayerBase):
    frames = 2

    def test_control_socket_roundtrip(self):
        from lyra.video.__main__ import _handler

        class Tc(FakeTranscoder):
            import threading as _t
            wake = _t.Event()

            def status(self):
                return {}
        tc = Tc()
        srv = ControlServer("tcp:127.0.0.1:0", _handler(self.player, tc, self.store)).start()
        try:
            c = ControlClient(srv.bound)
            self.assertEqual(c.call("status")["state"], "idle")
            st = c.call("play", video_id="vid_a")
            self.assertEqual((st["state"], st["frames_written"]), ("ended", 2))
            with self.assertRaises(VideoServiceError) as e:
                c.call("play", video_id="vid_nope")
            self.assertEqual(e.exception.code, "not_found")
            with self.assertRaises(VideoServiceError) as e:
                c.call("frobnicate")
            self.assertEqual(e.exception.code, "bad_request")
            self.assertEqual(c.call("kick"), {"queued": 0})
            self.assertTrue(tc.wake.is_set())
        finally:
            srv.stop()
        with self.assertRaises(VideoServiceError):
            ControlClient(srv.bound, timeout=1).call("status")


@unittest.skipUnless(HAVE_PYGAME, "pygame not installed (pip install pygame / apt install python3-pygame)")
class OverlayRenderTests(unittest.TestCase):
    def test_bands_have_panel_geometry(self):
        L = vp.ControlsLayout()
        r = vp.OverlayRenderer(L, 16)
        top, bottom = r.bands({"title": "A very long title " * 5, "state": "playing", "position_ms": 61_000,
                               "duration_ms": 3_600_000, "volume": 70})
        self.assertEqual(len(top), W * 2 * L.top_h)
        self.assertEqual(len(bottom), W * 2 * (H - L.bottom_y))
        self.assertIs(r.bands({"title": "A very long title " * 5, "state": "playing", "position_ms": 61_400,
                               "duration_ms": 3_600_000, "volume": 70})[0], top)     # cached per second
        self.assertNotEqual(set(bottom), {0})
        self.assertEqual(len(r.full_panel({"state": "paused"}, "Playing on HDMI")), FRAME)


if __name__ == "__main__":
    unittest.main()
