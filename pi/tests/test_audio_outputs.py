"""OutputManager with a stub MPD + the real BluetoothManager on the fake backend."""
import logging
import os
import tempfile
import unittest
from pathlib import Path

from lyra.audio import alsa
from lyra.audio.outputs import ConflictError, OutputManager
from lyra.bluetooth import BluetoothManager
from lyra.bluetooth.backend_fake import FakeBluetoothBackend
from lyra.config import Paths
from lyra.db import Database

HP = "00:1B:66:A1:B2:C3"
SPK = "4C:87:5D:12:34:56"


class StubMPD:
    """Minimal MPD: outputs(), enableoutput(id), disableoutput(id), status(), pause(1)."""

    def __init__(self, log):
        self.log = log
        self.outs = [{"outputid": "0", "outputname": "analog", "outputenabled": "1"},
                     {"outputid": "1", "outputname": "bluetooth", "outputenabled": "0"}]
        self.state = "stop"

    def outputs(self):
        return [dict(o) for o in self.outs]

    def _set(self, oid, val):
        for o in self.outs:
            if o["outputid"] == str(oid):
                o["outputenabled"] = val
                return
        raise KeyError(oid)

    def enableoutput(self, oid):
        self.log.append(("enable", self.name(oid)))
        self._set(oid, "1")

    def disableoutput(self, oid):
        self.log.append(("disable", self.name(oid)))
        self._set(oid, "0")

    def name(self, oid):
        return next(o["outputname"] for o in self.outs if o["outputid"] == str(oid))

    def status(self):
        return {"state": self.state, "volume": "60"}

    def pause(self, flag):
        self.log.append(("pause", flag))
        if flag and self.state == "play":
            self.state = "pause"

    def enabled(self):
        return [o["outputname"] for o in self.outs if o["outputenabled"] == "1"]


