"""Local API: a real ThreadingHTTPServer on an ephemeral loopback port, FakeMPD, fake Bluetooth."""
from __future__ import annotations

import http.client
import json
import unittest

from lyra.api.server import ApiServer, LocalApi
from lyra.audio.outputs import OutputManager
from lyra.bluetooth.backend_fake import FakeBluetoothBackend
from lyra.bluetooth.manager import BluetoothManager
from lyra.device.identity import load_or_create_identity

from tests.player_fixtures import Env

SPEAKER = "4C:87:5D:12:34:56"


class _Headers(dict):
    def get(self, k, default=None):  # case-insensitive like http.client's message
        for kk, v in self.items():
            if kk.lower() == k.lower():
                return v
        return default


class ApiTestBase(unittest.TestCase):
    pin = None

    def setUp(self):
        self.env = Env()
        e = self.env
        for i, t in enumerate(("t1", "t2", "t3")):
            e.add_track(t, title=f"Song {i}", artist="Band", album="Record", track_number=i + 1)
        e.add_playlist("pl_1", "Mix", ["t2", "t1", "t2"])
        (e.paths.artwork / "a1.jpg").write_bytes(b"\xff\xd8\xff\xe0jpegdata")
        e.db.execute("UPDATE tracks SET artwork_path='artwork/a1.jpg' WHERE id='t1'")
        self.engine = e.engine()
        self.bt_backend = FakeBluetoothBackend.with_demo_devices()
        self.bt = BluetoothManager(e.db, self.bt_backend)
        self.outputs = OutputManager(e.db, e.mpd, self.bt, on_output_lost=self.engine.pause_for_output_loss,
                                     mixer_init=None)
        self.bt.add_listener(self.outputs.on_bluetooth_event)
        self.outputs.restore()
        self.ident = load_or_create_identity(e.paths)
        self.api = LocalApi(config=None, db=e.db, paths=e.paths, engine=self.engine, library=e.library,
                            outputs=self.outputs, bluetooth=self.bt, identity=self.ident, pin=self.pin)
        self.server = ApiServer(self.api, "127.0.0.1", 0).start()

    def tearDown(self):
        self.server.stop()
        self.env.close()

    def req(self, method, path, body=None, headers=None, raw=None, local=True):
        c = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=10)
        h = {"Host": "lyra.local"}
        if method != "GET" and local:
            h["X-Lyra-Local"] = "1"
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        payload = r.read()
        hdrs = {k.lower(): v for k, v in r.getheaders()}
        c.close()
        try:
            js = json.loads(payload) if payload and "json" in hdrs.get("content-type", "") else None
        except ValueError:
            js = None
        return r.status, js, hdrs, payload


