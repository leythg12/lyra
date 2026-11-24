"""Regression tests for the security audit (SECURITY.md, findings table)."""
from __future__ import annotations

import os
import unittest
from unittest import mock

from lyra.api import server as server_mod
from lyra.api.server import LocalApi
from lyra.sync.client import INSECURE_ENV, CloudClient, insecure_http_allowed

from tests.player_fixtures import Env

LS = chr(0x2028)  # Unicode LINE SEPARATOR


class _Headers(dict):
    def get(self, k, default=None):  # case-insensitive like http.client's message
        for kk, v in self.items():
            if kk.lower() == k.lower():
                return v
        return default


class PinThrottleTests(unittest.TestCase):
    """SEC-07: wrong PINs from one LAN client lock that client out for a while."""

    def setUp(self):
        self.env = Env()
        self.addCleanup(self.env.close)
        self.env.add_track("t1", title="Song")
        self.api = LocalApi(config=None, db=self.env.db, paths=self.env.paths, engine=self.env.engine(),
                            library=self.env.library, pin="4821")
        self.now = 1000.0
        self.api._clock = lambda: self.now

    def lan(self, path, pin=None, ip="192.168.1.9"):
        h = {"Host": "lyra.local"}
        if pin is not None:
            h["X-Lyra-Pin"] = pin
        return self.api.handle("GET", path, _Headers(h), ip, lambda: b"")

    def test_lockout_after_repeated_wrong_pins(self):
        for _ in range(server_mod.PIN_MAX_FAILURES):
            self.assertEqual(self.lan("/api/player", "0000").status, 401)
        locked = self.lan("/api/player", "4821")  # even the right PIN is refused while locked
        self.assertEqual(locked.status, 429)
        self.assertIn("Retry-After", locked.headers)
        # another client is not affected; /api/status stays public
        self.assertEqual(self.lan("/api/player", "4821", ip="192.168.1.10").status, 200)
        self.assertEqual(self.lan("/api/status").status, 200)
        # lockout expires
        self.now += server_mod.PIN_LOCKOUT_S + 1
        self.assertEqual(self.lan("/api/player", "4821").status, 200)

    def test_missing_pin_is_not_counted_as_a_guess(self):
        for _ in range(server_mod.PIN_MAX_FAILURES * 2):
            self.assertEqual(self.lan("/api/player").status, 401)
        self.assertEqual(self.lan("/api/player", "4821").status, 200)

    def test_loopback_never_throttled(self):
        for _ in range(server_mod.PIN_MAX_FAILURES + 2):
            self.lan("/api/player", "0000", ip="127.0.0.1")
        self.assertEqual(self.lan("/api/player", ip="127.0.0.1").status, 200)


class InsecureHttpTests(unittest.TestCase):
    """SEC-08: the device token is never sent over plain HTTP to a non-loopback host."""

    def test_plain_http_only_for_loopback(self):
        with mock.patch.dict(os.environ, {INSECURE_ENV: ""}):
            for ok in ("http://127.0.0.1:8787/api/v1", "http://localhost:8787/api/v1", "http://[::1]:8787/api/v1",
                       "https://music.leyth.dev/api/v1", "https://192.168.1.5/api/v1"):
                CloudClient(ok, "x.y")
            for bad in ("http://music.leyth.dev/api/v1", "http://192.168.1.5/api/v1", "http://evil.example/api"):
                with self.assertRaises(ValueError):
                    CloudClient(bad, "x.y")
            self.assertFalse(insecure_http_allowed("10.0.0.1"))

    def test_explicit_dev_opt_in(self):
        with mock.patch.dict(os.environ, {INSECURE_ENV: "1"}):
            CloudClient("http://192.168.1.5:8787/api/v1", "x.y")


class M3uExportTests(unittest.TestCase):
    """SEC-09: playlist/track names cannot inject extra lines into exported m3u8 files."""

    def test_line_breaks_collapsed(self):
        env = Env()
        try:
            env.add_track("t1", title="Song\r../../etc/passwd", artist="Band" + LS + "X")
            env.add_playlist("pl_1", "Mix\r/etc/shadow", ["t1"])
            env.library.export_playlists()
            files = list(env.paths.playlists.glob("*.m3u8"))
            self.assertEqual(len(files), 1)
            # universal-newline read: an injected lone CR would show up as an extra line
            lines = files[0].read_text(encoding="utf-8").split("\n")
            self.assertEqual(len(lines), 5, lines)  # 4 lines + trailing newline
            for line in lines:
                self.assertNotIn(LS, line)
            self.assertEqual(lines[0], "#EXTM3U")
            self.assertTrue(lines[1].startswith("#PLAYLIST:"))
            self.assertTrue(lines[2].startswith("#EXTINF:"))
            self.assertTrue(lines[3].startswith("../music/cloud/"))
        finally:
            env.close()


if __name__ == "__main__":
    unittest.main()
