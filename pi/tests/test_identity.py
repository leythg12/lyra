"""LYRA Connect device identity (lyra.device.identity): format, CSPRNG, persistence, recovery."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from lyra.config import Paths
from lyra.device import identity as ident_mod
from lyra.device.identity import (DEVICE_ID_RE, load_identity, load_or_create_identity,
                                  new_device_id, new_device_secret)

PI_DIR = Path(__file__).resolve().parents[1]


class _TmpRoot(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.paths = Paths(Path(self._tmp.name) / "lyra")
        self.paths.ensure()

    def tearDown(self) -> None:
        self._tmp.cleanup()


class FormatTest(unittest.TestCase):
    def test_device_id_format(self) -> None:
        for _ in range(50):
            did = new_device_id()
            self.assertRegex(did, DEVICE_ID_RE)
            self.assertEqual(len(did), 5 + 36)
            self.assertEqual(did, did.upper())
            self.assertEqual(uuid.UUID(did[5:]).version, 4)

    def test_example_from_architecture_matches(self) -> None:
        self.assertRegex("LYRA-7F29A8D4-9C21-4B61-8E3A-1C2D3E4F5A6B", DEVICE_ID_RE)
        self.assertNotRegex("LYRA-7f29a8d4-9c21-4b61-8e3a-1c2d3e4f5a6b", DEVICE_ID_RE)
        self.assertNotRegex("LYRA-7F29A8D4-9C21-1B61-8E3A-1C2D3E4F5A6B", DEVICE_ID_RE)  # v1

    def test_short_id(self) -> None:
        i = ident_mod.Identity("LYRA-7F29A8D4-9C21-4B61-8E3A-1C2D3E4F5A6B", "x" * 43, "")
        self.assertEqual(i.short_id, "LYRA-7F29A8D4-9C21-4B61")
        self.assertEqual(i.token, "LYRA-7F29A8D4-9C21-4B61-8E3A-1C2D3E4F5A6B." + "x" * 43)

    def test_secret_is_32_bytes_base64url(self) -> None:
        import base64
        s = new_device_secret()
        self.assertRegex(s, r"^[A-Za-z0-9_-]{43}$")
        self.assertEqual(len(base64.urlsafe_b64decode(s + "=")), 32)


class RandomnessTest(_TmpRoot):
    def test_id_comes_from_secrets_csprng(self) -> None:
        fixed = bytes(range(16))
        with mock.patch.object(ident_mod.secrets, "token_bytes", return_value=fixed) as tb:
            did = new_device_id()
        tb.assert_called_once_with(16)
        expected = "LYRA-" + str(uuid.UUID(bytes=fixed, version=4)).upper()
        self.assertEqual(did, expected)

    def test_secret_comes_from_secrets_csprng(self) -> None:
        with mock.patch.object(ident_mod.secrets, "token_bytes", return_value=b"\x00" * 32) as tb:
            s = new_device_secret()
        tb.assert_called_once_with(32)
        self.assertEqual(s, "A" * 43)

    def test_unique_over_1000_generations(self) -> None:
        ids = {new_device_id() for _ in range(1000)}
        secrets_ = {new_device_secret() for _ in range(1000)}
        self.assertEqual(len(ids), 1000)
        self.assertEqual(len(secrets_), 1000)

    def test_never_uses_mac_address(self) -> None:
        boom = mock.Mock(side_effect=AssertionError("MAC address must never be used"))
        with mock.patch.object(uuid, "getnode", boom), mock.patch.object(uuid, "uuid1", boom), \
                mock.patch.object(uuid, "_unix_getnode", boom, create=True), \
                mock.patch.object(uuid, "_windll_getnode", boom, create=True):
            ident = load_or_create_identity(self.paths)
            new_device_id()
        self.assertRegex(ident.device_id, DEVICE_ID_RE)
        boom.assert_not_called()


class PersistenceTest(_TmpRoot):
    def test_created_once_and_stable(self) -> None:
        a = load_or_create_identity(self.paths)
        b = load_or_create_identity(self.paths)
        self.assertEqual(a, b)
        self.assertTrue(self.paths.identity_file.exists())
        self.assertTrue(self.paths.credentials_file.exists())
        # the secret is NOT stored in identity.json
        self.assertNotIn(a.device_secret, self.paths.identity_file.read_text(encoding="utf-8"))

    def test_never_regenerated(self) -> None:
        a = load_or_create_identity(self.paths)
        with mock.patch.object(ident_mod, "new_device_id", side_effect=AssertionError("regenerated")), \
                mock.patch.object(ident_mod, "new_device_secret", side_effect=AssertionError("regenerated")):
            for _ in range(5):
                self.assertEqual(load_or_create_identity(self.paths), a)

    def test_persists_across_reboot_new_process(self) -> None:
        a = load_or_create_identity(self.paths)
        code = ("import json; from pathlib import Path; from lyra.config import Paths; "
                "from lyra.device.identity import load_or_create_identity as f; "
                "i = f(Paths(Path(r'%s'))); print(json.dumps([i.device_id, i.device_secret]))" % self.paths.root)
        env = dict(os.environ, PYTHONPATH=str(PI_DIR))
        for _ in range(2):  # two "reboots"
            out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True,
                                 text=True, check=True, timeout=60).stdout
            self.assertEqual(json.loads(out), [a.device_id, a.device_secret])

    @unittest.skipIf(os.name == "nt", "POSIX file modes (0600) are not supported on Windows - verified on Linux/CI")
    def test_files_are_0600(self) -> None:
        load_or_create_identity(self.paths)
        for f in (self.paths.identity_file, self.paths.credentials_file):
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600, f)
        self.assertEqual(stat.S_IMODE(self.paths.device.stat().st_mode), 0o700)


class RecoveryTest(_TmpRoot):
    def test_restored_from_backup_when_identity_lost(self) -> None:
        a = load_or_create_identity(self.paths)
        self.paths.backups.mkdir(parents=True, exist_ok=True)
        (self.paths.backups / "identity.json").write_text(
            self.paths.identity_file.read_text(encoding="utf-8"), encoding="utf-8")
        self.paths.identity_file.unlink()
        b = load_or_create_identity(self.paths)
        self.assertEqual(b.device_id, a.device_id)
        self.assertEqual(b.device_secret, a.device_secret)  # secret file untouched

    def test_restored_from_backup_when_identity_corrupt(self) -> None:
        a = load_or_create_identity(self.paths)
        (self.paths.backups / "identity.json").write_text(
            json.dumps({"device_id": a.device_id, "created_at": a.created_at}), encoding="utf-8")
        self.paths.identity_file.write_text("{not json", encoding="utf-8")
        self.assertEqual(load_or_create_identity(self.paths).device_id, a.device_id)
        self.paths.identity_file.write_text("[1, 2]", encoding="utf-8")  # valid JSON, wrong shape
        self.assertEqual(load_or_create_identity(self.paths).device_id, a.device_id)

    def test_invalid_backup_is_ignored(self) -> None:
        (self.paths.backups / "identity.json").write_text(json.dumps({"device_id": "LYRA-nope"}), encoding="utf-8")
        i = load_or_create_identity(self.paths)
        self.assertRegex(i.device_id, DEVICE_ID_RE)
        self.assertNotEqual(i.device_id, "LYRA-nope")

    def test_lost_secret_keeps_id_and_mints_new_secret(self) -> None:
        a = load_or_create_identity(self.paths)
        self.paths.credentials_file.unlink()
        self.assertIsNone(load_identity(self.paths))
        b = load_or_create_identity(self.paths)
        self.assertEqual(b.device_id, a.device_id)       # same device in LYRA Web
        self.assertNotEqual(b.device_secret, a.device_secret)  # cloud answers 409 until re-added
        self.assertEqual(load_or_create_identity(self.paths), b)

    def test_truncated_secret_is_replaced(self) -> None:
        a = load_or_create_identity(self.paths)
        self.paths.credentials_file.write_text(json.dumps({"device_secret": "short"}), encoding="utf-8")
        b = load_or_create_identity(self.paths)
        self.assertEqual(b.device_id, a.device_id)
        self.assertGreaterEqual(len(b.device_secret), 43)

    def test_db_backup_copies_identity(self) -> None:
        from lyra import db
        a = load_or_create_identity(self.paths)
        db.open_db(self.paths).close()
        db.backup(self.paths)
        backup = json.loads((self.paths.backups / "identity.json").read_text(encoding="utf-8"))
        self.assertEqual(backup["device_id"], a.device_id)
        self.assertNotIn("device_secret", backup)


if __name__ == "__main__":
    unittest.main()
