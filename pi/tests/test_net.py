"""lyra-net: mode state machine, hotspot credentials, join fallback, socket protocol, and the
lyra-core side (/api/network/* proxy + captive portal limited to the hotspot address)."""
from __future__ import annotations

import json
import os
import socketserver
import subprocess
import tempfile
import unittest
from pathlib import Path

from lyra.api.server import ApiServer, LocalApi
from lyra.net import controller as ctl
from lyra.net.controller import (BOOT_GRACE_S, IDLE_RETRY_S, LOST_GRACE_S, NetController, NetError, Store,
                                 default_ssid, generate_password, wifi_qr_payload)
from lyra.net.nm import HOTSPOT_PROFILE, NM, Network, NmError, Observation
from lyra.net.server import dispatch

from tests.test_api_server import ApiTestBase, _Headers


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeNM:
    """Behaves like NetworkManager on a Pi 4: one radio, client OR access point, and NM's own
    autoconnect brings up a saved+visible network a few seconds after the radio is free."""

    def __init__(self, clock: Clock, autoconnect_delay: float = 8.0):
        self.clock = clock
        self.radio = True
        self.visible: dict[str, tuple[int, str]] = {}      # ssid -> (signal, psk)
        self.saved: list[dict] = []                          # {name, uuid, ssid, psk}
        self.connected: dict | None = None
        self.hotspot = False
        self.hotspot_cfg: dict | None = None
        self.stations = 0
        self.free_since = clock()
        self.autoconnect_delay = autoconnect_delay
        self.calls: list[tuple] = []
        self._n = 0
        self.rf = {"present": True, "soft_blocked": False, "hard_blocked": False}
        self.device = "wlan0"
        self.device_state_override: str | None = None    # e.g. "connecting" (nmtui activation)
        self.reg = "SA"
        self.security: dict[str, str] = {}               # ssid -> scanned SECURITY string

    # helpers
    def _uuid(self):
        self._n += 1
        return f"00000000-0000-0000-0000-{self._n:012d}"

    def save(self, ssid, psk, origin="nm", name=None):
        p = {"name": name or ssid, "uuid": self._uuid(), "ssid": ssid, "psk": psk, "origin": origin}
        self.saved.append(p)
        return p

    def lose_network(self, ssid):
        self.visible.pop(ssid, None)
        if self.connected and self.connected["ssid"] == ssid:
            self.connected = None
            self.free_since = self.clock()

    # NM interface used by NetController
    def observe(self):
        if not self.hotspot and not self.connected and self.radio \
                and self.clock() - self.free_since >= self.autoconnect_delay:
            for p in self.saved:
                if p["ssid"] in self.visible and self.visible[p["ssid"]][1] == p["psk"]:
                    self.connected = p
                    break
        rf = {"rfkill": dict(self.rf)}
        if self.rf["soft_blocked"] or self.rf["hard_blocked"]:
            return Observation(self.device, "unavailable", self.radio, extra=rf)
        if not self.device:
            return Observation(None, "unavailable", self.radio, extra=rf)
        if self.device_state_override:
            return Observation("wlan0", self.device_state_override, self.radio, "home-from-nmtui", "ext", extra=rf)
        if self.hotspot:
            return Observation("wlan0", "connected", self.radio, HOTSPOT_PROFILE, "hot-uuid", extra=rf)
        if self.connected:
            return Observation("wlan0", "connected", self.radio, self.connected["name"], self.connected["uuid"],
                               extra=rf)
        return Observation("wlan0", "disconnected", self.radio, extra=rf)

    def regdomain(self):
        return self.reg

    def station_count(self, device):
        return self.stations if self.hotspot else None

    def saved_wifi(self):
        return [{"name": p["name"], "uuid": p["uuid"], "ssid": p["ssid"], "origin": p.get("origin", "nm")}
                for p in self.saved]

    def ensure_hotspot(self, ssid, password, device):
        self.calls.append(("ensure_hotspot", ssid, password))
        self.hotspot_cfg = {"ssid": ssid, "password": password}

    def hotspot_up(self):
        self.calls.append(("hotspot_up",))
        self.connected = None
        self.hotspot = True

    def hotspot_down(self):
        self.calls.append(("hotspot_down",))
        if self.hotspot:
            self.hotspot = False
            self.free_since = self.clock()

    def set_radio(self, on):
        self.radio = on

    def rescan(self):
        if self.hotspot:
            raise NmError("Scanning not allowed while in AP mode")

    def scan_results(self, rescan=False):
        self.calls.append(("scan", rescan))
        return [Network(s, sig, self.security.get(s, "WPA2"), in_use=bool(self.connected and self.connected["ssid"] == s),
                        bands=["2.4", "5"])
                for s, (sig, _psk) in sorted(self.visible.items())]

    def delete(self, uuid):
        self.calls.append(("delete", uuid))
        self.saved = [p for p in self.saved if p["uuid"] != uuid]

    def connect_saved(self, uuid):
        p = next(p for p in self.saved if p["uuid"] == uuid)
        self._activate(p)

    def connect_new(self, ssid, password, device, security=None, hidden=False):
        self.calls.append(("connect_new", ssid, security, hidden))
        existing = next((p for p in self.saved if p["ssid"] == ssid and p.get("origin") != "netplan"), None)
        if existing:                            # explicit profile updated in place (field bug 2)
            existing["psk"] = password
            p = existing
        else:
            p = self.save(ssid, password, origin="lyra")
        self._activate(p)
        return p["uuid"]

    def _activate(self, p):
        self.clock.t += 20                       # activation takes a while
        if p["ssid"] not in self.visible:
            raise NmError("Network not found - move closer and try again")
        if self.visible[p["ssid"]][1] != p["psk"]:
            raise NmError("Wrong password")
        self.connected = p

    def ip_address(self, device):
        return "192.168.1.50" if self.connected else None


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.nm = FakeNM(self.clock)
        self.store = Store(Path(self.tmp.name) / "net")

    def tearDown(self):
        self.tmp.cleanup()

    def make(self):
        return NetController(self.nm, self.store, clock=self.clock, threaded=False, mac="dc:a6:32:12:ab:cd")

    def run_for(self, c, seconds, step=5.0):
        end = self.clock.t + seconds
        while self.clock.t < end:
            c.tick()
            self.clock.t += step
        c.tick()


