"""Local API /api/videos/* through a real ThreadingHTTPServer (ApiTestBase) -> routes_video ->
control socket (loopback TCP in tests) -> Player with a fake framebuffer file / audio sink."""
from __future__ import annotations

import http.client
import urllib.parse
import json
import unittest
from pathlib import Path

from lyra.screen.display import FbInfo
from lyra.video import pin as pinmod
from lyra.video.__main__ import _handler
from lyra.video.control import ControlClient, ControlServer
from lyra.video.player import Player
from lyra.video.transcode import Transcoder

from tests.test_api_server import ApiTestBase
from tests.test_video_player import CostSink, FakeAudio, FakeCore, FakeSource, Clock
from tests.test_video_store import MP4_HEAD, FakeFfmpeg, Usage


class VideoEnv:
    """Mixin for ApiTestBase subclasses: control socket + Player fakes behind routes_video."""

    def video_setup(self):
        self.vr = self.api.videos
        self.disk = {"total": 100 * 10**9, "free": 50 * 10**9}
        self.vr.store.disk_usage = lambda _p: Usage(self.disk["total"], self.disk["free"])
        self.store = self.vr.store
        fb = Path(self.env.tmp) / "fb1"
        fb.write_bytes(b"\0" * 480 * 320 * 2)
        self.clock = Clock()
        CostSink.clock, CostSink.cost, CostSink.log = self.clock, 0.0, []
        self.core = FakeCore()
        self.player = Player(self.store, self.core, panel=FbInfo(str(fb), "fb_ili9486", 480, 320, 16, 960),
                             sink_factory=CostSink, hdmi_finder=lambda: None, audio=FakeAudio(), overlay=None,
                             source_factory=lambda *a: FakeSource(5), clock=self.clock, sleep=self.clock.sleep,
                             threaded=False)
        self.tc = Transcoder(self.store, runner=FakeFfmpeg(), prefix=[])
        self.ctl = ControlServer("tcp:127.0.0.1:0", _handler(self.player, self.tc, self.store)).start()
        self.vr.control = ControlClient(self.ctl.bound)

    def video_teardown(self):
        self.ctl.stop()
        self.player.close()

    def raw_upload(self, data, name="Trip.mp4", length=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=10)
        h = {"Host": "lyra.local", "X-Lyra-Local": "1", "Content-Type": "application/octet-stream",
             "Content-Length": str(len(data) if length is None else length), **(headers or {})}
        try:
            c.putrequest("POST", "/api/videos/upload?filename=" + urllib.parse.quote(name))
            for k, v in h.items():
                c.putheader(k, v)
            c.endheaders()
            try:
                c.send(data)
            except OSError:
                pass
            r = c.getresponse()
            return r.status, json.loads(r.read() or b"null")
        finally:
            c.close()

    def upload_ready(self, name="Trip.mp4"):
        s, v = self.raw_upload(MP4_HEAD + b"v" * 20_000, name)
        self.assertEqual(s, 201, v)
        self.tc.process_next()
        return v


