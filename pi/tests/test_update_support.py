"""Shared fixtures for the lyra-update tests (no tests in this module): fake source trees, keys,
bundles, a fake host system / lyra-core / cloud, and a fake clock."""
from __future__ import annotations

import io
import os
import sqlite3
import tarfile
import tempfile
import unittest
from pathlib import Path
from typing import Any

from lyra.update import LYRA_SERVICES, UpdatePaths
from lyra.update.keys import crypto_available
from lyra.update.layout import Layout
from lyra.update.system import HealthChecker
from lyra.update.util import UpdateError, cmp_versions, sha256_file

HAVE_CRYPTO = crypto_available()
NEED_CRYPTO = unittest.skipUnless(HAVE_CRYPTO, "python cryptography not installed "
                                  "(pip install cryptography / apt install python3-cryptography)")


def symlinks_supported() -> bool:
    d = tempfile.mkdtemp()
    try:
        os.mkdir(os.path.join(d, "a"))
        os.symlink("a", os.path.join(d, "l"), target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        return False
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)


NEED_SYMLINKS = unittest.skipUnless(symlinks_supported(), "symlinks not permitted for this user "
                                    "(Windows: enable Developer Mode)")


def make_source_tree(root: Path, version: str, extra: dict[str, str] | None = None) -> Path:
    """A minimal repository-layout tree that is a valid LYRA release."""
    files = {
        "pi/lyra/__init__.py": "",
        "pi/lyra/config.py": f'VERSION = "{version}"\n',
        "pi/lyra/update/__init__.py": "",
        "pi/lyra/update/__main__.py": "print('updater')\n",
        "pi/os/systemd/lyra-core.service": "[Unit]\nDescription=x\n",
        "pi/os/update/keys/README": "keys\n",
        "pi/scripts/lyra": "#!/bin/sh\necho lyra\n",
        "deployment/installation/install.sh": "#!/bin/bash\necho install\n",
    }
    files.update(extra or {})
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        if text.startswith("#!") and os.name == "posix":
            os.chmod(p, 0o755)
    return root


class Keys:
    def __init__(self, base: Path):
        from lyra.update import keys as K
        self.K = K
        self.priv = K.generate_private_key()
        self.dir = base / "trusted"
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "lyra-release.pub").write_text(K.public_pem(self.priv.public_key()), encoding="ascii")

    def trusted(self):
        return self.K.TrustedKeys.load(self.dir)


def build(base: Path, keys: Keys, version: str, name: str | None = None, **kw: Any) -> Path:
    from lyra.update.bundle import build_bundle
    src = make_source_tree(base / f"src-{version}-{name or 'x'}", version, kw.pop("extra", None))
    out = base / "bundles" / (name or f"lyra-{version}.tar.gz")
    build_bundle(src, out, version=version, sign=kw.pop("sign", keys.priv.sign),
                 min_compatible_version=kw.pop("min_compatible_version", "0.4.0"), **kw)
    return out


def read_members(bundle: Path) -> list[tuple[tarfile.TarInfo, bytes]]:
    out = []
    with tarfile.open(bundle, "r:gz") as tf:
        for m in tf.getmembers():
            data = tf.extractfile(m).read() if m.isfile() else b""
            out.append((m, data))
    return out


def write_members(bundle: Path, members: list[tuple[tarfile.TarInfo, bytes]]) -> Path:
    with tarfile.open(bundle, "w:gz", format=tarfile.PAX_FORMAT) as tf:
        for m, data in members:
            m.size = len(data) if m.isfile() else 0
            tf.addfile(m, io.BytesIO(data) if m.isfile() else None)
    return bundle


# ---- fakes ---------------------------------------------------------------------------------------
class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t
        self.sleeps = 0
        self.on_sleep = None

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps += 1
        self.t += s
        if self.on_sleep:
            self.on_sleep(self)


class FakeCore:
    def __init__(self, layout: Layout):
        self.layout = layout
        self.playing = False
        self.bad_versions: set[str] = set()

    def api_ok(self) -> bool:
        return self.layout.current_version() not in self.bad_versions

    def playback_busy(self) -> bool:
        return self.playing


