"""MPD protocol client against a fake TCP MPD server (real sockets on 127.0.0.1)."""
from __future__ import annotations

import threading
import time
import unittest

from lyra.player.fake_mpd import FakeMPD, FakeMPDServer, tokenize
from lyra.player.mpd_client import (MPDClient, MPDConnectionError, MPDError, build_command, parse_ack,
                                    parse_pairs, quote_arg)


class ProtocolUnitTests(unittest.TestCase):
    def test_quoting_and_escaping(self):
        self.assertEqual(quote_arg('a "b" \\c'), '"a \\"b\\" \\\\c"')
        self.assertEqual(build_command("add", "x y"), b'add "x y"\n')
        self.assertEqual(build_command("seekcur", 1.5), b'seekcur "1.500"\n')
        self.assertEqual(tokenize(build_command("add", 'we"ird \\ päth').decode()[:-1]), ["add", 'we"ird \\ päth'])
        with self.assertRaises(MPDError):
            quote_arg("evil\nclose")
        with self.assertRaises(MPDError):
            build_command("bad name")

    def test_parse_ack(self):
        e = parse_ack("ACK [50@2] {add} No such directory")
        self.assertEqual((e.code, e.index, e.command, str(e)), (50, 2, "add", "No such directory"))

    def test_parse_pairs_lists(self):
        lines = ["file: a.mp3", "Pos: 0", "Id: 1", "file: b.mp3", "Pos: 1", "Id: 2"]
        self.assertEqual(parse_pairs(lines), [{"file": "a.mp3", "Pos": "0", "Id": "1"},
                                              {"file": "b.mp3", "Pos": "1", "Id": "2"}])
        outs = ["outputid: 0", "outputname: analog", "attribute: a=1", "attribute: b=2",
                "outputid: 1", "outputname: bluetooth"]
        r = parse_pairs(outs)
        self.assertEqual(len(r), 2)
        self.assertEqual(r[0]["attribute"], "a=1\nb=2")


class ClientServerTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeMPD()
        self.srv = FakeMPDServer(self.fake).start()
        self.c = MPDClient("127.0.0.1", self.srv.port, timeout=3)

    def tearDown(self):
        self.c.close()
        self.srv.stop()

    def test_status_and_queue_roundtrip(self):
        weird = 'cloud/ab/we"ird name ü \\.flac'
        self.c.clear()
        self.c.add("cloud/aa/one.mp3")
        self.c.add(weird)
        info = self.c.playlistinfo()
        self.assertEqual([s["file"] for s in info], ["cloud/aa/one.mp3", weird])
        self.c.play(1)
        st = self.c.status()
        self.assertEqual(st["state"], "play")
        self.assertEqual(st["song"], "1")
        self.assertEqual(self.c.currentsong()["file"], weird)
        self.c.setvol(42)
        self.c.random(1)
        self.c.repeat(1)
        self.c.single(1)
        self.c.crossfade(3)
        st = self.c.status()
        self.assertEqual((st["volume"], st["random"], st["repeat"], st["single"], st["xfade"]),
                         ("42", "1", "1", "1", "3"))
        self.c.pause(1)
        self.assertEqual(self.c.status()["state"], "pause")
        self.c.seek(0, 12.5)
        self.assertEqual(self.c.status()["song"], "0")
        self.c.seekcur(20)
        self.assertAlmostEqual(float(self.c.status()["elapsed"]), 20.0, delta=1.0)
        self.assertEqual(self.c.update(), "1")

    def test_outputs(self):
        outs = self.c.outputs()
        self.assertEqual([(o["outputid"], o["outputname"], o["outputenabled"]) for o in outs],
                         [("0", "analog", "1"), ("1", "bluetooth", "0")])
        self.c.enableoutput(1)
        self.c.disableoutput(0)
        outs = {o["outputname"]: o["outputenabled"] for o in self.c.outputs()}
        self.assertEqual(outs, {"analog": "0", "bluetooth": "1"})

    def test_ack_errors(self):
        self.fake.missing_uris.add("cloud/zz/gone.mp3")
        with self.assertRaises(MPDError) as cm:
            self.c.add("cloud/zz/gone.mp3")
        self.assertEqual(cm.exception.code, 50)
        self.assertEqual(cm.exception.command, "add")
        self.assertNotIsInstance(cm.exception, MPDConnectionError)
        with self.assertRaises(MPDError) as cm:
            self.c.play(99)
        self.assertEqual(cm.exception.code, 2)
        # the connection is still usable after an ACK
        self.c.ping()

    def test_add_many_skips_rejected(self):
        self.fake.missing_uris.update({"b", "d"})
        failed = self.c.add_many(["a", "b", "c", "d", "e"], chunk=2)
        self.assertEqual(failed, [1, 3])
        self.assertEqual([s["file"] for s in self.c.playlistinfo()], ["a", "c", "e"])

    def test_reconnects_once_after_broken_socket(self):
        self.c.ping()
        self.srv.drop_connections()
        time.sleep(0.05)
        self.c.ping()  # transparently reconnected
        self.assertTrue(self.c.connected)

    def test_unreachable_raises_connection_error(self):
        self.srv.stop()
        c = MPDClient("127.0.0.1", self.srv.port, timeout=0.5)
        with self.assertRaises(MPDConnectionError):
            c.status()

    def test_idle_timeout_and_change(self):
        self.assertEqual(self.c.idle("mixer", timeout=0.2), [])
        result: list = []
        t = threading.Thread(target=lambda: result.append(self.c.idle("mixer", timeout=5)))
        t.start()
        time.sleep(0.2)
        other = MPDClient("127.0.0.1", self.srv.port)
        other.setvol(10)  # also works while the idle connection is blocked
        other.close()
        t.join(5)
        self.assertEqual(result, [["mixer"]])

    def test_greeting_check(self):
        self.srv.version = "x"  # still "OK MPD x"
        c = MPDClient("127.0.0.1", self.srv.port)
        c.ping()
        c.close()


if __name__ == "__main__":
    unittest.main()
