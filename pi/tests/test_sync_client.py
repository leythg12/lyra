"""lyra.sync.client against the fake cloud: headers, typed errors, streaming Range download."""
from __future__ import annotations

import io
import ssl
import unittest

from lyra.config import VERSION
from lyra.device.identity import new_device_id, new_device_secret
from lyra.sync import client as c

from tests.fake_cloud import FakeCloud, free_port_url, sha


class ClientTest(unittest.TestCase):
    def setUp(self) -> None:
        self.cloud = FakeCloud().start()
        self.did, self.secret = new_device_id(), new_device_secret()
        self.cli = c.CloudClient(self.cloud.api_base, f"{self.did}.{self.secret}", connect_timeout=2, read_timeout=5)
        r = self.cli.post_json("/device/register", {"device_id": self.did, "device_secret": self.secret,
                                                    "info": {"hostname": "t", "version": VERSION, "model": "t"}},
                               auth=False)
        self.assertEqual(r["status"], "unclaimed")
        self.cloud.claim(self.did)

    def tearDown(self) -> None:
        self.cloud.stop()

    def test_headers_user_agent_and_bearer(self) -> None:
        self.cli.post_json("/device/heartbeat", {"state": {}, "recent_plays": []})
        reg, hb = self.cloud.requests[0], self.cloud.requests[-1]
        self.assertEqual(hb["headers"]["User-Agent"], f"LYRA-OS/{VERSION}")
        self.assertEqual(hb["headers"]["Authorization"], f"Bearer {self.did}.{self.secret}")
        self.assertNotIn("Authorization", reg["headers"])  # register is unauthenticated

    def test_typed_errors(self) -> None:
        cases = [(401, c.Unauthorized), (403, c.Forbidden), (404, c.NotFound), (409, c.Conflict),
                 (500, c.ServerError), (503, c.ServerError), (422, c.HTTPError)]
        for status, exc in cases:
            self.cloud.fail("/device/heartbeat", status)
            with self.assertRaises(exc) as cm:
                self.cli.post_json("/device/heartbeat", {"state": {}, "recent_plays": []})
            self.assertEqual(cm.exception.status, status)
        self.cloud.fail("/device/heartbeat", 429, retry_after=7)
        with self.assertRaises(c.RateLimited) as cm:
            self.cli.post_json("/device/heartbeat", {"state": {}, "recent_plays": []})
        self.assertEqual(cm.exception.retry_after, 7.0)
        self.assertEqual(cm.exception.code, "rate_limited")

    def test_network_errors(self) -> None:
        down = c.CloudClient(free_port_url() + "/api/v1", "x.y", connect_timeout=0.3, read_timeout=1)
        with self.assertRaises(c.NetworkError):
            down.get_json("/device/sync/changes", {"since": 0})
        self.cloud.offline = True
        with self.assertRaises(c.NetworkError):
            self.cli.get_json("/device/sync/changes", {"since": 0})

    def test_tls_verification_always_on(self) -> None:
        https = c.CloudClient("https://music.leyth.dev/api/v1", "x.y")
        self.assertEqual(https._ssl.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(https._ssl.check_hostname)
        with self.assertRaises(ValueError):
            c.CloudClient("ftp://example.com/api")

    def test_download_resume_206(self) -> None:
        data = bytes(range(256)) * 4000  # ~1 MB, several 256 KiB chunks
        t = self.cloud.add_track(data)
        f = io.BytesIO(data[:100_000])
        res = self.cli.download(f"/device/tracks/{t['id']}/file", f, offset=100_000)
        self.assertEqual(res.status, 206)
        self.assertFalse(res.restarted)
        self.assertEqual(res.total_size, len(data))
        self.assertEqual(f.getvalue(), data)
        self.assertEqual(self.cloud.requests[-1]["headers"]["Range"], "bytes=100000-")
        self.assertEqual(self.cloud.served_bytes[t["id"]], len(data) - 100_000)

    def test_download_server_ignores_range_restarts(self) -> None:
        data = b"abc" * 100_000
        t = self.cloud.add_track(data)
        self.cloud.ignore_range = True
        f = io.BytesIO(b"garbage-prefix")
        restarted = []
        res = self.cli.download(f"/device/tracks/{t['id']}/file", f, offset=14,
                                on_restart=lambda: restarted.append(1))
        self.assertEqual(res.status, 200)
        self.assertTrue(res.restarted)
        self.assertEqual(restarted, [1])
        self.assertEqual(f.getvalue(), data)

    def test_download_drop_keeps_bytes(self) -> None:
        data = b"z" * 700_000
        t = self.cloud.add_track(data)
        self.cloud.drop_after[t["id"]] = [300_000]
        f = io.BytesIO()
        with self.assertRaises(c.NetworkError):
            self.cli.download(f"/device/tracks/{t['id']}/file", f)
        self.assertEqual(len(f.getvalue()), 300_000)
        self.cli.download(f"/device/tracks/{t['id']}/file", f, offset=300_000)
        self.assertEqual(sha(f.getvalue()), t["sha256"])

    def test_download_too_many_bytes(self) -> None:
        t = self.cloud.add_track(b"q" * 5000)
        with self.assertRaises(c.BadResponse):
            self.cli.download(f"/device/tracks/{t['id']}/file", io.BytesIO(), max_bytes=1000)


if __name__ == "__main__":
    unittest.main()
