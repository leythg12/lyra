"""lyra-screen (touchscreen UI) and the lyra-core endpoints it relies on.

Pure-Python parts (Wi-Fi/nmcli parsing, touch calibration + gestures, framebuffer discovery and
dirty-band writes, API client, Bluetooth wrapper) run everywhere. UI tests need pygame and are
skipped without it (on the Pi: apt install python3-pygame; on a PC: pip install pygame).
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from lyra.bluetooth import parse
from lyra.screen import bluetooth as sbt
from lyra.screen import display, touch, wifi
from lyra.screen.api_client import ApiError, LocalApi, Unreachable
from lyra.screen.touch import Calibration, Gesture, GestureRecognizer

from tests.test_api_server import SPEAKER, ApiTestBase

try:
    import pygame  # noqa: F401
    HAVE_PYGAME = True
except ImportError:
    HAVE_PYGAME = False


# ---- lyra-core additions ----------------------------------------------------------------------
class BatteryParseTests(unittest.TestCase):
    def test_battery_percentage_parsed(self):
        info = ("Device 00:1B:66:A1:B2:C3 (public)\n\tName: MOMENTUM 4\n\tPaired: yes\n\tConnected: yes\n"
                "\tUUID: Audio Sink (0000110b-0000-1000-8000-00805f9b34fb)\n\tBattery Percentage: 0x50 (80)\n")
        self.assertEqual(parse.parse_info(info)["battery"], 80)

    def test_battery_hex_only_and_absent(self):
        self.assertEqual(parse.parse_info("Device 00:1B:66:A1:B2:C3\n\tBattery Percentage: 0x64\n")["battery"], 100)
        self.assertIsNone(parse.parse_info("Device 00:1B:66:A1:B2:C3\n\tName: X\n")["battery"])


class CoreEndpointTests(ApiTestBase):
    def setUp(self):
        super().setUp()
        for i, artist in enumerate(("ABBA", "Beatles", "Coldplay", "2Cellos")):
            self.env.add_track(f"x{i}", title=f"T{i}", artist=artist, album=f"{artist} Album")

    def test_artists_paging_and_prefix(self):
        s, js, _, _ = self.req("GET", "/api/artists")
        self.assertEqual(s, 200)
        everything = [a["artist"] for a in js["items"]]
        self.assertEqual(js["total"], len(everything))
        s, js, _, _ = self.req("GET", "/api/artists?limit=2&offset=1")
        self.assertEqual([a["artist"] for a in js["items"]], everything[1:3])
        self.assertEqual(js["total"], len(everything))
        s, js, _, _ = self.req("GET", "/api/artists?prefix=b")
        self.assertEqual([a["artist"] for a in js["items"]], ["Band", "Beatles"])
        s, js, _, _ = self.req("GET", "/api/artists?prefix=%23")
        self.assertEqual([a["artist"] for a in js["items"]], ["2Cellos"])
        s, js, _, _ = self.req("GET", "/api/artists?prefix=%25")       # LIKE wildcard is escaped
        self.assertEqual(js["items"], [])

    def test_albums_paging(self):
        s, js, _, _ = self.req("GET", "/api/albums?limit=1&prefix=C")
        self.assertEqual([a["album"] for a in js["items"]], ["Coldplay Album"])
        self.assertEqual(js["total"], 1)
        s, js, _, _ = self.req("GET", "/api/albums?limit=0")
        self.assertEqual(s, 422)

    def test_bluetooth_power_off_on(self):
        self.req("POST", "/api/bluetooth/pair", {"address": SPEAKER})
        s, js, _, _ = self.req("POST", "/api/bluetooth/power", {"on": False})
        self.assertEqual(s, 200)
        self.assertEqual((js["adapter"]["powered"], js["adapter"]["enabled"]), (False, False))
        self.assertFalse(self.bt_backend.devs[SPEAKER].connected)
        self.bt.tick()                                  # monitor must not power it back on
        self.assertFalse(self.bt_backend.powered)
        self.assertEqual(self.env.db.get_setting("bluetooth.enabled"), False)
        s, js, _, _ = self.req("POST", "/api/bluetooth/power", {"on": True})
        self.assertEqual((js["adapter"]["powered"], js["adapter"]["enabled"]), (True, True))
        s, js, _, _ = self.req("POST", "/api/bluetooth/power", {"on": "yes"})
        self.assertEqual(s, 422)

    def test_device_list_reports_battery(self):
        self.bt_backend.devs[SPEAKER].battery = 64
        self.req("POST", "/api/bluetooth/pair", {"address": SPEAKER})
        _, js, _, _ = self.req("GET", "/api/bluetooth/devices")
        dev = next(d for d in js["items"] if d["address"] == SPEAKER)
        self.assertEqual(dev["battery"], 64)


# ---- api client + bluetooth wrapper against the real local API ----------------------------------
class ScreenClientTests(ApiTestBase):
    def setUp(self):
        super().setUp()
        self.client = LocalApi(f"http://127.0.0.1:{self.server.port}")

    def test_player_and_library(self):
        self.assertIn("state", self.client.player())
        self.assertEqual(self.client.artists(0, 10)["total"], 1)
        tracks = self.client.tracks(0, 2, album="Record")
        self.assertEqual([t["title"] for t in tracks["items"]], ["Song 0", "Song 1"])
        st = self.client.play(context="playlist:pl_1", start_index=1)
        self.assertEqual(st["state"], "playing")
        self.assertEqual(self.client.set_volume(150)["volume"], 100)
        self.assertEqual(self.client.artwork("t1"), b"\xff\xd8\xff\xe0jpegdata")
        self.assertIsNone(self.client.artwork("t2"))

    def test_errors(self):
        with self.assertRaises(ApiError) as cm:
            self.client.set_output("bluetooth")          # nothing connected
        self.assertEqual(cm.exception.status, 409)
        with self.assertRaises(Unreachable):
            LocalApi("http://127.0.0.1:9", timeout=1).player()

    def test_bluetooth_control_pair_steps(self):
        bt = sbt.BluetoothControl(self.client)
        bt.scan(5)
        self.bt.wait_scan(5)
        res = bt.pair(SPEAKER)
        self.assertEqual(res.steps, [("Pair", True), ("Trust", True), ("Connect", True)])
        self.assertIsNone(res.error)
        self.assertEqual(bt.state().connected.address, SPEAKER)
        self.assertEqual(self.client.audio()["output"], "bluetooth")   # core switched the output
        bt.disconnect(SPEAKER)
        self.assertIsNone(bt.state().connected)
        bt.set_power(False)
        st = bt.state()
        self.assertFalse(st.enabled or st.powered)
        self.bt_backend.set_refuse_pairing("00:1B:66:A1:B2:C3")
        bt.set_power(True)
        res = bt.pair("00:1B:66:A1:B2:C3")
        self.assertFalse(res.paired)
        self.assertIn("pairing mode", res.error)


# ---- touch --------------------------------------------------------------------------------------
class TouchTests(unittest.TestCase):
    TARGETS = [(32, 32), (448, 32), (448, 288), (32, 288)]

    def test_calibration_detects_swapped_and_inverted_axes(self):
        # panel rotated 90°: screen x follows raw Y (inverted), screen y follows raw X
        def raw_for(sx, sy):
            return (200 + sy / 320 * 3700, 3900 - sx / 480 * 3700)
        raw = [raw_for(*t) for t in self.TARGETS]
        cal = Calibration.from_points(raw, [tuple(map(float, t)) for t in self.TARGETS])
        self.assertEqual((cal.x.source, cal.y.source), ("y", "x"))
        for sx, sy in [(240, 160), (10, 300), (470, 5)]:
            mx, my = cal.map(*raw_for(sx, sy))
            self.assertLessEqual(abs(mx - sx), 1)
            self.assertLessEqual(abs(my - sy), 1)
        self.assertEqual(cal.map(-99999, 99999), (0, 0))             # clamped to the screen
        self.assertEqual(cal.map(99999, -99999), (479, 319))

    def test_calibration_roundtrip_and_bad_input(self):
        cal = Calibration.default(swap_xy=True, invert_y=True)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.json"
            cal.save(p)
            self.assertEqual(Calibration.load(p).to_json(), cal.to_json())
            (Path(d) / "bad.json").write_text("{nope")
            self.assertIsNone(Calibration.load(Path(d) / "bad.json"))
        with self.assertRaises(ValueError):
            Calibration.from_points([(1, 1)] * 4, [tuple(map(float, t)) for t in self.TARGETS])

    def test_gestures(self):
        t = [0.0]
        g = GestureRecognizer(clock=lambda: t[0])
        g.down(100, 100)
        g.move(104, 103)
        self.assertEqual([x.kind for x in g.up()], ["up", "tap"])
        g.down(100, 100)
        t[0] += 0.7
        self.assertEqual([x.kind for x in g.poll()], ["long_press"])
        self.assertEqual([x.kind for x in g.up()], ["up"])
        g.down(300, 100)
        drags = g.move(250, 105) + g.move(180, 108)
        self.assertTrue(all(x.kind == "drag" for x in drags))
        t[0] += 0.2
        self.assertEqual([x.kind for x in g.up()], ["up", "swipe_left"])
        g.down(100, 50)
        g.move(102, 120)
        g.move(103, 200)
        ends = g.up()
        self.assertEqual(ends[-1].kind, "drag_end")
        self.assertEqual(ends[-1].dy, 150)

    def test_find_touch_device(self):
        with tempfile.TemporaryDirectory() as d:
            for ev, name in (("event0", "vc4-hdmi"), ("event2", "ADS7846 Touchscreen")):
                p = Path(d) / ev / "device"
                p.mkdir(parents=True)
                (p / "name").write_text(name + "\n")
            os.environ.pop("LYRA_TOUCH_DEVICE", None)
            self.assertEqual(touch.find_touch_device(d, "/dev/input").replace("\\", "/"), "/dev/input/event2")
            (Path(d) / "event2" / "device" / "name").write_text("Some Mouse\n")
            self.assertIsNone(touch.find_touch_device(d, "/dev/input"))


# ---- framebuffer ----------------------------------------------------------------------------
class _FakeSurface:
    def __init__(self, w, h, bpp, fill=0):
        self.w, self.h, self.bpp = w, h, bpp
        self.data = bytearray([fill]) * (w * h * bpp // 8)

    def get_pitch(self):
        return self.w * self.bpp // 8

    def get_buffer(self):
        data = bytes(self.data)
        return type("B", (), {"raw": data})()


class DisplayTests(unittest.TestCase):
    def _sysfs(self, d, entries):
        for fb, (name, size, bpp) in entries.items():
            p = Path(d) / fb
            p.mkdir(parents=True)
            (p / "name").write_text(name + "\n")
            (p / "virtual_size").write_text(size + "\n")
            (p / "bits_per_pixel").write_text(f"{bpp}\n")

    def test_finds_spi_panel_not_hdmi(self):
        os.environ.pop("LYRA_SCREEN_FBDEV", None)
        os.environ.pop("SDL_FBDEV", None)
        with tempfile.TemporaryDirectory() as d:
            self._sysfs(d, {"fb0": ("BCM2708 FB", "1920,1080", 32), "fb1": ("fb_ili9486", "480,320", 16)})
            info = display.find_spi_framebuffer(d, "/dev")
            self.assertEqual((info.path.replace("\\", "/"), info.width, info.height, info.bpp, info.stride),
                             ("/dev/fb1", 480, 320, 16, 960))
        with tempfile.TemporaryDirectory() as d:
            self._sysfs(d, {"fb0": ("BCM2708 FB", "1920,1080", 32)})
            self.assertIsNone(display.find_spi_framebuffer(d, "/dev"))

    def test_dirty_band_writes(self):
        with tempfile.TemporaryDirectory() as d:
            dev = Path(d) / "fb"
            dev.write_bytes(b"\0" * 480 * 320 * 2)
            w = display.FramebufferWriter(display.FbInfo(str(dev), "fb_ili9486", 480, 320, 16, 960))
            try:
                surf = _FakeSurface(480, 320, 16, 0x11)
                self.assertEqual(w.push(surf), 480 * 320 * 2)            # first frame: everything
                self.assertEqual(w.push(surf), 0)                        # unchanged: nothing
                surf.data[960 * 100: 960 * 101] = b"\x22" * 960          # touch one row (band 12)
                self.assertEqual(w.push(surf), 960 * display.BAND_ROWS)
            finally:
                w.close()
            raw = dev.read_bytes()
            self.assertEqual(raw[960 * 100:960 * 101], b"\x22" * 960)
            self.assertEqual(raw[:960], b"\x11" * 960)

    def test_surface_format(self):
        self.assertEqual(display.surface_format(16)[1][:3], (0xF800, 0x07E0, 0x001F))
        with self.assertRaises(ValueError):
            display.surface_format(24)


class ImportTests(unittest.TestCase):
    """`import lyra.screen` must not need pygame/evdev (service checks, tooling)."""

    def test_package_import_is_light(self):
        import subprocess as sp
        import sys
        code = ("import sys, lyra.screen, lyra.screen.wifi, lyra.screen.touch, lyra.screen.display, "
                "lyra.screen.api_client, lyra.screen.bluetooth; "
                "print('pygame' in sys.modules, 'evdev' in sys.modules)")
        root = str(Path(__file__).resolve().parents[1])
        out = sp.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=root,
                     env=dict(os.environ, PYTHONPATH=root), timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.split(), ["False", "False"])


# ---- UI (pygame) ----------------------------------------------------------------------------
@unittest.skipUnless(HAVE_PYGAME, "pygame not installed")
class UiTests(ApiTestBase):
    def setUp(self):
        os.environ["SDL_VIDEODRIVER"] = "dummy"
        os.environ["SDL_AUDIODRIVER"] = "dummy"
        super().setUp()
        from lyra.screen.ui import App
        from tests.test_net import Clock, FakeNM, InProcNet
        from lyra.net.controller import NetController, Store
        self.net_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.net_tmp.cleanup)
        self.nm = FakeNM(Clock())
        self.netctl = NetController(self.nm, Store(Path(self.net_tmp.name)), clock=self.nm.clock, threaded=False)
        self.api.net = InProcNet(self.netctl)              # lyra-core -> lyra-net (in process)
        self.app = App(LocalApi(f"http://127.0.0.1:{self.server.port}"), display.NullWriter(),
                       calibration=Calibration.default(), systemctl=self._systemctl)
        self.systemctl_calls: list[list[str]] = []
        self.app.start_poller()
        self.wait(lambda: self.app.connected and self.app.player is not None)

    def tearDown(self):
        self.app.stop()
        super().tearDown()

    def _systemctl(self, args):
        self.systemctl_calls.append(args)

    def wait(self, cond, timeout=8.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.app.process_results()
            self.app.render()
            if cond():
                return
            time.sleep(0.05)
        self.fail("condition not reached")

    def tap(self, x, y):
        self.app.render()
        self.app.dispatch(Gesture("down", x, y, start_x=x, start_y=y))
        self.app.dispatch(Gesture("tap", x, y, start_x=x, start_y=y))

    def find_hit(self, pred_rect):
        self.app.render()
        return [h for h in self.app.hits if pred_rect(h.rect)]

    def test_touch_targets_are_at_least_44px(self):
        for name in ("now", "library", "settings"):
            self.app.goto(name)
            self.app.render()
            for h in self.app.hits:
                if (h.on_tap or h.on_drag) and h.feedback and h.rect.height < 44 and h.rect.bottom < 276:
                    # (list rows partially scrolled out at the clip edge are excluded via bottom check)
                    self.fail(f"{name}: tap target {h.rect} smaller than 44 px")

    def test_play_pause_and_controls(self):
        self.app.play(context="playlist:pl_1")
        self.wait(lambda: self.engine.state()["state"] == "playing")
        self.tap(240, 228)                                   # play/pause
        self.wait(lambda: self.engine.state()["state"] == "paused")
        self.tap(330, 228)                                   # next
        self.wait(lambda: self.engine.state()["queue_index"] == 1)
        vol = self.engine.state()["volume"]
        self.tap(480 - 12 - 22, 22 + 82 + 22)                # volume +
        self.wait(lambda: self.engine.state()["volume"] == min(100, vol + 5))
        self.tap(420, 228)                                   # repeat off -> all
        self.wait(lambda: self.engine.state()["repeat"] == "all")

    def test_swipe_navigation_and_library_drilldown(self):
        self.app.dispatch(Gesture("down", 300, 100, start_x=300, start_y=100))
        self.app.dispatch(Gesture("swipe_left", 150, 100, -150, 0, 300, 100))
        self.assertEqual(self.app.screen.name, "library")
        lib = self.app.screens["library"]
        self.wait(lambda: lib.stack[-1].list.rows)
        self.tap(200, 22 + 44 + 24)                          # first artist row
        self.assertEqual(lib.stack[-1].kind, "artist")
        self.wait(lambda: lib.stack[-1].list.rows)
        self.tap(200, 22 + 44 + 2 * 48 + 24)                 # first album (after Play/Shuffle rows)
        self.assertEqual(lib.stack[-1].kind, "album")
        self.wait(lambda: lib.stack[-1].list.rows)
        self.tap(200, 22 + 44 + 48 + 48 + 24)                # second track of the album
        self.wait(lambda: self.engine.state()["state"] == "playing")
        self.assertEqual(self.engine.state()["track"]["title"], "Song 1")
        self.assertEqual(self.app.screen.name, "now")

    def test_search_with_keyboard(self):
        from lyra.screen.ui import Keyboard
        self.app.goto("library")
        self.tap(480 - 27, 22 + 21)                          # search button
        kb = self.app.overlays[-1]
        self.assertIsInstance(kb, Keyboard)
        for ch in "song 2":
            kb._type(ch)
        self.tap(400, 58 + 4 * 52 + 26)                      # Search (OK) key
        lib = self.app.screens["library"]
        self.assertEqual(lib.stack[-1].kind, "search")
        self.wait(lambda: lib.stack[-1].list.rows)
        self.assertEqual([r.title for r in lib.stack[-1].list.rows], ["Song 2"])

    def _close_dialog_ok(self):
        from lyra.screen.ui import Dialog
        dlg = self.app.overlays[-1]
        self.assertIsInstance(dlg, Dialog)
        label, cb, _style = dlg.buttons[-1]
        self.app.close_overlay(dlg, cb)

    def test_wifi_join_from_hotspot_wrong_password_falls_back(self):
        from lyra.screen.ui import Keyboard, NetworksPage, Progress
        self.netctl.start_hotspot()                          # LYRA is in hotspot mode
        self.nm.visible["Home"] = (80, "rightpassword")
        st = self.app.screens["settings"]
        self.app.goto("settings")
        st.set_tab("wifi")
        self.wait(lambda: st.net and st.net.get("state") == "hotspot")
        self.tap(120, 22 + 44 + 108 + 22)                    # "Networks" button
        page = self.app.overlays[-1]
        self.assertIsInstance(page, NetworksPage)
        self.wait(lambda: not page.scanning)
        self.assertIn("last scan", page.scan_info)          # AP mode: cached scan, no radio change
        page.tap(page.list.rows[0])                          # "Other network…" (manual SSID)
        kb = self.app.overlays[-1]
        self.assertIsInstance(kb, Keyboard)
        self.app.close_overlay(kb, lambda: kb.on_done("Home"))
        pw = self.app.overlays[-1]
        self.assertTrue(pw.masked)
        self.app.close_overlay(pw, lambda: pw.on_done("wrongpassword"))
        prog = self.app.overlays[-1]
        self.assertIsInstance(prog, Progress)
        self.wait(lambda: prog.done, timeout=15)
        self.assertFalse(prog.ok)
        self.assertIn("Wrong password", prog.detail)
        self.assertIn("hotspot is back", prog.detail)
        self.assertTrue(self.nm.hotspot)
        self.assertEqual(self.app.network_icon()[0], "radio-tower")

    def test_wifi_mode_and_hotspot_qr(self):
        from lyra.screen.ui import HotspotPage, QrOverlay
        st = self.app.screens["settings"]
        self.app.goto("settings")
        st.set_tab("wifi")
        self.wait(lambda: st.net is not None)
        st.set_mode("hotspot")
        self.wait(lambda: self.nm.hotspot)
        self.app.overlays.clear()
        self.app.push_overlay(HotspotPage(st))
        page = self.app.overlays[-1]
        self.wait(lambda: page.info is not None)
        self.assertEqual(page.info["ssid"], self.netctl.creds["ssid"])
        page.show_qr()
        self.assertIsInstance(self.app.overlays[-1], QrOverlay)
        self.app.render()                                    # QR codes draw without error

    def test_bluetooth_pair_flow_shows_three_steps(self):
        from lyra.screen.ui import Progress
        st = self.app.screens["settings"]
        self.app.goto("settings")
        st.set_tab("bt")
        self.wait(lambda: st.bt_state is not None)
        dev = next(d for d in st.bt_state.devices if d.address == SPEAKER)
        from lyra.screen.ui import Row
        st._bt_tap(Row(dev.name, data=dev))
        prog = self.app.overlays[-1]
        self.assertIsInstance(prog, Progress)
        self.wait(lambda: prog.done, timeout=15)
        self.assertTrue(prog.ok, prog.detail)
        self.assertEqual(prog.steps, [("Pair", True), ("Trust", True), ("Connect", True)])

    def test_output_toggle_without_bt_offers_settings(self):
        from lyra.screen.ui import Dialog
        self.app.toggle_output()
        self.wait(lambda: self.app.overlays and isinstance(self.app.overlays[-1], Dialog))

    def test_system_actions_use_systemctl_without_sudo(self):
        self.app.system_power("poweroff")
        self.wait(lambda: self.systemctl_calls)
        self.assertEqual(self.systemctl_calls, [["poweroff"]])

    def test_splash_when_core_unreachable(self):
        from lyra.screen.ui import App
        app = App(LocalApi("http://127.0.0.1:9", timeout=0.5), display.NullWriter(),
                  calibration=Calibration.default())
        app.start_poller()
        time.sleep(1.0)
        self.assertFalse(app.connected)
        app.present()
        self.assertEqual(app.hits, [])                       # splash: nothing tappable
        app.stop()


if __name__ == "__main__":
    unittest.main()
