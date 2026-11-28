"""lyra-update bundles and release layout: signing, verification, safe extraction, version policy,
key rotation, atomic symlink switch, install-source."""
from __future__ import annotations

import json
import os
import shutil
import tarfile
import tempfile
import unittest
from pathlib import Path

from lyra.update.bundle import check_versions, validate_manifest, verify_bundle
from lyra.update.layout import Layout
from lyra.update.util import UpdateError, atomic_write_json, cmp_versions, parse_version, read_json

from tests.test_update_support import (NEED_CRYPTO, NEED_SYMLINKS, Keys, build, make_source_tree, read_members,
                                       write_members)


class Tmp(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="lyra-upd-"))

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)


class UtilTests(Tmp):
    def test_semver(self):
        self.assertEqual(parse_version("1.20.3"), (1, 20, 3))
        self.assertEqual(cmp_versions("0.10.0", "0.9.9"), 1)
        for bad in ("1.2", "01.2.3", "1.2.3-beta", "v1.2.3", "", None, "1.2.3.4"):
            with self.assertRaises(UpdateError, msg=bad):
                parse_version(bad)

    def test_atomic_json(self):
        p = self.base / "a" / "s.json"
        atomic_write_json(p, {"x": 1})
        atomic_write_json(p, {"x": 2})
        self.assertEqual(read_json(p), {"x": 2})
        self.assertEqual([x.name for x in p.parent.iterdir()], ["s.json"])


