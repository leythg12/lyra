"""lyra-core end to end: starts with zero network, MPD down, and never dials a non-loopback host."""
from __future__ import annotations

import http.client
import ipaddress
import json
import shutil
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lyra.config import Config, Paths
from lyra.core import Core

_real_create = socket.create_connection
_real_connect = socket.socket.connect


def _is_loop(addr) -> bool:
    if not isinstance(addr, tuple):
        return True  # AF_UNIX path (systemd notify socket)
    host = addr[0]
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class NetworkBlocked(OSError):
    pass


class OfflineCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lyra-core-")
        self.attempts: list = []
        test = self

        def create_connection(address, *a, **kw):
            if not _is_loop(address):
                test.attempts.append(address)
                raise NetworkBlocked(f"network blocked in test: {address}")
            return _real_create(address, *a, **kw)

        def connect(sock, address):
            if not _is_loop(address):
                test.attempts.append(address)
                raise NetworkBlocked(f"network blocked in test: {address}")
            return _real_connect(sock, address)

        self.patches = [mock.patch("socket.create_connection", create_connection),
                        mock.patch.object(socket.socket, "connect", connect)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_core(self, **cfg) -> Core:
        config = Config(paths=Paths(Path(self.tmp)), local_api_host="127.0.0.1", local_api_port=0,
                        bluetooth_backend="fake", **cfg)
        return Core(config)

    def get(self, core, path, method="GET", body=None):
        c = http.client.HTTPConnection("127.0.0.1", core.api_server.port, timeout=10)
        h = {"Host": "lyra.local"}
        data = None
        if method != "GET":
            h.update({"X-Lyra-Local": "1", "Content-Type": "application/json"})
            data = json.dumps(body or {}).encode()
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = (r.status, json.loads(r.read() or b"null"))
        c.close()
        return out

    def test_core_runs_fully_offline_with_fake_mpd(self):
        core = self.make_core(mpd_backend="fake")
        local = Path(self.tmp) / "music" / "local"
        local.mkdir(parents=True)
        (local / "Offline Band - First Song.mp3").write_bytes(b"\xff\xfb" + b"a" * 64)
        core.start()
        try:
            for t in core._threads:
                if t.name == "local-scan":
                    t.join(10)
            s, st = self.get(core, "/api/status")
            self.assertEqual(s, 200)
            self.assertFalse(st["device"]["cloud_online"])
            self.assertTrue(st["device"]["id"].startswith("LYRA-"))
            s, tracks = self.get(core, "/api/tracks")
            self.assertEqual(tracks["total"], 1)
            s, p = self.get(core, "/api/player/play", "POST", {"context": "library"})
            self.assertEqual((s, p["state"]), (200, "playing"))
            self.assertEqual(self.get(core, "/api/diagnostics")[0], 200)
            self.assertEqual(self.get(core, "/api/bluetooth/devices")[0], 200)
            self.assertEqual(self.get(core, "/api/player/pause", "POST")[1]["state"], "paused")
            self.assertTrue(core.healthy())
        finally:
            core.stop()
        self.assertEqual(self.attempts, [], "lyra-core tried to reach the network")

    def test_core_serves_while_mpd_is_down(self):
        # a loopback port nobody listens on
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        core = self.make_core(mpd_backend="mpd", mpd_host="127.0.0.1", mpd_port=port)
        core.start()
        try:
            s, st = self.get(core, "/api/status")
            self.assertEqual(s, 200)
            self.assertFalse(st["player"]["mpd_connected"])
            s, err = self.get(core, "/api/player/next", "POST")
            self.assertEqual((s, err["error"]["code"]), (503, "mpd_unavailable"))
            checks = {c["name"]: c["ok"] for c in self.get(core, "/api/diagnostics")[1]["checks"]}
            self.assertFalse(checks["mpd"])
        finally:
            core.stop()
        self.assertEqual(self.attempts, [])

    def test_restart_resumes_paused(self):
        core = self.make_core(mpd_backend="fake")
        local = Path(self.tmp) / "music" / "local"
        local.mkdir(parents=True)
        (local / "A - One.mp3").write_bytes(b"\xff\xfb1")
        (local / "A - Two.mp3").write_bytes(b"\xff\xfb22")
        core.start()
        try:
            for t in core._threads:
                if t.name == "local-scan":
                    t.join(10)
            self.get(core, "/api/player/play", "POST", {"context": "library", "start_index": 1})
        finally:
            core.stop()
        core2 = self.make_core(mpd_backend="fake")  # new process, new (empty) fake MPD
        core2.start()
        try:
            st = self.get(core2, "/api/player")[1]
            self.assertEqual((st["state"], st["queue_index"], st["track"]["title"]), ("paused", 1, "Two"))
        finally:
            core2.stop()


if __name__ == "__main__":
    unittest.main()
