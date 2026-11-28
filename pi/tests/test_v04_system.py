"""v0.4 lead-owned pieces: Imager/netplan adoption (field bug 3), the root helper lyra.sys.apply
(Wi-Fi country / rfkill = field bug 1, verbose boot), /api/system + /api/display, night mode and
gesture helpers, and touchscreen integration (5-tap hidden section, update lock, boot error)."""
from __future__ import annotations

import json
import os
import tempfile
import time
import types
import unittest
from datetime import datetime
from pathlib import Path

from lyra.net import importer
from lyra.sys import apply

try:
    import pygame  # noqa: F401
    HAVE_PYGAME = True
except ImportError:
    HAVE_PYGAME = False

IMAGER_NETPLAN = """\
network:
  version: 2
  wifis:
    renderer: NetworkManager
    wlan0:
      dhcp4: true
      regulatory-domain: "FR"
      access-points:
        "Home Net":
          password: "secret pass;1"
        "Cafe":
          auth:
            key-management: none
      optional: true
"""


class Result:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


class ImporterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        r = Path(self.tmp.name)
        self.netplan, self.nm, self.run_nm = r / "netplan", r / "nm", r / "run-nm"
        self.archive, self.cloud, self.country = r / "archive", r / "cloud.cfg.d", r / "lyra-net" / "country"
        for d in (self.netplan, self.nm, self.run_nm):
            d.mkdir(parents=True)
        (self.netplan / "50-cloud-init.yaml").write_text(IMAGER_NETPLAN, encoding="utf-8")
        (self.netplan / "90-NM-1234.yaml").write_text(IMAGER_NETPLAN, encoding="utf-8")
        (self.run_nm / "netplan-wlan0-Home Net.nmconnection").write_text(
            "[connection]\ntype=wifi\n[wifi]\nssid=Home Net\n", encoding="utf-8")

    def run_import(self):
        return importer.run_import(self.netplan, self.nm, self.run_nm, self.archive, self.cloud, self.country)

    def test_parse(self):
        entries, cc = importer.parse_netplan(IMAGER_NETPLAN)
        self.assertEqual(cc, "FR")
        by = {e.ssid: e for e in entries}
        self.assertEqual(by["Home Net"].key_mgmt, "wpa-psk")
        self.assertEqual(by["Home Net"].password, "secret pass;1")
        self.assertIsNone(by["Cafe"].key_mgmt)

    def test_imager_wifi_adopted_as_lyra_profile(self):
        s = self.run_import()
        self.assertEqual(sorted(s["imported"]), ["Cafe", "Home Net"])
        files = sorted(p.name for p in self.nm.glob("*.nmconnection"))
        self.assertEqual(len(files), 2)
        self.assertTrue(all(f.startswith(importer.PROFILE_PREFIX) for f in files))
        home = next(p for p in self.nm.glob("*.nmconnection") if "ssid=Home Net" in p.read_text("utf-8"))
        text = home.read_text("utf-8")
        self.assertIn("key-mgmt=wpa-psk", text)            # never a profile without key-mgmt (bug 2)
        self.assertIn("psk=secret pass\\;1", text)
        cafe = next(p for p in self.nm.glob("*.nmconnection") if "ssid=Cafe" in p.read_text("utf-8"))
        self.assertNotIn("[wifi-security]", cafe.read_text("utf-8"))
        if os.name == "posix":
            self.assertEqual(home.stat().st_mode & 0o777, 0o600)
        # netplan source archived, cloud-init network config disabled, runtime duplicate gone
        self.assertFalse((self.netplan / "50-cloud-init.yaml").exists())
        self.assertTrue((self.archive / "50-cloud-init.yaml").exists())
        self.assertTrue((self.netplan / "90-NM-1234.yaml").exists())        # NM's own: untouched
        self.assertIn("config: disabled", (self.cloud / "99-lyra-disable-network-config.cfg").read_text())
        self.assertEqual(list(self.run_nm.glob("netplan-*")), [])
        self.assertEqual(self.country.read_text().strip(), "FR")
        self.assertNotIn("secret", json.dumps(s))           # summary never contains passwords

    def test_idempotent_and_user_country_wins(self):
        self.country.parent.mkdir(parents=True)
        self.country.write_text("SA\n")
        (self.country.parent / "country.user-set").write_text("")
        self.run_import()
        (self.netplan / "50-cloud-init.yaml").write_text(IMAGER_NETPLAN, encoding="utf-8")   # re-created
        s = self.run_import()
        self.assertEqual(sorted(s["skipped"]), ["Cafe", "Home Net"])
        self.assertEqual(len(list(self.nm.glob("*.nmconnection"))), 2)
        self.assertEqual(self.country.read_text().strip(), "SA")


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cmd = self.root / "cmdline.txt"
        self.cmd.write_text("console=tty1 root=PARTUUID=1 rootwait quiet loglevel=3 splash\n")
        self.country = self.root / "country"
        self.calls = []

    def runner(self, rc_for=None):
        def run(argv):
            self.calls.append(list(argv))
            return Result(1, "", "Operation not permitted") if rc_for and argv[0] == rc_for else Result()
        return run

    def rfkill(self, soft="0", hard="0"):
        d = self.root / "rfkill" / "rfkill0"
        d.mkdir(parents=True, exist_ok=True)
        (d / "type").write_text("wlan\n")
        (d / "soft").write_text(soft + "\n")
        (d / "hard").write_text(hard + "\n")
        return self.root / "rfkill"

    def test_edit_cmdline(self):
        out = apply.edit_cmdline("a b loglevel=7 c", add=["x", "b"], remove=["c"], remove_prefixes=["loglevel="])
        self.assertEqual(out, "a b x\n")

    def test_verbose_boot_toggles_quiet_tokens(self):
        apply.boot_verbose({"verbose": True}, cmdline=self.cmd)
        t = self.cmd.read_text().split()
        self.assertNotIn("quiet", t)
        self.assertFalse(any(x.startswith("loglevel=") for x in t))
        self.assertIn("rootwait", t)
        apply.boot_verbose({"verbose": False}, cmdline=self.cmd)
        t = self.cmd.read_text().split()
        for tok in apply.QUIET_TOKENS:
            self.assertIn(tok, t)
        with self.assertRaises(apply.ApplyError):
            apply.boot_verbose({"verbose": "yes"}, cmdline=self.cmd)

    def test_wifi_country_default_sa_and_unblock(self):
        msg = apply.wifi_country(self.runner(), self.country, self.cmd, self.rfkill())
        self.assertIn("SA", msg)
        self.assertIn(["iw", "reg", "set", "SA"], self.calls)
        self.assertIn(["rfkill", "unblock", "wifi"], self.calls)
        self.assertIn("cfg80211.ieee80211_regdom=SA", self.cmd.read_text())
        self.country.write_text("fr\n")
        apply.wifi_country(self.runner(), self.country, self.cmd, self.rfkill())
        t = self.cmd.read_text()
        self.assertIn("cfg80211.ieee80211_regdom=FR", t)
        self.assertNotIn("regdom=SA", t)

    def test_wifi_country_failure_is_an_error(self):
        # field bug 1: an rfkill failure must not be swallowed
        with self.assertRaises(apply.ApplyError):
            apply.wifi_country(self.runner(rc_for="rfkill"), self.country, self.cmd, self.rfkill())
        with self.assertRaises(apply.ApplyError):
            apply.wifi_country(self.runner(), self.country, self.cmd, self.rfkill(soft="1"))
        with self.assertRaises(apply.ApplyError):
            apply.wifi_country(self.runner(), self.country, self.cmd, self.rfkill(hard="1"))
        self.country.write_text("../x\n")
        with self.assertRaises(apply.ApplyError):
            apply.wifi_country(self.runner(), self.country, self.cmd, self.rfkill())

    def test_ssh_key_regex(self):
        self.assertTrue(apply.KEY_RE.match("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl me@pc"))
        self.assertFalse(apply.KEY_RE.match("command=\"rm -rf /\" ssh-ed25519 AAAA"))
        self.assertFalse(apply.KEY_RE.match("ssh-ed25519 AAAA\nssh-rsa BBBB"))


