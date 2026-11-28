"""Everything the updater does to the host, behind small interfaces so tests can fake them:

* :class:`HostSystem`  systemctl, ``install.sh --activate``, apt, self-test, reboot
* :class:`CoreProbe`   lyra-core over loopback HTTP (``/api/status``, ``/api/player``, videos)
* :class:`HealthChecker`  the post-switch health check (60 s budget)
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Callable, Iterable, Sequence

from .util import UpdateError

log = logging.getLogger("lyra.update.system")
PYTHON = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable


class Runner:
    """``run(argv) -> (returncode, combined output)``; never raises for a non-zero exit."""

    def __call__(self, argv: Sequence[str], timeout: float = 120, env: dict | None = None) -> tuple[int, str]:
        try:
            p = subprocess.run(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, timeout=timeout, env=env, check=False)
        except FileNotFoundError:
            return 127, f"{argv[0]}: not found"
        except subprocess.TimeoutExpired as e:
            out = (e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes) else ""
            return 124, out + f"\n{argv[0]}: timed out after {timeout:.0f}s"
        return p.returncode, (p.stdout or b"").decode("utf-8", "replace")


def _tail(text: str, n: int = 600) -> str:
    text = text.strip()
    return text if len(text) <= n else "..." + text[-n:]


class HostSystem:
    def __init__(self, run: Runner | None = None, python: str = PYTHON):
        self.run = run or Runner()
        self.python = python

    # ---- systemd -----------------------------------------------------------------------------
    def unit_exists(self, unit: str) -> bool:
        rc, out = self.run(["systemctl", "list-unit-files", "--no-legend", "--no-pager", unit], 30)
        return rc == 0 and unit in out

    def is_active(self, unit: str) -> bool:
        return self.run(["systemctl", "is-active", "--quiet", unit], 30)[0] == 0

    def is_enabled(self, unit: str) -> bool:
        rc, out = self.run(["systemctl", "is-enabled", unit], 30)
        return rc == 0 and out.strip().splitlines()[-1:] in (["enabled"], ["static"], ["enabled-runtime"])

    def wanted_units(self, units: Iterable[str]) -> list[str]:
        """The units that exist and are enabled or currently running."""
        return [u for u in units if self.unit_exists(u) and (self.is_enabled(u) or self.is_active(u))]

    def restart(self, units: Sequence[str]) -> None:
        if not units:
            return
        rc, out = self.run(["systemctl", "restart", *units], 180)
        if rc != 0:
            raise UpdateError(f"systemctl restart failed: {_tail(out)}", "restart_failed")

    def stop(self, units: Sequence[str]) -> None:
        if units:
            self.run(["systemctl", "stop", *units], 120)

    def daemon_reload(self) -> None:
        self.run(["systemctl", "daemon-reload"], 120)

    def restart_updater(self) -> None:
        # --no-block: the job is queued and systemd stops this very process afterwards.
        self.run(["systemctl", "--no-block", "restart", "lyra-update.service"], 30)

    def reboot(self) -> None:
        self.run(["systemctl", "--no-block", "reboot"], 30)

    # ---- releases ------------------------------------------------------------------------------
    def activate(self, release: Path) -> None:
        script = Path(release) / "installation" / "install.sh"
        if not script.is_file():
            raise UpdateError(f"{script} not found", "activate_failed")
        rc, out = self.run(["bash", str(script), "--activate", "--src", str(release)], 600)
        if rc != 0:
            raise UpdateError(f"install.sh --activate failed ({rc}): {_tail(out)}", "activate_failed")

    def self_test(self, release: Path, keys_dir: Path, version: str) -> tuple[bool, str]:
        env = {"PATH": os.environ.get("PATH", "/usr/sbin:/usr/bin:/sbin:/bin"), "PYTHONPATH": str(release),
               "PYTHONDONTWRITEBYTECODE": "1", "LANG": "C.UTF-8"}
        rc, out = self.run([self.python, "-m", "lyra.update", "--self-test", "--keys", str(keys_dir),
                            "--expect-version", version], 90, env)
        return rc == 0, _tail(out)

    # ---- apt -----------------------------------------------------------------------------------
    def missing_packages(self, pkgs: Sequence[str]) -> list[str]:
        missing = []
        for p in pkgs:
            rc, out = self.run(["dpkg-query", "-W", "-f=${Status}", p], 30)
            if rc != 0 or "install ok installed" not in out:
                missing.append(p)
        return missing

    def apt_install(self, pkgs: Sequence[str]) -> None:
        env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "DEBIAN_FRONTEND": "noninteractive", "LANG": "C.UTF-8"}
        rc, out = self.run(["apt-get", "update"], 600, env)
        if rc != 0:
            raise UpdateError(f"the update needs packages ({', '.join(pkgs)}) but apt cannot reach the "
                              f"package servers (offline?): {_tail(out, 300)}", "offline")
        rc, out = self.run(["apt-get", "install", "-y", "--no-install-recommends",
                            "-o", "Dpkg::Options::=--force-confold", *pkgs], 1800, env)
        if rc != 0:
            raise UpdateError(f"apt-get install {' '.join(pkgs)} failed: {_tail(out)}", "packages_failed")


class CoreProbe:
    """lyra-core on loopback (no PIN needed from 127.0.0.1, GET needs no X-Lyra-Local)."""

    def __init__(self, base_url: str = "http://127.0.0.1:80", timeout: float = 5.0):
        u = urllib.parse.urlsplit(base_url)
        self.host = u.hostname or "127.0.0.1"
        self.port = u.port or 80
        self.timeout = timeout

    def _get(self, path: str) -> tuple[int, dict | None]:
        c = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            c.request("GET", path, headers={"Host": "localhost", "User-Agent": "lyra-update"})
            r = c.getresponse()
            body = r.read(1024 * 1024)
            try:
                js = json.loads(body) if body else None
            except ValueError:
                js = None
            return r.status, js if isinstance(js, dict) else None
        finally:
            c.close()

    def api_ok(self) -> bool:
        try:
            return self._get("/api/status")[0] == 200
        except (OSError, http.client.HTTPException):
            return False

    def playback_busy(self) -> bool:
        """True while music or a video plays. lyra-core unreachable counts as idle (nothing can
        be playing through LYRA without it, and an update may be what repairs it)."""
        try:
            st, js = self._get("/api/player")
            if st == 200 and js and js.get("state") == "playing":
                return True
            st, js = self._get("/api/videos/player")
            if st == 200 and js and js.get("state") == "playing":
                return True
        except (OSError, http.client.HTTPException):
            return False
        return False


class HealthChecker:
    """Healthy = lyra-core answers ``GET /api/status`` with 200, ``mpd`` and ``lyra-net`` are
    active, and ``lyra-screen`` is active iff the panel device exists; held for ``settle_s``
    (catches services that crash-loop right after start). Budget: ``timeout_s`` (60 s)."""

    def __init__(self, system: HostSystem, core: CoreProbe, panel_device: Path, *,
                 timeout_s: float = 60.0, settle_s: float = 5.0, interval_s: float = 2.0,
                 monotonic: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.system = system
        self.core = core
        self.panel_device = Path(panel_device)
        self.timeout_s = timeout_s
        self.settle_s = settle_s
        self.interval_s = interval_s
        self.monotonic = monotonic
        self.sleep = sleep

    def problems(self) -> list[str]:
        bad = []
        if not self.core.api_ok():
            bad.append("lyra-core does not answer GET /api/status")
        for unit in ("mpd.service", "lyra-net.service"):
            if not self.system.is_active(unit):
                bad.append(f"{unit} is not active")
        if self.panel_device.exists() and not self.system.is_active("lyra-screen.service"):
            bad.append("lyra-screen.service is not active (touchscreen present)")
        return bad

    def check(self) -> tuple[bool, str]:
        deadline = self.monotonic() + self.timeout_s
        healthy_since = None
        bad: list[str] = ["not checked"]
        while True:
            bad = self.problems()
            now = self.monotonic()
            if not bad:
                if healthy_since is None:
                    healthy_since = now
                if now - healthy_since >= self.settle_s:
                    return True, "healthy"
            else:
                healthy_since = None
            if now >= deadline:
                return False, "; ".join(bad) if bad else "not stable within the health-check window"
            self.sleep(self.interval_s)
