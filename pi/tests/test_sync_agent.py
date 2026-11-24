"""SyncAgent: registration/claim, heartbeat payload, plays, commands, offline backoff, removal."""
from __future__ import annotations

import threading
import time
import unittest

from lyra.sync.common import K, parse_iso
from lyra.sync.local import LocalCoreClient

from tests.fake_cloud import SyncHarness, free_port_url, sha

DEVICE_STATE_KEYS = {
    "playback": {"state", "track_id", "position_ms", "duration_ms", "volume", "shuffle", "repeat", "context"},
    "audio": {"output", "bluetooth"},
    "storage": {"total_bytes", "free_bytes", "music_bytes"},
    "system": {"cpu_temp_c", "mem_used_bytes", "mem_total_bytes", "uptime_s", "load_1m", "throttled"},
    "sync": {"last_sync_at", "last_result", "pending_downloads", "cursor", "errors"},
    "errors": None,
}


class RegistrationTest(SyncHarness):
    def test_unclaimed_then_claimed(self) -> None:
        a = self.agent
        self.assertTrue(a.heartbeat_once())
        self.assertTrue(a.registered)
        self.assertFalse(self.db.get_state(K.CLAIMED))
        code = self.db.get_state(K.CLAIM_CODE)
        self.assertEqual(len(code), 8)
        self.assertIn(code, self.db.get_state(K.CLAIM_URL))
        self.assertEqual(self.db.get_state(K.AGENT_STATE), "unclaimed")
        self.assertTrue(self.db.get_state(K.CLOUD_ONLINE))
        reg = self.cloud.requests_to("/device/register$")[0]["body"]
        self.assertEqual(reg["device_id"], self.identity.device_id)
        self.assertEqual(set(reg["info"]), {"hostname", "version", "model"})

        self.cloud.claim(self.identity.device_id, owner="Alice", name="Living room")
        self.agent.sync_event.clear()
        self.assertTrue(a.heartbeat_once())
        self.assertTrue(self.db.get_state(K.CLAIMED))
        self.assertEqual(self.db.get_state(K.OWNER_NAME), "Alice")
        self.assertIsNone(self.db.get_state(K.CLAIM_CODE))
        self.assertEqual(self.db.get_state(K.AGENT_STATE), "claimed")
        self.assertEqual(self.db.get_state(K.DEVICE_NAME), "Living room")
        self.assertEqual(self.db.get_setting("device.name"), "Living room")
        self.assertIsNotNone(self.db.get_state(K.LAST_HEARTBEAT_AT))
        self.assertTrue(a.sync_event.is_set(), "newly claimed device must start a sync")

    def test_registration_conflict_409(self) -> None:
        self.cloud.devices[self.identity.device_id] = {
            "secret_hash": sha(b"another-secret-another-secret-123"), "claimed": True, "owner": "Bob",
            "name": "x", "claim_code": None, "claim_expires_at": None, "deletion_policy": "keep",
            "state": None, "plays": []}
        a = self.agent
        with self.assertLogs("lyra.sync.agent", "ERROR"):
            self.assertFalse(a.heartbeat_once())
        self.assertFalse(a.registered)
        self.assertEqual(self.db.get_state(K.AGENT_STATE), "registration_error")
        self.assertIn("CONFLICT", self.db.get_state(K.REGISTRATION_ERROR))
        self.assertAlmostEqual(a.next_heartbeat_delay(), 3600, delta=1)
        n = len(self.cloud.requests_to("/device/register"))
        self.assertFalse(a.heartbeat_once())          # within the hour: no new attempt
        self.assertEqual(len(self.cloud.requests_to("/device/register")), n)
        self.clock.advance(3601)
        with self.assertLogs("lyra.sync.agent", "ERROR"):
            self.assertFalse(a.heartbeat_once())      # retried hourly
        self.assertEqual(len(self.cloud.requests_to("/device/register")), n + 1)
        # owner removes the device in the web -> next hourly retry succeeds
        self.cloud.delete_device(self.identity.device_id)
        self.clock.advance(3601)
        self.assertTrue(a.heartbeat_once())
        self.assertIsNone(self.db.get_state(K.REGISTRATION_ERROR))

    def test_claim_code_renewed_when_expired(self) -> None:
        a = self.agent
        a.heartbeat_once()
        old = self.db.get_state(K.CLAIM_CODE)
        exp = parse_iso(self.db.get_state(K.CLAIM_EXPIRES_AT))
        self.clock.wall = exp
        self.clock.advance(60)
        self.assertTrue(a.heartbeat_once())
        self.assertEqual(len(self.cloud.requests_to("/device/claim-code")), 1)
        new = self.db.get_state(K.CLAIM_CODE)
        self.assertNotEqual(new, old)
        self.assertIn(new, self.db.get_state(K.CLAIM_URL))

    def test_cloud_down_at_start_never_raises(self) -> None:
        a = self.make_agent(api_base=free_port_url() + "/api/v1", connect_timeout=0.3)
        for _ in range(3):
            self.assertFalse(a.heartbeat_once())
        self.assertFalse(a.registered)
        self.assertFalse(self.db.get_state(K.CLOUD_ONLINE))
        self.assertEqual(a.hb_failures, 3)


