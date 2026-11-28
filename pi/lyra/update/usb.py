"""``python3 -m lyra.update.usb <kernel device>`` - lyra-update-usb@<dev>.service (root), started
by udev (pi/os/update/90-lyra-update-usb.rules) when a USB stick partition appears.

Mounts the partition read-only (``ro,nosuid,nodev,noexec``) under ``/run/lyra-usb/<dev>``, looks
for ``lyra-<version>.tar.gz`` in the top directory (and ``lyra/``), hands the newest one to
lyra-update as an *offered* update (``uploaded``, origin ``usb``: verified and copied, then shown
in the UI) and unmounts again. It never installs anything by itself.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from pathlib import Path

from .util import cmp_versions

log = logging.getLogger("lyra.update.usb")
DEV_RE = re.compile(r"^(sd[a-z]{1,2}[0-9]{0,2}|mmcblk[1-9]p?[0-9]{0,2})$")
BUNDLE_RE = re.compile(r"^lyra-(\d+\.\d+\.\d+)\.tar\.gz$")
FS_TYPES = ("vfat", "exfat", "ext4", "ext3", "ext2")
MAX_CANDIDATES = 20


def find_bundles(mount: Path) -> list[tuple[str, Path]]:
    found = []
    seen_dirs: set[tuple[int, int]] = set()
    for d in (mount, mount / "lyra", mount / "LYRA"):
        if not d.is_dir() or d.is_symlink():
            continue
        st = d.stat()
        key = (st.st_dev, st.st_ino)
        if key in seen_dirs:    # case-insensitive filesystems (vfat/exfat): lyra == LYRA
            continue
        seen_dirs.add(key)
        try:
            names = sorted(os.listdir(d))[:500]
        except OSError:
            continue
        for n in names:
            m = BUNDLE_RE.match(n)
            p = d / n
            if m and p.is_file() and not p.is_symlink():
                found.append((m.group(1), p))
    found.sort(key=lambda vp: tuple(int(x) for x in vp[0].split(".")), reverse=True)
    return found[:MAX_CANDIDATES]


def _run(argv: list[str]) -> tuple[int, str]:
    p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60, check=False)
    return p.returncode, p.stdout.decode("utf-8", "replace")


def offer_from(mount: Path, client: object, current: str | None = None) -> dict | None:
    """Offer the newest bundle on the stick (falling back to older ones if it fails to verify)."""
    for version, path in find_bundles(mount):
        if current and cmp_versions(version, current) <= 0:
            log.info("skipping %s (not newer than %s)", path.name, current)
            continue
        try:
            r = client.call("uploaded", timeout=300, path=str(path), origin="usb")  # type: ignore[attr-defined]
            log.info("offered %s from USB (%s)", version, path)
            return r
        except Exception as e:  # noqa: BLE001
            log.warning("%s rejected: %s", path.name, e)
    return None


def main(argv: list[str] | None = None) -> int:
    from . import UpdatePaths
    from .layout import Layout
    from .server import UpdateClient

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 1 or not DEV_RE.match(args[0]):
        log.error("usage: python3 -m lyra.update.usb <sdXN>")
        return 2
    dev = args[0]
    paths = UpdatePaths.from_env()
    rc, fstype = _run(["blkid", "-o", "value", "-s", "TYPE", f"/dev/{dev}"])
    fstype = fstype.strip()
    if rc != 0 or fstype not in FS_TYPES:
        log.info("/dev/%s: no supported filesystem (%s)", dev, fstype or "none")
        return 0
    mount = paths.usb_root / dev
    mount.mkdir(parents=True, exist_ok=True)
    os.chmod(paths.usb_root, 0o755)
    opts = "ro,nosuid,nodev,noexec" + (",uid=0,gid=0,fmask=0022,dmask=0022" if fstype in ("vfat", "exfat") else "")
    rc, out = _run(["mount", "-t", fstype, "-o", opts, f"/dev/{dev}", str(mount)])
    if rc != 0:
        log.error("mount /dev/%s failed: %s", dev, out.strip())
        mount.rmdir()
        return 1
    try:
        cur = Layout(paths.code_root).current_version()
        r = offer_from(mount, UpdateClient(str(paths.socket), timeout=300), cur)
        if r is None:
            log.info("no newer LYRA update on /dev/%s", dev)
    finally:
        _run(["umount", str(mount)])
        try:
            mount.rmdir()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
