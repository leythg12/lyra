#!/usr/bin/env python3
"""LYRA end-to-end integration test (stdlib only).

Runs the real cloud Worker (``wrangler dev``, local D1 + R2, fresh persisted state) and a
simulated Raspberry Pi (temporary ``LYRA_ROOT``, real ``lyra.device.firstboot``, real
``lyra.core`` with the fake MPD + fake Bluetooth backends, real ``lyra.sync``) and drives the
whole product scenario through the public HTTP APIs:

  register -> claim -> upload (binding mode) -> playlists -> sync -> offline playback
  (Bluetooth + analog) -> reboot without internet -> cloud back -> incremental sync
  (reorder + delete under 'keep') -> remote control -> authorization checks.

Usage (from the repository root)::

    python tests/e2e/run_e2e.py [--keep] [--verbose]

Prints PASS/FAIL per step, exits non-zero on failure, always tears the processes down and prints
the log directory when something failed (or with ``--keep``).
Requirements: Python 3.11+, Node.js with ``cloud/worker/node_modules`` installed (``npm ci``).
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.parse
from pathlib import Path
from typing import Any, Callable

REPO = Path(__file__).resolve().parents[2]
WORKER_DIR = REPO / "cloud" / "worker"
PI_DIR = REPO / "pi"
WIN = os.name == "nt"
DEVICE_ID_RE = re.compile(r"^LYRA-[0-9A-F]{8}-[0-9A-F]{4}-4[0-9A-F]{3}-[89AB][0-9A-F]{3}-[0-9A-F]{12}$")
BT_HEADPHONES = "00:1B:66:A1:B2:C3"   # FakeBluetoothBackend.with_demo_devices()

VERBOSE = False


def log(msg: str) -> None:
    if VERBOSE:
        print(f"    . {msg}", flush=True)


class StepFailed(AssertionError):
    pass


def check(cond: Any, msg: str) -> None:
    if not cond:
        raise StepFailed(msg)


def wait_for(pred: Callable[[], Any], timeout: float, what: str, interval: float = 0.5) -> Any:
    deadline = time.monotonic() + timeout
    last_exc: BaseException | None = None
    while time.monotonic() < deadline:
        try:
            v = pred()
            if v:
                return v
        except Exception as e:  # noqa: BLE001
            last_exc = e
        time.sleep(interval)
    raise StepFailed(f"timeout after {timeout:.0f}s waiting for {what}"
                     + (f" (last error: {last_exc!r})" if last_exc else ""))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


# ==== HTTP =====================================================================================
class Resp:
    def __init__(self, status: int, headers: dict[str, str], body: bytes, set_cookies: list[str]):
        self.status, self.headers, self.body, self.set_cookies = status, headers, body, set_cookies

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8")) if self.body else None

    def __repr__(self) -> str:
        return f"<{self.status} {self.body[:300]!r}>"


def http_request(method: str, url: str, body: Any = None, headers: dict[str, str] | None = None,
                 raw: bytes | None = None, timeout: float = 30.0) -> Resp:
    u = urllib.parse.urlsplit(url)
    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=timeout)
    h = dict(headers or {})
    data = raw
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        h.setdefault("Content-Type", "application/json")
    path = u.path + (("?" + u.query) if u.query else "")
    try:
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        payload = r.read()
        return Resp(r.status, {k.lower(): v for k, v in r.getheaders()}, payload,
                    r.msg.get_all("Set-Cookie") or [])
    finally:
        conn.close()


class CloudUser:
    """A browser-like API client: X-Lyra-Client header + cookie jar (the session cookie is
    ``Secure``; we keep it manually because dev runs on plain http://127.0.0.1)."""

    def __init__(self, base: str):
        self.base = base.rstrip("/") + "/api/v1"
        self.cookies: dict[str, str] = {}

    def req(self, method: str, path: str, body: Any = None, *, csrf: bool = True, raw: bytes | None = None,
            headers: dict[str, str] | None = None) -> Resp:
        h = dict(headers or {})
        if csrf and method not in ("GET", "HEAD"):
            h["X-Lyra-Client"] = "web"
        if self.cookies:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        r = http_request(method, self.base + path, body, h, raw)
        for sc in r.set_cookies:
            name, _, rest = sc.partition("=")
            value = rest.split(";", 1)[0]
            if "Max-Age=0" in sc or not value:
                self.cookies.pop(name.strip(), None)
            else:
                self.cookies[name.strip()] = value
        return r

    def ok(self, method: str, path: str, body: Any = None, expect: tuple[int, ...] = (200, 201, 204)) -> Any:
        r = self.req(method, path, body)
        check(r.status in expect, f"{method} {path} -> {r.status} {r.body[:300]!r}")
        return r.json()


class LocalApi:
    def __init__(self, port: int):
        self.base = f"http://127.0.0.1:{port}"

    def get(self, path: str) -> Any:
        r = http_request("GET", self.base + path, timeout=10)
        check(r.status == 200, f"GET {path} -> {r!r}")
        return r.json()

    def post(self, path: str, body: Any = None, expect: tuple[int, ...] = (200, 202)) -> Any:
        r = http_request("POST", self.base + path, body if body is not None else {},
                         {"X-Lyra-Local": "1"}, timeout=30)
        check(r.status in expect, f"POST {path} -> {r!r}")
        return r.json()


# ==== test media ===============================================================================
def _id3v2(title: str, artist: str) -> bytes:
    def frame(fid: str, text: str) -> bytes:
        data = b"\x03" + text.encode("utf-8")   # encoding 3 = UTF-8 (ID3v2.4)
        return fid.encode("ascii") + _syncsafe(len(data)) + b"\x00\x00" + data

    body = frame("TIT2", title) + frame("TPE1", artist) + b"\x00" * 64   # + padding
    return b"ID3\x04\x00\x00" + _syncsafe(len(body)) + body


def _syncsafe(n: int) -> bytes:
    return bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])