class AutoModeTests(Base):
    def test_no_known_network_starts_hotspot_after_45s(self):
        c = self.make()
        self.run_for(c, BOOT_GRACE_S - 10)
        self.assertFalse(self.nm.hotspot)
        self.run_for(c, 15)
        self.assertTrue(self.nm.hotspot)
        self.assertEqual(self.nm.hotspot_cfg["ssid"], "LYRA-ABCD")
        self.assertEqual(c.status()["state"], "hotspot")

    def test_known_network_connects_and_no_hotspot(self):
        self.nm.save("Home", "secretpass")
        self.nm.visible["Home"] = (80, "secretpass")
        c = self.make()
        self.run_for(c, 300)
        self.assertFalse(self.nm.hotspot)
        st = c.status()
        self.assertEqual((st["state"], st["ssid"], st["ip"]), ("client", "Home", "192.168.1.50"))

    def test_lost_connection_waits_two_minutes_then_hotspot(self):
        self.nm.save("Home", "secretpass")
        self.nm.visible["Home"] = (80, "secretpass")
        c = self.make()
        self.run_for(c, 30)
        self.nm.lose_network("Home")
        self.run_for(c, LOST_GRACE_S - 20)
        self.assertFalse(self.nm.hotspot, "must not fall back before ~2 min")
        self.run_for(c, 30)
        self.assertTrue(self.nm.hotspot)

    def test_idle_hotspot_retries_known_network_only_without_clients(self):
        c = self.make()
        self.run_for(c, 60)
        self.assertTrue(self.nm.hotspot)
        self.nm.save("Home", "secretpass")
        self.nm.visible["Home"] = (70, "secretpass")
        self.nm.stations = 1                                  # a phone is using the hotspot
        self.run_for(c, IDLE_RETRY_S * 2)
        self.assertTrue(self.nm.hotspot, "never drop a connected client")
        self.nm.stations = 0
        self.run_for(c, IDLE_RETRY_S + 60)
        self.assertFalse(self.nm.hotspot)
        self.assertEqual(c.status()["state"], "client")

    def test_idle_retry_failure_returns_to_hotspot(self):
        c = self.make()
        self.run_for(c, 60)
        self.nm.save("Gone", "secretpass")                   # saved but not in range
        self.nm.stations = 0
        self.run_for(c, IDLE_RETRY_S + 30)
        downs = self.nm.calls.count(("hotspot_down",))
        self.assertGreaterEqual(downs, 1)
        self.run_for(c, BOOT_GRACE_S + 10)
        self.assertTrue(self.nm.hotspot)

    def test_manual_stop_in_auto_comes_back_if_nothing_connects(self):
        c = self.make()
        self.run_for(c, 60)
        c.stop_hotspot()
        self.assertFalse(self.nm.hotspot)
        self.run_for(c, BOOT_GRACE_S + 10)
        self.assertTrue(self.nm.hotspot)