class FakeDb:
    def __init__(self):
        self.s = {}

    def get_setting(self, k, default=None):
        return self.s.get(k, default)

    def set_setting(self, k, v):
        self.s[k] = v


class SystemRoutesTests(unittest.TestCase):
    def setUp(self):
        from lyra.api.routes_system import SystemSettings
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / "zoneinfo" / "Asia").mkdir(parents=True)
        (root / "zoneinfo" / "Asia" / "Riyadh").write_bytes(b"TZif")
        (root / "boot").mkdir()
        (root / "boot" / "cmdline.txt").write_text("root=x quiet\n")
        self.calls = []
        self.rc = 0

        def run(argv):
            self.calls.append(argv)
            return Result(self.rc, "inactive\n" if "is-active" in argv else "", "boom")
        api = types.SimpleNamespace(paths=types.SimpleNamespace(root=root), db=FakeDb())
        self.ss = SystemSettings(api, runner=run, boot_dir=root / "boot", zoneinfo=root / "zoneinfo")
        self.req = root / "system-requests"

    def test_timezone_validated_and_applied(self):
        from lyra.api.server import ApiError
        self.ss.h_action("timezone", {"timezone": "Asia/Riyadh"}, {})
        self.assertEqual(json.loads((self.req / "timezone.json").read_text()), {"timezone": "Asia/Riyadh"})
        self.assertIn(["systemctl", "start", "lyra-apply@timezone.service"], self.calls)
        for bad in ("Mars/Base", "../etc/passwd", "", 5):
            with self.assertRaises(ApiError):
                self.ss.h_action("timezone", {"timezone": bad}, {})

    def test_apply_failure_reported(self):
        from lyra.api.server import ApiError
        self.rc = 1
        with self.assertRaises(ApiError) as cm:
            self.ss.h_action("verbose-boot", {"enabled": True}, {})
        self.assertEqual(cm.exception.status, 502)

    def test_ssh_keys_merge_and_reject_garbage(self):
        from lyra.api.server import ApiError
        key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl me@pc"
        self.ss.h_action("ssh", {"enabled": True, "add_key": key}, {})
        self.ss.h_action("ssh", {"enabled": True, "add_key": key}, {})
        req = json.loads((self.req / "ssh.json").read_text())
        self.assertEqual(req, {"enabled": True, "password_auth": False, "authorized_keys": [key]})
        with self.assertRaises(ApiError):
            self.ss.h_action("ssh", {"enabled": True, "add_key": "not a key"}, {})
        self.ss.h_action("ssh", {"enabled": False}, {})       # off by default / turning off keeps keys
        self.assertFalse(json.loads((self.req / "ssh.json").read_text())["enabled"])
        self.assertFalse(self.ss.state()["verbose_boot"])    # cmdline has "quiet"

    def test_display_settings(self):
        from lyra.api.server import ApiError
        d = self.ss.display()
        self.assertEqual((d["idle_timeout_s"], d["clock_24h"], d["night_start"], d["night_end"]),
                         (120, True, "22:00", "07:00"))
        self.ss.h_display_patch({"idle_timeout_s": 0, "night_start": "21:30"}, {})
        d = self.ss.display()
        self.assertEqual((d["idle_timeout_s"], d["night_start"]), (0, "21:30"))
        for bad in ({"idle_timeout_s": 5}, {"night_end": "25:00"}, {"brightness": 0}, {"nope": 1}, {}):
            with self.assertRaises(ApiError):
                self.ss.h_display_patch(bad, {})


