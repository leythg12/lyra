"""lyra-update service: install / health-check rollback / power loss at every phase / self-update
check / recovery unit / waiting for idle playback / offered bundles / key rotation / socket."""
from __future__ import annotations

import json
import os
import shutil
import socket
import tempfile
import threading
import unittest
from pathlib import Path

from lyra.update import keys as K
from lyra.update.bundle import rotation_block
from lyra.update.server import ControlServer, UpdateClient, UpdateClientError, dispatch, make_handler
from lyra.update.service import in_quiet_window
from lyra.update.util import UpdateError, read_json

from tests.test_update_support import NEED_CRYPTO, NEED_SYMLINKS, Env, PowerLoss, db_rows


@NEED_CRYPTO
@NEED_SYMLINKS
class ServiceTestBase(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="lyra-upd-svc-"))
        self.env = Env(self.base)

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def assertConsistent(self, env=None):
        env = env or self.env
        svc = env.service()
        self.assertIsNone(svc.job)
        self.assertEqual(env.leftovers(), [])
        cur = env.layout.current_version()
        self.assertIn(cur, ("0.4.0", "0.5.0"))
        self.assertEqual(env.layout.installed_versions(),
                         sorted({cur, env.layout.previous_version()} - {None}))
        return cur, svc.state.get("last_result")


