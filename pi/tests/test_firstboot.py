"""lyra.device.firstboot: idempotent first boot (dirs, identity, DB, defaults, marker)."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from lyra.config import DEFAULT_SETTINGS, Config, Paths
from lyra.db import Database
from lyra.device import firstboot
from lyra.device.identity import DEVICE_ID_RE


class FirstBootTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.paths = Paths(Path(self._tmp.name) / "var-lib-lyra")
        self.config = Config(paths=self.paths)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_first_run_creates_everything(self) -> None:
        s = firstboot.run_firstboot(self.paths, self.config)
        self.assertTrue(s["ok"])
        self.assertFalse(s["already_done"])
        self.assertTrue(s["identity_created"])
        self.assertRegex(s["device_id"], DEVICE_ID_RE)
        self.assertTrue(s["device_id"].startswith(s["short_id"]))
        for d in self.paths.all_dirs():
            self.assertTrue(d.is_dir(), d)
        self.assertTrue(self.paths.database.exists())
        self.assertTrue(firstboot.marker_path(self.paths).exists())
        self.assertEqual(firstboot.marker_path(self.paths), self.paths.device / "firstboot.done")
        self.assertEqual(sorted(s["settings_initialised"]), sorted(DEFAULT_SETTINGS))
        self.assertFalse(s["claimed"])
        # summary never leaks the secret
        secret = json.loads(self.paths.credentials_file.read_text(encoding="utf-8"))["device_secret"]
        self.assertNotIn(secret, json.dumps(s))

    def test_database_initialised(self) -> None:
        firstboot.run_firstboot(self.paths, self.config)
        db = Database.open(self.paths)
        try:
            tables = {r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"tracks", "playlists", "settings", "sync_state", "schema_version"} <= tables)
            self.assertEqual(db.one("SELECT version FROM schema_version")["version"], 1)
            self.assertIs(db.get_state("claimed"), False)
            self.assertEqual(db.all_settings(), DEFAULT_SETTINGS)
        finally:
            db.close()

    def test_idempotent_and_preserves_user_state(self) -> None:
        first = firstboot.run_firstboot(self.paths, self.config)
        db = Database.open(self.paths)
        db.set_setting("player.volume", 33)
        db.set_state("claimed", True)
        db.close()
        marker_before = firstboot.marker_path(self.paths).read_text(encoding="utf-8")

        second = firstboot.run_firstboot(self.paths, self.config)
        self.assertTrue(second["already_done"])
        self.assertFalse(second["identity_created"])
        self.assertEqual(second["device_id"], first["device_id"])
        self.assertEqual(second["settings_initialised"], [])
        self.assertFalse(second["claimed_initialised"])
        self.assertTrue(second["claimed"])
        db = Database.open(self.paths)
        try:
            self.assertEqual(db.get_setting("player.volume"), 33)
            self.assertEqual(db.one("SELECT COUNT(*) AS n FROM schema_version")["n"], 1)
        finally:
            db.close()
        self.assertEqual(firstboot.marker_path(self.paths).read_text(encoding="utf-8"), marker_before)

    def test_writes_identity_backup_without_secret(self) -> None:
        s = firstboot.run_firstboot(self.paths, self.config)
        data = json.loads((self.paths.backups / "identity.json").read_text(encoding="utf-8"))
        self.assertEqual(data["device_id"], s["device_id"])
        self.assertNotIn("device_secret", data)

    def test_recovers_identity_after_loss(self) -> None:
        s = firstboot.run_firstboot(self.paths, self.config)
        self.paths.identity_file.unlink()
        again = firstboot.run_firstboot(self.paths, self.config)
        self.assertEqual(again["device_id"], s["device_id"])

    def test_partial_previous_run_is_completed(self) -> None:
        # e.g. power cut after the identity was written but before the DB existed
        self.paths.ensure()
        from lyra.device.identity import load_or_create_identity
        ident = load_or_create_identity(self.paths)
        s = firstboot.run_firstboot(self.paths, self.config)
        self.assertEqual(s["device_id"], ident.device_id)
        self.assertFalse(s["identity_created"])
        self.assertTrue(self.paths.database.exists())

    def test_cli_main(self) -> None:
        env = {"LYRA_ROOT": str(self.paths.root), "LYRA_CONFIG": os.path.join(self._tmp.name, "none.conf")}
        with mock.patch.dict(os.environ, env):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = firstboot.main(["--json"])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertRegex(out["device_id"], DEVICE_ID_RE)
        self.assertEqual(out["cloud_url"], "https://music.leyth.dev")


if __name__ == "__main__":
    unittest.main()