class ApiTests(ApiTestBase):
    def test_status_shape_and_no_cors(self):
        s, js, h, _ = self.req("GET", "/api/status", headers={"Origin": "http://evil.example"})
        self.assertEqual(s, 200)
        self.assertEqual(set(js) >= {"device", "player", "audio", "storage", "system"}, True)
        d = js["device"]
        for k in ("id", "short_id", "name", "version", "claimed", "claim_code", "claim_url", "cloud_online", "last_sync_at"):
            self.assertIn(k, d)
        self.assertEqual(d["id"], self.ident.device_id)
        for k in ("state", "track", "position_ms", "duration_ms", "volume", "shuffle", "repeat", "context",
                  "queue_length", "queue_index", "crossfade_s", "sleep_timer_ends_at"):
            self.assertIn(k, js["player"])
        self.assertEqual(js["audio"]["output"], "analog")
        self.assertEqual(set(js["storage"]), {"total_bytes", "free_bytes", "music_bytes"})
        self.assertFalse(any(k.startswith("access-control") for k in h))
        self.assertEqual(h["x-content-type-options"], "nosniff")
        s, _, h, _ = self.req("OPTIONS", "/api/player/play", local=False,
                              headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"})
        self.assertGreaterEqual(s, 400)
        self.assertFalse(any(k.startswith("access-control") for k in h))

    def test_claim_info_and_qr(self):
        s, _, _, _ = self.req("GET", "/api/device/qr.svg")
        self.assertEqual(s, 404)
        db = self.env.db
        db.set_state("claim_code", "ABCD-EFGH")
        db.set_state("claim_url", "https://music.leyth.dev/devices/claim?code=ABCD-EFGH")
        s, js, _, _ = self.req("GET", "/api/status")
        self.assertEqual((js["device"]["claimed"], js["device"]["claim_code"]), (False, "ABCD-EFGH"))
        s, _, h, body = self.req("GET", "/api/device/qr.svg")
        self.assertEqual(s, 200)
        self.assertEqual(h["content-type"], "image/svg+xml")
        self.assertIn(b"<svg", body)
        db.set_state("claimed", True)
        db.set_state("owner_name", "Leyth")
        s, js, _, _ = self.req("GET", "/api/status")
        self.assertEqual((js["device"]["claimed"], js["device"]["owner_name"], js["device"]["claim_code"]), (True, "Leyth", None))

    def test_csrf_header_required_for_non_get(self):
        for m, p in (("POST", "/api/player/pause"), ("PATCH", "/api/settings"), ("DELETE", "/api/favorites/t1"),
                     ("POST", "/api/internal/command")):
            s, js, _, _ = self.req(m, p, body={}, local=False)
            self.assertEqual(s, 403, (m, p))
            self.assertEqual(js["error"]["code"], "forbidden")
        s, _, _, _ = self.req("POST", "/api/player/pause", body={}, headers={"X-Lyra-Local": "0"}, local=False)
        self.assertEqual(s, 403)

    def test_host_header_rebinding_defence(self):
        s, _, _, _ = self.req("GET", "/api/status", headers={"Host": "attacker.example.com"})
        self.assertEqual(s, 421)
        for host in ("127.0.0.1:80", "192.168.1.20", "[::1]:8080", "lyra.local", "lyra", "localhost:80"):
            s, _, _, _ = self.req("GET", "/api/player", headers={"Host": host})
            self.assertEqual(s, 200, host)

    def test_internal_loopback_only(self):
        noop = lambda: b"{}"  # noqa: E731
        hdr = _Headers({"Host": "lyra.local", "X-Lyra-Local": "1", "Content-Type": "application/json"})
        for ip in ("192.168.1.50", "10.0.0.2", "::ffff:192.168.1.5"):
            r = self.api.handle("POST", "/api/internal/library-changed", hdr, ip, noop)
            self.assertEqual(r.status, 403, ip)
            r = self.api.handle("GET", "/api/internal/report", hdr, ip, noop)
            self.assertEqual(r.status, 403, ip)
        for ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            r = self.api.handle("GET", "/api/internal/report", hdr, ip, noop)
            self.assertEqual(r.status, 200, ip)
        # public endpoints work from the LAN
        self.assertEqual(self.api.handle("GET", "/api/player", hdr, "192.168.1.50", noop).status, 200)

    def test_body_validation(self):
        s, js, _, _ = self.req("POST", "/api/player/volume", raw=b"x" * (64 * 1024 + 1),
                               headers={"Content-Type": "application/json"})
        self.assertEqual((s, js["error"]["code"]), (413, "payload_too_large"))
        cases = [
            (b"{bad json", "application/json", 400),
            (b"[1,2]", "application/json", 400),
            (b'{"volume": NaN}', "application/json", 400),
            (b'{"volume": 5, "volume": 6}', "application/json", 400),
            (b'{"volume": 5}', "text/plain", 415),
            (b'{"volume": "5"}', "application/json", 422),
            (b'{"volume": true}', "application/json", 422),
            (b'{"volume": 500}', "application/json", 422),
            (b'{"volume": 5, "extra": 1}', "application/json", 422),
            (b'{}', "application/json", 422),
            (b'\xff\xfe', "application/json", 400),
        ]
        for raw, ct, want in cases:
            s, js, _, _ = self.req("POST", "/api/player/volume", raw=raw, headers={"Content-Type": ct})
            self.assertEqual(s, want, raw)
            self.assertIn("error", js)
        s, js, _, _ = self.req("POST", "/api/player/volume", body={"volume": 33})
        self.assertEqual((s, js["volume"]), (200, 33))

    def test_static_files_and_traversal(self):
        s, _, h, body = self.req("GET", "/")
        self.assertEqual(s, 200)
        self.assertTrue(h["content-type"].startswith("text/html"))
        self.assertIn("frame-ancestors 'none'", h["content-security-policy"])
        self.assertIn(b"app.js", body)
        self.assertTrue(self.req("GET", "/app.js")[2]["content-type"].startswith("text/javascript"))
        self.assertTrue(self.req("GET", "/app.css")[2]["content-type"].startswith("text/css"))
        s, _, h, _ = self.req("HEAD", "/app.css")
        self.assertEqual(s, 200)
        for p in ("/../server.py", "/%2e%2e/server.py", "/..%2fserver.py", "/static/../server.py",
                  "/%2e%2e%2f%2e%2e%2fdb.py", "/.hidden", "/app.js%00.css", "/C:/Windows/win.ini",
                  "/..\\server.py", "/nope.html", "/__init__.py"):
            s, _, _, _ = self.req("GET", p)
            self.assertEqual(s, 404, p)
        s, _, _, _ = self.req("POST", "/index.html", body={})
        self.assertEqual(s, 405)

    def test_artwork_and_traversal(self):
        s, _, h, body = self.req("GET", "/api/artwork/t1")
        self.assertEqual((s, h["content-type"], body[:3]), (200, "image/jpeg", b"\xff\xd8\xff"))
        self.assertEqual(self.req("GET", "/api/artwork/t2")[0], 404)
        for p in ("/api/artwork/..%2f..%2fdatabase%2flyra.db", "/api/artwork/../../etc/passwd",
                  "/api/artwork/t1%00", "/api/playlist-artwork/..", "/api/artwork/" + "a" * 65):
            self.assertEqual(self.req("GET", p)[0], 404, p)
        (self.env.paths.root / "secret.jpg").write_bytes(b"secret")
        self.env.db.execute("UPDATE tracks SET artwork_path='../secret.jpg' WHERE id='t2'")
        self.assertEqual(self.req("GET", "/api/artwork/t2")[0], 404)

    def test_library_endpoints(self):
        s, js, _, _ = self.req("GET", "/api/tracks?q=song&limit=2")
        self.assertEqual((s, js["total"], len(js["items"])), (200, 3, 2))
        self.assertEqual(self.req("GET", "/api/tracks?limit=0")[0], 422)
        self.assertEqual(self.req("GET", "/api/tracks?limit=abc")[0], 422)
        self.assertEqual(self.req("GET", "/api/tracks?sort=evil")[0], 422)
        self.assertEqual(self.req("GET", "/api/tracks?hack=1")[0], 422)
        self.assertEqual(self.req("GET", "/api/artists")[1]["items"], [{"artist": "Band", "track_count": 3}])
        self.assertEqual(self.req("GET", "/api/albums?artist=Band")[1]["items"][0]["album"], "Record")
        pls = self.req("GET", "/api/playlists")[1]["items"]
        self.assertEqual((pls[0]["id"], pls[0]["track_count"], pls[0]["available_count"]), ("pl_1", 3, 3))
        pl = self.req("GET", "/api/playlists/pl_1")[1]
        self.assertEqual([t["id"] for t in pl["tracks"]], ["t2", "t1", "t2"])
        self.assertEqual(self.req("GET", "/api/playlists/pl_nope")[0], 404)
        s, js, _, _ = self.req("POST", "/api/playlists", body={"name": "Local", "track_ids": ["t3", "t1"]})
        self.assertEqual(s, 201)
        pid = js["id"]
        self.assertEqual(self.req("POST", "/api/playlists", body={"name": "x", "track_ids": ["zz"]})[0], 422)
        self.assertEqual(self.req("DELETE", "/api/playlists/pl_1")[0], 403)
        self.assertEqual(self.req("DELETE", "/api/playlists/" + pid)[0], 204)
        self.assertEqual(self.req("POST", "/api/favorites/t3", body={})[1], {"track_id": "t3", "favorite": True})
        self.assertEqual([t["id"] for t in self.req("GET", "/api/favorites")[1]["items"]], ["t3"])
        self.assertEqual(self.req("DELETE", "/api/favorites/t3")[0], 200)
        self.assertEqual(self.req("POST", "/api/favorites/nope", body={})[0], 404)
        (self.env.paths.music_local / "X - Y.mp3").write_bytes(b"\xff\xfbdata")
        self.assertEqual(self.req("POST", "/api/library/rescan", body={})[1], {"added": 1, "removed": 0})
        self.assertEqual(self.req("GET", "/api/history?limit=5")[1], {"items": []})
        self.assertEqual(self.req("GET", "/api/nope")[0], 404)
        self.assertEqual(self.req("PUT", "/api/tracks", body={})[0], 405)

    def test_player_endpoints(self):
        s, js, _, _ = self.req("POST", "/api/player/play", body={"context": "playlist:pl_1"})
        self.assertEqual((s, js["state"], js["track"]["id"]), (200, "playing", "t2"))
        self.assertEqual(self.req("POST", "/api/player/next", body={})[1]["track"]["id"], "t1")
        self.assertEqual(self.req("POST", "/api/player/pause")[1]["state"], "paused")
        self.assertEqual(self.req("POST", "/api/player/toggle", body={})[1]["state"], "playing")
        self.assertEqual(self.req("POST", "/api/player/seek", body={"position_ms": 30000})[1]["position_ms"], 30000)
        self.assertEqual(self.req("POST", "/api/player/shuffle", body={"shuffle": True})[1]["shuffle"], True)
        self.assertEqual(self.req("POST", "/api/player/repeat", body={"repeat": "one"})[1]["repeat"], "one")
        self.assertEqual(self.req("POST", "/api/player/repeat", body={"repeat": "maybe"})[0], 422)
        self.assertEqual(self.req("POST", "/api/player/crossfade", body={"seconds": 4})[1]["crossfade_s"], 4)
        self.assertEqual(self.req("POST", "/api/player/crossfade", body={"seconds": 13})[0], 422)
        self.assertIsNotNone(self.req("POST", "/api/player/sleep", body={"minutes": 30})[1]["sleep_timer_ends_at"])
        self.assertIsNone(self.req("POST", "/api/player/sleep", body={"minutes": 0})[1]["sleep_timer_ends_at"])
        self.assertEqual(self.req("POST", "/api/player/previous", body={})[0], 200)
        self.assertEqual(self.req("POST", "/api/player/stop", body={})[1]["state"], "stopped")
        self.assertEqual(self.req("POST", "/api/player/play", body={"context": "playlist:pl_x"})[0], 404)
        self.assertEqual(self.req("POST", "/api/player/play", body={"context": "weird"})[0], 422)
        self.assertEqual(self.req("POST", "/api/player/play", body={"context": "library", "start_index": 99})[0], 422)
        self.assertEqual(self.req("GET", "/api/player")[1]["state"], "stopped")
        self.assertEqual(self.req("GET", "/api/player/queue")[1]["context"], "playlist:pl_1")
        self.env.mpd.down = True
        s, js, _, _ = self.req("POST", "/api/player/next", body={})
        self.assertEqual((s, js["error"]["code"]), (503, "mpd_unavailable"))
        self.assertEqual(self.req("GET", "/api/status")[0], 200)  # status still answers

    def test_audio_and_bluetooth(self):
        s, js, _, _ = self.req("POST", "/api/audio/output", body={"output": "bluetooth"})
        self.assertEqual((s, js["error"]["code"]), (409, "conflict"))
        self.assertEqual(self.req("POST", "/api/audio/output", body={"output": "hdmi"})[0], 422)
        s, js, _, _ = self.req("GET", "/api/bluetooth/devices")
        self.assertEqual(s, 200)
        self.assertIn(SPEAKER, [d["address"] for d in js["items"]])
        self.assertIn("powered", js["adapter"])
        self.assertEqual(self.req("POST", "/api/bluetooth/scan", body={"seconds": 5})[0], 202)
        self.assertEqual(self.req("POST", "/api/bluetooth/scan", body={"seconds": 2})[0], 422)
        self.bt.wait_scan(10)
        self.assertEqual(self.req("POST", "/api/bluetooth/pair", body={"address": "bad; rm -rf /"})[0], 422)
        s, js, _, _ = self.req("POST", "/api/bluetooth/pair", body={"address": SPEAKER.lower()})
        self.assertEqual(s, 200, js)
        self.assertTrue(js["connected"])
        audio = self.req("GET", "/api/audio")[1]
        self.assertEqual((audio["output"], audio["bluetooth"]["address"]), ("bluetooth", SPEAKER))
        outs = {o["outputname"]: o["outputenabled"] for o in self.env.mpd.outputs()}
        self.assertEqual(outs, {"analog": "0", "bluetooth": "1"})
        self.assertEqual(self.req("POST", "/api/audio/output", body={"output": "analog"})[1]["output"], "analog")
        self.assertEqual(self.req("POST", "/api/bluetooth/disconnect", body={"address": SPEAKER})[0], 200)
        self.assertEqual(self.req("POST", "/api/bluetooth/forget", body={"address": SPEAKER})[0], 200)

    def test_settings(self):
        s, js, _, _ = self.req("GET", "/api/settings")
        self.assertEqual(s, 200)
        self.assertNotIn("player.state", js)
        self.assertEqual(js["player.repeat"], "off")
        s, js, _, _ = self.req("PATCH", "/api/settings", body={"player.volume": 20, "device.name": " Kitchen ",
                                                               "player.resume_autoplay": True})
        self.assertEqual((s, js["player.volume"], js["device.name"], js["player.resume_autoplay"]), (200, 20, "Kitchen", True))
        self.assertEqual(self.env.mpd.volume, 20)
        for bad in ({"player.volume": "x"}, {"nope": 1}, {"audio.output": "hdmi"}, {"device.name": ""},
                    {"sync.deletion_policy": "wipe"}, {"audio.bt_address": "zz"}, {}):
            self.assertEqual(self.req("PATCH", "/api/settings", body=bad)[0], 422, bad)

    def test_internal_command_mapping(self):
        def cmd(t, payload=None):
            return self.req("POST", "/api/internal/command", body={"id": "cmd_1", "type": t, "payload": payload or {}})

        s, js, _, _ = cmd("play_playlist", {"playlist_id": "pl_1", "start_index": 1})
        self.assertEqual((s, js), (200, {"status": "done"}))
        self.assertEqual(self.engine.state()["track"]["id"], "t1")
        for t, p, check in (
                ("pause", {}, lambda st: st["state"] == "paused"),
                ("play", {}, lambda st: st["state"] == "playing"),
                ("toggle", {}, lambda st: st["state"] == "paused"),
                ("next", {}, lambda st: st["queue_index"] == 2),
                ("previous", {}, lambda st: st["queue_index"] == 1),
                ("set_volume", {"volume": 15}, lambda st: st["volume"] == 15),
                ("seek", {"position_ms": 5000}, lambda st: st["position_ms"] == 5000),
                ("set_shuffle", {"shuffle": True}, lambda st: st["shuffle"] is True),
                ("set_repeat", {"repeat": "all"}, lambda st: st["repeat"] == "all"),
                ("stop", {}, lambda st: st["state"] == "stopped")):
            s, js, _, _ = cmd(t, p)
            self.assertEqual((s, js), (200, {"status": "done"}), t)
            self.assertTrue(check(self.engine.state()), t)
        self.assertEqual(cmd("set_output", {"output": "analog"})[1], {"status": "done"})
        r = cmd("set_output", {"output": "bluetooth"})[1]
        self.assertEqual(r["status"], "failed")
        r = cmd("set_volume", {"volume": 900})[1]
        self.assertEqual(r["status"], "failed")
        self.assertEqual(cmd("set_volume", {})[1]["status"], "failed")
        self.assertEqual(cmd("play_playlist", {"playlist_id": "pl_missing"})[1]["status"], "failed")
        self.assertEqual(cmd("sync_now")[0], 400)
        self.assertEqual(cmd("format_disk")[0], 400)
        self.assertEqual(self.req("POST", "/api/internal/command", body={"type": "play", "payload": []})[0], 400)
        s, js, _, _ = self.req("GET", "/api/internal/report")
        self.assertEqual(set(js), {"playback", "audio"})
        self.assertEqual(set(js["audio"]), {"output", "bluetooth"})
        self.assertEqual(js["playback"]["state"], "stopped")
        self.assertEqual(self.req("POST", "/api/internal/library-changed", body={})[1]["ok"], True)

    def test_library_changed_moves_m3u8_of_cloud_deleted_playlist(self):
        pls = self.env.paths.playlists
        self.assertEqual(self.req("POST", "/api/internal/library-changed", body={})[0], 200)
        self.assertEqual(len(list(pls.glob("*--pl_1.m3u8"))), 1)
        self.env.db.execute("DELETE FROM playlists WHERE id='pl_1'")  # what lyra-sync does
        self.assertEqual(self.req("POST", "/api/internal/library-changed", body={})[0], 200)
        self.assertEqual(list(pls.glob("*.m3u8")), [])
        self.assertEqual(len(list((pls / "deleted").glob("*--pl_1.m3u8"))), 1)

    def test_diagnostics(self):
        s, js, _, _ = self.req("GET", "/api/diagnostics")
        self.assertEqual(s, 200)
        names = {c["name"]: c for c in js["checks"]}
        for n in ("mpd", "bluetooth_adapter", "bluealsa", "disk", "database", "network", "cloud"):
            self.assertIn(n, names)
        self.assertTrue(names["mpd"]["ok"])
        self.assertTrue(names["database"]["ok"])


class PinTests(ApiTestBase):
    pin = "4821"

    def lan(self, method, path, headers=None):
        hdr = _Headers({"Host": "lyra.local", "X-Lyra-Local": "1", **(headers or {})})
        return self.api.handle(method, path, hdr, "192.168.1.9", lambda: b"")

    def test_pin_required_from_lan(self):
        self.assertEqual(self.lan("GET", "/api/status").status, 200)
        self.assertEqual(self.lan("GET", "/").status, 200)
        self.assertEqual(self.lan("GET", "/api/player").status, 401)
        self.assertEqual(self.lan("POST", "/api/player/pause").status, 401)
        self.assertEqual(self.lan("GET", "/api/player", {"X-Lyra-Pin": "0000"}).status, 401)
        self.assertEqual(self.lan("GET", "/api/player", {"X-Lyra-Pin": "4821"}).status, 200)
        # loopback (lyra-sync, CLI) is not asked for the PIN
        self.assertEqual(self.req("GET", "/api/player")[0], 200)



class PinConfigTests(unittest.TestCase):
    """CR-PL-2: ``Config.local_api_pin`` from lyra.conf / env, used by ``load_pin``."""

    def setUp(self):
        import os
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conf = os.path.join(self._tmp.name, "lyra.conf")
        self._env = {k: os.environ.pop(k) for k in ("LYRA_LOCAL_API_PIN", "LYRA_CONFIG") if k in os.environ}
        self.addCleanup(lambda: os.environ.update(self._env))

    def write(self, text):
        with open(self.conf, "w", encoding="utf-8") as f:
            f.write(text)

    def test_config_reads_pin_from_file_and_env(self):
        import os
        from lyra.config import load_config
        self.write("[lyra]\nlocal_api_pin = 1234 \n")
        self.assertEqual(load_config(self.conf).local_api_pin, "1234")
        os.environ["LYRA_LOCAL_API_PIN"] = "9876"
        try:
            self.assertEqual(load_config(self.conf).local_api_pin, "9876")
        finally:
            del os.environ["LYRA_LOCAL_API_PIN"]
        self.write("[lyra]\nlocal_api_pin =\n")
        self.assertIsNone(load_config(self.conf).local_api_pin)
        self.write("[lyra]\n")
        self.assertIsNone(load_config(self.conf).local_api_pin)

    def test_load_pin_prefers_config_field_and_keeps_fallbacks(self):
        import os
        from pathlib import Path
        from lyra.api.server import load_pin
        from lyra.config import Config, Paths
        os.environ["LYRA_CONFIG"] = self.conf  # missing file: no file fallback
        try:
            root = Paths(Path(self._tmp.name))
            self.assertEqual(load_pin(Config(paths=root, local_api_pin="555")), "555")
            self.assertEqual(load_pin(Config(paths=root, extra={"local_api_pin": "666"})), "666")
            self.assertIsNone(load_pin(Config(paths=root)))
            os.environ["LYRA_LOCAL_API_PIN"] = " 777 "
            self.assertEqual(load_pin(Config(paths=root)), "777")
        finally:
            os.environ.pop("LYRA_LOCAL_API_PIN", None)
            os.environ.pop("LYRA_CONFIG", None)


if __name__ == "__main__":
    unittest.main()