@NEED_CRYPTO
class BundleTests(Tmp):
    def setUp(self):
        super().setUp()
        self.keys = Keys(self.base)

    def bundle(self, version="0.5.0", **kw):
        return build(self.base, self.keys, version, **kw)

    def assertRejected(self, bundle, needle, current="0.4.0", **kw):
        with self.assertRaises(UpdateError) as cm:
            verify_bundle(bundle, self.keys.trusted(), current, **kw)
        self.assertIn(needle, str(cm.exception))
        return cm.exception

    def test_roundtrip_and_extract(self):
        b = self.bundle(changelog="Better", required_packages=["python3-cryptography"])
        vb = verify_bundle(b, self.keys.trusted(), "0.4.0")
        self.assertEqual(vb.version, "0.5.0")
        self.assertEqual(vb.manifest["changelog"], "Better")
        dest = self.base / "out"
        vb = verify_bundle(b, self.keys.trusted(), "0.4.0", extract_to=dest)
        self.assertEqual((dest / "lyra" / "config.py").read_text(), 'VERSION = "0.5.0"\n')
        self.assertTrue((dest / "installation" / "install.sh").is_file())
        self.assertEqual(json.loads((dest / "MANIFEST.json").read_bytes()), vb.manifest)
        if os.name == "posix":
            self.assertTrue(os.stat(dest / "scripts" / "lyra").st_mode & 0o100)
            self.assertFalse(os.stat(dest / "lyra" / "config.py").st_mode & 0o111)
        names = [m.name for m, _ in read_members(b)]
        self.assertEqual(names[:2], ["manifest.json", "manifest.sig"])

    def test_bad_signature_rejected(self):
        other = Keys(self.base / "other")
        b = build(self.base, other, "0.5.0")
        self.assertRejected(b, "signature")
        ms = read_members(self.bundle())
        ms[1] = (ms[1][0], b"AAAA\n")
        self.assertRejected(write_members(self.base / "short.tar.gz", ms), "signature")

    def test_modified_manifest_rejected(self):
        ms = read_members(self.bundle())
        m = json.loads(ms[0][1])
        m["requires_reboot"] = True
        ms[0] = (ms[0][0], json.dumps(m, indent=2, sort_keys=True).encode() + b"\n")
        self.assertRejected(write_members(self.base / "m.tar.gz", ms), "signature")

    def test_tampered_payload_rejected(self):
        ms = read_members(self.bundle())
        for i, (m, data) in enumerate(ms):
            if m.name == "payload/lyra/config.py":
                ms[i] = (m, data + b"# evil\n")
        self.assertRejected(write_members(self.base / "t.tar.gz", ms), "checksum mismatch")

    def test_extra_file_rejected(self):
        ms = read_members(self.bundle())
        ti = tarfile.TarInfo("payload/lyra/evil.py")
        ms.append((ti, b"import os\n"))
        self.assertRejected(write_members(self.base / "e.tar.gz", ms), "not listed in the manifest")

    def test_missing_file_rejected(self):
        ms = [x for x in read_members(self.bundle()) if x[0].name != "payload/scripts/lyra"]
        self.assertRejected(write_members(self.base / "mi.tar.gz", ms), "missing")

    def test_duplicate_file_rejected(self):
        ms = read_members(self.bundle())
        ms.append(next(x for x in ms if x[0].name == "payload/lyra/config.py"))
        self.assertRejected(write_members(self.base / "d.tar.gz", ms), "duplicate")

    def test_path_traversal_rejected(self):
        for name in ("payload/../../etc/passwd", "/etc/passwd", "payload/lyra/../../x", "payload\\..\\x",
                     "payload//lyra/x", "../manifest.json"):
            ms = read_members(self.bundle())
            ms.append((tarfile.TarInfo(name), b"x"))
            with self.subTest(name=name):
                self.assertRejected(write_members(self.base / "p.tar.gz", ms), "unsafe path")

    def test_symlink_hardlink_device_rejected(self):
        for kind, needle in ((tarfile.SYMTYPE, "symlink"), (tarfile.LNKTYPE, "hard link"),
                             (tarfile.CHRTYPE, "special"), (tarfile.FIFOTYPE, "special")):
            ms = read_members(self.bundle())
            ti = tarfile.TarInfo("payload/lyra/link")
            ti.type = kind
            ti.linkname = "/etc/shadow"
            ms.insert(3, (ti, b""))
            dest = self.base / f"x{kind!r}"
            with self.subTest(kind=kind):
                self.assertRejected(write_members(self.base / "s.tar.gz", ms), needle, extract_to=dest)
                self.assertFalse((dest / "lyra" / "link").exists())

    def test_manifest_must_come_first(self):
        ms = read_members(self.bundle())
        ms = ms[2:] + ms[:2]
        self.assertRejected(write_members(self.base / "o.tar.gz", ms), "must start with")

    def test_not_a_tarball(self):
        p = self.base / "junk.tar.gz"
        p.write_bytes(b"\x1f\x8b" + os.urandom(500))
        self.assertRejected(p, "corrupt bundle")

    def test_size_limit(self):
        b = self.bundle()
        self.assertRejected(b, "larger than", max_bundle_bytes=100)

    def test_no_trusted_keys(self):
        from lyra.update.keys import TrustedKeys
        with self.assertRaises(UpdateError):
            verify_bundle(self.bundle(), TrustedKeys([]), "0.4.0")

    def test_downgrade_refused_unless_explicit(self):
        b = self.bundle("0.4.0", name="same.tar.gz")
        e = self.assertRejected(b, "already installed")
        self.assertEqual(e.code, "downgrade")
        old = self.bundle("0.4.0", name="old.tar.gz")
        e = self.assertRejected(old, "older", current="0.6.0")
        self.assertEqual(e.code, "downgrade")
        vb = verify_bundle(old, self.keys.trusted(), "0.6.0", allow_downgrade=True)
        self.assertEqual(vb.version, "0.4.0")

    def test_min_compatible_enforced(self):
        b = self.bundle("0.7.0", min_compatible_version="0.5.0")
        e = self.assertRejected(b, "requires at least 0.5.0", current="0.4.0")
        self.assertEqual(e.code, "incompatible")
        self.assertEqual(verify_bundle(b, self.keys.trusted(), "0.5.2").version, "0.7.0")
        e = self.assertRejected(b, "requires at least", current="0.4.0", allow_downgrade=True)

    def test_source_version_must_match(self):
        from lyra.update.bundle import build_bundle
        src = make_source_tree(self.base / "mm", "0.5.0")
        with self.assertRaises(UpdateError):
            build_bundle(src, self.base / "x.tar.gz", version="0.6.0", sign=self.keys.priv.sign)

    def test_key_rotation_block(self):
        from lyra.update import keys as K
        from lyra.update.bundle import rotation_block
        new = K.generate_private_key()
        rot = rotation_block(self.keys.priv, K.public_pem(new.public_key()))
        vb = verify_bundle(self.bundle(key_rotation=rot), self.keys.trusted(), "0.4.0")
        self.assertEqual(vb.rotation_key, K.public_pem(new.public_key()))
        # signature_by_old made by another key: rejected
        bad = rotation_block(new, K.public_pem(new.public_key()))
        self.assertRejected(self.bundle("0.5.1", key_rotation=bad), "signature_by_old")
        # after the rotation is applied, bundles signed with the new key verify
        path = K.add_trusted_key(self.keys.dir, vb.rotation_key)
        self.assertTrue(path.name.startswith("rotated-"))
        self.assertIsNone(K.add_trusted_key(self.keys.dir, vb.rotation_key))   # idempotent
        b2 = build(self.base, self.keys, "0.6.0", sign=new.sign)
        self.assertEqual(verify_bundle(b2, self.keys.trusted(), "0.5.0").signer, K.fingerprint(new.public_key()))

    def test_manifest_validation(self):
        good = json.loads(read_members(self.bundle())[0][1])
        validate_manifest(good)
        for patch in ({"format": 2}, {"channel": "nightly"}, {"version": "1.0"}, {"requires_reboot": "yes"},
                      {"required_packages": ["rm -rf /"]}, {"files": {"payload/../x": "0" * 64}},
                      {"files": {"other/x": "0" * 64}}, {"migrations": [{"id": "a", "touches": ["../etc"]}]},
                      {"migrations": [{"id": "a", "touches": ["device/credentials.json"]}]}, {"unknown": 1},
                      {"min_compatible_version": "9.9.9"}):
            with self.subTest(patch=patch), self.assertRaises(UpdateError):
                validate_manifest({**good, **patch})
        with self.assertRaises(UpdateError):
            check_versions(good, "garbage")