class HeartbeatTest(SyncHarness):
    def test_payload_matches_device_state_exactly(self) -> None:
        self.claimed_agent()
        body = self.cloud.heartbeats[-1]
        self.assertEqual(set(body), {"state", "recent_plays"})
        state = body["state"]
        self.assertEqual(set(state), set(DEVICE_STATE_KEYS))
        for k, keys in DEVICE_STATE_KEYS.items():
            if keys is not None:
                self.assertEqual(set(state[k]), keys, k)
        self.assertEqual(set(state["audio"]["bluetooth"]), {"address", "name", "connected"})
        pb = state["playback"]
        self.assertEqual(pb["state"], "playing")
        self.assertEqual(pb["volume"], 55)
        self.assertEqual(pb["repeat"], "all")
        self.assertIsInstance(state["system"]["load_1m"], float)
        self.assertEqual(state["system"]["cpu_temp_c"], 48.5)
        self.assertIn(state["sync"]["last_result"], ("ok", "partial", "failed", "never"))
        self.assertIsInstance(state["sync"]["cursor"], int)
        self.assertIsInstance(state["errors"], list)
        self.assertLessEqual(len(state["errors"]), 10)

    def test_core_unreachable_reports_stopped_and_fails_commands(self) -> None:
        self.agent = self.make_agent()
        self.agent.local_core = LocalCoreClient(free_port_url(), timeout=0.3, command_timeout=0.3)
        self.claimed_agent()
        state = self.cloud.heartbeats[-1]["state"]
        self.assertEqual(state["playback"]["state"], "stopped")
        self.assertEqual(state["audio"]["output"], "analog")
        self.assertIsNone(state["audio"]["bluetooth"])
        self.assertTrue(any("lyra-core unreachable" in e for e in state["errors"]))
        cid = self.cloud.add_command(self.identity.device_id, "pause")
        self.agent.heartbeat_once()
        cmd = self.cloud.command(self.identity.device_id, cid)
        self.assertEqual(cmd["status"], "failed")
        self.assertIn("unreachable", cmd["error"])

    def test_recent_plays_reported_once(self) -> None:
        self.claimed_agent()
        rows = [("trk_aaaaaaaaaaaaaaaaaaaa", 200000), ("loc_localonly", 50000), ("trk_bbbbbbbbbbbbbbbbbbbb", 31000)]
        for tid, ms in rows:
            self.db.execute("INSERT INTO play_history(track_id, played_at, duration_played_ms) VALUES (?,?,?)",
                            (tid, "2026-11-24T09:00:00.000Z", ms))
        self.cloud.fail("/device/heartbeat", 500)
        self.assertFalse(self.agent.heartbeat_once())
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM play_history WHERE reported=0")["n"], 3)
        self.assertTrue(self.agent.heartbeat_once())
        sent = self.cloud.heartbeats[-1]["recent_plays"]
        self.assertEqual([p["track_id"] for p in sent], ["trk_aaaaaaaaaaaaaaaaaaaa", "trk_bbbbbbbbbbbbbbbbbbbb"])
        self.assertEqual(set(sent[0]), {"track_id", "played_at", "duration_played_ms"})
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM play_history WHERE reported=0")["n"], 0)
        self.assertTrue(self.agent.heartbeat_once())
        self.assertEqual(self.cloud.heartbeats[-1]["recent_plays"], [])
        self.assertEqual(len(self.cloud.devices[self.identity.device_id]["plays"]), 2)

    def test_settings_adopted_from_cloud(self) -> None:
        self.claimed_agent()
        self.cloud.set_device(self.identity.device_id, deletion_policy="mirror", name="Kitchen")
        self.agent.heartbeat_once()
        self.assertEqual(self.db.get_setting("sync.deletion_policy"), "mirror")
        self.assertEqual(self.db.get_state(K.DELETION_POLICY), "mirror")
        self.assertEqual(self.db.get_setting("device.name"), "Kitchen")

    def test_library_revision_triggers_sync(self) -> None:
        self.claimed_agent()
        self.sync()
        self.agent.sync_event.clear()
        self.agent.heartbeat_once()
        self.assertFalse(self.agent.sync_event.is_set())
        self.cloud.add_track(b"new")
        self.agent.heartbeat_once()
        self.assertTrue(self.agent.sync_event.is_set())

    def test_rate_limited_heartbeat_waits_retry_after(self) -> None:
        self.claimed_agent()
        self.cloud.fail("/device/heartbeat", 429, retry_after=42)
        self.assertFalse(self.agent.heartbeat_once())
        self.assertAlmostEqual(self.agent.next_heartbeat_delay(), 42, delta=0.01)