class OtherModeTests(Base):
    def test_client_only_never_starts_hotspot(self):
        c = self.make()
        c.set_mode("client")
        self.run_for(c, 1800)
        self.assertFalse(self.nm.hotspot)
        c.start_hotspot()                                    # manual override still works
        self.assertTrue(self.nm.hotspot)
        c.stop_hotspot()
        self.run_for(c, 600)
        self.assertFalse(self.nm.hotspot)

    def test_hotspot_only(self):
        self.nm.save("Home", "secretpass")
        self.nm.visible["Home"] = (80, "secretpass")
        c = self.make()
        self.run_for(c, 30)
        c.set_mode("hotspot")
        self.assertTrue(self.nm.hotspot)
        with self.assertRaises(NetError) as cm:
            c.stop_hotspot()
        self.assertEqual(cm.exception.code, "conflict")

    def test_mode_persists_across_restart(self):
        c = self.make()
        c.set_mode("hotspot")
        self.assertEqual(self.make().mode, "hotspot")
        with self.assertRaises(NetError):
            c.set_mode("bogus")


class JoinTests(Base):
    def _in_hotspot(self):
        c = self.make()
        self.run_for(c, 60)
        self.assertTrue(self.nm.hotspot)
        return c

    def test_wrong_password_falls_back_to_hotspot_and_removes_profile(self):
        c = self._in_hotspot()
        self.nm.visible["Home"] = (80, "rightpassword")
        res = c.join(ssid="Home", password="wrongpassword")
        self.assertTrue(res["drops_connection"])
        self.assertEqual(res["fallback"], "hotspot")
        self.assertTrue(self.nm.hotspot, "hotspot must be back")
        lj = c.status()["last_join"]
        self.assertEqual((lj["ok"], lj["error"], lj["fell_back_to_hotspot"]), (False, "Wrong password", True))
        self.assertEqual(self.nm.saved, [], "failed profile must not be kept")

    def test_unknown_network_falls_back(self):
        c = self._in_hotspot()
        c.join(ssid="Nowhere", password="whatever12")
        self.assertTrue(self.nm.hotspot)
        self.assertIn("not found", c.status()["last_join"]["error"])

    def test_successful_join_leaves_hotspot_and_hotspot_only_mode(self):
        c = self._in_hotspot()
        c.set_mode("hotspot")
        self.nm.visible["Home"] = (80, "rightpassword")
        c.join(ssid="Home", password="rightpassword")
        self.assertFalse(self.nm.hotspot)
        st = c.status()
        self.assertEqual((st["state"], st["ssid"], st["mode"], st["last_join"]["ok"]), ("client", "Home", "auto", True))
        self.run_for(c, 600)
        self.assertFalse(self.nm.hotspot)

    def test_join_validation(self):
        c = self.make()
        for bad in ({"ssid": ""}, {"ssid": "x" * 33}, {"ssid": "Home", "password": "short"},
                    {"uuid": "not-a-uuid"}):
            with self.subTest(bad=bad), self.assertRaises((NetError, NmError)):
                c.join(**bad)


class ScanTests(Base):
    def test_scan_in_client_mode_updates_cache_and_hotspot_returns_cache(self):
        self.nm.save("Home", "secretpass")
        self.nm.visible.update({"Home": (80, "secretpass"), "Cafe": (40, "x")})
        c = self.make()
        self.run_for(c, 20)
        res = c.scan()
        self.assertFalse(res["cached"])
        self.assertEqual({n["ssid"]: n["saved"] for n in res["networks"]}, {"Home": True, "Cafe": False})
        c.set_mode("hotspot")
        res2 = c.scan()
        self.assertTrue(res2["cached"])
        self.assertEqual(res2["at"], res["at"])
        self.assertIn("hotspot", res2["reason"])


