"""LYRA OTA updater (lyra-update): signed release bundles, A/B-style release directories with an
atomic ``current``/``previous`` symlink switch, health-checked installs with automatic rollback,
and power-loss safe state. See ``docs/UPDATES.md`` and ``docs/V04_CONTRACTS.md``.

Modules:

* :mod:`lyra.update.util`     atomic JSON files, SemVer, hashing
* :mod:`lyra.update.layout`   ``/opt/lyra/releases/<v>``, ``current``/``previous``, install-source
* :mod:`lyra.update.keys`     Ed25519 trusted keys (``python3-cryptography``)
* :mod:`lyra.update.bundle`   bundle build (developer) and verification + safe extraction (device)
* :mod:`lyra.update.service`  the root daemon's install / rollback / recovery state machine
* :mod:`lyra.update.server`   control socket (JSON lines) and :class:`UpdateClient`
* :mod:`lyra.update.cloud`    update checks/downloads with the device identity
* :mod:`lyra.update.recover`  OnFailure recovery (runs from ``/opt/lyra/previous``)
* :mod:`lyra.update.usb`      offline bundles from a USB stick (offered, never auto-installed)
* :mod:`lyra.update.ctl`      command line client (``lyra update ...``)

This package must import without ``cryptography``: lyra-core only uses :mod:`lyra.update.server`
(the client side) and never loads the crypto code.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_SOCKET = "/run/lyra-update/control.sock"
SOCKET_ENV = "LYRA_UPDATE_SOCKET"
# Services restarted after a switch (only those that are installed and enabled/active).
LYRA_SERVICES = ("lyra-net.service", "lyra-core.service", "lyra-sync.service", "lyra-screen.service",
                 "lyra-video.service")
# Services stopped while the database is restored (they hold it open).
DB_SERVICES = ("lyra-sync.service", "lyra-video.service", "lyra-core.service")
UPDATER_UNIT = "lyra-update.service"


@dataclass(frozen=True)
class UpdatePaths:
    """Every filesystem location the updater touches (injectable for tests/simulation)."""

    code_root: Path = Path("/opt/lyra")
    state_dir: Path = Path("/var/lib/lyra-update")
    run_dir: Path = Path("/run/lyra-update")
    keys_dir: Path = Path("/etc/lyra/update-keys")
    lyra_root: Path = Path("/var/lib/lyra")
    usb_root: Path = Path("/run/lyra-usb")
    reboot_required: Path = Path("/run/reboot-required")
    panel_device: Path = Path("/dev/lyra-panel")

    @classmethod
    def under(cls, base: Path | str) -> "UpdatePaths":
        b = Path(base)
        return cls(code_root=b / "opt-lyra", state_dir=b / "state", run_dir=b / "run",
                   keys_dir=b / "keys", lyra_root=b / "lyra", usb_root=b / "usb",
                   reboot_required=b / "run" / "reboot-required", panel_device=b / "dev" / "lyra-panel")

    @classmethod
    def from_env(cls) -> "UpdatePaths":
        """``LYRA_UPDATE_BASE=<dir>`` puts everything under one directory (simulation on a dev
        machine); otherwise the production paths."""
        base = os.environ.get("LYRA_UPDATE_BASE")
        return cls.under(base) if base else cls()

    @property
    def socket(self) -> Path: return self.run_dir / "control.sock"
    @property
    def status_file(self) -> Path: return self.run_dir / "status.json"
    @property
    def state_file(self) -> Path: return self.state_dir / "state.json"
    @property
    def config_file(self) -> Path: return self.state_dir / "config.json"
    @property
    def downloads(self) -> Path: return self.state_dir / "downloads"
    @property
    def offered(self) -> Path: return self.state_dir / "offered"
    @property
    def backups(self) -> Path: return self.state_dir / "backups"
    @property
    def incoming(self) -> Path: return self.lyra_root / "updates-incoming"
    @property
    def database(self) -> Path: return self.lyra_root / "database" / "lyra.db"
