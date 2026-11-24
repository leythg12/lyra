"""Local SQLite access shared by lyra-core and lyra-sync.

* WAL mode + busy timeout so the two processes can share the file safely.
* ``open_db`` runs an integrity check; a corrupt database is moved aside and the newest backup
  from ``backups/`` is restored (or a fresh DB is created) so playback can always start.
"""
from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .config import DEFAULT_SETTINGS, Paths

log = logging.getLogger("lyra.db")
SCHEMA_VERSION = 1
_SCHEMA_FILE = Path(__file__).with_name("schema.sql")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def connect(path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=10, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA_FILE.read_text(encoding="utf-8"))
    row = conn.execute("SELECT version FROM schema_version").fetchone()
    if row is None:
        conn.execute("INSERT INTO schema_version(version) VALUES (?)", (SCHEMA_VERSION,))
    # future: elif row["version"] < SCHEMA_VERSION: apply incremental migrations here


def _integrity_ok(path: Path) -> bool:
    try:
        c = sqlite3.connect(str(path), timeout=10)
        try:
            res = c.execute("PRAGMA quick_check").fetchone()
            return bool(res) and res[0] == "ok"
        finally:
            c.close()
    except sqlite3.DatabaseError:
        return False


def open_db(paths: Paths) -> sqlite3.Connection:
    """Open (creating/migrating/recovering as needed) the local database."""
    paths.database_dir.mkdir(parents=True, exist_ok=True)
    db_path = paths.database
    if db_path.exists() and not _integrity_ok(db_path):
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        bad = db_path.with_name(f"lyra.db.corrupt-{stamp}")
        log.error("database failed integrity check; moving to %s", bad)
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(db_path) + suffix)
            if p.exists():
                p.replace(Path(str(bad) + suffix))
        backups = sorted(paths.backups.glob("lyra-*.db"), reverse=True)
        for b in backups:
            if _integrity_ok(b):
                shutil.copy2(b, db_path)
                log.warning("restored database from backup %s", b.name)
                break
    conn = connect(db_path)
    migrate(conn)
    return conn


class Database:
    """Thread-safe convenience wrapper (one connection, serialized with a lock)."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.lock = threading.RLock()

    @classmethod
    def open(cls, paths: Paths) -> "Database":
        return cls(open_db(paths))

    def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
        with self.lock:
            return self.conn.execute(sql, params)

    def query(self, sql: str, params: Any = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, params).fetchall()

    def one(self, sql: str, params: Any = ()) -> sqlite3.Row | None:
        with self.lock:
            return self.conn.execute(sql, params).fetchone()

    def transaction(self) -> "_Tx":
        return _Tx(self)

    # ---- key/value helpers -------------------------------------------------------------
    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.one("SELECT value FROM settings WHERE key=?", (key,))
        if row is None:
            return DEFAULT_SETTINGS.get(key, default) if default is None else default
        return json.loads(row["value"])

    def set_setting(self, key: str, value: Any) -> None:
        self.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))

    def all_settings(self) -> dict[str, Any]:
        out = dict(DEFAULT_SETTINGS)
        for r in self.query("SELECT key, value FROM settings"):
            out[r["key"]] = json.loads(r["value"])
        return out

    def get_state(self, key: str, default: Any = None) -> Any:
        row = self.one("SELECT value FROM sync_state WHERE key=?", (key,))
        return default if row is None else json.loads(row["value"])

    def set_state(self, key: str, value: Any) -> None:
        self.execute("INSERT INTO sync_state(key,value) VALUES(?,?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))

    def close(self) -> None:
        with self.lock:
            self.conn.close()


class _Tx:
    def __init__(self, db: Database):
        self.db = db

    def __enter__(self) -> sqlite3.Connection:
        self.db.lock.acquire()
        self.db.conn.execute("BEGIN IMMEDIATE")
        return self.db.conn

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            self.db.conn.execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            self.db.lock.release()


def backup(paths: Paths, keep: int = 7) -> Path:
    """Write a consistent snapshot to backups/lyra-YYYYmmdd.db and prune old ones."""
    paths.backups.mkdir(parents=True, exist_ok=True)
    target = paths.backups / f"lyra-{datetime.now().strftime('%Y%m%d')}.db"
    if target.exists():
        target.unlink()
    conn = connect(paths.database)
    try:
        conn.execute("VACUUM INTO ?", (str(target),))
    finally:
        conn.close()
    for old in sorted(paths.backups.glob("lyra-*.db"), reverse=True)[keep:]:
        old.unlink(missing_ok=True)
    if paths.identity_file.exists():
        shutil.copy2(paths.identity_file, paths.backups / "identity.json")
    return target


def iter_rows(cur: sqlite3.Cursor) -> Iterator[dict[str, Any]]:
    for r in cur:
        yield dict(r)