class FakeSystem:
    def __init__(self, paths: UpdatePaths, core: FakeCore):
        self.paths = paths
        self.core = core
        self.layout = Layout(paths.code_root)
        self.calls: list[tuple] = []
        self.units = set(LYRA_SERVICES) | {"mpd.service"}
        self.inactive: set[str] = set()
        self.activate_fail: set[str] = set()
        self.self_test_fail: set[str] = set()
        self.missing: set[str] = set()
        self.apt_online = True
        self.reboots = 0
        self.updater_restarts = 0
        self.playing_at_activate: list[bool] = []

    def unit_exists(self, u: str) -> bool:
        return u in self.units

    def is_active(self, u: str) -> bool:
        return u in self.units and u not in self.inactive

    def wanted_units(self, units):
        return [u for u in units if u in self.units]

    def restart(self, units) -> None:
        cur = self.layout.current_version()
        self.calls.append(("restart", cur))
        # The "new code" writes the database when it starts (a migration).
        db = self.paths.database
        if db.exists():
            c = sqlite3.connect(str(db))
            c.execute("INSERT INTO t(v) VALUES (?)", (f"written-by-{cur}",))
            c.commit()
            c.close()

    def stop(self, units) -> None:
        self.calls.append(("stop", tuple(units)))

    def activate(self, release: Path) -> None:
        self.calls.append(("activate", Path(release).name))
        self.playing_at_activate.append(self.core.playing)
        if Path(release).name in self.activate_fail:
            raise UpdateError("install.sh --activate failed (fake)", "activate_failed")

    def self_test(self, release: Path, keys_dir: Path, version: str):
        self.calls.append(("self_test", version))
        return (version not in self.self_test_fail, "self-test (fake)")

    def missing_packages(self, pkgs):
        return [p for p in pkgs if p in self.missing]

    def apt_install(self, pkgs) -> None:
        self.calls.append(("apt", tuple(pkgs)))
        if not self.apt_online:
            raise UpdateError("apt offline (fake)", "offline")
        self.missing -= set(pkgs)

    def restart_updater(self) -> None:
        self.updater_restarts += 1

    def reboot(self) -> None:
        self.reboots += 1

    def activated(self) -> list[str]:
        return [c[1] for c in self.calls if c[0] == "activate"]


class FakeCloud:
    def __init__(self, bundle: Path, version: str, channel: str = "stable", requires_reboot: bool = False):
        self.data = bundle.read_bytes()
        self.release = {"version": version, "channel": channel, "sha256": sha256_file(bundle),
                        "size_bytes": len(self.data), "min_compatible_version": "0.4.0",
                        "requires_reboot": requires_reboot, "changelog": "new", "published_at": None,
                        "url": f"/api/v1/device/updates/{version}/bundle"}
        self.drop_at: int | None = None
        self.offsets: list[int] = []
        self.checks = 0

    def latest(self, channel: str, current: str) -> dict:
        self.checks += 1
        if cmp_versions(self.release["version"], current) > 0:
            return {"available": True, "release": dict(self.release)}
        return {"available": False, "release": None}

    def download(self, release, f, offset, on_chunk=None, should_stop=None) -> None:
        self.offsets.append(offset)
        f.seek(offset)
        f.truncate()
        end = len(self.data)
        if self.drop_at is not None and offset < self.drop_at:
            end = self.drop_at
            self.drop_at = None
            f.write(self.data[offset:end])
            raise UpdateError("connection reset (fake)", "offline")
        f.write(self.data[offset:end])
        if on_chunk:
            on_chunk(b"x")


class PowerLoss(BaseException):
    """Simulated power cut: not an Exception, so no handler in the updater catches it."""


def init_db(paths: UpdatePaths) -> None:
    paths.database.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(paths.database))
    c.execute("CREATE TABLE t(v TEXT)")
    c.execute("INSERT INTO t(v) VALUES ('original')")
    c.commit()
    c.close()


def db_rows(paths: UpdatePaths) -> list[str]:
    c = sqlite3.connect(str(paths.database))
    try:
        return [r[0] for r in c.execute("SELECT v FROM t ORDER BY rowid")]
    finally:
        c.close()


class Env:
    """A device: release 0.4.0 installed from source, a database, trusted keys, fakes."""

    def __init__(self, base: Path, keys: "Keys | None" = None):
        self.base = base
        self.paths = UpdatePaths.under(base / "dev")
        self.keys = keys or Keys(base)
        self.paths.keys_dir.mkdir(parents=True, exist_ok=True)
        for p in self.keys.dir.glob("*.pub"):
            (self.paths.keys_dir / p.name).write_bytes(p.read_bytes())
        self.layout = Layout(self.paths.code_root)
        self.layout.install_source(make_source_tree(base / "src-0.4.0-installed", "0.4.0"))
        init_db(self.paths)
        self.core = FakeCore(self.layout)
        self.system = FakeSystem(self.paths, self.core)
        self.clock = Clock()
        self.cloud: FakeCloud | None = None

    def service(self, fault=None, running: str = "0.4.0"):
        from lyra.update.service import UpdateService
        health = HealthChecker(self.system, self.core, self.paths.panel_device, timeout_s=6, settle_s=0,
                               interval_s=1, monotonic=self.clock, sleep=self.clock.sleep)
        return UpdateService(self.paths, self.system, self.core, cloud_factory=lambda: self.cloud,
                             health=health, running_version=running, clock=self.clock, monotonic=self.clock,
                             sleep=self.clock.sleep, fault=fault, idle_poll_s=5, retry_sleep_s=1)

    def bundle(self, version: str = "0.5.0", **kw: Any) -> Path:
        return build(self.base, self.keys, version, **kw)

    def online(self, version: str = "0.5.0", **kw: Any) -> FakeCloud:
        rr = kw.get("requires_reboot", False)
        self.cloud = FakeCloud(self.bundle(version, **kw), version, requires_reboot=rr)
        return self.cloud

    def leftovers(self) -> list[str]:
        out = [p.name for p in self.layout.releases.iterdir() if p.name.endswith((".partial", ".old"))]
        out += [p.name for p in self.paths.downloads.glob("*.part")]
        return out