@NEED_SYMLINKS
class LayoutTests(Tmp):
    def test_install_source_switch_and_prune(self):
        lay = Layout(self.base / "opt")
        for v in ("0.4.0", "0.4.1", "0.4.2"):
            lay.install_source(make_source_tree(self.base / f"s{v}", v))
        self.assertEqual(lay.current_version(), "0.4.2")
        self.assertEqual(lay.previous_version(), "0.4.1")
        self.assertEqual(lay.installed_versions(), ["0.4.1", "0.4.2"])   # last 2 kept
        rel = lay.release_dir("0.4.2")
        self.assertEqual(sorted(p.name for p in rel.iterdir()),
                         ["MANIFEST.json", "installation", "lyra", "os", "scripts"])
        self.assertEqual(json.loads((rel / "MANIFEST.json").read_text())["version"], "0.4.2")
        self.assertEqual(os.readlink(lay.current_link).replace("\\", "/"), "releases/0.4.2")
        self.assertFalse(any(p.name.startswith(".") for p in lay.root.iterdir()))
        # re-install of the current version swaps the tree in place
        lay.install_source(make_source_tree(self.base / "s042b", "0.4.2", {"pi/lyra/new.py": "x=1\n"}))
        self.assertTrue((lay.current_link / "lyra" / "new.py").is_file())
        self.assertEqual(lay.previous_version(), "0.4.1")

    def test_set_links_and_versions(self):
        lay = Layout(self.base / "opt")
        lay.install_source(make_source_tree(self.base / "a", "1.0.0"))
        lay.install_source(make_source_tree(self.base / "b", "1.1.0"))
        lay.set_links("1.0.0", "1.1.0")
        self.assertEqual((lay.current_version(), lay.previous_version()), ("1.0.0", "1.1.0"))
        lay.set_links("1.1.0", None)
        self.assertIsNone(lay.previous_version())
        with self.assertRaises(UpdateError):
            lay.set_links("2.0.0", None)
        (lay.releases / "1.2.0.partial").mkdir()
        lay.prune(protect=["1.2.0"])
        self.assertTrue((lay.releases / "1.2.0.partial").exists())
        self.assertEqual(lay.remove_partials(), ["1.2.0.partial"])

    def test_cli_install_source(self):
        from lyra.update.layout import main
        src = make_source_tree(self.base / "repo", "0.4.0")
        self.assertEqual(main(["install-source", "--src", str(src), "--root", str(self.base / "opt")]), 0)
        self.assertEqual(Layout(self.base / "opt").current_version(), "0.4.0")
        self.assertEqual(main(["install-source", "--src", str(self.base / "nope"), "--root", str(self.base / "o2")]), 1)

    def test_source_symlink_refused(self):
        src = make_source_tree(self.base / "repo", "0.4.0")
        try:
            os.symlink("/etc/passwd", src / "pi" / "lyra" / "evil")
        except OSError:
            self.skipTest("cannot create file symlinks")
        with self.assertRaises(UpdateError):
            Layout(self.base / "opt").install_source(src)


if __name__ == "__main__":
    unittest.main()
