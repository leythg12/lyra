"""Touchscreen Videos page (lyra.screen.videos) against the real local API + control socket + player
fakes: render with thumbnails, tap -> play, taps forwarded while a video plays, end -> back to the
UI with "Resume music?", PIN prompt with the on-screen keyboard. Needs pygame."""
from __future__ import annotations

import os
import time
import unittest

from lyra.screen import display
from lyra.screen.api_client import LocalApi
from lyra.screen.touch import Calibration

from tests.test_api_server import ApiTestBase
from tests.test_video_api import VideoEnv

try:
    import pygame  # noqa: F401
    HAVE_PYGAME = True
except ImportError:
    HAVE_PYGAME = False


@unittest.skipUnless(HAVE_PYGAME, "pygame not installed (pip install pygame / apt install python3-pygame)")
class VideoScreenTests(VideoEnv, ApiTestBase):

    def setUp(self):
        os.environ["SDL_VIDEODRIVER"] = "dummy"
        os.environ["SDL_AUDIODRIVER"] = "dummy"
        super().setUp()
        self.video_setup()
        from lyra.screen.ui import App
        self.app = App(LocalApi(f"http://127.0.0.1:{self.server.port}"), display.NullWriter(),
                       calibration=Calibration.default(), systemctl=lambda a: None)
        self.app.start_poller()
        self.wait(lambda: self.app.connected)

    def tearDown(self):
        self.app.stop()
        self.video_teardown()
        super().tearDown()

    def wait(self, cond, timeout=8.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.app.process_results()
            if not self.app.video_active:
                self.app.render()
            if cond():
                return
            time.sleep(0.03)
        self.fail("condition not reached")

    def page(self):
        from lyra.screen.videos import VideosPage
        return next((o for o in self.app.overlays if isinstance(o, VideosPage)), None)

    def test_page_play_end_resume_music(self):
        from lyra.screen import videos
        from lyra.screen.ui import Dialog
        v = self.upload_ready("Beach day.mp4")
        videos.open_videos(self.app)
        self.wait(lambda: self.page() and self.page().list.rows)
        row = self.page().list.rows[0]
        self.assertEqual((row.data["title"], row.data["state"]), ("Beach day", "ready"))
        self.wait(lambda: any(k.startswith(v["id"]) and img is not None
                              for k, img in videos.state(self.app).thumbs.items()) or
                  videos.state(self.app).thumbs)              # thumb fetched (fake bytes -> None is fine)
        self.app.render()
        # touch targets of the page are >= 44 px
        for h in self.app.hits:
            if h.on_tap and h.feedback:
                self.assertGreaterEqual(h.rect.height, 44, h.rect)
        self.app.dispatch(__import__("lyra.screen.touch", fromlist=["Gesture"]).Gesture(
            "down", 200, 76, start_x=200, start_y=76))
        self.app.dispatch(__import__("lyra.screen.touch", fromlist=["Gesture"]).Gesture(
            "tap", 200, 76, start_x=200, start_y=76))
        self.assertTrue(self.app.video_active)               # presenting stops before the first frame
        self.wait(lambda: self.player.frames_written == 5)
        self.assertEqual(self.core.paused, 1)
        self.app.present()                                    # no-op while the video owns the panel
        videos.poll(self.app, now=time.monotonic() + 10)
        self.wait(lambda: not self.app.video_active)
        dlg = self.app.overlays[-1]
        self.assertIsInstance(dlg, Dialog)
        self.assertEqual(dlg.title, "Resume music?")
        self.app.close_overlay(dlg, dlg.buttons[1][1])        # "Resume"
        self.wait(lambda: self.core.resumed == 1)
        self.assertIsNotNone(self.page())                     # back on the Videos page

    def test_forward_tap_and_external_start(self):
        from lyra.screen import videos
        v = self.upload_ready()
        p = self.player
        p.state, p.video_id, p.duration_ms, p.position_ms, p.controls_visible = "paused", v["id"], 60_000, 0, False
        videos.poll(self.app, now=time.monotonic() + 10)       # started elsewhere (web UI)
        self.wait(lambda: self.app.video_active)
        videos.forward_tap(self.app, 240, 120)
        self.wait(lambda: p.controls_visible)
        r = p.layout.buttons["back"]
        videos.forward_tap(self.app, r.x + 5, r.y + 5)        # back -> stop -> UI returns
        self.wait(lambda: not self.app.video_active)

    def test_pin_prompt(self):
        from lyra.screen import videos
        from lyra.screen.ui import Keyboard
        self.upload_ready()
        self.req("POST", "/api/videos/pin", {"pin": "2468"})
        videos.open_videos(self.app)
        self.wait(lambda: any(isinstance(o, Keyboard) for o in self.app.overlays))
        kb = next(o for o in self.app.overlays if isinstance(o, Keyboard))
        self.assertTrue(kb.masked)
        kb.text = "1111"
        self.app.close_overlay(kb, lambda: kb.on_done(kb.text))
        self.wait(lambda: any(isinstance(o, Keyboard) for o in self.app.overlays))   # wrong: asked again
        kb = next(o for o in self.app.overlays if isinstance(o, Keyboard))
        kb.text = "2468"
        self.app.close_overlay(kb, lambda: kb.on_done(kb.text))
        self.wait(lambda: self.page() and self.page().list.rows)
        self.assertTrue(videos.state(self.app).token)

    def test_leaving_returns_to_previous_screen(self):
        from lyra.screen import videos
        self.app.goto("settings")
        videos.open_videos(self.app)
        self.wait(lambda: self.page() is not None and not self.page().loading)
        self.app.close_overlay(self.page())
        self.assertEqual(self.app.screen.name, "settings")
        self.assertIsNone(self.page())


if __name__ == "__main__":
    unittest.main()