def make_mp3(title: str, artist: str, frames: int) -> bytes:
    """ID3v2.4 tag + ``frames`` MPEG-1 Layer III frames (128 kb/s, 44.1 kHz, mono, no CRC).
    All-zero side info / main data decodes to digital silence. 1152 samples per frame."""
    header = bytes([0xFF, 0xFB, 0x90, 0xC0])
    frame_len = 144 * 128000 // 44100                 # 417 bytes, padding bit 0
    frame = header + b"\x00" * (frame_len - 4)
    return _id3v2(title, artist) + frame * frames


def make_flac(seed: int) -> bytes:
    """``fLaC`` + a STREAMINFO block (last-metadata-block flag set) + filler frames."""
    sample_rate, channels, bps, total = 44100, 2, 16, 44100 * 2
    packed = (sample_rate << 44) | ((channels - 1) << 41) | ((bps - 1) << 36) | total
    streaminfo = struct.pack(">HH", 4096, 4096) + (0).to_bytes(3, "big") + (0).to_bytes(3, "big") \
        + packed.to_bytes(8, "big") + hashlib.md5(str(seed).encode()).digest()
    block = bytes([0x80]) + len(streaminfo).to_bytes(3, "big") + streaminfo
    return b"fLaC" + block + bytes([0xFF, 0xF8, 0x69, 0x08]) + bytes(range(256)) * 8


