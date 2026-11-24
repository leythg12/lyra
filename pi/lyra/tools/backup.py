"""Database backup / restore.

``python -m lyra.tools.backup``                 snapshot -> backups/lyra-YYYYmmdd.db (keep 7) + identity copy
``python -m lyra.tools.backup list``            list existing backups
``python -m lyra.tools.backup restore <file>``  replace the live DB with a verified backup

Restore must run while ``lyra-core``/``lyra-sync`` are stopped (``lyra restore`` does that). The
current database is kept as ``lyra.db.pre-restore-<stamp>`` so a restore can itself be undone.
The device identity and secret are never touched by a DB restore.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from ..config import Paths, load_config
from ..db import backup as db_backup


class RestoreError(Exception):
    pass


def create_backup(paths: Paths, keep: int = 7) -> Path:
    if not paths.database.exists():
        raise FileNotFoundError(f"no database at {paths.database} (first boot not run yet?)")
    return db_backup(paths, keep=keep)


def list_backups(paths: Paths) -> list[dict]:
    out = []
    for p in sorted(paths.backups.glob("lyra-*.db"), reverse=True):
        st = p.stat()
        out.append({"file": str(p), "size_bytes": st.st_size,
                    "modified": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds")})
    return out


def verify_backup(file: Path) -> None:
    """Raise RestoreError unless ``file`` is an intact LYRA database."""
    if not file.is_file():
        raise RestoreError(f"backup not found: {file}")
    try:
        conn = sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    except sqlite3.Error as exc:
        raise RestoreError(f"cannot open {file}: {exc}") from exc
    try:
        res = conn.execute("PRAGMA quick_check").fetchone()
        if not res or res[0] != "ok":
            raise RestoreError(f"integrity check failed for {file}: {res[0] if res else '?'}")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing = {"schema_version", "tracks", "settings"} - tables
        if missing:
            raise RestoreError(f"{file} is not a LYRA database (missing {', '.join(sorted(missing))})")
    except sqlite3.DatabaseError as exc:
        raise RestoreError(f"{file} is not a valid SQLite database: {exc}") from exc
    finally:
        conn.close()


def restore_backup(paths: Paths, file: Path) -> dict:
    file = Path(file)
    verify_backup(file)
    paths.database_dir.mkdir(parents=True, exist_ok=True)
    live = paths.database
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    previous = None
    if live.exists():
        previous = live.with_name(f"lyra.db.pre-restore-{stamp}")
        # Fold the WAL into the main file first so the kept copy is complete.
        try:
            c = sqlite3.connect(str(live), timeout=10)
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            c.close()
        except sqlite3.Error:
            pass
        shutil.copy2(live, previous)
    tmp = live.with_name(f".lyra.db.restore-{stamp}")
    shutil.copy2(file, tmp)
    for suffix in ("-wal", "-shm"):
        Path(str(live) + suffix).unlink(missing_ok=True)
    os.replace(tmp, live)
    return {"restored_from": str(file), "database": str(live),
            "previous": str(previous) if previous else None}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m lyra.tools.backup", description=__doc__.splitlines()[0])
    ap.add_argument("--keep", type=int, default=7, help="number of daily backups to keep (default 7)")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("create", help="create a backup (default)")
    sub.add_parser("list", help="list backups")
    r = sub.add_parser("restore", help="restore the database from a backup file")
    r.add_argument("file", type=Path)
    args = ap.parse_args(argv)
    paths = load_config().paths
    try:
        if args.cmd in (None, "create"):
            target = create_backup(paths, keep=args.keep)
            print(json.dumps({"backup": str(target)}))
        elif args.cmd == "list":
            print(json.dumps(list_backups(paths), indent=2))
        elif args.cmd == "restore":
            print(json.dumps(restore_backup(paths, args.file)))
    except (RestoreError, FileNotFoundError, sqlite3.Error, OSError) as exc:
        print(f"lyra-backup: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