class InstallTests(ServiceTestBase):
    def test_online_install_commits(self):
        cloud = self.env.online("0.5.0")
        svc = self.env.service()
        r = svc.check()
        self.assertTrue(r["available"])
        self.assertEqual(r["release"]["version"], "0.5.0")
        out = svc.start_install("online", background=False)
        self.assertEqual(out["target"], "0.5.0")
        lay = self.env.layout
        self.assertEqual((lay.current_version(), lay.previous_version()), ("0.5.0", "0.4.0"))
        res = svc.state["last_result"]
        self.assertTrue(res["ok"])
        self.assertEqual(res["version"], "0.5.0")
        self.assertIsNone(svc.job)
        self.assertEqual(svc.state["probation"]["version"], "0.5.0")
        self.assertEqual(self.env.system.activated(), ["0.5.0"])
        self.assertIn(("self_test", "0.5.0"), self.env.system.calls)
        self.assertEqual(self.env.system.updater_restarts, 1)   # old updater hands over to the new one
        st = read_json(self.env.paths.status_file)
        self.assertEqual((st["phase"], st["progress"], st["current"]), ("done", 100, "0.5.0"))
        self.assertEqual(json.loads((lay.release_dir("0.5.0") / "MANIFEST.json").read_text())["version"], "0.5.0")
        self.assertEqual(self.env.leftovers(), [])
        self.assertEqual(list(self.env.paths.downloads.iterdir()), [])
        self.assertEqual(cloud.offsets, [0])
        full = svc.full_status()
        for k in ("status", "config", "current", "previous", "last_result", "available", "offered"):
            self.assertIn(k, full)
        self.assertIsNone(full["available"])

    def test_download_resumes_with_range(self):
        cloud = self.env.online("0.5.0")
        cloud.drop_at = len(cloud.data) // 2
        svc = self.env.service()
        svc.start_install("online", background=False)
        self.assertEqual(cloud.offsets, [0, len(cloud.data) // 2])
        self.assertEqual(self.env.layout.current_version(), "0.5.0")

    def test_sha_mismatch_from_cloud_aborts(self):
        cloud = self.env.online("0.5.0")
        cloud.release["sha256"] = "0" * 64
        svc = self.env.service()
        svc.start_install("online", background=False)
        self.assertEqual(self.env.layout.current_version(), "0.4.0")
        self.assertIn("SHA-256", svc.state["last_result"]["reason"])
        self.assertIsNone(svc.state["last_result"]["rolled_back_to"])
        self.assertEqual(self.env.system.activated(), [])

    def test_up_to_date(self):
        self.env.online("0.4.0")
        svc = self.env.service()
        self.assertFalse(svc.check()["available"])
        with self.assertRaises(UpdateError) as cm:
            svc.start_install("online", background=False)
        self.assertEqual(cm.exception.code, "up_to_date")

    def test_beta_only_on_beta_channel(self):
        cloud = self.env.online("0.5.0")
        cloud.release["channel"] = "beta"
        svc = self.env.service()
        self.assertFalse(svc.check()["available"])
        svc.set_config(channel="beta")
        self.assertTrue(svc.check()["available"])
        self.assertEqual(read_json(self.env.paths.config_file)["channel"], "beta")

    def test_failed_health_check_rolls_back(self):
        self.env.online("0.5.0")
        self.env.core.bad_versions.add("0.5.0")
        svc = self.env.service()
        svc.start_install("online", background=False)
        lay = self.env.layout
        self.assertEqual(lay.current_version(), "0.4.0")
        self.assertFalse(lay.release_dir("0.5.0").exists())
        self.assertEqual(self.env.system.activated(), ["0.5.0", "0.4.0"])    # previous re-activated
        res = svc.state["last_result"]
        self.assertFalse(res["ok"])
        self.assertEqual(res["rolled_back_to"], "0.4.0")
        self.assertIn("health check failed", res["reason"])
        self.assertTrue(res["healthy_after_rollback"])
        rows = db_rows(self.env.paths)
        self.assertNotIn("written-by-0.5.0", rows)                          # DB restored
        self.assertEqual(rows[0], "original")
        self.assertEqual(read_json(self.env.paths.status_file)["phase"], "failed")
        self.assertEqual(self.env.leftovers(), [])
        self.assertEqual(self.env.system.updater_restarts, 0)

    def test_service_down_after_switch_rolls_back(self):
        self.env.online("0.5.0")
        self.env.system.inactive.add("lyra-net.service")
        svc = self.env.service()
        svc.start_install("online", background=False)
        self.assertEqual(self.env.layout.current_version(), "0.4.0")
        self.assertIn("lyra-net.service is not active", svc.state["last_result"]["reason"])

    def test_screen_checked_only_with_panel(self):
        self.env.online("0.5.0")
        self.env.system.inactive.add("lyra-screen.service")
        svc = self.env.service()
        svc.start_install("online", background=False)
        self.assertEqual(self.env.layout.current_version(), "0.5.0")   # no panel: screen not required
        env2 = Env(self.base / "two")
        env2.online("0.5.0")
        env2.system.inactive.add("lyra-screen.service")
        env2.paths.panel_device.parent.mkdir(parents=True)
        env2.paths.panel_device.write_text("")
        svc2 = env2.service()
        svc2.start_install("online", background=False)
        self.assertEqual(env2.layout.current_version(), "0.4.0")
        self.assertIn("lyra-screen", svc2.state["last_result"]["reason"])

    def test_activate_failure_rolls_back(self):
        self.env.online("0.5.0")
        self.env.system.activate_fail.add("0.5.0")
        svc = self.env.service()
        svc.start_install("online", background=False)
        self.assertEqual(self.env.layout.current_version(), "0.4.0")
        self.assertEqual(self.env.system.activated(), ["0.5.0", "0.4.0"])
        self.assertEqual(db_rows(self.env.paths), ["original", "written-by-0.4.0"])

    def test_self_update_verified(self):
        self.env.online("0.5.0")
        self.env.system.self_test_fail.add("0.5.0")
        svc = self.env.service()
        svc.start_install("online", background=False)
        self.assertEqual(self.env.layout.current_version(), "0.4.0")
        self.assertIn("self-test", svc.state["last_result"]["reason"])
        self.assertEqual(self.env.system.updater_restarts, 0)

    def test_required_packages_offline_fails_before_switch(self):
        self.env.online("0.5.0", required_packages=["python3-newthing"])
        self.env.system.missing.add("python3-newthing")
        self.env.system.apt_online = False
        svc = self.env.service()
        svc.start_install("online", background=False)
        self.assertEqual(self.env.layout.current_version(), "0.4.0")
        self.assertEqual(self.env.system.activated(), [])
        self.assertFalse(svc.state["last_result"]["changed"])
        self.assertFalse(self.env.layout.release_dir("0.5.0").exists())

    def test_required_packages_installed_when_missing(self):
        self.env.online("0.5.0", required_packages=["python3-newthing", "python3-have"])
        self.env.system.missing.add("python3-newthing")
        svc = self.env.service()
        svc.start_install("online", background=False)
        self.assertIn(("apt", ("python3-newthing",)), self.env.system.calls)
        self.assertEqual(self.env.layout.current_version(), "0.5.0")

    def test_migration_files_backed_up_and_restored(self):
        touched = self.env.paths.lyra_root / "playlists" / "p.json"
        touched.parent.mkdir(parents=True)
        touched.write_text("old")
        self.env.online("0.5.0", migrations=[{"id": "m1", "touches": ["playlists/p.json", "new/file"]}])
        self.env.core.bad_versions.add("0.5.0")
        orig_restart = self.env.system.restart

        def restart(units):
            if self.env.layout.current_version() == "0.5.0":
                touched.write_text("migrated")
                (self.env.paths.lyra_root / "new").mkdir(exist_ok=True)
                (self.env.paths.lyra_root / "new" / "file").write_text("x")
            orig_restart(units)
        self.env.system.restart = restart
        svc = self.env.service()
        svc.start_install("online", background=False)
        self.assertEqual(touched.read_text(), "old")
        self.assertFalse((self.env.paths.lyra_root / "new" / "file").exists())

    def test_requires_reboot_only_with_consent(self):
        self.env.online("0.5.0", requires_reboot=True)
        svc = self.env.service()
        svc.start_install("online", background=False)
        self.assertEqual(self.env.system.reboots, 0)
        self.assertEqual(svc.state["pending_reboot"], "0.5.0")
        self.assertTrue(read_json(self.env.paths.status_file)["requires_reboot"])
        env2 = Env(self.base / "two")
        env2.online("0.5.0", requires_reboot=True)
        svc2 = env2.service()
        svc2.start_install("online", reboot=True, background=False)
        self.assertEqual(env2.system.reboots, 1)

    def test_quiet_window_reboot_only_with_auto(self):
        self.env.online("0.5.0", requires_reboot=True)
        svc = self.env.service()
        svc.start_install("online", background=False)
        import time as _t
        lt = _t.localtime(self.env.clock.t)
        self.env.clock.t += ((3 - lt.tm_hour) % 24) * 3600 - lt.tm_min * 60 + 600   # 03:10 local
        self.assertTrue(in_quiet_window(self.env.clock.t))
        svc.tick()
        self.assertEqual(self.env.system.reboots, 0)                     # auto off: never
        svc.set_config(auto=True)
        self.env.core.playing = True
        svc.tick()
        self.assertEqual(self.env.system.reboots, 0)                     # music plays: not now
        self.env.core.playing = False
        svc.tick()
        self.assertEqual(self.env.system.reboots, 1)
        svc.tick()
        self.assertEqual(self.env.system.reboots, 1)

    def test_os_reboot_required_surfaced(self):
        svc = self.env.service()
        self.assertFalse(svc.full_status()["os_reboot_required"])
        self.env.paths.reboot_required.write_text("*** System restart required ***\n")
        Path(str(self.env.paths.reboot_required) + ".pkgs").write_text("libc6\nlibssl3\n")
        st = svc.full_status()
        self.assertTrue(st["os_reboot_required"])
        self.assertEqual(st["os_reboot_packages"], ["libc6", "libssl3"])
        svc.tick()
        self.assertTrue(read_json(self.env.paths.status_file)["os_reboot_required"])

    def test_busy_refused(self):
        self.env.online("0.5.0")
        svc = self.env.service()
        svc.state["job"] = {"kind": "install", "phase": "download"}
        with self.assertRaises(UpdateError) as cm:
            svc.start_install("online", background=False)
        self.assertEqual(cm.exception.code, "busy")


class IdleTests(ServiceTestBase):
    def test_waits_while_music_plays(self):
        self.env.online("0.5.0")
        self.env.core.playing = True

        def stop_after(clock):
            if clock.sleeps >= 4:
                self.env.core.playing = False
        self.env.clock.on_sleep = stop_after
        svc = self.env.service()
        seen = []
        svc.fault = lambda point: seen.append((point, self.env.core.playing))
        svc.start_install("online", background=False)
        self.assertEqual(self.env.layout.current_version(), "0.5.0")
        self.assertEqual(self.env.system.playing_at_activate, [False])
        self.assertIn(("wait_idle", True), seen)
        self.assertGreaterEqual(self.env.clock.sleeps, 4)

    def test_now_skips_waiting(self):
        self.env.online("0.5.0")
        self.env.core.playing = True
        svc = self.env.service()
        svc.start_install("online", now=True, background=False)
        self.assertEqual(self.env.system.playing_at_activate, [True])
        self.assertEqual(self.env.layout.current_version(), "0.5.0")

    def test_auto_check_installs_only_when_auto(self):
        self.env.online("0.5.0")
        svc = self.env.service()
        self.assertEqual(svc.auto_check(), {"auto": False, "started": False})
        svc.set_config(auto=True)
        svc._spawn = lambda job, bg: svc._run_job(job)      # run inline
        r = svc.auto_check()
        self.assertTrue(r["started"])
        self.assertEqual(self.env.layout.current_version(), "0.5.0")


class PowerLossTests(ServiceTestBase):
    POINTS = ("download", "verify", "unpacked", "packages", "backup", "activate", "activated", "switch",
              "switched", "restart", "health", "self_test", "commit", "committed")

    def run_cut(self, point, unhealthy=False):
        env = Env(self.base / point / ("bad" if unhealthy else "ok"))
        env.online("0.5.0")
        if unhealthy:
            env.core.bad_versions.add("0.5.0")

        def fault(p):
            if p == point:
                raise PowerLoss(p)
        svc = env.service(fault=fault)
        with self.assertRaises(PowerLoss):
            svc.start_install("online", background=False)
        # "reboot": a fresh process (the updater of whatever is current now) recovers
        running = env.layout.current_version()
        env.service(running=running).recover_on_start()
        return env

    def test_power_loss_at_every_phase(self):
        for point in self.POINTS:
            with self.subTest(point=point):
                env = self.run_cut(point)
                cur, res = self.assertConsistent(env)
                if point in ("download", "verify", "unpacked", "packages", "backup"):
                    self.assertEqual(cur, "0.4.0")
                    self.assertFalse(res["ok"])
                    self.assertIn("interrupted", res["reason"])
                    self.assertFalse(env.layout.release_dir("0.5.0").exists())
                    self.assertEqual(env.system.activated(), [])
                    self.assertEqual(db_rows(env.paths), ["original"])
                elif point in ("activate", "activated", "switch"):
                    self.assertEqual(cur, "0.4.0")              # not switched yet: roll back
                    self.assertEqual(res["rolled_back_to"], "0.4.0")
                    self.assertEqual(env.system.activated()[-1], "0.4.0")
                    self.assertNotIn("written-by-0.5.0", db_rows(env.paths))
                else:
                    self.assertEqual(cur, "0.5.0")              # switched + healthy: committed
                    self.assertTrue(res["ok"])
                    self.assertEqual(env.layout.previous_version(), "0.4.0")

    def test_power_loss_after_switch_unhealthy_rolls_back(self):
        for point in ("switched", "restart", "health"):
            with self.subTest(point=point):
                env = self.run_cut(point, unhealthy=True)
                cur, res = self.assertConsistent(env)
                self.assertEqual(cur, "0.4.0")
                self.assertFalse(res["ok"])
                self.assertNotIn("written-by-0.5.0", db_rows(env.paths))
                self.assertFalse(env.layout.release_dir("0.5.0").exists())

    def test_power_loss_during_rollback(self):
        env = Env(self.base / "rb")
        env.online("0.5.0")
        env.core.bad_versions.add("0.5.0")

        def fault(p):
            if p == "rollback":
                raise PowerLoss(p)
        with self.assertRaises(PowerLoss):
            env.service(fault=fault).start_install("online", background=False)
        env.service(running=env.layout.current_version()).recover_on_start()
        cur, res = self.assertConsistent(env)
        self.assertEqual(cur, "0.4.0")
        self.assertIn("health check failed", res["reason"])
        self.assertNotIn("written-by-0.5.0", db_rows(env.paths))

    def test_recover_with_no_job_cleans_strays(self):
        svc = self.env.service()
        (self.env.layout.releases / "0.9.0.partial").mkdir()
        (self.env.paths.downloads / "lyra-0.9.0.tar.gz.part").write_bytes(b"x")
        svc.recover_on_start()
        self.assertEqual(self.env.leftovers(), [])


class RollbackAndRecoverTests(ServiceTestBase):
    def installed(self, **kw):
        self.env.online("0.5.0", **kw)
        svc = self.env.service()
        svc.start_install("online", background=False)
        self.assertEqual(self.env.layout.current_version(), "0.5.0")
        return svc

    def test_manual_rollback(self):
        svc = self.installed()
        svc.start_rollback(background=False)
        lay = self.env.layout
        self.assertEqual((lay.current_version(), lay.previous_version()), ("0.4.0", "0.5.0"))
        self.assertTrue(svc.state["last_result"]["ok"])
        self.assertEqual(svc.state["last_result"]["action"], "rollback")
        # and forward again
        svc.start_rollback(background=False)
        self.assertEqual(lay.current_version(), "0.5.0")

    def test_manual_rollback_restores_snapshot_only_after_migrations(self):
        svc = self.installed(migrations=[{"id": "schema2", "touches": []}])
        self.assertIn("written-by-0.5.0", db_rows(self.env.paths))
        svc.start_rollback(background=False)
        rows = db_rows(self.env.paths)
        self.assertNotIn("written-by-0.5.0", rows)       # pre-update snapshot came back
        env2 = Env(self.base / "nomig")
        env2.online("0.5.0")
        s2 = env2.service()
        s2.start_install("online", background=False)
        s2.start_rollback(background=False)
        self.assertIn("written-by-0.5.0", db_rows(env2.paths))   # no migration: user data kept

    def test_failed_manual_rollback_reverts(self):
        svc = self.installed()
        self.env.core.bad_versions.add("0.4.0")
        svc.start_rollback(background=False)
        lay = self.env.layout
        self.assertEqual((lay.current_version(), lay.previous_version()), ("0.5.0", "0.4.0"))
        self.assertFalse(svc.state["last_result"]["ok"])
        self.assertEqual(svc.state["last_result"]["rolled_back_to"], "0.5.0")

    def test_rollback_without_previous(self):
        svc = self.env.service()
        with self.assertRaises(UpdateError) as cm:
            svc.start_rollback(background=False)
        self.assertEqual(cm.exception.code, "not_found")

    def test_recover_unit_rolls_back_release_on_probation(self):
        from lyra.update.recover import recover
        self.installed()
        svc = self.env.service(running="0.4.0")   # recovery runs the previous release's code
        self.assertTrue(recover(svc))
        lay = self.env.layout
        self.assertEqual(lay.current_version(), "0.4.0")
        self.assertFalse(lay.release_dir("0.5.0").exists())
        self.assertFalse(svc.state["last_result"]["ok"])
        self.assertIn("failed to run", svc.state["last_result"]["reason"])
        self.assertFalse(recover(self.env.service()))      # nothing left to do

    def test_recover_does_nothing_after_probation(self):
        from lyra.update.recover import recover
        svc = self.installed()
        new = self.env.service(running="0.5.0")
        self.env.clock.t += 1000
        new.tick()
        self.assertIsNone(new.state["probation"])
        self.assertFalse(recover(self.env.service()))
        self.assertEqual(self.env.layout.current_version(), "0.5.0")

    def test_key_rotation_applied_after_install(self):
        new = K.generate_private_key()
        rot = rotation_block(self.env.keys.priv, K.public_pem(new.public_key()))
        self.installed(key_rotation=rot)
        rotated = list(self.env.paths.keys_dir.glob("rotated-*.pub"))
        self.assertEqual(len(rotated), 1)
        self.assertEqual(K.fingerprint(K.parse_public_pem(rotated[0].read_bytes())), K.fingerprint(new.public_key()))

    def test_key_rotation_not_applied_when_rolled_back(self):
        new = K.generate_private_key()
        rot = rotation_block(self.env.keys.priv, K.public_pem(new.public_key()))
        self.env.online("0.5.0", key_rotation=rot)
        self.env.core.bad_versions.add("0.5.0")
        self.env.service().start_install("online", background=False)
        self.assertEqual(list(self.env.paths.keys_dir.glob("rotated-*.pub")), [])


class OfferedBundleTests(ServiceTestBase):
    def drop(self, bundle):
        inc = self.env.paths.incoming
        inc.mkdir(parents=True, exist_ok=True)
        p = inc / "lyra-upload-1.tar.gz"
        shutil.copyfile(bundle, p)
        return p

    def test_upload_offer_then_install(self):
        p = self.drop(self.env.bundle("0.5.0", changelog="hello"))
        svc = self.env.service()
        r = svc.uploaded(str(p))
        self.assertEqual((r["verified"], r["version"], r["changelog"], r["downgrade"]), (True, "0.5.0", "hello", False))
        self.assertFalse(p.exists())                                # moved into the updater's directory
        self.assertEqual(svc.full_status()["offered"]["version"], "0.5.0")
        self.assertNotIn("path", svc.full_status()["offered"])
        svc.start_install("file", background=False)
        self.assertEqual(self.env.layout.current_version(), "0.5.0")
        self.assertIsNone(svc.state["offered"])
        self.assertEqual(list(self.env.paths.offered.iterdir()), [])

    def test_bad_upload_rejected_and_removed(self):
        other = Env(self.base / "other")
        p = self.drop(other.bundle("0.5.0"))
        svc = self.env.service()
        with self.assertRaises(UpdateError) as cm:
            svc.uploaded(str(p))
        self.assertEqual(cm.exception.code, "verify_failed")
        self.assertFalse(p.exists())
        self.assertIsNone(svc.state.get("offered"))
        self.assertEqual(list(self.env.paths.offered.iterdir()), [])

    def test_paths_outside_incoming_refused(self):
        b = self.env.bundle("0.5.0")
        svc = self.env.service()
        with self.assertRaises(UpdateError) as cm:
            svc.uploaded(str(b))
        self.assertEqual(cm.exception.code, "forbidden")
        self.assertEqual(svc.uploaded(str(b), "cli", privileged=True)["version"], "0.5.0")
        self.assertTrue(b.exists())                                 # root's own file is not deleted

    def test_usb_stick_offers_newest(self):
        from lyra.update.usb import find_bundles, offer_from
        stick = self.env.paths.usb_root / "sda1"
        (stick / "lyra").mkdir(parents=True)
        shutil.copyfile(self.env.bundle("0.5.0"), stick / "lyra-0.5.0.tar.gz")
        shutil.copyfile(self.env.bundle("0.6.0"), stick / "lyra" / "lyra-0.6.0.tar.gz")
        (stick / "lyra-9.9.9.tar.gz.txt").write_text("no")
        self.assertEqual([v for v, _ in find_bundles(stick)], ["0.6.0", "0.5.0"])
        svc = self.env.service()

        class Client:
            def call(self, op, timeout=None, **args):
                self.args = (op, args)
                return svc.uploaded(args["path"], args["origin"], privileged=True)
        c = Client()
        r = offer_from(stick, c, "0.4.0")
        self.assertEqual(r["version"], "0.6.0")
        self.assertEqual(c.args[1]["origin"], "usb")
        self.assertTrue((stick / "lyra" / "lyra-0.6.0.tar.gz").exists())   # stick untouched
        self.assertEqual(self.env.layout.current_version(), "0.4.0")          # never auto-installed

    def test_downgrade_offer_needs_confirmation(self):
        p = self.drop(self.env.bundle("0.3.9", min_compatible_version="0.3.0"))
        svc = self.env.service()
        self.assertTrue(svc.uploaded(str(p))["downgrade"])
        with self.assertRaises(UpdateError) as cm:
            svc.start_install("file", background=False)
        self.assertEqual(cm.exception.code, "downgrade")
        svc.start_install("file", downgrade=True, background=False)
        self.assertEqual(self.env.layout.current_version(), "0.3.9")


class SocketTests(ServiceTestBase):
    def test_dispatch_ops(self):
        svc = self.env.service()
        h = make_handler(svc)
        r = dispatch(h, b'{"op":"status","args":{}}', False)
        self.assertTrue(r["ok"])
        self.assertEqual(r["result"]["current"], "0.4.0")
        r = dispatch(h, b'{"op":"set_config","args":{"auto":true}}', False)
        self.assertEqual(r["result"], {"channel": "stable", "auto": True})
        self.assertEqual(dispatch(h, b'{"op":"set_config","args":{"channel":"x"}}', False)["error"]["code"],
                         "validation_failed")
        self.assertEqual(dispatch(h, b'{"op":"nope"}', False)["error"]["code"], "bad_request")
        self.assertEqual(dispatch(h, b'{"op":"install","args":{"evil":1}}', False)["error"]["code"],
                         "validation_failed")
        self.assertEqual(dispatch(h, b'{"op":"uploaded","args":{"path":"/x","origin":"usb"}}', False)["error"]["code"],
                         "forbidden")
        self.assertEqual(dispatch(h, b'not json', False)["error"]["code"], "bad_request")
        self.assertEqual(dispatch(h, b'{"op":"rollback"}', False)["error"]["code"], "not_found")

    @unittest.skipUnless(hasattr(socket, "AF_UNIX") and os.name == "posix", "unix sockets (Linux)")
    def test_unix_socket_roundtrip_and_peer_check(self):
        svc = self.env.service()
        path = str(self.base / "c.sock")
        srv = ControlServer(path, make_handler(svc), allowed_uids={os.getuid()}, group=None).start()
        try:
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o660)
            st = UpdateClient(path).call("status")
            self.assertEqual(st["current"], "0.4.0")
            srv.allowed_uids = {os.getuid() + 12345}
            with self.assertRaises(UpdateClientError) as cm:
                UpdateClient(path).call("status")
            self.assertEqual(cm.exception.code, "forbidden")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_client_unavailable(self):
        with self.assertRaises(UpdateClientError) as cm:
            UpdateClient(str(self.base / "missing.sock"), timeout=1).call("status")
        self.assertEqual(cm.exception.code, "unavailable")


class CloudClientTests(unittest.TestCase):
    def test_bundle_url_must_stay_on_the_api(self):
        from lyra.sync.client import CloudClient
        from lyra.update.cloud import UpdateCloud, validate_release
        c = UpdateCloud(CloudClient("https://music.example/api/v1", "tok"))
        rel = validate_release({"version": "0.5.0", "channel": "stable", "sha256": "A" * 64, "size_bytes": 10,
                                "url": "/api/v1/device/updates/0.5.0/bundle"})
        self.assertEqual(rel["sha256"], "a" * 64)
        self.assertEqual(c.bundle_path(rel), "/device/updates/0.5.0/bundle")
        for url in ("https://evil.example/x", "/api/v1/device/updates/0.6.0/bundle", "//evil/api/v1/x",
                    "/api/v1/device/updates/0.5.0/bundle?x=1"):
            with self.subTest(url=url), self.assertRaises(UpdateError):
                c.bundle_path({**rel, "url": url})
        for bad in ({"version": "x"}, {**rel, "sha256": "zz"}, {**rel, "size_bytes": -1}, {**rel, "channel": "dev"}):
            with self.assertRaises(UpdateError):
                validate_release(bad)


class SelfTestCommandTests(unittest.TestCase):
    @NEED_CRYPTO
    def test_self_test_subprocess(self):
        import subprocess
        import sys
        from tests.test_update_support import Keys
        base = Path(tempfile.mkdtemp())
        try:
            keys = Keys(base)
            pi = str(Path(__file__).resolve().parents[1])
            env = {**os.environ, "PYTHONPATH": pi}
            p = subprocess.run([sys.executable, "-m", "lyra.update", "--self-test", "--keys", str(keys.dir)],
                               capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertTrue(json.loads(p.stdout)["ok"])
            p = subprocess.run([sys.executable, "-m", "lyra.update", "--self-test", "--keys", str(base / "none")],
                               capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(p.returncode, 1)
            self.assertIn("no trusted release keys", p.stdout)
            p = subprocess.run([sys.executable, "-m", "lyra.update", "--self-test", "--keys", str(keys.dir),
                                "--expect-version", "9.9.9"], capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(p.returncode, 1)
        finally:
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