class VideoApiTests(VideoEnv, ApiTestBase):
    def setUp(self):
        super().setUp()
        self.video_setup()

    def tearDown(self):
        self.video_teardown()
        super().tearDown()

    def test_list_upload_transcode_play(self):
        s, js, _, _ = self.req("GET", "/api/videos")
        self.assertEqual(s, 200)
        for k in ("items", "free_bytes", "max_upload_bytes", "upload_limit_bytes", "pin_enabled"):
            self.assertIn(k, js)
        self.assertEqual((js["items"], js["pin_enabled"], js["max_upload_bytes"]), ([], False, 2 * 1024 ** 3))
        s, v = self.raw_upload(MP4_HEAD + b"v" * 20_000)
        self.assertEqual((s, v["state"], v["title"]), (201, "processing", "Trip"))
        self.assertTrue(self.tc.wake.is_set())                    # kicked the transcoder
        s, js, _, _ = self.req("POST", f"/api/videos/{v['id']}/play", {})
        self.assertEqual(s, 409)
        self.tc.process_next()
        s, js, _, _ = self.req("GET", "/api/videos")
        self.assertEqual((js["items"][0]["state"], js["items"][0]["has_thumb"]), ("ready", True))
        s, _, h, body = self.req("GET", f"/api/videos/{v['id']}/thumb")
        self.assertEqual((s, h["content-type"]), (200, "image/jpeg"))
        self.assertTrue(body.startswith(b"out:"))
        s, js, _, _ = self.req("POST", f"/api/videos/{v['id']}/play", {})
        self.assertEqual((s, js["state"], js["frames_written"], js["music_was_playing"]), (200, "ended", 5, True))
        s, js, _, _ = self.req("GET", "/api/videos/player")
        for k in ("state", "video_id", "position_ms", "duration_ms", "music_was_playing"):
            self.assertIn(k, js)
        self.assertEqual((js["video_id"], js["available"]), (v["id"], True))
        s, js, _, _ = self.req("POST", "/api/videos/player/music", {"resume": True})
        self.assertEqual((s, js["music_was_playing"], self.core.resumed), (200, False, 1))

    def test_player_controls_validation(self):
        v = self.upload_ready()
        self.player.state, self.player.video_id, self.player.duration_ms = "paused", v["id"], 60_000
        self.player.position_ms = 30_000
        s, js, _, _ = self.req("POST", "/api/videos/player/seek", {"delta_ms": 10_000})
        self.assertEqual((s, js["position_ms"]), (200, 40_000))
        self.assertEqual(self.req("POST", "/api/videos/player/seek", {})[0], 422)
        self.assertEqual(self.req("POST", "/api/videos/player/volume", {"volume": 101})[0], 422)
        s, js, _, _ = self.req("POST", "/api/videos/player/volume", {"volume": 30})
        self.assertEqual(js["volume"], 30)
        s, js, _, _ = self.req("POST", "/api/videos/player/tap", {"x": 240, "y": 100})
        self.assertEqual(s, 200)
        self.assertIn("action", js)
        self.assertEqual(self.req("POST", "/api/videos/player/tap", {"x": "a", "y": 1})[0], 422)
        self.assertEqual(self.req("POST", "/api/videos/player/stop", {})[1]["state"], "idle")
        self.assertEqual(self.req("POST", "/api/videos/player/stop", {}, local=False)[0], 403)   # CSRF header

    def test_upload_rejected_before_body_is_read(self):
        self.store.set_setting("video.max_upload_bytes", 10_000)
        s, js = self.raw_upload(b"x" * 10, length=10_001)       # body never sent: answered immediately
        self.assertEqual((s, js["error"]["code"]), (413, "payload_too_large"))
        self.store.set_setting("video.max_upload_bytes", 10**12)
        self.disk["free"] = 5 * 10**9 + 1000
        s, js = self.raw_upload(b"x" * 10, length=50_000_000)
        self.assertEqual((s, js["error"]["code"]), (507, "storage_full"))
        s, js = self.raw_upload(b"x" * 10, name="notes.txt")
        self.assertEqual(s, 415)
        self.disk["free"] = 50 * 10**9
        s, js = self.raw_upload(b"<html>" + b"z" * 1000)
        self.assertEqual((s, js["error"]["code"]), (415, "unsupported_media_type"))
        # client aborts mid-body: half the bytes, then the connection is closed
        import socket
        import time
        sk = socket.create_connection(("127.0.0.1", self.server.port), timeout=10)
        sk.sendall(b"POST /api/videos/upload?filename=a.mp4 HTTP/1.1\r\nHost: lyra.local\r\nX-Lyra-Local: 1\r\n"
                   b"Content-Length: 1000000\r\n\r\n" + MP4_HEAD + b"x" * 300_000)
        sk.shutdown(socket.SHUT_WR)
        resp = sk.recv(4096)
        sk.close()
        self.assertIn(b" 400 ", resp.split(b"\r\n")[0])
        for _ in range(50):
            if not list(self.store.tmp.iterdir()):
                break
            time.sleep(0.05)
        self.assertEqual(list(self.store.tmp.iterdir()), [])
        self.assertEqual(list(self.store.originals.iterdir()), [])
        self.assertEqual(self.req("GET", "/api/videos")[1]["items"], [])

    def test_rename_delete(self):
        v = self.upload_ready()
        s, js, _, _ = self.req("PATCH", f"/api/videos/{v['id']}", {"title": "Summer"})
        self.assertEqual((s, js["title"]), (200, "Summer"))
        self.assertEqual(self.req("PATCH", f"/api/videos/{v['id']}", {"title": ""})[0], 422)
        self.assertEqual(self.req("PATCH", f"/api/videos/{v['id']}", {"name": "x"})[0], 422)
        s, js, _, _ = self.req("DELETE", f"/api/videos/{v['id']}", {})
        self.assertEqual((s, js["deleted"]), (200, True))
        self.assertEqual(self.req("DELETE", f"/api/videos/{v['id']}", {})[0], 404)
        self.assertEqual(self.req("GET", f"/api/videos/{v['id']}/thumb")[0], 404)
        self.assertEqual([p for p in self.store.dir.rglob("*") if p.is_file()], [])

    def test_pin_unlock_rate_limit(self):
        v = self.upload_ready()
        self.assertEqual(self.req("POST", "/api/videos/pin", {"pin": "12a4"})[0], 422)
        s, js, _, _ = self.req("POST", "/api/videos/pin", {"pin": "2468"})
        self.assertEqual((s, js["pin_enabled"]), (200, True))
        tok = js["token"]
        self.assertNotIn("2468", json.dumps(self.store.setting("video.pin_hash")))
        s, js, _, _ = self.req("GET", "/api/videos")
        self.assertEqual((s, js["error"]["code"]), (401, "videos_locked"))
        self.assertEqual(self.req("GET", f"/api/videos/{v['id']}/thumb")[0], 401)
        self.assertEqual(self.req("POST", f"/api/videos/{v['id']}/play", {})[0], 401)
        self.assertEqual(self.raw_upload(MP4_HEAD + b"x" * 10)[0], 401)
        s, js, _, _ = self.req("GET", "/api/videos?t=" + tok)
        self.assertEqual((s, js["pin_enabled"]), (200, True))
        s, js, _, _ = self.req("PATCH", f"/api/videos/{v['id']}", {"title": "Locked"},
                               headers={"X-Lyra-Videos-Token": tok})
        self.assertEqual(s, 200)
        s, js, _, _ = self.req("GET", "/api/videos/player")         # player status stays open, no title
        self.assertEqual(s, 200)
        self.assertNotIn("title", js)
        s, js, _, _ = self.req("POST", "/api/videos/unlock", {"pin": "2468"})
        self.assertEqual(s, 200)
        self.assertTrue(js["token"])
        for _ in range(pinmod.MAX_FAILURES - 1):
            s, js, _, _ = self.req("POST", "/api/videos/unlock", {"pin": "0000"})
            self.assertEqual((s, js["error"]["code"]), (401, "wrong_pin"))
        s, js, h, _ = self.req("POST", "/api/videos/unlock", {"pin": "0000"})
        self.assertEqual(s, 429)
        self.assertIn("retry-after", h)
        self.assertEqual(self.req("POST", "/api/videos/unlock", {"pin": "2468"})[0], 429)
        self.vr.gate = pinmod.PinGate()
        tok = self.req("POST", "/api/videos/unlock", {"pin": "2468"})[1]["token"]
        self.assertEqual(self.req("POST", "/api/videos/pin", {"pin": None, "current_pin": "1111"})[0], 401)
        s, js, _, _ = self.req("POST", "/api/videos/pin", {"pin": None, "current_pin": "2468"})
        self.assertEqual((s, js["pin_enabled"]), (200, False))
        self.assertEqual(self.req("GET", "/api/videos")[0], 200)

    def test_settings_and_section_not_advertised(self):
        s, js, _, _ = self.req("GET", "/api/videos/settings")
        self.assertEqual(js["av_offset_ms"], {"analog": 0, "bluetooth": 200})
        s, js, _, _ = self.req("PATCH", "/api/videos/settings", {"panel_fps": 10, "av_offset_ms": {"bluetooth": 250},
                                                                 "output": "hdmi"})
        self.assertEqual((s, js["panel_fps"], js["av_offset_ms"]["bluetooth"], js["output"]), (200, 10, 250, "hdmi"))
        self.assertEqual(self.req("PATCH", "/api/videos/settings", {"output": "tv"})[0], 422)
        for path in ("/api/settings", "/api/status"):
            s, js, _, body = self.req("GET", path)
            self.assertEqual(s, 200)
            self.assertNotIn(b"video", body.lower(), path)

    def test_player_unavailable(self):
        self.ctl.stop()
        s, js, _, _ = self.req("GET", "/api/videos/player")
        self.assertEqual((s, js["state"], js["available"]), (200, "idle", False))
        v = self.upload_ready()
        s, js, _, _ = self.req("POST", f"/api/videos/{v['id']}/play", {})
        self.assertEqual((s, js["error"]["code"]), (503, "unavailable"))
        self.ctl = ControlServer("tcp:127.0.0.1:0", _handler(self.player, self.tc, self.store)).start()


if __name__ == "__main__":
    unittest.main()
