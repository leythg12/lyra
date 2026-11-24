"""BluetoothManager on the fake backend: persistence, events, auto-reconnect backoff."""
import logging
import os
import tempfile
import time
import unittest
from pathlib import Path

from lyra.bluetooth import BluetoothManager, create_backend
from lyra.bluetooth.backend_fake import FakeBluetoothBackend
from lyra.bluetooth.errors import (AdapterUnavailable, ConnectionFailed, DeviceNotFound,
                                   InvalidAddress, PairingFailed)
from lyra.bluetooth.manager import BOOT_RETRY_DELAYS_S, _Reconnect
from lyra.config import Paths
from lyra.db import Database

HP = "00:1B:66:A1:B2:C3"
SPK = "4C:87:5D:12:34:56"
PHONE = "F8:4E:17:AA:01:02"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


class Base(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["LYRA_ROOT"] = self.tmp.name
        self.paths = Paths(Path(self.tmp.name))
        self.db = Database.open(self.paths)
        self.fake = FakeBluetoothBackend()
        self.fake.add_device(HP, "MOMENTUM 4", icon="audio-headset")
        self.fake.add_device(SPK, "JBL Flip 5", icon="audio-card")
        self.fake.add_device(PHONE, "Galaxy", icon="phone", audio=False)
        self.clock = Clock()
        self.events = []
        self.mgr = self.new_manager()

    def new_manager(self, db=None):
        return BluetoothManager(db or self.db, self.fake,
                                on_event=lambda e, d: self.events.append((e, d)),
                                clock=self.clock, poll_interval=3600)

    def tearDown(self):
        self.mgr.stop()
        self.db.close()
        os.environ.pop("LYRA_ROOT", None)
        logging.disable(logging.NOTSET)
        self.tmp.cleanup()

    def scan(self, mgr=None):
        m = mgr or self.mgr
        m.scan(5)
        m.wait_scan(5)

    def names(self):
        return [e for e, _ in self.events]


class CreateBackendTest(unittest.TestCase):
    def test_factory(self):
        class Cfg:
            bluetooth_backend = "fake"
        self.assertEqual(create_backend(Cfg()).name, "fake")
        self.assertEqual(create_backend("bluetoothctl").name, "bluetoothctl")
        with self.assertRaises(ValueError):
            create_backend("pipewire")


class PairingTest(Base):
    def test_scan_emits_discovered_and_lists_audio_devices_only(self):
        self.scan()
        disc = [d["address"] for e, d in self.events if e == "discovered"]
        self.assertCountEqual(disc, [HP, SPK, PHONE])
        listed = [d["address"] for d in self.mgr.devices()]
        self.assertCountEqual(listed, [HP, SPK])          # the phone is hidden
        d = self.mgr.devices()[0]
        self.assertEqual(set(d), {"address", "name", "paired", "trusted", "connected", "rssi",
                                  "icon", "battery", "preferred"})

    def test_scan_validates_seconds(self):
        for bad in (4, 31, "10", 10.0, True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.mgr.scan(bad)

    def test_pair_trust_connect_persist(self):
        self.scan()
        dev = self.mgr.pair(HP.lower())
        self.assertTrue(dev["paired"] and dev["trusted"] and dev["connected"] and dev["preferred"])
        row = self.db.one("SELECT * FROM bt_devices WHERE address=?", (HP,))
        self.assertEqual((row["name"], row["paired"], row["trusted"], row["preferred"]),
                         ("MOMENTUM 4", 1, 1, 1))
        self.assertIsNotNone(row["last_connected_at"])
        self.assertEqual(self.db.get_setting("audio.bt_address"), HP)
        self.assertIn("connected", self.names())
        self.assertEqual(self.mgr.connected_audio_device()["address"], HP)

    def test_pair_unknown_device_runs_discovery_first(self):
        dev = self.mgr.pair(SPK)          # never scanned: manager scans to find it
        self.assertTrue(dev["connected"])
        self.assertIn(("scan", 10), self.fake.calls)

    def test_pair_refused_emits_pair_failed(self):
        self.scan()
        self.fake.set_refuse_pairing(HP)
        with self.assertRaises(PairingFailed):
            self.mgr.pair(HP)
        ev = [d for e, d in self.events if e == "pair_failed"]
        self.assertEqual(ev[0]["address"], HP)
        self.assertEqual(ev[0]["code"], "pairing_failed")
        self.assertIsNone(self.db.one("SELECT 1 FROM bt_devices WHERE address=?", (HP,)))

    def test_pair_out_of_range(self):
        self.fake.set_in_range(HP, False)
        with self.assertRaises(DeviceNotFound):
            self.mgr.pair(HP)
        self.assertIn("pair_failed", self.names())

    def test_invalid_addresses_rejected(self):
        for fn in (self.mgr.pair, self.mgr.connect, self.mgr.disconnect, self.mgr.forget):
            with self.subTest(fn=fn.__name__), self.assertRaises(InvalidAddress):
                fn("00:1B:66:A1:B2:C3; reboot")
        self.assertEqual([c for c in self.fake.calls if c[0] != "ensure_powered"], [])

    def test_connect_switches_preferred_and_single_sink(self):
        self.scan()
        self.mgr.pair(HP)
        self.mgr.pair(SPK)
        rows = {r["address"]: r["preferred"] for r in self.db.query("SELECT * FROM bt_devices")}
        self.assertEqual(rows, {HP: 0, SPK: 1})
        self.assertEqual(self.db.get_setting("audio.bt_address"), SPK)
        self.assertFalse(self.fake.devs[HP].connected)         # only one sink at a time
        dis = [d for e, d in self.events if e == "disconnected"]
        self.assertEqual(dis[-1]["address"], HP)
        self.assertTrue(dis[-1]["expected"])

    def test_connect_unpaired_or_unreachable_fails(self):
        self.scan()
        with self.assertRaises(ConnectionFailed):
            self.mgr.connect(HP)                  # not paired
        self.mgr.pair(HP)
        self.mgr.disconnect(HP)
        self.fake.set_in_range(HP, False)
        with self.assertRaises(ConnectionFailed):
            self.mgr.connect(HP)

    def test_forget(self):
        self.scan()
        self.mgr.pair(HP)
        self.mgr.forget(HP)
        self.assertIsNone(self.db.one("SELECT 1 FROM bt_devices WHERE address=?", (HP,)))
        self.assertIsNone(self.db.get_setting("audio.bt_address"))
        self.assertFalse(self.fake.devs[HP].paired)
        self.assertIn(("remove", HP), self.fake.calls)
        self.assertEqual(self.names()[-1], "disconnected")

    def test_db_known_device_listed_even_if_bluez_forgot_it(self):
        self.scan()
        self.mgr.pair(HP)
        self.fake.devs[HP].connected = self.fake.devs[HP].paired = False
        self.fake.devs[HP].discovered = False   # e.g. /var/lib/bluetooth wiped
        devs = {d["address"]: d for d in self.mgr.devices()}
        self.assertIn(HP, devs)
        self.assertFalse(devs[HP]["connected"])
        self.assertTrue(devs[HP]["preferred"])

    def test_adapter(self):
        self.assertEqual(self.mgr.adapter(), {"powered": True, "discovering": False,
                                              "address": "DC:A6:32:00:00:01", "enabled": True})
        missing = BluetoothManager(self.db, FakeBluetoothBackend(present=False))
        with self.assertRaises(AdapterUnavailable):
            missing.connect(HP)
        self.assertFalse(missing.adapter()["powered"])


class PreferencePersistenceTest(Base):
    def test_preference_survives_restart(self):
        self.scan()
        self.mgr.pair(HP)
        self.mgr.stop()
        self.db.close()
        db2 = Database.open(self.paths)
        try:
            m2 = BluetoothManager(db2, self.fake)
            self.assertEqual(m2.preferred_address(), HP)
            self.assertTrue([d for d in m2.devices() if d["address"] == HP][0]["preferred"])
        finally:
            db2.close()
            self.db = Database.open(self.paths)   # for tearDown


class ReconnectTest(Base):
    def setUp(self):
        super().setUp()
        self.scan()
        self.mgr.pair(HP)
        self.db.set_setting("audio.output", "bluetooth")
        self.events.clear()
        self.mgr.tick()            # prime: HP connected
        self.events.clear()

    def connects(self):
        return sum(1 for c in self.fake.calls if c == ("connect", HP))

    def test_unexpected_disconnect_backoff_5_15_60_then_5min(self):
        self.fake.set_in_range(HP, False)
        base = self.connects()
        self.mgr.tick()
        ev = [d for e, d in self.events if e == "disconnected"]
        self.assertEqual(ev[0]["address"], HP)
        self.assertFalse(ev[0]["expected"])
        self.assertEqual(self.connects(), base)          # not before 5 s
        schedule = [5, 15, 60, 300, 300]
        for i, delay in enumerate(schedule, start=1):
            self.clock.advance(delay - 1)
            self.mgr.tick()
            self.assertEqual(self.connects(), base + i - 1, f"too early at attempt {i}")
            self.clock.advance(1)
            self.mgr.tick()
            self.assertEqual(self.connects(), base + i, f"attempt {i} missing")
        # device comes back → next attempt succeeds and "connected" is emitted
        self.fake.set_in_range(HP, True)
        self.clock.advance(300)
        self.mgr.tick()
        self.assertTrue(self.fake.devs[HP].connected)
        self.assertEqual(self.names()[-1], "connected")
        self.assertIsNone(self.mgr._reconnect)

    def test_steady_retry_stops_when_output_not_bluetooth(self):
        self.fake.set_in_range(HP, False)
        self.mgr.tick()
        self.db.set_setting("audio.output", "analog")
        for delay in (5, 15, 60):
            self.clock.advance(delay)
            self.mgr.tick()
        self.assertIsNone(self.mgr._reconnect)
        n = self.connects()
        self.clock.advance(3600)
        self.mgr.tick()
        self.assertEqual(self.connects(), n)

    def test_user_disconnect_does_not_reconnect(self):
        self.mgr.disconnect(HP)
        ev = [d for e, d in self.events if e == "disconnected"]
        self.assertTrue(ev[0]["expected"])
        n = self.connects()
        for _ in range(5):
            self.clock.advance(400)
            self.mgr.tick()
        self.assertEqual(self.connects(), n)
        self.assertEqual(self.names().count("disconnected"), 1)   # no duplicate from polling

    def test_peer_reconnect_detected_by_polling(self):
        self.fake.drop_connection(HP)
        self.mgr.tick()
        self.fake.peer_connect(HP)          # headphones reconnect on their own
        self.mgr.tick()
        self.assertEqual(self.names(), ["disconnected", "connected"])
        self.assertIsNone(self.mgr._reconnect)

    def test_boot_reconnect_immediate_and_non_blocking(self):
        self.mgr.stop()
        self.fake.drop_connection(HP)
        m2 = self.new_manager()
        self.events.clear()
        m2.start()                          # returns immediately, monitor thread does the work
        for _ in range(100):
            if self.fake.devs[HP].connected:
                break
            time.sleep(0.01)
        m2.stop()
        self.assertTrue(self.fake.devs[HP].connected)
        self.assertIn("connected", self.names())

    def test_boot_reconnect_schedule_when_device_off(self):
        self.mgr.stop()
        self.fake.set_in_range(HP, False)
        m2 = self.new_manager()
        # drive the boot schedule deterministically instead of via the thread
        m2._reconnect = _Reconnect(HP, BOOT_RETRY_DELAYS_S, 0, self.clock(), "boot")
        base = self.connects()
        m2.tick()
        self.assertEqual(self.connects(), base + 1)     # immediate
        self.clock.advance(5)
        m2.tick()
        self.assertEqual(self.connects(), base + 2)

    def test_second_sink_is_dropped_while_preferred_connected(self):
        self.fake.devs[SPK].discovered = True
        self.fake.devs[SPK].paired = self.fake.devs[SPK].trusted = True
        self.fake.peer_connect(SPK)
        self.mgr.tick()
        self.assertFalse(self.fake.devs[SPK].connected)
        self.assertTrue(self.fake.devs[HP].connected)

    def test_listener_exception_does_not_break_monitor(self):
        def boom(e, d):
            raise RuntimeError("listener bug")
        self.mgr.add_listener(boom)
        self.fake.drop_connection(HP)
        self.mgr.tick()
        self.assertIn("disconnected", self.names())


if __name__ == "__main__":
    unittest.main()