@unittest.skipUnless(HAVE_PYGAME, "pygame not installed")
class ExtrasTests(unittest.TestCase):
    def test_night_schedule(self):
        from lyra.screen.extras import night_active, night_now_until
        cfg = {"night_enabled": True, "night_start": "22:00", "night_end": "07:00"}
        self.assertTrue(night_active(cfg, datetime(2026, 1, 1, 23, 0)))
        self.assertTrue(night_active(cfg, datetime(2026, 1, 1, 6, 59)))
        self.assertFalse(night_active(cfg, datetime(2026, 1, 1, 7, 0)))
        self.assertFalse(night_active(cfg, datetime(2026, 1, 1, 12, 0)))
        self.assertFalse(night_active(dict(cfg, night_enabled=False), datetime(2026, 1, 1, 23, 0)))
        manual = dict(cfg, night_enabled=False, night_now_until=night_now_until(cfg, datetime(2026, 1, 1, 15, 0)))
        self.assertEqual(manual["night_now_until"], "2026-01-02T07:00")
        self.assertTrue(night_active(manual, datetime(2026, 1, 1, 15, 1)))
        self.assertFalse(night_active(manual, datetime(2026, 1, 2, 8, 0)))

    def test_tap_counter(self):
        from lyra.screen.extras import TapCounter
        now = [0.0]
        c = TapCounter(clock=lambda: now[0])
        res = []
        for t in (0, 0.5, 1.0, 1.5, 2.0):
            now[0] = t
            res.append(c.tap())
        self.assertEqual(res, [False] * 4 + [True])
        for t in (10, 11, 12, 13, 14.5):          # spread over > 3 s: no trigger
            now[0] = t
            self.assertFalse(c.tap())

    def test_boot_status_line(self):
        from lyra.screen.extras import boot_status_line
        self.assertEqual(boot_status_line(None, 1)[0], "Starting…")
        hs = {"hotspot": {"active": True, "ssid": "LYRA-ab12", "password": "pw123456", "url": "http://10.42.0.1"}}
        line, sub = boot_status_line(hs, 30)
        self.assertIn("LYRA-ab12", line)
        self.assertIn("pw123456", sub)
        self.assertEqual(boot_status_line({"state": "connecting"}, 5)[0], "Connecting to Wi-Fi…")


if HAVE_PYGAME:
    from tests.test_screen import UiTests as _UiBase
    from tests.test_api_server import ApiTestBase as _ApiBase
else:  # pragma: no cover
    _UiBase = _ApiBase = unittest.TestCase