class CredentialTests(Base):
    def test_password_generation(self):
        pws = {generate_password() for _ in range(500)}
        self.assertEqual(len(pws), 500)
        for pw in list(pws)[:50]:
            self.assertEqual(len(pw), 12)
            self.assertTrue(set(pw) <= set(ctl.PASSWORD_ALPHABET))

    def test_credentials_generated_once_and_private(self):
        c = self.make()
        first = dict(c.creds)
        self.assertEqual(self.make().creds["password"], first["password"])
        f = Path(self.tmp.name) / "net" / "hotspot.json"
        self.assertTrue(f.exists())
        if os.name == "posix":
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)
        f.write_text("{broken")
        self.assertNotEqual(self.make().creds["password"], "")

    def test_configure_validation_and_apply(self):
        c = self.make()
        self.run_for(c, 60)
        for kw in ({"password": "short12"}, {"password": "x" * 64}, {"password": "pässwörd123"},
                   {"ssid": "x" * 33}, {"ssid": "  "}):
            with self.subTest(kw=kw), self.assertRaises(NmError):
                c.configure_hotspot(**kw)
        c.configure_hotspot(ssid="Car LYRA", password="road-trip-2026")
        self.assertEqual(self.nm.hotspot_cfg, {"ssid": "Car LYRA", "password": "road-trip-2026"})
        self.assertEqual(self.make().creds["ssid"], "Car LYRA")
        self.assertTrue(self.nm.hotspot)

    def test_default_ssid_and_qr_payload(self):
        self.assertEqual(default_ssid("dc:a6:32:12:ab:cd"), "LYRA-ABCD")
        self.assertRegex(default_ssid(None), r"^LYRA-[0-9A-F]{4}$")
        self.assertEqual(wifi_qr_payload("My;Net", 'p:a"ss'), 'WIFI:T:WPA;S:My\\;Net;P:p\\:a\\"ss;;')
        r = self.make().reveal()
        self.assertIn("http://10.42.0.1/", r["urls"])


class ProtocolTests(Base):
    def test_dispatch(self):
        c = self.make()
        ok = dispatch(c, json.dumps({"op": "status"}).encode())
        self.assertTrue(ok["ok"])
        self.assertEqual(dispatch(c, b"{nope")["error"]["code"], "bad_request")
        self.assertEqual(dispatch(c, json.dumps({"op": "rm -rf"}).encode())["error"]["code"], "bad_request")
        bad = dispatch(c, json.dumps({"op": "set_mode", "args": {"mode": "auto", "x": 1}}).encode())
        self.assertEqual(bad["error"]["code"], "validation_failed")

    @unittest.skipUnless(hasattr(socketserver, "UnixStreamServer"), "Unix sockets (Linux only)")
    def test_socket_roundtrip(self):
        from lyra.net.server import ControlServer, NetClient
        path = os.path.join(self.tmp.name, "s.sock")
        srv = ControlServer(path, self.make()).start()
        try:
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o660)
            self.assertEqual(NetClient(path).call("set_mode", mode="client")["mode"], "client")
            with self.assertRaises(NetError):
                NetClient(path).call("set_mode", mode="nope")
        finally:
            srv.shutdown()


class NmCommandTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.exists = False

        def runner(argv, timeout):
            self.calls.append(list(argv[1:]))
            out = f"{HOTSPOT_PROFILE}\nHome\n" if self.exists and "NAME" in argv else ""
            return subprocess.CompletedProcess(argv, 0, out, "")
        self.nm = NM(runner=runner, nmcli="nmcli", iw="iw")

    def test_hotspot_profile(self):
        self.nm.ensure_hotspot("LYRA-ABCD", "abcdefgh2345", "wlan0")
        add = self.calls[-1]
        self.assertEqual(add[:8], ["connection", "add", "type", "wifi", "ifname", "wlan0", "con-name", HOTSPOT_PROFILE])
        kv = dict(zip(add[8::2], add[9::2]))
        self.assertEqual((kv["802-11-wireless.mode"], kv["802-11-wireless.band"], kv["802-11-wireless.channel"]),
                         ("ap", "bg", "6"))
        self.assertEqual((kv["ipv4.method"], kv["ipv4.addresses"]), ("shared", "10.42.0.1/24"))
        self.assertEqual((kv["wifi-sec.key-mgmt"], kv["wifi-sec.proto"], kv["connection.autoconnect"]),
                         ("wpa-psk", "rsn", "no"))
        self.exists = True
        self.nm.ensure_hotspot("LYRA-ABCD", "abcdefgh2345", "wlan0")
        self.assertEqual(self.calls[-1][:3], ["connection", "modify", HOTSPOT_PROFILE])
        with self.assertRaises(NmError):
            self.nm.ensure_hotspot("LYRA", "short", "wlan0")


# ---- lyra-core: network API + captive portal ----------------------------------------------------
class InProcNet:
    def __init__(self, controller):
        self.c = controller
        self.ops = []

    def call(self, op, timeout=None, **args):
        self.ops.append(op)
        return self.c.handle(op, args)