class CommandTest(SyncHarness):
    def test_commands_in_order_acked_and_fast_mode(self) -> None:
        self.claimed_agent()
        self.assertAlmostEqual(self.agent.next_heartbeat_delay(), 15.0)
        did = self.identity.device_id
        ids = [self.cloud.add_command(did, "set_volume", {"volume": 30}),
               self.cloud.add_command(did, "pause"),
               self.cloud.add_command(did, "sync_now"),
               self.cloud.add_command(did, "reboot_now")]
        self.agent.sync_event.clear()
        self.assertTrue(self.agent.heartbeat_once())
        self.assertEqual([c["type"] for c in self.core.commands], ["set_volume", "pause"])
        self.assertEqual(self.core.commands[0], {"id": ids[0], "type": "set_volume", "payload": {"volume": 30}})
        self.assertEqual(self.core.missing_header, 0)
        st = [self.cloud.command(did, i) for i in ids]
        self.assertEqual([c["status"] for c in st], ["done", "done", "done", "failed"])
        self.assertIn("unsupported", st[3]["error"])
        self.assertTrue(self.agent.sync_event.is_set(), "sync_now must trigger a sync")
        acks = [r["path"] for r in self.cloud.requests_to("/ack$")]
        self.assertEqual(acks, [f"/api/v1/device/commands/{i}/ack" for i in ids])
        self.assertAlmostEqual(self.agent.next_heartbeat_delay(), 3.0)   # fast mode
        self.clock.advance(121)
        self.assertAlmostEqual(self.agent.next_heartbeat_delay(), 15.0)

    def test_failed_core_command_is_acked_failed(self) -> None:
        self.claimed_agent()
        self.core.command_result = {"status": "failed", "error": "no bluetooth device"}
        cid = self.cloud.add_command(self.identity.device_id, "set_output", {"output": "bluetooth"})
        self.agent.heartbeat_once()
        c = self.cloud.command(self.identity.device_id, cid)
        self.assertEqual((c["status"], c["error"]), ("failed", "no bluetooth device"))

    def test_lost_ack_retried(self) -> None:
        self.claimed_agent()
        cid = self.cloud.add_command(self.identity.device_id, "next")
        self.cloud.fail("/ack$", 503)
        self.agent.heartbeat_once()
        self.assertEqual(self.cloud.command(self.identity.device_id, cid)["status"], "delivered")
        self.agent.heartbeat_once()
        self.assertEqual(self.cloud.command(self.identity.device_id, cid)["status"], "done")
        self.assertEqual(len(self.core.commands), 1, "command must not be executed twice")


