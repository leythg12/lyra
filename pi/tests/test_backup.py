"""lyra.tools.backup (create/list/restore) and lyra.tools.diagnostics (offline checks)."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from lyra.config import Config, Paths
from lyra.db import Database
from lyra.device.firstboot import run_firstboot
from lyra.tools import backup, diagnostics


class _Device(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.paths = Paths(Path(self._tmp.name) / "lyra")
        self.config = Config(paths=self.paths)
        self.summary = run_firstboot(self.paths, self.config)
        self.env = {"LYRA_ROOT": str(self.paths.root), "LYRA_CONFIG": os.path.join(self._tmp.name, "none.conf")}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def set_volume(self, v: int) -> None:
        db = Database.open(self.paths)
        db.set_setting("player.volume", v)
        db.close()

    def volume(self) -> int:
        db = Database.open(self.paths)
        try:
            return db.get_setting("player.volume")
        finally:
            db.close()


class BackupTest(_Device):
    def test_create_and_list(self) -> None:
        target = backup.create_backup(self.paths)
        self.assertTrue(target.exists())
        self.assertRegex(target.name, r"^lyra-\d{8}\.db$")
        backup.verify_backup(target)
        self.assertEqual([b["file"] for b in backup.list_backups(self.paths)], [str(target)])
        self.assertTrue((self.paths.backups / "identity.json").exists())

    def test_restore_roundtrip(self) -> None:
        self.set_volume(11)
        snap = backup.create_backup(self.paths)
        self.set_volume(99)
        result = backup.restore_backup(self.paths, snap)
        self.assertEqual(self.volume(), 11)
        self.assertIsNotNone(result["previous"])
        prev = sqlite3.connect(result["previous"])
        try:
            v = prev.execute("SELECT value FROM settings WHERE key='player.volume'").fetchone()[0]
        finally:
            prev.close()
        self.assertEqual(json.loads(v), 99)  # pre-restore copy is complete (WAL folded in)

    def test_restore_keeps_identity(self) -> None:
        snap = backup.create_backup(self.paths)
        before = (self.paths.identity_file.read_text(encoding="utf-8"),
                  self.paths.credentials_file.read_text(encoding="utf-8"))
        backup.restore_backup(self.paths, snap)
        after = (self.paths.identity_file.read_text(encoding="utf-8"),
                 self.paths.credentials_file.read_text(encoding="utf-8"))
        self.assertEqual(before, after)

    def test_restore_rejects_garbage_and_foreign_db(self) -> None:
        bad = Path(self._tmp.name) / "bad.db"
        bad.write_bytes(b"this is not sqlite" * 100)
        with self.assertRaises(backup.RestoreError):
            backup.restore_backup(self.paths, bad)
        foreign = Path(self._tmp.name) / "foreign.db"
        c = sqlite3.connect(str(foreign))
        c.execute("CREATE TABLE x(a)")
        c.commit()
        c.close()
        with self.assertRaises(backup.RestoreError):
            backup.restore_backup(self.paths, foreign)
        with self.assertRaises(backup.RestoreError):
            backup.restore_backup(self.paths, Path(self._tmp.name) / "missing.db")
        self.assertEqual(self.volume(), 60)  # live DB untouched

    def test_retention(self) -> None:
        for day in range(1, 10):
            (self.paths.backups / f"lyra-202601{day:02d}.db").write_bytes(b"")
        backup.create_backup(self.paths, keep=7)
        self.assertEqual(len(list(self.paths.backups.glob("lyra-*.db"))), 7)

    def test_cli(self) -> None:
        with mock.patch.dict(os.environ, self.env):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(backup.main([]), 0)
            target = json.loads(out.getvalue())["backup"]
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(backup.main(["restore", target]), 0)
            self.assertEqual(json.loads(out.getvalue())["restored_from"], target)
            with redirect_stderr(io.StringIO()):
                self.assertEqual(backup.main(["restore", os.path.join(self._tmp.name, "nope.db")]), 1)

    def test_no_database_yet(self) -> None:
        empty = Paths(Path(self._tmp.name) / "empty")
        with self.assertRaises(FileNotFoundError):
            backup.create_backup(empty)


class DiagnosticsTest(_Device):
    def test_offline_report_shape(self) -> None:
        cfg = Config(paths=self.paths, mpd_port=1, local_api_port=1)
        r = diagnostics.run_diagnostics(cfg, offline=True, timeout=0.5)
        names = [c["name"] for c in r["checks"]]
        for n in ("identity", "mpd", "local_api", "bluetooth_adapter", "bluealsa", "disk_free",
                  "database", "memory", "cgroup_memory", "temperature", "throttling",
                  "default_route", "dns", "cloud"):
            self.assertIn(n, names)
        by = {c["name"]: c for c in r["checks"]}
        self.assertTrue(by["identity"]["ok"])
        self.assertTrue(by["database"]["ok"])
        self.assertFalse(by["mpd"]["ok"])  # nothing listens on port 1
        self.assertIsNone(by["cloud"]["ok"])
        self.assertFalse(r["ok"])
        self.assertNotIn(json.loads(self.paths.credentials_file.read_text())["device_secret"], json.dumps(r))
        json.dumps(r)  # serialisable

    def test_fixture_linux_checks(self) -> None:
        base = Path(self._tmp.name)
        proc, sysr = base / "proc", base / "sys"
        (proc / "self").mkdir(parents=True)
        (proc / "net").mkdir()
        (proc / "net" / "route").write_text(
            "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"
            "wlan0\t00000000\t0101A8C0\t0003\t0\t0\t600\t00000000\t0\t0\t0\n")
        (proc / "1234").mkdir()
        (proc / "1234" / "comm").write_text("bluealsad\n")
        (sysr / "class" / "bluetooth" / "hci0").mkdir(parents=True)
        (sysr / "fs" / "cgroup").mkdir(parents=True)
        (sysr / "fs" / "cgroup" / "cgroup.controllers").write_text("cpuset cpu io pids\n")
        self.assertEqual(diagnostics.check_default_route(proc), (True, "IPv4 default route via wlan0"))
        self.assertTrue(diagnostics.check_process({"bluealsa", "bluealsad"}, "bluealsa", proc)[0])
        self.assertTrue(diagnostics.check_bluetooth_adapter(sysr)[0])
        ok, detail = diagnostics.check_cgroup_memory(sysr)
        self.assertFalse(ok)
        self.assertIn("cgroup_enable=memory", detail)
        self.assertIsNone(diagnostics.parse_default_route("Iface\tDestination\n"))

    def test_corrupt_db_fails(self) -> None:
        p = Path(self._tmp.name) / "corrupt.db"
        p.write_bytes(b"\0" * 4096)
        r = diagnostics._check("database", lambda: diagnostics.check_db(p))
        self.assertIsNot(r["ok"], True)


if __name__ == "__main__":
    unittest.main()