class Base(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["LYRA_ROOT"] = self.tmp.name
        self.paths = Paths(Path(self.tmp.name))
        self.db = Database.open(self.paths)
        self.log = []
        self.mpd = StubMPD(self.log)
        self.fake = FakeBluetoothBackend()
        self.fake.add_device(HP, "MOMENTUM 4", icon="audio-headset", discovered=True)
        self.fake.add_device(SPK, "JBL Flip 5", icon="audio-card", discovered=True)
        self.bt, self.out = self.build()

    def build(self, db=None):
        db = db or self.db
        bt = BluetoothManager(db, self.fake, poll_interval=3600)
        out = OutputManager(db, self.mpd, bt, on_output_lost=self.player_pause, mixer_init=None)
        bt.add_listener(out.on_bluetooth_event)
        return bt, out

    def player_pause(self):
        # the player engine pauses MPD; record what was enabled at that instant
        self.log.append(("output_lost", tuple(self.mpd.enabled()), self.mpd.state))
        self.mpd.pause(1)

    def tearDown(self):
        self.bt.stop()
        self.db.close()
        os.environ.pop("LYRA_ROOT", None)
        logging.disable(logging.NOTSET)
        self.tmp.cleanup()


class SetOutputTest(Base):
    def test_exactly_one_output_enabled(self):
        self.bt.pair(HP)
        s = self.out.set_output("bluetooth")
        self.assertEqual(self.mpd.enabled(), ["bluetooth"])
        self.assertEqual(s["output"], "bluetooth")
        self.assertEqual(s["bluetooth"], {"address": HP, "name": "MOMENTUM 4", "connected": True})
        self.assertEqual(s["available_outputs"], ["analog", "bluetooth"])
        # enable-before-disable: never zero outputs
        self.assertEqual(self.log[-2:], [("enable", "bluetooth"), ("disable", "analog")])
        s = self.out.set_output("analog")
        self.assertEqual(self.mpd.enabled(), ["analog"])
        self.assertEqual(self.db.get_setting("audio.output"), "analog")
        self.assertEqual(s["bluetooth"]["connected"], True)   # still connected, just unused

    def test_both_enabled_is_repaired(self):
        self.mpd.outs[1]["outputenabled"] = "1"
        self.out.set_output("analog")
        self.assertEqual(self.mpd.enabled(), ["analog"])

    def test_bluetooth_without_device_is_conflict(self):
        with self.assertRaises(ConflictError):
            self.out.set_output("bluetooth")
        self.assertEqual(self.mpd.enabled(), ["analog"])
        self.assertEqual(self.db.get_setting("audio.output"), "analog")

    def test_bluetooth_with_unreachable_device_is_conflict(self):
        self.bt.pair(HP)
        self.bt.disconnect(HP)
        self.fake.set_in_range(HP, False)
        with self.assertRaises(ConflictError):
            self.out.set_output("bluetooth", HP)
        self.assertEqual(self.mpd.enabled(), ["analog"])

    def test_bluetooth_connects_preferred_paired_device(self):
        self.bt.pair(HP)
        self.bt.disconnect(HP)
        s = self.out.set_output("bluetooth")
        self.assertTrue(self.fake.devs[HP].connected)
        self.assertEqual(s["output"], "bluetooth")

    def test_explicit_address_and_validation(self):
        self.bt.pair(HP)
        self.bt.pair(SPK)
        self.out.set_output("bluetooth", HP.lower())
        self.assertEqual(self.db.get_setting("audio.bt_address"), HP)
        with self.assertRaises(ValueError):
            self.out.set_output("bluetooth", "HP; reboot")
        with self.assertRaises(ValueError):
            self.out.set_output("hdmi")

    def test_explicit_switch_keeps_playing(self):
        self.bt.pair(HP)
        self.mpd.state = "play"
        self.out.set_output("bluetooth")
        self.assertEqual(self.mpd.state, "play")
        self.assertNotIn("output_lost", [e[0] for e in self.log])

    def test_mpd_without_bluetooth_output(self):
        self.mpd.outs.pop()
        self.bt.pair(HP)
        with self.assertRaises(ConflictError):
            self.out.set_output("bluetooth")
        self.assertEqual(self.out.state()["available_outputs"], ["analog"])


class FailoverTest(Base):
    def setUp(self):
        super().setUp()
        self.bt.pair(HP)
        self.out.set_output("bluetooth")
        self.bt.tick()                         # prime monitor state
        self.mpd.state = "play"
        self.log.clear()

    def test_disconnect_during_playback_pauses_first_then_falls_back(self):
        self.fake.drop_connection(HP)          # battery died / walked away
        self.bt.tick()
        kinds = [e[0] for e in self.log]
        self.assertEqual(kinds[0], "output_lost")
        # at the time the player was paused, bluetooth was still the enabled output
        self.assertEqual(self.log[0][1:], (("bluetooth",), "play"))
        self.assertLess(kinds.index("output_lost"), kinds.index("enable"))
        self.assertEqual(self.mpd.state, "pause")
        self.assertEqual(self.mpd.enabled(), ["analog"])
        s = self.out.state()
        self.assertEqual(s["output"], "analog")
        self.assertEqual(s["preferred_output"], "bluetooth")
        self.assertEqual(s["bluetooth"], {"address": HP, "name": "MOMENTUM 4", "connected": False})
        self.assertEqual(self.db.get_setting("audio.output"), "bluetooth")   # preference kept

    def test_reconnect_switches_back_paused(self):
        self.fake.drop_connection(HP)
        self.bt.tick()
        self.log.clear()
        self.bt.clock = lambda: 10 ** 9          # make the 5 s retry due
        self.bt.tick()                           # auto-reconnect succeeds
        self.assertTrue(self.fake.devs[HP].connected)
        self.assertEqual(self.mpd.enabled(), ["bluetooth"])
        self.assertEqual(self.mpd.state, "pause")   # never auto-plays
        self.assertEqual(self.out.state()["output"], "bluetooth")

    def test_reconnect_while_user_plays_on_analog_pauses_before_switch(self):
        self.fake.drop_connection(HP)
        self.bt.tick()
        self.mpd.state = "play"                  # user pressed play on the jack
        self.log.clear()
        self.fake.peer_connect(HP)
        self.bt.tick()
        kinds = [e[0] for e in self.log]
        self.assertEqual(kinds[0], "output_lost")
        self.assertEqual(self.mpd.state, "pause")
        self.assertEqual(self.mpd.enabled(), ["bluetooth"])

    def test_no_fallback_stays_on_bluetooth_paused(self):
        self.db.set_setting("audio.fallback_to_analog", False)
        self.fake.drop_connection(HP)
        self.bt.tick()
        self.assertEqual(self.mpd.state, "pause")
        self.assertEqual(self.mpd.enabled(), ["bluetooth"])
        self.fake.peer_connect(HP)
        self.bt.tick()
        self.assertEqual(self.mpd.enabled(), ["bluetooth"])
        self.assertEqual(self.mpd.state, "pause")

    def test_other_device_connecting_does_not_steal_output(self):
        self.fake.drop_connection(HP)
        self.bt.tick()
        self.fake.devs[SPK].paired = self.fake.devs[SPK].trusted = True
        self.fake.peer_connect(SPK)
        self.bt.tick()
        self.assertEqual(self.mpd.enabled(), ["analog"])

    def test_disconnect_while_on_analog_is_ignored(self):
        self.out.set_output("analog")
        self.log.clear()
        self.fake.drop_connection(HP)
        self.bt.tick()
        self.assertEqual(self.log, [])
        self.assertEqual(self.mpd.state, "play")


class RestoreTest(Base):
    def test_restore_analog_default(self):
        self.mpd.outs[0]["outputenabled"] = "0"
        self.mpd.outs[1]["outputenabled"] = "1"
        self.out.restore()
        self.assertEqual(self.mpd.enabled(), ["analog"])

    def test_restore_bluetooth_waits_on_analog_then_switches(self):
        self.bt.pair(HP)
        self.out.set_output("bluetooth")
        self.bt.stop()
        self.fake.drop_connection(HP)
        self.mpd.outs[0]["outputenabled"], self.mpd.outs[1]["outputenabled"] = "0", "1"
        # "reboot": new managers on the same database
        self.db.close()
        self.db = Database.open(self.paths)
        self.bt, self.out = self.build(self.db)
        self.out.restore()
        self.assertEqual(self.mpd.enabled(), ["analog"])
        self.assertEqual(self.out.state()["output"], "analog")
        self.assertEqual(self.out.preference(), "bluetooth")
        self.bt.start()                        # boot reconnect in the monitor thread
        import time
        for _ in range(200):
            if self.mpd.enabled() == ["bluetooth"]:
                break
            time.sleep(0.01)
        self.assertEqual(self.mpd.enabled(), ["bluetooth"])
        self.assertNotEqual(self.mpd.state, "play")

    def test_restore_bluetooth_already_connected(self):
        self.bt.pair(HP)
        self.db.set_setting("audio.output", "bluetooth")
        self.out.restore()
        self.assertEqual(self.mpd.enabled(), ["bluetooth"])

    def test_restore_never_raises(self):
        class Broken(StubMPD):
            def outputs(self):
                raise ConnectionRefusedError("mpd down")
        out = OutputManager(self.db, Broken([]), self.bt, mixer_init=lambda: 1 / 0)
        out.restore()
        self.assertEqual(out.state()["output"], "analog")


class AlsaTest(unittest.TestCase):
    def test_init_analog_mixer_commands(self):
        calls = []
        ok = alsa.init_analog_mixer(runner=lambda argv, t: calls.append(list(argv)) or 0,
                                    amixer="/usr/bin/amixer")
        self.assertTrue(ok)
        self.assertEqual(calls[0], ["/usr/bin/amixer", "-q", "-c", "Headphones", "sset", "PCM", "0dB"])
        self.assertEqual(calls[1][-1], "unmute")

    def test_missing_card_tolerated(self):
        logging.disable(logging.CRITICAL)
        try:
            self.assertFalse(alsa.init_analog_mixer(runner=lambda a, t: 1, amixer="/usr/bin/amixer"))
        finally:
            logging.disable(logging.NOTSET)

    def test_rejects_bad_arguments(self):
        with self.assertRaises(ValueError):
            alsa.init_analog_mixer(card="Headphones; reboot", amixer="/usr/bin/amixer",
                                   runner=lambda a, t: 0)
        with self.assertRaises(ValueError):
            alsa.init_analog_mixer(level="loud", amixer="/usr/bin/amixer", runner=lambda a, t: 0)

    def test_card_detection(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "cards"
            p.write_text(" 0 [Headphones     ]: bcm2835_headpho - bcm2835 Headphones\n")
            self.assertTrue(alsa.analog_card_present(p))
            self.assertFalse(alsa.analog_card_present(Path(d) / "missing"))


if __name__ == "__main__":
    unittest.main()
