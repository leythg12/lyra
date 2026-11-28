"""Developer side: keygen.sh + release.sh in a throw-away git repository, then the produced bundle
is verified with the device-side code (the full sign -> verify roundtrip). Linux/WSL only (bash,
git, openssl, python3 with cryptography). Static checks of the updater's OS files run anywhere."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.test_os_files import find_bash, parse_unit, values
from tests.test_update_support import HAVE_CRYPTO

REPO = Path(__file__).resolve().parents[2]
UNITS = REPO / "pi" / "os" / "systemd"
TOOLS_OK = (sys.platform.startswith("linux") and HAVE_CRYPTO
            and all(shutil.which(t) for t in ("bash", "git", "openssl", "tar", "sha256sum")))


@unittest.skipUnless(TOOLS_OK, "release.sh needs Linux bash, git, openssl and python3 cryptography "
                     "(run the suite under WSL/Linux)")
class ReleaseScriptTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="lyra-release-test-"))
        self.repo = self.base / "repo"
        ign = shutil.ignore_patterns("__pycache__", "*.pyc")
        for rel in ("pi/lyra", "pi/os", "pi/scripts", "deployment/installation", "deployment/release"):
            shutil.copytree(REPO / rel, self.repo / rel, ignore=ign)
        for rel in ("deployment/release.sh", "deployment/keygen.sh", "tools/lint_no_emoji.py"):
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / rel, self.repo / rel)
        for p in (self.repo / "pi" / "os" / "update" / "keys").glob("*.pub"):
            p.unlink()   # the test generates its own key
        self.key = self.base / "home" / ".lyra" / "keys" / "lyra-release.key"
        self.env = {**os.environ, "LYRA_SIGNING_KEY": str(self.key), "HOME": str(self.base / "home"),
                    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        self.env.pop("LYRA_RELEASE_TOKEN", None)

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def sh(self, *args, check=True):
        p = subprocess.run(list(args), cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=300)
        if check and p.returncode != 0:
            self.fail(f"{args} failed ({p.returncode}):\n{p.stdout}\n{p.stderr}")
        return p

    def version(self):
        from lyra.update.util import read_source_version
        return read_source_version(self.repo / "pi" / "lyra")

    def test_keygen_release_verify_roundtrip(self):
        self.sh("bash", "deployment/keygen.sh")
        self.assertTrue(self.key.is_file())
        self.assertEqual(self.key.stat().st_mode & 0o777, 0o600)
        pub = self.repo / "pi" / "os" / "update" / "keys" / "lyra-release.pub"
        self.assertIn("BEGIN PUBLIC KEY", pub.read_text())
        self.assertNotEqual(self.sh("bash", "deployment/keygen.sh", check=False).returncode, 0)  # no overwrite

        self.sh("git", "init", "-q")
        self.sh("git", "add", "-A")
        self.sh("git", "commit", "-q", "-m", "release test")
        v = self.version()
        # wrong version: refused with bump instructions
        p = self.sh("bash", "deployment/release.sh", "9.9.9", "--no-upload", "--skip-tests", check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("To bump", p.stderr)
        # dirty tree: refused
        (self.repo / "pi" / "lyra" / "__init__.py").write_text("# dirty\n")
        p = self.sh("bash", "deployment/release.sh", v, "--no-upload", "--skip-tests", check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("uncommitted", p.stderr)
        self.sh("git", "checkout", "--", "pi/lyra/__init__.py")
        # an untracked file never ships
        (self.repo / "pi" / "lyra" / "untracked_secret.py").write_text("x = 1\n")
        out = self.sh("bash", "deployment/release.sh", v, "--no-upload", "--skip-tests", "--channel", "beta").stdout
        self.assertIn("git push origin v" + v, out)
        bundle = self.repo / "dist" / "releases" / f"lyra-{v}.tar.gz"
        self.assertTrue(bundle.is_file())
        sha = (bundle.parent / (bundle.name + ".sha256")).read_text().split()[0]

        from lyra.update.bundle import verify_bundle
        from lyra.update.keys import TrustedKeys
        from lyra.update.util import sha256_file
        self.assertEqual(sha, sha256_file(bundle))
        vb = verify_bundle(bundle, TrustedKeys.load(pub.parent), None, extract_to=self.base / "x")
        self.assertEqual(vb.version, v)
        self.assertEqual(vb.manifest["channel"], "beta")
        self.assertEqual(vb.manifest["git_commit"], self.sh("git", "rev-parse", "HEAD").stdout.strip())
        self.assertIn("python3-cryptography", vb.manifest["required_packages"])
        self.assertNotIn("payload/lyra/untracked_secret.py", vb.manifest["files"])
        self.assertTrue((self.base / "x" / "installation" / "install.sh").is_file())
        self.assertTrue((self.base / "x" / "os" / "update" / "keys" / "lyra-release.pub").is_file())
        self.assertTrue(os.stat(self.base / "x" / "installation" / "install.sh").st_mode & 0o100)
        self.assertIn("v" + v, self.sh("git", "tag", "-l").stdout.split())
        # the tag exists now: a second run is refused
        p = self.sh("bash", "deployment/release.sh", v, "--no-upload", "--skip-tests", check=False)
        self.assertNotEqual(p.returncode, 0)

    def test_upload_needs_token(self):
        self.sh("bash", "deployment/keygen.sh")
        self.sh("git", "init", "-q")
        self.sh("git", "add", "-A")
        self.sh("git", "commit", "-q", "-m", "t")
        p = self.sh("bash", "deployment/release.sh", self.version(), "--skip-tests", check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("LYRA_RELEASE_TOKEN", p.stderr)


class UpdaterOsFilesTests(unittest.TestCase):
    def test_units(self):
        u = parse_unit(UNITS / "lyra-update.service")
        svc = dict(u["Service"])
        self.assertEqual(svc["ExecStart"], "/usr/bin/python3 -m lyra.update")
        self.assertIn("PYTHONPATH=/opt/lyra/current", values(u, "Service", "Environment"))
        self.assertEqual(svc["RuntimeDirectory"], "lyra-update")
        self.assertEqual(svc["StateDirectory"], "lyra-update")
        self.assertIn("lyra-update-rollback.service", values(u, "Unit", "OnFailure"))
        r = parse_unit(UNITS / "lyra-update-rollback.service")
        self.assertIn("PYTHONPATH=/opt/lyra/previous", values(r, "Service", "Environment"))
        self.assertEqual(values(r, "Service", "ExecStart"), ["/usr/bin/python3 -m lyra.update.recover"])
        self.assertEqual(values(r, "Install", "WantedBy"), [])          # only via OnFailure=
        t = parse_unit(UNITS / "lyra-update-check.timer")
        self.assertEqual(values(t, "Timer", "Persistent"), ["true"])
        self.assertTrue(values(t, "Timer", "RandomizedDelaySec"))
        usb = parse_unit(UNITS / "lyra-update-usb@.service")
        self.assertEqual(values(usb, "Service", "ExecStart"), ["/usr/bin/python3 -m lyra.update.usb %i"])
        rules = (REPO / "pi" / "os" / "update" / "90-lyra-update-usb.rules").read_text()
        self.assertIn('SYSTEMD_WANTS}+="lyra-update-usb@%k.service"', rules)

    def test_unattended_upgrades_security_only(self):
        conf = (REPO / "pi" / "os" / "update" / "apt" / "52lyra-unattended-upgrades").read_text()
        self.assertIn("#clear Unattended-Upgrade::Origins-Pattern;", conf)
        self.assertIn('label=Debian-Security', conf)
        self.assertIn('Unattended-Upgrade::Automatic-Reboot "false";', conf)
        timer = parse_unit(REPO / "pi" / "os" / "update" / "systemd" / "apt-daily-upgrade.timer.d" / "lyra.conf")
        self.assertEqual(values(timer, "Timer", "OnCalendar"), ["", "*-*-* 04:00:00"])

    def test_no_private_keys_in_repo(self):
        for p in (REPO / "pi" / "os" / "update" / "keys").glob("*"):
            self.assertNotIn("PRIVATE KEY", p.read_text(errors="replace"), p)

    def test_scripts_bash_syntax(self):
        bash = find_bash()
        if not bash:
            self.skipTest("bash not found")
        for s in ("deployment/release.sh", "deployment/keygen.sh"):
            p = subprocess.run([bash, "-n", str(REPO / s)], capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, f"{s}: {p.stderr}")
            self.assertNotIn(b"\r\n", (REPO / s).read_bytes(), s)