# ==== processes ================================================================================
class Proc:
    def __init__(self, name: str, args: list[str], cwd: Path, env: dict[str, str], logdir: Path):
        self.name = name
        self.logfile = logdir / f"{name}.log"
        self._fh = open(self.logfile, "ab")
        self._fh.write(f"\n===== start {time.strftime('%H:%M:%S')} {' '.join(args)}\n".encode())
        self._fh.flush()
        kw: dict[str, Any] = {}
        if WIN:
            kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        else:
            kw["start_new_session"] = True
        self.p = subprocess.Popen(args, cwd=str(cwd), env=env, stdout=self._fh, stderr=subprocess.STDOUT,
                                  stdin=subprocess.DEVNULL, **kw)

    def alive(self) -> bool:
        return self.p.poll() is None

    def kill(self) -> None:
        """Hard kill of the whole process tree (simulates pulling the plug)."""
        if self.p.poll() is None:
            if WIN:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.p.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                try:
                    os.killpg(self.p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            try:
                self.p.wait(timeout=15)
            except subprocess.TimeoutExpired:
                pass
        self._fh.close()

    def tail(self, n: int = 25) -> str:
        try:
            return "\n".join(self.logfile.read_text("utf-8", "replace").splitlines()[-n:])
        except OSError:
            return ""


class Env:
    def __init__(self, work: Path):
        self.work = work
        self.logs = work / "logs"
        self.logs.mkdir(parents=True, exist_ok=True)
        self.state = work / "wrangler-state"
        self.assets = work / "assets"
        self.assets.mkdir(exist_ok=True)
        (self.assets / "index.html").write_text("<!doctype html><title>LYRA e2e</title>", "utf-8")
        self.root = work / "pi-root"
        self.cloud_port = free_port()
        self.api_port = free_port()
        self.cloud_url = f"http://127.0.0.1:{self.cloud_port}"
        self.wrangler: Proc | None = None
        self.core: Proc | None = None
        self.sync: Proc | None = None

    # ---- cloud ----
    def _wrangler_cmd(self) -> list[str]:
        js = WORKER_DIR / "node_modules" / "wrangler" / "bin" / "wrangler.js"
        check(js.exists(), f"{js} not found - run `npm ci` in cloud/worker")
        cfg = WORKER_DIR / "wrangler.toml"            # git-ignored; fall back to the committed example
        cfg = cfg if cfg.exists() else WORKER_DIR / "wrangler.example.toml"
        return ["node", str(js), "--config", str(cfg)]

    def _node_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.update({"CI": "1", "WRANGLER_SEND_METRICS": "false", "NO_COLOR": "1", "FORCE_COLOR": "0"})
        return env

    def migrate(self) -> str:
        r = subprocess.run(self._wrangler_cmd() + ["d1", "migrations", "apply", "lyra-db", "--local",
                                                   "--persist-to", str(self.state)],
                           cwd=str(WORKER_DIR), env=self._node_env(), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=180)
        (self.logs / "migrations.log").write_text(r.stdout + r.stderr, "utf-8")
        check(r.returncode == 0, f"migrations failed (exit {r.returncode}): {r.stderr[-500:]}")
        return r.stdout

    def start_cloud(self) -> None:
        args = self._wrangler_cmd() + [
            "dev", "--ip", "127.0.0.1", "--port", str(self.cloud_port), "--persist-to", str(self.state),
            "--assets", str(self.assets), "--show-interactive-dev-session=false", "--log-level", "info",
            "--var", "ALLOW_SIGNUP:true", "--var", f"PUBLIC_URL:{self.cloud_url}",
            "--inspector-port", str(free_port())]
        self.wrangler = Proc("wrangler", args, WORKER_DIR, self._node_env(), self.logs)

        def ready() -> bool:
            if not self.wrangler.alive():
                raise StepFailed("wrangler exited:\n" + self.wrangler.tail())
            r = http_request("GET", self.cloud_url + "/api/v1/auth/me", timeout=3)
            return r.status == 401
        wait_for(ready, 120, "wrangler dev to answer /api/v1/auth/me", 1.0)

    def stop_cloud(self) -> None:
        if self.wrangler:
            self.wrangler.kill()
            self.wrangler = None
        wait_for(lambda: not port_open(self.cloud_port), 20, "cloud port to close")

    # ---- pi ----
    def pi_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.update({
            "PYTHONPATH": str(PI_DIR), "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
            "LYRA_ROOT": str(self.root), "LYRA_CONFIG": str(self.work / "lyra.conf"),
            "LYRA_CLOUD_URL": self.cloud_url, "LYRA_LOCAL_API_HOST": "127.0.0.1",
            "LYRA_LOCAL_API_PORT": str(self.api_port), "LYRA_MPD_BACKEND": "fake",
            "LYRA_BLUETOOTH_BACKEND": "fake", "LYRA_LOG_LEVEL": os.environ.get("LYRA_E2E_LOG_LEVEL", "DEBUG"),
        })
        env.pop("JOURNAL_STREAM", None)
        env.pop("NOTIFY_SOCKET", None)
        return env

    def firstboot(self) -> dict:
        r = subprocess.run([sys.executable, "-m", "lyra.device.firstboot", "--json"], cwd=str(REPO),
                           env=self.pi_env(), capture_output=True, text=True, timeout=60)
        (self.logs / "firstboot.log").write_text(r.stdout + r.stderr, "utf-8")
        check(r.returncode == 0, f"firstboot exit {r.returncode}: {r.stderr[-500:]}")
        return json.loads(r.stdout)

    def start_pi(self) -> None:
        self.core = Proc("lyra-core", [sys.executable, "-m", "lyra.core"], REPO, self.pi_env(), self.logs)
        local = LocalApi(self.api_port)

        def ready() -> bool:
            if not self.core.alive():
                raise StepFailed("lyra-core exited:\n" + self.core.tail())
            return bool(local.get("/api/status"))
        wait_for(ready, 60, "lyra-core local API", 0.5)
        self.sync = Proc("lyra-sync", [sys.executable, "-m", "lyra.sync"], REPO, self.pi_env(), self.logs)

    def kill_pi(self) -> None:
        for p in (self.sync, self.core):
            if p:
                p.kill()
        self.sync = self.core = None

    def teardown(self) -> None:
        self.kill_pi()
        if self.wrangler:
            self.wrangler.kill()
            self.wrangler = None

    # ---- pi database (read-only view, like a technician would inspect it) ----
    def pi_db(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        db = self.root / "database" / "lyra.db"
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=10)
        try:
            conn.row_factory = sqlite3.Row
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    def pi_state(self, key: str, default: Any = None) -> Any:
        rows = self.pi_db("SELECT value FROM sync_state WHERE key=?", (key,))
        return json.loads(rows[0]["value"]) if rows else default

    def pi_playlist_order(self, pid: str) -> list[str]:
        return [r["track_id"] for r in self.pi_db(
            "SELECT track_id FROM playlist_tracks WHERE playlist_id=? ORDER BY position", (pid,))]


# ==== scenario =================================================================================
class Scenario:
    def __init__(self, env: Env):
        self.e = env
        self.local = LocalApi(env.api_port)
        self.user = CloudUser(env.cloud_url)
        self.user2 = CloudUser(env.cloud_url)
        self.device_id = ""
        self.tracks: list[dict] = []          # cloud Track objects, upload order
        self.files: dict[str, bytes] = {}     # track id -> bytes
        self.pl1: dict = {}
        self.pl2: dict = {}

    # ---------- helpers ----------
    def status(self) -> dict:
        return self.local.get("/api/status")

    def cloud_device(self, user: CloudUser | None = None) -> dict | None:
        items = (user or self.user).ok("GET", "/devices")["items"]
        return next((d for d in items if d["id"] == self.device_id), None)

    def upload(self, filename: str, data: bytes, meta: dict) -> dict:
        sha = hashlib.sha256(data).hexdigest()
        r = self.user.ok("POST", "/uploads", {"filename": filename, "size_bytes": len(data),
                                              "mime": "audio/flac" if filename.endswith(".flac") else "audio/mpeg",
                                              "sha256": sha, "metadata": meta})
        check(r["duplicate"] is False, f"unexpected duplicate for {filename}")
        up = r["upload"]
        check(up["mode"] == "binding", f"expected binding mode, got {up['mode']}")
        nums = list(range(1, up["part_count"] + 1))
        parts = self.user.ok("POST", f"/uploads/{up['id']}/parts", {"part_numbers": nums})["parts"]
        check(len(parts) == len(nums), "part URL count")
        for p in parts:
            n = p["part_number"]
            chunk = data[(n - 1) * up["part_size"]: n * up["part_size"]]
            pr = http_request(p["method"], p["url"], raw=chunk, headers=dict(p.get("headers") or {}))
            check(pr.status == 200, f"PUT part {n} -> {pr!r}")
            etag = pr.json()["etag"]
            self.user.ok("POST", f"/uploads/{up['id']}/parts/{n}", {"etag": etag, "size_bytes": len(chunk)},
                         expect=(204,))
        t = self.user.ok("POST", f"/uploads/{up['id']}/complete")["track"]
        check(t["sha256"] == sha and t["size_bytes"] == len(data) and t["status"] == "ready",
              f"track after complete: {t}")
        self.files[t["id"]] = data
        return t

    def pi_track_rows(self) -> dict[str, sqlite3.Row]:
        return {r["id"]: r for r in self.e.pi_db("SELECT * FROM tracks WHERE source='cloud'")}

    def wait_synced_files(self, ids: list[str], timeout: float = 120) -> None:
        def done() -> bool:
            rows = self.pi_track_rows()
            return all(i in rows and rows[i]["available"] == 1 for i in ids)
        wait_for(done, timeout, f"{len(ids)} tracks downloaded on the Pi", 1.0)

    # ---------- steps ----------
    def s01_cloud_up(self) -> str:
        out = self.e.migrate()
        check("0001_init.sql" in out and "0002_worker_support.sql" in out, "migrations listed")
        self.e.start_cloud()
        return f"wrangler dev on :{self.e.cloud_port}, D1 migrations applied, state {self.e.state.name}"

    def s02_firstboot(self) -> str:
        s = self.e.firstboot()
        check(s["ok"] and s["identity_created"], f"firstboot summary {s}")
        check(DEVICE_ID_RE.match(s["device_id"]), f"device id format {s['device_id']}")
        self.device_id = s["device_id"]
        s2 = self.e.firstboot()   # idempotent: same identity
        check(s2["device_id"] == self.device_id and s2["already_done"] and not s2["identity_created"],
              "second firstboot changed the identity")
        return f"device id {self.device_id} (firstboot idempotent)"

    def s03_pi_up_and_registered(self) -> str:
        self.e.start_pi()

        def unclaimed_code() -> dict | None:
            d = self.status()["device"]
            return d if d.get("registered") and d.get("claim_code") and not d["claimed"] else None
        d = wait_for(unclaimed_code, 60, "device registered with a claim code in /api/status")
        check(d["id"] == self.device_id, "status shows another device id")
        check(re.fullmatch(r"[0-9A-Z-]{8,9}", d["claim_code"]), f"claim code format {d['claim_code']!r}")
        check(d["claim_url"] and d["claim_url"].startswith(self.e.cloud_url), f"claim_url {d['claim_url']}")
        qr = http_request("GET", self.local.base + "/api/device/qr.svg")
        check(qr.status == 200 and b"<svg" in qr.body, "claim QR svg")
        self.claim_code = d["claim_code"]
        return f"unclaimed, claim code {d['claim_code']} visible in GET /api/status (+ QR)"

    def s04_signup(self) -> str:
        r = self.user.req("POST", "/auth/signup", {"email": "owner@example.test", "password": "correct horse battery",
                                                   "name": "Owner"}, csrf=False)
        check(r.status == 403, f"signup without X-Lyra-Client must be 403, got {r.status}")
        u = self.user.ok("POST", "/auth/signup", {"email": "owner@example.test", "password": "correct horse battery",
                                                  "name": "Owner"})["user"]
        check(u["is_owner"] is True, "first user is owner")
        check("lyra_session" in self.user.cookies, "session cookie set")
        me = self.user.ok("GET", "/auth/me")["user"]
        check(me["id"] == u["id"], "/auth/me")
        return f"user {u['id']} (owner), cookie session, CSRF header enforced"

    def s05_claim(self) -> str:
        d = self.user.ok("POST", "/devices/claim", {"claim_code": self.claim_code, "name": "Living room"})["device"]
        check(d["id"] == self.device_id, "claimed device id")
        check(d["deletion_policy"] == "keep", "default deletion policy keep")
        r = self.user.req("POST", "/devices/claim", {"claim_code": self.claim_code})
        check(r.status in (404, 409), f"re-using the claim code must fail, got {r.status}")
        st = wait_for(lambda: (s := self.status()["device"])["claimed"] and s, 45,
                      "Pi to see the claim via heartbeat")
        check(st["owner_name"] == "Owner", f"owner name on Pi {st.get('owner_name')}")
        check(st["claim_code"] is None, "claim code hidden after claim")
        wait_for(lambda: self.status()["device"]["name"] == "Living room", 45, "device name from cloud")
        return "claimed; Pi shows owner 'Owner' and name 'Living room'"

    def s06_upload(self) -> str:
        specs = [("01 Sunrise.mp3", make_mp3("Sunrise", "E2E Band", 60), {"title": "Sunrise", "artist": "E2E Band",
                  "album": "Test Album", "track_number": 1, "duration_ms": 1567}),
                 ("02 Noon.mp3", make_mp3("Noon", "E2E Band", 80), {"title": "Noon", "artist": "E2E Band",
                  "album": "Test Album", "track_number": 2, "duration_ms": 2090}),
                 ("03 Dusk.mp3", make_mp3("Dusk", "E2E Band", 100), {"title": "Dusk", "artist": "E2E Band",
                  "album": "Test Album", "track_number": 3, "duration_ms": 2612}),
                 ("04 Night.mp3", make_mp3("Night", "Other Artist", 70), {"title": "Night",
                  "artist": "Other Artist", "album": "Other Album", "duration_ms": 1828}),
                 ("05 Lossless.flac", make_flac(5), {"title": "Lossless", "artist": "E2E Band",
                  "album": "Hi-Fi", "duration_ms": 2000})]
        for fn, data, meta in specs:
            self.tracks.append(self.upload(fn, data, meta))
        fmts = [t["format"] for t in self.tracks]
        check(fmts == ["mp3", "mp3", "mp3", "mp3", "flac"], f"formats {fmts}")
        # duplicate detection on the same content
        dup = self.user.ok("POST", "/uploads", {"filename": "copy.mp3", "size_bytes": len(specs[0][1]),
                                                "sha256": hashlib.sha256(specs[0][1]).hexdigest(), "metadata": {}})
        check(dup["duplicate"] is True, "re-upload of identical file must be a duplicate")
        # magic-byte check rejects garbage pretending to be mp3
        junk = b"this is not audio" * 10
        r = self.user.ok("POST", "/uploads", {"filename": "junk.mp3", "size_bytes": len(junk),
                                              "sha256": hashlib.sha256(junk).hexdigest(), "metadata": {}})
        up = r["upload"]
        p = self.user.ok("POST", f"/uploads/{up['id']}/parts", {"part_numbers": [1]})["parts"][0]
        check(http_request("PUT", p["url"], raw=junk).status == 200, "junk part PUT")
        rc = self.user.req("POST", f"/uploads/{up['id']}/complete")
        check(rc.status == 415, f"junk upload must be rejected 415, got {rc.status}")
        lst = self.user.ok("GET", "/tracks")
        check(lst["total"] == 5, f"cloud track total {lst['total']}")
        return "4 MP3 (ID3v2.4 + MPEG-1 L3 frames) + 1 FLAC via create/parts/PUT/record/complete; dup + 415 checked"

    def s07_playlists(self) -> str:
        t = [x["id"] for x in self.tracks]
        order1 = [t[2], t[0], t[4], t[0], t[1]]         # duplicate t0
        order2 = [t[3], t[1], t[1], t[2]]               # duplicate t1
        self.pl1 = self.user.ok("POST", "/playlists", {"name": "Morning Mix", "track_ids": order1})["playlist"]
        self.pl2 = self.user.ok("POST", "/playlists", {"name": "Evening", "description": "e2e",
                                                       "track_ids": order2})["playlist"]
        for pl, order in ((self.pl1, order1), (self.pl2, order2)):
            got = self.user.ok("GET", f"/playlists/{pl['id']}")["playlist"]["track_ids"]
            check(got == order, f"cloud order {got} != {order}")
        self.order1, self.order2 = order1, order2
        return f"{self.pl1['id']} (5 entries, dup), {self.pl2['id']} (4 entries, dup)"

    def s08_sync(self) -> str:
        d = wait_for(lambda: (x := self.cloud_device()) and x["status"] == "online" and x, 45, "device online")
        cmd = self.user.ok("POST", f"/devices/{self.device_id}/commands", {"type": "sync_now", "payload": {}})["command"]
        ids = [x["id"] for x in self.tracks]
        self.wait_synced_files(ids, 120)

        def cmd_done() -> bool:
            items = self.user.ok("GET", f"/devices/{self.device_id}/commands")["items"]
            c = next(i for i in items if i["id"] == cmd["id"])
            return c["status"] == "done"
        wait_for(cmd_done, 45, "sync_now command acked done")
        return f"sync_now {cmd['id']} done; {len(ids)} tracks downloaded (device {d['status']})"

    def s09_verify_files_playlists(self) -> str:
        rows = self.pi_track_rows()
        for tid, data in self.files.items():
            r = rows[tid]
            sha = hashlib.sha256(data).hexdigest()
            ext = "flac" if data[:4] == b"fLaC" else "mp3"
            check(r["rel_path"] == f"cloud/{sha[:2]}/{sha}.{ext}", f"content-addressed path {r['rel_path']}")
            f = self.e.root / "music" / r["rel_path"]
            check(f.is_file(), f"{f} missing")
            check(hashlib.sha256(f.read_bytes()).hexdigest() == sha, f"sha256 mismatch for {f}")
            check(r["sha256"] == sha and r["size_bytes"] == len(data), "db sha/size")

        def orders_match() -> bool:
            return (self.e.pi_playlist_order(self.pl1["id"]) == self.order1
                    and self.e.pi_playlist_order(self.pl2["id"]) == self.order2)
        wait_for(orders_match, 30, "Pi playlist order == cloud order")
        api_pl = self.local.get(f"/api/playlists/{self.pl1['id']}")
        check([x["id"] for x in api_pl["tracks"]] == self.order1, "local API playlist order")
        lst = self.local.get("/api/tracks")
        check(lst["total"] == 5, f"local /api/tracks total {lst['total']}")
        m3u = self.e.root / "playlists"
        wait_for(lambda: any(m3u.glob("*.m3u8")), 20, "m3u8 export for MPD")
        st = self.status()["device"]
        check(st["last_sync_at"], "last_sync_at set")
        return "5 files content-addressed + sha256 verified; both playlists identical incl. duplicates; m3u8 exported"

    def s10_disconnect(self) -> str:
        self.e.stop_cloud()
        wait_for(lambda: self.status()["device"]["cloud_online"] is False, 60, "Pi to notice the cloud is down")
        check(self.e.sync and self.e.sync.alive(), "lyra-sync exited after the outage")
        return "wrangler stopped; Pi reports cloud_online=false; lyra-sync still running"

    def s11_bluetooth_play1(self) -> str:
        devs = self.local.get("/api/bluetooth/devices")
        check(any(d["address"] == BT_HEADPHONES for d in devs["items"]), "fake headphones discoverable")
        self.local.post("/api/bluetooth/scan", {"seconds": 5}, expect=(200, 202))
        d = self.local.post("/api/bluetooth/pair", {"address": BT_HEADPHONES})
        check(d.get("paired") and d.get("connected"), f"pair result {d}")
        a = self.local.post("/api/audio/output", {"output": "bluetooth", "address": BT_HEADPHONES})
        check(a["output"] == "bluetooth" and a["bluetooth"] and a["bluetooth"]["connected"], f"audio {a}")
        p = self.local.post("/api/player/play", {"context": f"playlist:{self.pl1['id']}"})
        check(p["state"] == "playing", f"player state {p['state']}")
        check(p["context"] == f"playlist:{self.pl1['id']}", "player context")
        q = self.local.get("/api/player/queue")
        check([i["id"] for i in q["items"]] == self.order1, f"queue {[i['id'] for i in q['items']]}")
        check(p["track"]["id"] == self.order1[0], "first track playing")
        time.sleep(1.5)
        p2 = self.local.get("/api/player")
        check(p2["state"] == "playing" and p2["position_ms"] > 0, f"position advances: {p2['position_ms']}")
        diag = self.local.get("/api/audio")
        check(diag["output"] == "bluetooth", "output still bluetooth")
        return f"paired {BT_HEADPHONES}, output=bluetooth, playlist 1 playing, queue == cloud order (5)"

    def s12_analog_play2(self) -> str:
        a = self.local.post("/api/audio/output", {"output": "analog"})
        check(a["output"] == "analog", f"audio {a}")
        p = self.local.post("/api/player/play", {"context": f"playlist:{self.pl2['id']}", "start_index": 1})
        check(p["state"] == "playing" and p["context"] == f"playlist:{self.pl2['id']}", f"player {p}")
        q = self.local.get("/api/player/queue")
        check([i["id"] for i in q["items"]] == self.order2, "queue == playlist 2 order")
        check(q["index"] == 1 and p["track"]["id"] == self.order2[1], "started at index 1")
        self.local.post("/api/player/volume", {"volume": 42})
        self.local.post("/api/player/pause")
        time.sleep(0.5)
        self.local.post("/api/player/next")   # -> index 2 (the duplicate entry)
        st = self.local.get("/api/player")
        check(st["queue_index"] == 2 and st["track"]["id"] == self.order2[2], f"next -> {st['queue_index']}")
        if st["state"] != "playing":
            self.local.post("/api/player/play")
        time.sleep(1.5)
        st = self.local.post("/api/player/pause")
        check(st["state"] == "paused" and st["position_ms"] >= 1000, f"paused at {st['position_ms']} ms")
        self.before_reboot = st
        # let the engine persist its state (on every change)
        time.sleep(1.0)
        return (f"output=analog, playlist 2 from index 1, volume 42, next -> duplicate entry (index 2), "
                f"paused at {st['position_ms']} ms")

    def s13_reboot_offline(self) -> str:
        self.e.kill_pi()   # hard kill = power cut
        check(not port_open(self.e.api_port), "local API still up after kill")
        self.e.start_pi()
        st = self.status()
        check(st["device"]["id"] == self.device_id, "device id changed after reboot")
        check(st["device"]["claimed"], "claim survives reboot")
        p = st["player"]
        check(p["context"] == f"playlist:{self.pl2['id']}", f"resume context {p['context']}")
        check(p["state"] == "paused", f"resumed state {p['state']} (expected paused, resume_autoplay off)")
        check(p["queue_index"] == 2 and p["track"]["id"] == self.order2[2], f"resume index {p['queue_index']}")
        check(p["volume"] == 42, f"volume {p['volume']}")
        check(abs(p["position_ms"] - self.before_reboot["position_ms"]) <= 1000,
              f"resume position {p['position_ms']} vs {self.before_reboot['position_ms']} before reboot")
        check(st["audio"]["output"] == "analog", "output analog after reboot")
        lst = self.local.get("/api/tracks")
        check(lst["total"] == 5, "library after reboot")
        check([x["id"] for x in self.local.get(f"/api/playlists/{self.pl1['id']}")["tracks"]] == self.order1,
              "playlist 1 after reboot")
        p = self.local.post("/api/player/play")
        check(p["state"] == "playing" and p["track"]["id"] == self.order2[2], "resume playback offline")
        p = self.local.post("/api/player/play", {"context": f"playlist:{self.pl1['id']}"})
        check(p["state"] == "playing", "play playlist 1 offline after reboot")
        wait_for(lambda: self.status()["device"]["cloud_online"] is False, 40, "cloud_online false after reboot")
        check(self.e.sync.alive(), "lyra-sync died while offline after reboot")
        return "same device id; library, playlists, resume (paused @ idx 2, vol 42, analog) intact; playback works offline"

    def s14_sync_survives_outage(self) -> str:
        time.sleep(3)
        check(self.e.sync and self.e.sync.alive(), "lyra-sync not alive")
        text = self.e.sync.logfile.read_text("utf-8", "replace")
        check("cloud unreachable" in text and "will keep retrying with backoff" in text,
              "backoff warning not logged")
        check("Traceback" not in text, "lyra-sync logged a traceback")
        return "lyra-sync alive through outage + reboot; 'cloud unreachable ... backoff' logged, no traceback"

    def s15_cloud_back(self) -> str:
        from datetime import datetime, timezone
        restarted_at = datetime.now(timezone.utc)
        self.e.start_cloud()   # same --persist-to state
        me = self.user.ok("GET", "/auth/me")["user"]
        check(me["email"] == "owner@example.test", "session survived the worker restart")
        t0 = time.monotonic()

        def fresh_online() -> dict | None:
            # "online" alone could still be the last pre-outage heartbeat (45 s window):
            # require a heartbeat received after the restart.
            x = self.cloud_device()
            if not x or x["status"] != "online" or not x["last_seen_at"]:
                return None
            seen = datetime.fromisoformat(x["last_seen_at"].replace("Z", "+00:00"))
            return x if seen >= restarted_at else None
        d = wait_for(fresh_online, 330, "heartbeat to resume (device online in GET /devices)", 2.0)
        wait_for(lambda: self.status()["device"]["cloud_online"] is True, 30, "Pi cloud_online true")
        check(d["state"] and d["state"]["playback"]["context"] == f"playlist:{self.pl1['id']}",
              f"cloud sees device state {d['state'] and d['state']['playback']} errors={d['state'] and d['state']['errors']}")
        return f"device online again after {time.monotonic() - t0:.0f}s (heartbeat backoff), state reported"

    def s16_incremental_sync(self) -> str:
        t = [x["id"] for x in self.tracks]
        new1 = [t[1], t[0], t[0], t[4], t[2], t[3]]
        self.user.ok("PUT", f"/playlists/{self.pl1['id']}/tracks", {"track_ids": new1})
        victim = t[3]   # in playlist 2 (and now 1)
        self.user.ok("DELETE", f"/tracks/{victim}", expect=(204,))
        cloud1 = self.user.ok("GET", f"/playlists/{self.pl1['id']}")["playlist"]["track_ids"]
        cloud2 = self.user.ok("GET", f"/playlists/{self.pl2['id']}")["playlist"]["track_ids"]
        check(victim not in cloud1 and victim not in cloud2, "cloud removed the deleted track from playlists")
        cursor_before = self.e.pi_state("cursor", 0)

        def applied() -> bool:
            return (self.e.pi_playlist_order(self.pl1["id"]) == cloud1
                    and self.e.pi_playlist_order(self.pl2["id"]) == cloud2
                    and self.pi_track_rows()[victim]["cloud_deleted"] == 1)
        wait_for(applied, 90, "incremental sync (reorder + delete) on the Pi", 1.0)
        r = self.pi_track_rows()[victim]
        f = self.e.root / "music" / r["rel_path"]
        check(f.is_file(), "keep policy: file must stay on disk")
        check(r["available"] == 1, "keep policy: track stays available")
        tr = self.local.get(f"/api/tracks?q=Night")
        check(any(x["id"] == victim and x["cloud_deleted"] for x in tr["items"]), "local API shows cloud_deleted")
        cursor_after = self.e.pi_state("cursor", 0)
        check(cursor_after > cursor_before > 0, f"cursor advanced incrementally {cursor_before}->{cursor_after}")
        rows = self.e.pi_db("SELECT COUNT(*) AS n FROM tracks WHERE source='cloud'")
        check(rows[0]["n"] == 5, "no rows lost")
        return f"pl1 reordered (6), {victim} removed from playlists, flagged cloud_deleted, file kept; cursor {cursor_before}->{cursor_after}"

    def _command(self, ctype: str, payload: dict) -> dict:
        cmd = self.user.ok("POST", f"/devices/{self.device_id}/commands", {"type": ctype, "payload": payload})["command"]

        def done() -> dict | None:
            items = self.user.ok("GET", f"/devices/{self.device_id}/commands")["items"]
            c = next(i for i in items if i["id"] == cmd["id"])
            check(c["status"] not in ("failed", "expired"), f"command {ctype} {c['status']}: {c.get('error')}")
            return c if c["status"] == "done" else None
        return wait_for(done, 45, f"command {ctype} done", 1.0)

    def s17_remote_control(self) -> str:
        p = self.local.get("/api/player")
        if p["state"] != "playing":
            self.local.post("/api/player/play")
        self._command("pause", {})
        check(self.local.get("/api/player")["state"] == "paused", "player not paused after remote pause")
        self._command("set_volume", {"volume": 17})
        check(self.local.get("/api/player")["volume"] == 17, "volume not 17 after remote set_volume")
        self._command("play_playlist", {"playlist_id": self.pl2["id"], "start_index": 0})
        p = self.local.get("/api/player")
        check(p["state"] == "playing" and p["context"] == f"playlist:{self.pl2['id']}", f"play_playlist {p}")
        d = wait_for(lambda: (x := self.cloud_device()) and x["state"]["playback"]["volume"] == 17 and x, 30,
                     "cloud to see volume 17 in device state")
        bad = self.user.req("POST", f"/devices/{self.device_id}/commands", {"type": "set_volume",
                                                                           "payload": {"volume": 101}})
        check(bad.status == 422, f"invalid volume must be 422, got {bad.status}")
        return "pause, set_volume(17), play_playlist via cloud -> local player changed, commands done"

    def s18_authorization(self) -> str:
        u2 = self.user2.ok("POST", "/auth/signup", {"email": "intruder@example.test",
                                                    "password": "another long password", "name": "Mallory"})["user"]
        check(u2["is_owner"] is False, "second user must not be owner")
        check(self.user2.ok("GET", "/devices")["items"] == [], "user 2 sees devices of user 1")
        check(self.user2.ok("GET", "/tracks")["total"] == 0, "user 2 sees tracks of user 1")
        check(self.user2.ok("GET", "/playlists")["items"] == [], "user 2 sees playlists of user 1")
        tid = self.tracks[0]["id"]
        for m, path, body in (("GET", f"/devices/{self.device_id}", None),
                              ("POST", f"/devices/{self.device_id}/commands", {"type": "pause", "payload": {}}),
                              ("DELETE", f"/devices/{self.device_id}", None),
                              ("GET", f"/tracks/{tid}", None), ("GET", f"/tracks/{tid}/stream", None),
                              ("DELETE", f"/tracks/{tid}", None),
                              ("GET", f"/playlists/{self.pl1['id']}", None)):
            r = self.user2.req(m, path, body)
            check(r.status == 404, f"user 2 {m} {path} -> {r.status} (expected 404)")
        anon = CloudUser(self.e.cloud_url)
        check(anon.req("GET", "/tracks").status == 401, "anonymous GET /tracks must be 401")
        # a second (fake) device, claimed by user 2, must not read user 1's files
        dev_b = "LYRA-" + "0F1E2D3C-4B5A-4978-8695-A4B3C2D1E0F9"
        secret_b = "s" * 43
        r = http_request("POST", self.e.cloud_url + "/api/v1/device/register",
                         {"device_id": dev_b, "device_secret": secret_b,
                          "info": {"hostname": "other", "version": "e2e", "model": "sim"}})
        check(r.status == 201, f"register device B -> {r!r}")
        self.user2.ok("POST", "/devices/claim", {"claim_code": r.json()["claim_code"]})
        hb = {"Authorization": f"Bearer {dev_b}.{secret_b}"}
        rf = http_request("GET", self.e.cloud_url + f"/api/v1/device/tracks/{tid}/file", headers=hb)
        check(rf.status == 404, f"device B reading user 1's track -> {rf.status}")
        ch = http_request("GET", self.e.cloud_url + "/api/v1/device/sync/changes?since=0", headers=hb).json()
        check(ch["tracks"] == [] and ch["playlists"] == [], "device B change feed leaks user 1 data")
        # device A's id with device B's secret, and a forged secret
        for tok in (f"{self.device_id}.{secret_b}", f"{self.device_id}.{'x' * 43}"):
            r = http_request("POST", self.e.cloud_url + "/api/v1/device/heartbeat",
                             {"state": None, "recent_plays": []}, {"Authorization": f"Bearer {tok}"})
            check(r.status == 401, f"forged device token -> {r.status}")
        r = http_request("POST", self.e.cloud_url + "/api/v1/device/register",
                         {"device_id": self.device_id, "device_secret": secret_b, "info": {}})
        check(r.status == 409, f"re-register A with another secret -> {r.status}")
        # local API CSRF guard
        r = http_request("POST", self.local.base + "/api/player/pause", {})
        check(r.status == 403, f"local POST without X-Lyra-Local -> {r.status}")
        # device A still fine (forged attempts must not have hurt it)
        wait_for(lambda: (x := self.cloud_device()) and x["status"] == "online", 30, "device A still online")
        return "user 2 isolated (404/empty); device B token rejected for A's data; forged tokens 401; 409 on secret clash"

    def run(self) -> list[tuple[str, str, str, float]]:
        steps = [
            ("1  cloud: wrangler dev + D1 migrations (fresh state)", self.s01_cloud_up),
            ("2  pi: firstboot generates unique LYRA ID", self.s02_firstboot),
            ("3  pi: core+sync start, register, claim code in /api/status", self.s03_pi_up_and_registered),
            ("4  cloud: user signup (X-Lyra-Client, cookie)", self.s04_signup),
            ("5  cloud: claim device with code", self.s05_claim),
            ("6  cloud: upload 4 MP3 + 1 FLAC (binding multipart)", self.s06_upload),
            ("7  cloud: two playlists with order + duplicates", self.s07_playlists),
            ("8  sync: sync_now command + downloads", self.s08_sync),
            ("9  pi: files content-addressed, sha256, playlist order", self.s09_verify_files_playlists),
            ("10 disconnect internet (stop wrangler)", self.s10_disconnect),
            ("11 offline: pair BT, output BT, play playlist 1", self.s11_bluetooth_play1),
            ("12 offline: output analog, play playlist 2", self.s12_analog_play2),
            ("13 reboot without internet (kill+restart core/sync)", self.s13_reboot_offline),
            ("14 lyra-sync survives outage with backoff", self.s14_sync_survives_outage),
            ("15 cloud back: heartbeat resumes, device online", self.s15_cloud_back),
            ("16 incremental sync: reorder + delete (keep policy)", self.s16_incremental_sync),
            ("17 remote control: pause / set_volume / play_playlist", self.s17_remote_control),
            ("18 authorization: cross-user, foreign device token", self.s18_authorization),
        ]
        results: list[tuple[str, str, str, float]] = []
        failed = False
        for name, fn in steps:
            if failed:
                results.append((name, "SKIP", "previous step failed", 0.0))
                print(f"SKIP  {name}", flush=True)
                continue
            t0 = time.monotonic()
            try:
                detail = fn() or ""
                status = "PASS"
            except Exception as e:  # noqa: BLE001
                status, detail, failed = "FAIL", f"{type(e).__name__}: {e}", True
                if not isinstance(e, StepFailed):
                    detail += "\n" + traceback.format_exc()
            dt = time.monotonic() - t0
            results.append((name, status, detail, dt))
            print(f"{status}  {name}  ({dt:.1f}s)\n      {detail}", flush=True)
        return results


def main() -> int:
    global VERBOSE
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--keep", action="store_true", help="keep the temp dir (logs, Pi root, wrangler state)")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    VERBOSE = args.verbose
    work = Path(tempfile.mkdtemp(prefix="lyra-e2e-"))
    env = Env(work)
    print(f"LYRA e2e - work dir {work}", flush=True)
    results: list = []
    try:
        results = Scenario(env).run()
    except KeyboardInterrupt:
        print("interrupted", flush=True)
    finally:
        env.teardown()
    ok = bool(results) and all(r[1] == "PASS" for r in results)
    (env.logs / "results.json").write_text(json.dumps(
        [{"step": n, "status": s, "detail": d, "seconds": round(t, 1)} for n, s, d, t in results], indent=2), "utf-8")
    passed = sum(1 for r in results if r[1] == "PASS")
    print(f"\n{'PASS' if ok else 'FAIL'}: {passed}/{len(results)} steps passed", flush=True)
    if not ok or args.keep:
        print(f"logs: {env.logs}", flush=True)
        for p in sorted(env.logs.glob("*.log")):
            print(f"  {p}")
    else:
        shutil.rmtree(work, ignore_errors=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