class CoreNetworkApiTests(ApiTestBase):
    def setUp(self):
        super().setUp()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.fnm = FakeNM(self.clock)
        self.ctl = NetController(self.fnm, Store(Path(self.tmpdir.name)), clock=self.clock, threaded=False)
        self.api.net = InProcNet(self.ctl)

    def tearDown(self):
        super().tearDown()
        self.tmpdir.cleanup()

    def handle(self, path, host="lyra.local", local_ip="10.42.0.1", method="GET"):
        h = _Headers({"Host": host})
        return self.api.handle(method, path, h, "10.42.0.23", lambda: b"", local_ip=local_ip)

    def test_captive_portal_only_on_hotspot_address(self):
        self.ctl.start_hotspot()
        for path, host in (("/generate_204", "connectivitycheck.gstatic.com"),
                           ("/hotspot-detect.html", "captive.apple.com"),
                           ("/connecttest.txt", "www.msftconnecttest.com"),
                           ("/anything", "example.com"),
                           ("/generate_204", "10.42.0.1")):
            with self.subTest(path=path, host=host):
                r = self.handle(path, host)
                self.assertEqual(r.status, 302)
                self.assertEqual(r.headers["Location"], "http://10.42.0.1/")
        self.assertEqual(self.handle("/api/player", "10.42.0.1").status, 200)    # the real UI works
        self.assertEqual(self.handle("/", "lyra.local").status, 200)
        # same requests on the home network: behaviour unchanged (no redirects)
        self.assertEqual(self.handle("/generate_204", "lyra.local", local_ip="192.168.1.50").status, 404)
        self.assertEqual(self.handle("/anything", "example.com", local_ip="192.168.1.50").status, 421)

    def test_no_captive_when_hotspot_inactive(self):
        self.ctl.set_mode("client")
        self.api.cache.clear()
        self.assertEqual(self.handle("/generate_204", "lyra.local").status, 404)

    def test_network_endpoints(self):
        s, js, _, _ = self.req("GET", "/api/network")
        self.assertEqual((s, js["mode"], js["hotspot"]["ssid"][:5]), (200, "auto", "LYRA-"))
        self.assertNotIn("password", json.dumps(js))                   # never in a GET
        s, js, _, _ = self.req("POST", "/api/network/mode", {"mode": "hotspot"})
        self.assertEqual((s, js["state"]), (200, "hotspot"))
        s, js, _, _ = self.req("POST", "/api/network/hotspot/reveal", {})
        self.assertEqual(s, 200)
        self.assertEqual(len(js["password"]), 12)
        self.assertIn("<svg", js["qr_wifi_svg"])
        s, _, _, _ = self.req("POST", "/api/network/hotspot/reveal", {}, local=False)
        self.assertEqual(s, 403)                                         # CSRF header required
        s, js, _, _ = self.req("POST", "/api/network/hotspot/config", {"password": "short"})
        self.assertEqual((s, js["error"]["code"]), (422, "validation_failed"))
        s, js, _, _ = self.req("POST", "/api/network/hotspot/stop", {})
        self.assertEqual(s, 409)                                         # hotspot-only mode
        self.fnm.visible["Home"] = (80, "rightpassword")
        s, js, _, _ = self.req("POST", "/api/network/connect", {"ssid": "Home", "password": "wrongpassword"})
        self.assertEqual((s, js["drops_connection"]), (202, True))
        s, js, _, _ = self.req("GET", "/api/network")
        self.assertEqual((js["state"], js["last_join"]["ok"]), ("hotspot", False))
        s, js, _, _ = self.req("GET", "/api/status")
        self.assertEqual(js["network"]["state"], "hotspot")

    def test_network_unavailable(self):
        self.api.net = None
        s, js, _, _ = self.req("GET", "/api/network")
        self.assertEqual(s, 503)
        s, js, _, _ = self.req("GET", "/api/status")
        self.assertEqual(s, 200)
        self.assertIsNone(js["network"])


class CoreNetworkPinTests(ApiTestBase):
    pin = "482915"

    def test_network_changes_need_pin_from_lan(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.api.net = InProcNet(NetController(FakeNM(Clock()), Store(Path(tmp.name)), clock=Clock(), threaded=False))
        s, _, _, _ = self.req("POST", "/api/network/hotspot/reveal", {})
        # requests in this harness come from 127.0.0.1 (loopback = the touchscreen): allowed
        self.assertEqual(s, 200)
        resp = self.api.handle("POST", "/api/network/hotspot/reveal",
                               _Headers({"Host": "lyra.local", "X-Lyra-Local": "1", "Content-Type": "application/json"}),
                               "192.168.1.77", lambda: b"{}", local_ip="192.168.1.50")
        self.assertEqual(resp.status, 401)


if __name__ == "__main__":
    unittest.main()
