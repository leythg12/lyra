"""lyra-core /api/update/* routes (routes_update.py): proxying to the lyra-update socket, the
streaming upload (size limit, free-space check, gzip check, file handed over then removed)."""
from __future__ import annotations

import gzip
import shutil
import socket
import tempfile
from collections import namedtuple
from pathlib import Path
from unittest import mock

from lyra.api import routes_update
from lyra.update.server import UpdateClientError

from tests.test_api_server import ApiTestBase


class FakeUpdateClient:
    def __init__(self):
        self.calls = []
        self.fail: UpdateClientError | None = None
        self.seen_upload: bytes | None = None

    def call(self, op, timeout=None, **args):
        self.calls.append((op, args))
        if self.fail:
            raise self.fail
        if op == "status":
            return {"status": {"phase": "idle"}, "config": {"channel": "stable", "auto": False},
                    "current": "0.4.0", "previous": None, "last_result": None}
        if op == "uploaded":
            p = Path(args["path"])
            self.seen_upload = p.read_bytes()
            p.unlink()          # the updater moves the file into its own directory
            return {"verified": True, "version": "0.5.0", "changelog": "c"}
        return {"ok": op}


class UpdateRouteTests(ApiTestBase):
    def setUp(self):
        super().setUp()
        self.client = FakeUpdateClient()
        self.api.update_client = self.client
        self.incoming = Path(tempfile.mkdtemp(prefix="lyra-incoming-"))
        self.api.update_incoming = self.incoming

    def tearDown(self):
        super().tearDown()
        shutil.rmtree(self.incoming, ignore_errors=True)

    def test_status_and_actions(self):
        s, js, _, _ = self.req("GET", "/api/update")
        self.assertEqual((s, js["current"]), (200, "0.4.0"))
        self.assertEqual(self.req("POST", "/api/update/check", {})[0], 200)
        s, js, _, _ = self.req("POST", "/api/update/install", {"now": True})
        self.assertEqual(s, 202)
        self.assertEqual(self.client.calls[-1], ("install", {"source": "online", "now": True}))
        self.req("POST", "/api/update/install", {"source": "file", "reboot": True})
        self.assertEqual(self.client.calls[-1], ("install", {"source": "file", "reboot": True}))
        self.assertEqual(self.req("POST", "/api/update/rollback", {})[0], 202)
        s, _, _, _ = self.req("POST", "/api/update/config", {"channel": "beta", "auto": True})
        self.assertEqual(s, 200)
        self.assertEqual(self.client.calls[-1], ("set_config", {"channel": "beta", "auto": True}))

    def test_validation(self):
        self.assertEqual(self.req("POST", "/api/update/install", {"evil": 1})[0], 422)
        self.assertEqual(self.req("POST", "/api/update/install", {"source": "ftp"})[0], 422)
        self.assertEqual(self.req("POST", "/api/update/install", {"now": "yes"})[0], 422)
        self.assertEqual(self.req("POST", "/api/update/config", {"channel": "nightly"})[0], 422)
        self.assertEqual(self.req("POST", "/api/update/config", {})[0], 422)
        self.assertEqual(self.req("POST", "/api/update/install", {}, local=False)[0], 403)   # X-Lyra-Local

    def test_errors_mapped(self):
        self.client.fail = UpdateClientError("down", "unavailable")
        self.assertEqual(self.req("GET", "/api/update")[0], 503)
        self.client.fail = UpdateClientError("busy", "busy")
        s, js, _, _ = self.req("POST", "/api/update/install", {})
        self.assertEqual((s, js["error"]["code"]), (409, "busy"))
        self.client.fail = UpdateClientError("bad", "verify_failed")
        self.assertEqual(self.req("POST", "/api/update/install", {"source": "file"})[0], 422)

    def test_upload_streams_and_hands_over(self):
        body = gzip.compress(b"x" * 300_000)
        s, js, _, _ = self.req("POST", "/api/update/upload", raw=body,
                               headers={"Content-Type": "application/gzip"})
        self.assertEqual(s, 200, js)
        self.assertEqual(js, {"verified": True, "version": "0.5.0", "changelog": "c"})
        self.assertEqual(self.client.seen_upload, body)
        op, args = self.client.calls[-1]
        self.assertEqual(op, "uploaded")
        self.assertEqual(Path(args["path"]).parent, self.incoming)
        self.assertEqual(list(self.incoming.iterdir()), [])

    def test_upload_not_gzip(self):
        s, js, _, _ = self.req("POST", "/api/update/upload", raw=b"PK\x03\x04 zip file")
        self.assertEqual(s, 415)
        self.assertEqual(list(self.incoming.iterdir()), [])

    def test_upload_verify_failure_cleans_up(self):
        self.client.fail = UpdateClientError("bad signature", "verify_failed")
        s, js, _, _ = self.req("POST", "/api/update/upload", raw=gzip.compress(b"y"))
        self.assertEqual((s, js["error"]["code"]), (422, "verify_failed"))
        self.assertEqual(list(self.incoming.iterdir()), [])

    def test_upload_free_space_check(self):
        Usage = namedtuple("Usage", "total used free")
        with mock.patch.object(routes_update.shutil, "disk_usage", return_value=Usage(10**9, 10**9, 10**6)):
            s, js, _, _ = self.req("POST", "/api/update/upload", raw=gzip.compress(b"z" * 1000))
        self.assertEqual((s, js["error"]["code"]), (507, "no_space"))
        self.assertEqual([c for c in self.client.calls if c[0] == "uploaded"], [])

    def test_upload_size_limit(self):
        # Declared 300 MB: refused from the headers alone, before any body byte is read.
        sock = socket.create_connection(("127.0.0.1", self.server.port), timeout=10)
        try:
            sock.sendall(b"POST /api/update/upload HTTP/1.1\r\nHost: lyra.local\r\nX-Lyra-Local: 1\r\n"
                         b"Content-Type: application/gzip\r\nContent-Length: 314572800\r\n\r\n")
            resp = sock.recv(65536).decode("latin-1")
        finally:
            sock.close()
        self.assertTrue(resp.startswith("HTTP/1.1 413") or resp.startswith("HTTP/1.0 413"), resp[:80])
        self.assertEqual(list(self.incoming.iterdir()), [])

    def test_upload_requires_local_header(self):
        s, _, _, _ = self.req("POST", "/api/update/upload", raw=gzip.compress(b"a"), local=False)
        self.assertEqual(s, 403)
