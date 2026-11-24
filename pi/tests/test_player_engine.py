"""Player engine with FakeMPD and an injected clock (no real time passes)."""
from __future__ import annotations

import random
import unittest

from lyra.player.engine import Conflict, InvalidRequest, MPDUnavailable, PlayerEngine
from lyra.player.fake_mpd import FakeMPD
from lyra.player.library import NotFound

from tests.player_fixtures import Env


def run(env: Env, engine: PlayerEngine, seconds: float, step: float = 1.0) -> None:
    t = 0.0
    while t < seconds - 1e-9:
        d = min(step, seconds - t)
        env.clock.advance(d)
        engine.tick()
        t += d


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        for i, t in enumerate(("t1", "t2", "t3", "t4")):
            self.env.add_track(t, title=f"Song {i + 1}", track_number=i + 1, duration_ms=100_000)
        self.env.add_playlist("pl_1", "Mix", ["t3", "t1", "t3", "t2"])
        self.e = self.env.engine()

    def tearDown(self):
        self.env.close()

    def mpd_files(self):
        return [s["file"] for s in self.env.mpd.playlistinfo()]

    def history(self):
        return [dict(r) for r in self.env.db.query("SELECT * FROM play_history ORDER BY id")]

    # ---- queue ---------------------------------------------------------------------------
    def test_play_playlist_mirrors_queue_with_duplicates(self):
        st = self.e.play(context="playlist:pl_1")
        self.assertEqual(st["state"], "playing")
        self.assertEqual(st["track"]["id"], "t3")
        self.assertEqual((st["queue_length"], st["queue_index"], st["context"]), (4, 0, "playlist:pl_1"))
        self.assertEqual(self.mpd_files(), [self.env.rel(t) for t in ("t3", "t1", "t3", "t2")])
        self.assertEqual(self.env.mpd.consume_on, 0)
        st = self.e.next()
        self.assertEqual(st["track"]["id"], "t1")
        st = self.e.next()
        self.assertEqual((st["track"]["id"], st["queue_index"]), ("t3", 2))

    def test_start_index_and_track_id(self):
        self.env.add_track("tx", available=False, create_file=False)
        self.env.add_playlist("pl_2", "Gap", ["t1", "tx", "t2"])
        st = self.e.play(context="playlist:pl_2", start_index=1)  # unavailable → next available
        self.assertEqual(st["track"]["id"], "t2")
        self.assertEqual(st["queue_length"], 2)
        st = self.e.play(context="album:Album", track_id="t3")
        self.assertEqual(st["track"]["id"], "t3")
        with self.assertRaises(InvalidRequest):
            self.e.play(context="playlist:pl_2", start_index=3)
        with self.assertRaises(InvalidRequest):
            self.e.play(context="library", track_id="nope")

    def test_invalid_contexts(self):
        with self.assertRaises(NotFound):
            self.e.play(context="playlist:pl_missing")
        self.env.add_playlist("pl_empty", "Empty", [])
        with self.assertRaises(Conflict):
            self.e.play(context="playlist:pl_empty")
        self.env.add_track("ty", available=False, create_file=False)
        self.env.add_playlist("pl_dead", "Dead", ["ty", "ty"])
        with self.assertRaises(Conflict):
            self.e.play(context="playlist:pl_dead")
        with self.assertRaises(ValueError):
            self.e.play(context="bogus:thing")
        with self.assertRaises(Conflict):  # nothing queued yet
            self.e.play()

    def test_previous_restarts_after_three_seconds(self):
        self.e.play(context="library", start_index=1)
        run(self.env, self.e, 5)
        st = self.e.previous()
        self.assertEqual(st["track"]["id"], "t2")
        self.assertLess(st["position_ms"], 1000)
        run(self.env, self.e, 2)
        st = self.e.previous()
        self.assertEqual(st["track"]["id"], "t1")

    def test_repeat_modes(self):
        self.e.set_repeat("one")
        self.assertEqual((self.env.mpd.repeat_on, self.env.mpd.single_on), (1, 1))
        self.e.play(context="library")
        run(self.env, self.e, 105, step=5)
        st = self.e.state()
        self.assertEqual((st["track"]["id"], st["state"]), ("t1", "playing"))
        self.e.set_repeat("all")
        self.assertEqual((self.env.mpd.repeat_on, self.env.mpd.single_on), (1, 0))
        self.e.play(context="library", start_index=3)
        run(self.env, self.e, 105, step=5)
        self.assertEqual(self.e.state()["track"]["id"], "t1")  # wrapped
        self.e.set_repeat("off")
        self.assertEqual((self.env.mpd.repeat_on, self.env.mpd.single_on), (0, 0))
        self.e.play(context="library", start_index=3)
        run(self.env, self.e, 105, step=5)
        self.assertEqual(self.e.state()["state"], "stopped")
        with self.assertRaises(InvalidRequest):
            self.e.set_repeat("sometimes")
        self.assertEqual(self.env.db.get_setting("player.repeat"), "off")

    def test_shuffle_uses_mpd_random(self):
        self.e.rng = random.Random(7)
        st = self.e.play(context="library", shuffle=True)
        self.assertTrue(st["shuffle"])
        self.assertEqual(self.env.mpd.random_on, 1)
        self.assertTrue(self.env.db.get_setting("player.shuffle"))
        seen = {st["track"]["id"]}
        for _ in range(3):
            seen.add(self.e.next()["track"]["id"])
        self.assertEqual(seen, {"t1", "t2", "t3", "t4"})  # every track once per round
        self.e.set_shuffle(False)
        self.assertEqual(self.env.mpd.random_on, 0)
        with self.assertRaises(InvalidRequest):
            self.e.set_shuffle("yes")

    def test_volume_seek_crossfade_validation(self):
        self.e.play(context="library")
        self.assertEqual(self.e.set_volume(35)["volume"], 35)
        self.assertEqual(self.env.mpd.volume, 35)
        self.assertEqual(self.e.seek(42_000)["position_ms"], 42_000)
        self.assertEqual(self.e.set_crossfade(5)["crossfade_s"], 5)
        self.assertEqual(self.env.mpd.xfade, 5)
        for bad in (-1, 101, True, "50", 3.5):
            with self.assertRaises(InvalidRequest, msg=repr(bad)):
                self.e.set_volume(bad)
        with self.assertRaises(InvalidRequest):
            self.e.set_crossfade(13)
        with self.assertRaises(InvalidRequest):
            self.e.seek(-5)

    def test_pause_toggle_stop(self):
        self.e.play(context="library")
        self.assertEqual(self.e.pause()["state"], "paused")
        self.assertEqual(self.e.toggle()["state"], "playing")
        self.assertEqual(self.e.toggle()["state"], "paused")
        self.assertEqual(self.e.stop_playback()["state"], "stopped")
        self.assertEqual(self.e.play()["state"], "playing")

    # ---- history -------------------------------------------------------------------------
    def test_history_rule_30s(self):
        self.e.play(context="playlist:pl_1")
        run(self.env, self.e, 20)
        self.e.next()  # 20 s of a 100 s track: not a play
        self.assertEqual(self.history(), [])
        run(self.env, self.e, 31)
        h = self.history()
        self.assertEqual(len(h), 1)
        self.assertEqual((h[0]["track_id"], h[0]["context"]), ("t1", "playlist:pl_1"))
        run(self.env, self.e, 9)
        self.e.pause()
        run(self.env, self.e, 50)  # paused time does not count
        self.e.next()
        h = self.history()
        self.assertEqual(len(h), 1)
        self.assertAlmostEqual(h[0]["duration_played_ms"], 40_000, delta=1500)

    def test_history_rule_half_of_short_track(self):
        self.env.add_track("short", duration_ms=40_000, album="Short")
        self.e.play(context="album:Short")
        run(self.env, self.e, 19)
        self.assertEqual(self.history(), [])
        run(self.env, self.e, 2)
        self.assertEqual([h["track_id"] for h in self.history()], ["short"])

    def test_history_counts_each_repeat_one_play(self):
        self.env.add_track("short", duration_ms=40_000, album="Short")
        self.e.set_repeat("one")
        self.e.play(context="album:Short")
        run(self.env, self.e, 105, step=1)
        self.assertEqual(len(self.history()), 3)  # plays start at 0/40/80 s, each counted at +20 s

    # ---- resume --------------------------------------------------------------------------
    def test_resume_after_reboot_paused(self):
        self.e.play(context="playlist:pl_1", start_index=1)
        run(self.env, self.e, 3)
        self.e.seek(50_000)
        run(self.env, self.e, 10)
        self.e.stop()  # lifecycle stop (persist); simulate power loss right after
        # reboot: new MPD process (empty queue) + new engine on the same database
        mpd2 = FakeMPD(clock=self.env.clock, music_root=self.env.paths.music)
        mpd2.durations = dict(self.env.mpd.durations)
        e2 = self.env.engine(mpd=mpd2)
        st = e2.state()
        self.assertEqual(st["state"], "paused")
        self.assertEqual((st["track"]["id"], st["queue_index"], st["context"]), ("t1", 1, "playlist:pl_1"))
        self.assertAlmostEqual(st["position_ms"], 60_000, delta=1500)
        self.assertEqual(mpd2.state, "stop")  # nothing is played automatically
        self.assertEqual([s["file"] for s in mpd2.playlistinfo()],
                         [self.env.rel(t) for t in ("t3", "t1", "t3", "t2")])
        st = e2.play()
        self.assertEqual(st["state"], "playing")
        self.assertEqual(st["track"]["id"], "t1")
        self.assertAlmostEqual(st["position_ms"], 60_000, delta=1500)

    def test_resume_autoplay(self):
        self.env.db.set_setting("player.resume_autoplay", True)
        self.e.play(context="library", start_index=2)
        run(self.env, self.e, 12)
        self.e.stop()
        mpd2 = FakeMPD(clock=self.env.clock, music_root=self.env.paths.music)
        e2 = self.env.engine(mpd=mpd2)
        st = e2.state()
        self.assertEqual((st["state"], st["track"]["id"]), ("playing", "t3"))

    def test_resume_drops_tracks_deleted_while_off(self):
        self.e.play(context="library", start_index=1)
        run(self.env, self.e, 12)
        self.e.stop()
        self.env.db.execute("UPDATE tracks SET available=0 WHERE id='t2'")
        e2 = self.env.engine(mpd=FakeMPD(clock=self.env.clock, music_root=self.env.paths.music))
        st = e2.state()
        self.assertEqual((st["queue_length"], st["track"]["id"], st["position_ms"]), (3, "t3", 0))

    def test_state_persisted_every_10s_and_on_change(self):
        self.e.play(context="library")
        s1 = self.env.db.get_setting("player.state")
        self.assertEqual(s1["state"], "playing")
        self.assertEqual(self.env.db.get_setting("player.queue"), ["t1", "t2", "t3", "t4"])
        run(self.env, self.e, 11)
        s2 = self.env.db.get_setting("player.state")
        self.assertGreaterEqual(s2["position_ms"], 9_000)

    # ---- errors --------------------------------------------------------------------------
    def test_missing_file_is_skipped_and_marked(self):
        (self.env.paths.music / self.env.rel("t2")).unlink()
        st = self.e.play(context="library")
        self.assertEqual(st["queue_length"], 3)
        self.assertNotIn(self.env.rel("t2"), self.mpd_files())
        self.assertTrue(self.env.library.get_track("t2")["missing"])

    def test_mpd_db_behind_triggers_update_without_marking_missing(self):
        self.env.mpd.missing_uris.add(self.env.rel("t2"))
        st = self.e.play(context="library")
        self.assertEqual(st["queue_length"], 3)
        self.assertFalse(self.env.library.get_track("t2")["missing"])
        self.assertIn(("update", None), self.env.mpd.calls)

    def test_corrupt_file_marked_and_skipped(self):
        self.env.mpd.corrupt_uris.add(self.env.rel("t2"))
        self.e.play(context="library")
        run(self.env, self.e, 101, step=1)
        st = self.e.state()
        self.assertEqual((st["state"], st["track"]["id"]), ("playing", "t3"))
        t2 = self.env.library.get_track("t2")
        self.assertTrue(t2["corrupt"])
        self.assertFalse(t2["available"])
        self.assertEqual(st["queue_length"], 3)
        self.assertIsNone(self.env.mpd.error)

    def test_mpd_restart_restores_queue_paused(self):
        self.e.play(context="library", start_index=1)
        run(self.env, self.e, 20)
        self.env.mpd.restart()
        self.e.tick()
        st = self.e.state()
        self.assertEqual((st["state"], st["track"]["id"], st["queue_length"]), ("paused", "t2", 4))
        self.assertAlmostEqual(st["position_ms"], 20_000, delta=1500)
        self.assertEqual(len(self.env.mpd.playlistinfo()), 4)

    def test_mpd_down(self):
        self.e.play(context="library")
        self.env.mpd.down = True
        st = self.e.state()
        self.assertFalse(st["mpd_connected"])
        with self.assertRaises(MPDUnavailable):
            self.e.next()
        self.env.mpd.down = False
        self.e.tick()
        self.assertTrue(self.e.state()["mpd_connected"])

    # ---- sleep timer ---------------------------------------------------------------------
    def test_sleep_timer_fades_then_pauses_and_restores_volume(self):
        self.e.set_volume(80)
        self.e.play(context="library")
        st = self.e.set_sleep_timer(1)
        self.assertIsNotNone(st["sleep_timer_ends_at"])
        run(self.env, self.e, 50)
        self.assertEqual(self.env.mpd.volume, 80)
        run(self.env, self.e, 5)
        self.assertAlmostEqual(self.env.mpd.volume, 40, delta=9)
        run(self.env, self.e, 6)
        st = self.e.state()
        self.assertEqual(st["state"], "paused")
        self.assertEqual(self.env.mpd.volume, 80)
        self.assertIsNone(st["sleep_timer_ends_at"])
        self.assertEqual(st["volume"], 80)

    def test_sleep_timer_cancel_during_fade(self):
        self.e.set_volume(60)
        self.e.play(context="library")
        self.e.set_sleep_timer(1)
        run(self.env, self.e, 55)
        self.assertLess(self.env.mpd.volume, 60)
        self.e.set_sleep_timer(0)
        self.assertEqual(self.env.mpd.volume, 60)
        run(self.env, self.e, 10)
        self.assertEqual(self.e.state()["state"], "playing")
        with self.assertRaises(InvalidRequest):
            self.e.set_sleep_timer(-1)

    # ---- integration hooks ---------------------------------------------------------------
    def test_pause_for_output_loss(self):
        self.e.play(context="library")
        self.e.pause_for_output_loss()
        self.assertEqual(self.e.state()["state"], "paused")
        self.env.mpd.down = True
        self.e.pause_for_output_loss()  # never raises

    def test_library_changed_drops_deleted_keeps_position(self):
        self.e.play(context="library", start_index=2)
        run(self.env, self.e, 15)
        self.env.db.execute("UPDATE tracks SET available=0 WHERE id IN ('t1','t4')")
        res = self.e.on_library_changed()
        self.assertTrue(res["queue_changed"])
        st = self.e.state()
        self.assertEqual((st["track"]["id"], st["queue_index"], st["queue_length"], st["state"]), ("t3", 1, 2, "playing"))
        self.assertGreaterEqual(st["position_ms"], 14_000)
        self.assertEqual(self.mpd_files(), [self.env.rel("t2"), self.env.rel("t3")])
        self.assertIn(("update", None), self.env.mpd.calls)

    def test_report_shape(self):
        self.e.play(context="playlist:pl_1")
        r = self.e.report()
        self.assertEqual(set(r), {"state", "track_id", "position_ms", "duration_ms", "volume", "shuffle",
                                  "repeat", "context"})
        self.assertEqual((r["state"], r["track_id"]), ("playing", "t3"))


if __name__ == "__main__":
    unittest.main()
