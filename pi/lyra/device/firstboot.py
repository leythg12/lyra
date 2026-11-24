"""LYRA first boot (``lyra-firstboot.service``, also run by install.sh).

Idempotent - every step is safe to repeat, so the systemd condition on ``firstboot.done`` is only an
optimisation:

1. create the ``/var/lib/lyra`` tree (``Paths.ensure``; device dir 0700)
2. load or create the device identity + secret (never regenerated once present)
3. back the identity up to ``backups/identity.json`` (device ID only, never the secret)
4. open/create/migrate the SQLite database
5. insert default settings that are not set yet (existing values are never overwritten)
6. initialise ``sync_state.claimed = false`` if absent
7. write ``device/firstboot.done``

The hostname is deliberately *not* changed here: the image ships with ``lyra`` and the owner may
have chosen another one in Raspberry Pi Imager, which must win.

CLI: ``python -m lyra.device.firstboot [--json]``
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from ..config import DEFAULT_SETTINGS, VERSION, Config, Paths, load_config
from ..db import Database
from .identity import _write_private, load_identity, load_or_create_identity

MARKER_NAME = "firstboot.done"


def marker_path(paths: Paths) -> Path:
    return paths.device / MARKER_NAME


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _backup_identity(paths: Paths, device_id: str, created_at: str) -> Path:
    target = paths.backups / "identity.json"
    current = None
    try:
        current = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    if not isinstance(current, dict) or current.get("device_id") != device_id:
        _write_private(target, {"device_id": device_id, "created_at": created_at})
    return target


def run_firstboot(paths: Paths, config: Config | None = None) -> dict:
    """Run every first-boot step; returns a summary (never contains the device secret)."""
    already = marker_path(paths).exists()
    paths.ensure()

    had_identity = load_identity(paths) is not None
    identity = load_or_create_identity(paths)
    backup_file = _backup_identity(paths, identity.device_id, identity.created_at)

    db = Database.open(paths)
    try:
        inserted = []
        with db.transaction() as conn:
            for key, value in DEFAULT_SETTINGS.items():
                cur = conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)",
                                   (key, json.dumps(value)))
                if cur.rowcount:
                    inserted.append(key)
            cur = conn.execute("INSERT OR IGNORE INTO sync_state(key, value) VALUES ('claimed', ?)",
                               (json.dumps(False),))
            claimed_initialised = bool(cur.rowcount)
        claimed = db.get_state("claimed", False)
        quick_check = db.one("PRAGMA quick_check")[0]
    finally:
        db.close()

    marker = marker_path(paths)
    if not already:
        marker.write_text(json.dumps({"completed_at": _now(), "version": VERSION,
                                      "device_id": identity.device_id}) + "\n", encoding="utf-8")
        try:
            os.chmod(marker, 0o600)
        except OSError:
            pass

    return {
        "ok": quick_check == "ok",
        "already_done": already,
        "device_id": identity.device_id,
        "short_id": identity.short_id,
        "identity_created": not had_identity,
        "identity_backup": str(backup_file),
        "database": str(paths.database),
        "database_check": quick_check,
        "settings_initialised": inserted,
        "claimed": claimed,
        "claimed_initialised": claimed_initialised,
        "marker": str(marker),
        "cloud_url": config.cloud_url if config else None,
        "version": VERSION,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m lyra.device.firstboot",
                                 description="Initialise LYRA device state (idempotent).")
    ap.add_argument("--json", action="store_true", help="print the summary as JSON")
    args = ap.parse_args(argv)
    config = load_config()
    try:
        summary = run_firstboot(config.paths, config)
    except Exception as exc:  # report clearly in the journal; systemd marks the unit failed
        print(f"lyra-firstboot: FAILED: {exc!r}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        state = "already initialised" if summary["already_done"] else "initialised"
        print(f"LYRA device {state}: {summary['short_id']} (full ID {summary['device_id']})")
        print(f"database {summary['database']}: {summary['database_check']}")
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