class OfflineTest(SyncHarness):
    def test_backoff_grows_and_recovers(self) -> None:
        self.claimed_agent()
        t = self.cloud.add_track(b"offline-song" * 100)
        self.cloud.offline = True
        delays = []
        for _ in range(6):
            self.assertFalse(self.agent.heartbeat_once())
            delays.append(round(self.agent.next_heartbeat_delay()))
        self.assertEqual(delays, [30, 60, 120, 240, 300, 300])
        self.assertFalse(self.db.get_state(K.CLOUD_ONLINE))
        res = self.agent.sync_once()                      # sync while offline: no crash
        self.assertEqual(res.result, "failed")
        self.assertTrue(res.network_error)
        self.assertEqual(self.agent.next_sync_delay(), 30)
        self.agent.sync_once()
        self.assertEqual(self.agent.next_sync_delay(), 60)
        self.cloud.offline = False
        self.assertTrue(self.agent.heartbeat_once())
        self.assertTrue(self.db.get_state(K.CLOUD_ONLINE))
        self.assertAlmostEqual(self.agent.next_heartbeat_delay(), 15.0)
        res = self.agent.sync_once()
        self.assertEqual(res.result, "ok")
        self.assertEqual(self.track(t["id"])["available"], 1)
        self.assertEqual(self.agent.sync_failures, 0)

    def test_jitter_bounds(self) -> None:
        self.claimed_agent()
        self.agent.rand = lambda: 0.0
        self.assertAlmostEqual(self.agent.next_heartbeat_delay(), 13.5)
        self.agent.rand = lambda: 1.0
        self.assertAlmostEqual(self.agent.next_heartbeat_delay(), 16.5)


class DeviceRemovedTest(SyncHarness):
    def test_401_after_claim_reregisters_and_keeps_music(self) -> None:
        self.claimed_agent()
        t = self.cloud.add_track(b"keep-me" * 1000)
        p = self.cloud.add_playlist("Old owner's mix", [t["id"]])
        self.sync()
        rel = self.track(t["id"])["rel_path"]
        self.assertTrue((self.paths.music / rel).is_file())

        self.cloud.delete_device(self.identity.device_id)
        self.assertFalse(self.agent.heartbeat_once())           # 401
        self.assertFalse(self.agent.claimed)
        self.assertFalse(self.agent.registered)
        self.assertEqual(self.db.get_state(K.CURSOR), 0)
        self.assertTrue(self.db.get_state(K.SAFE_RECONCILE))
        self.assertTrue(self.agent.heartbeat_once())            # re-registered, new claim code
        self.assertTrue(self.agent.registered)
        self.assertTrue(self.db.get_state(K.CLAIM_CODE))
        self.assertEqual(self.track(t["id"])["available"], 1)
        self.assertTrue((self.paths.music / rel).is_file())

        # a different owner with an empty library claims it, deletion policy mirror
        self.cloud.tracks.clear()
        self.cloud.playlists.clear()
        self.cloud.claim(self.identity.device_id, owner="Bob")
        self.cloud.set_device(self.identity.device_id, deletion_policy="mirror")
        self.assertTrue(self.agent.heartbeat_once())
        res = self.agent.sync_once()
        self.assertTrue(res.full)
        row = self.track(t["id"])
        self.assertEqual((row["available"], row["cloud_deleted"]), (1, 1), "nothing deleted after re-claim")
        self.assertTrue((self.paths.music / rel).is_file())
        pl = self.db.one("SELECT source FROM playlists WHERE id=?", (p["id"],))
        self.assertEqual(pl["source"], "local")
        self.assertFalse(self.db.get_state(K.SAFE_RECONCILE))

    def test_sync_401_marks_unregistered(self) -> None:
        self.claimed_agent()
        self.cloud.fail("/device/sync/changes", 401)
        res = self.agent.sync_once()
        self.assertIsNotNone(res.auth_error)
        self.assertFalse(self.agent.registered)


class RunLoopTest(SyncHarness):
    def test_threads_start_and_stop_cleanly(self) -> None:
        a = self.agent
        th = threading.Thread(target=a.run, kwargs={"install_signals": False}, daemon=True)
        th.start()
        deadline = time.time() + 5
        while time.time() < deadline and not self.cloud.heartbeats:
            time.sleep(0.02)
        self.assertTrue(self.cloud.heartbeats, "heartbeat thread should heartbeat right away")
        a.stop()
        th.join(timeout=5)
        self.assertFalse(th.is_alive())


if __name__ == "__main__":
    unittest.main()