@unittest.skipUnless(HAVE_PYGAME, "pygame not installed")
class ScreenV04Tests(_UiBase):
    """Reuses UiTests' fixture (real local API + in-process lyra-net); its own tests are not re-run."""

    def nav_x(self, name):
        return {"settings": 80, "now": 240, "library": 400}[name]

    def test_single_tap_opens_settings_and_five_taps_open_hidden_section(self):
        from lyra.screen.ui import NAV_Y
        opened = []
        self.app.open_hidden_videos = lambda: opened.append(1)
        self.app.goto("now")
        self.tap(self.nav_x("settings"), NAV_Y + 10)
        self.assertEqual(self.app.screen.name, "settings")      # first tap: Settings immediately
        self.assertEqual(opened, [])
        for _ in range(4):
            self.tap(self.nav_x("settings"), NAV_Y + 10)
        self.assertEqual(opened, [1])
        self.assertEqual(self.app.screen.name, "settings")

    def test_slow_taps_never_open_hidden_section(self):
        from lyra.screen.ui import NAV_Y
        opened = []
        self.app.open_hidden_videos = lambda: opened.append(1)
        clock = [100.0]
        self.app.settings_taps.clock = lambda: clock[0]
        for _ in range(6):
            self.tap(self.nav_x("settings"), NAV_Y + 10)
            clock[0] += 1.0
        self.assertEqual(opened, [])

    def test_update_in_progress_locks_input_and_shows_update_screen(self):
        st = Path(self.net_tmp.name) / "update-status.json"
        st.write_text(json.dumps({"phase": "installing", "progress": 40, "target": "0.4.1"}))
        self.app.update_status_path = st
        self.app._read_update_state()
        self.assertTrue(self.app.update_blocking())
        self.app.goto("now")
        self.app.render()
        self.assertEqual(self.app.hits, [])
        self.tap(self.nav_x("settings"), 300)
        self.assertEqual(self.app.screen.name, "now")
        self.assertTrue(self.app._blocks_idle())                 # never dim during an update
        st.write_text(json.dumps({"phase": "done"}))
        self.app._read_update_state()
        self.assertFalse(self.app.update_blocking())

    def test_video_mode_forwards_taps(self):
        got = []
        fake = types.SimpleNamespace(forward_tap=lambda app, x, y: got.append((x, y)), poll=lambda app: None,
                                     open_videos=lambda app: None)
        self.app._videos = lambda: fake
        self.app.video_active = True
        self.app.goto("now")
        self.tap(80, 300)
        self.assertEqual(got, [(80, 300)])
        self.assertEqual(self.app.screen.name, "now")
        self.assertTrue(self.app._blocks_idle())
        self.app.video_active = False

    def test_night_filter_dims_ui(self):
        self.app.goto("now")
        self.app.display_cfg.update(night_enabled=False, night_now_until=None)
        self.app.present(force=True)
        day = self.app.canvas.copy()
        self.app.display_cfg["night_now_until"] = "2999-01-01T07:00"
        self.app.present(force=True)
        night = self.app.canvas
        bright = lambda s: sum(sum(s.get_at((x, y))[:3]) for x in range(0, 480, 16) for y in range(0, 320, 16))
        self.assertLess(bright(night), bright(day) * 0.7)


if HAVE_PYGAME:
    for _n in dir(_UiBase):
        if _n.startswith("test_") and _n not in ScreenV04Tests.__dict__:
            setattr(ScreenV04Tests, _n, None)


@unittest.skipUnless(HAVE_PYGAME, "pygame not installed")
class BootScreenTests(unittest.TestCase):
    def setUp(self):
        os.environ["SDL_VIDEODRIVER"] = "dummy"
        os.environ["SDL_AUDIODRIVER"] = "dummy"

    def test_boot_failure_shows_error_screen_with_hotspot_info(self):
        from lyra.screen import display, extras
        from lyra.screen.api_client import LocalApi
        from lyra.screen.touch import Calibration
        from lyra.screen.ui import App
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = Path(tmp.name) / "status.json"
        st.write_text(json.dumps({"state": "hotspot", "hotspot": {"active": True, "ssid": "LYRA-ab12",
                                  "password": "pw123456", "url": "http://10.42.0.1"}}))
        app = App(LocalApi("http://127.0.0.1:9", timeout=0.3), display.NullWriter(), calibration=Calibration.default())
        app.net_public_status = st
        seen = []
        orig = extras.draw_boot_error
        extras.draw_boot_error = lambda a, s, net, el: (seen.append(net), orig(a, s, net, el))
        try:
            app.present(force=True)                       # just booted: splash, no error
            self.assertEqual(seen, [])
            app.boot_started = time.monotonic() - extras.BOOT_FAIL_S - 1
            app.present(force=True)
            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0]["hotspot"]["ssid"], "LYRA-ab12")
            self.assertEqual(app.hits, [])
        finally:
            extras.draw_boot_error = orig
            app.stop()


if __name__ == "__main__":
    unittest.main()
