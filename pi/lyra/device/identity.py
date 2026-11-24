"""LYRA Connect device identity.

* device_id: ``LYRA-`` + uppercase UUIDv4 (CSPRNG). Never derived from a MAC address.
* device_secret: 32 random bytes, base64url, stored separately with mode 0600.
Both files are written atomically and never regenerated once present. If the identity file is lost
but a backup exists in ``backups/identity.json`` it is restored instead of minting a new identity.
"""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..config import Paths

DEVICE_ID_RE = re.compile(r"^LYRA-[0-9A-F]{8}-[0-9A-F]{4}-4[0-9A-F]{3}-[89AB][0-9A-F]{3}-[0-9A-F]{12}$")


@dataclass(frozen=True)
class Identity:
    device_id: str
    device_secret: str
    created_at: str

    @property
    def short_id(self) -> str:
        return "-".join(self.device_id.split("-")[:4])  # LYRA-7F29A8D4-9C21-4B61

    @property
    def token(self) -> str:
        return f"{self.device_id}.{self.device_secret}"


def new_device_id() -> str:
    return "LYRA-" + str(uuid.UUID(bytes=secrets.token_bytes(16), version=4)).upper()


def new_device_secret() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")


def _write_private(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _read_json(path: Path) -> dict | None:
    """Return the JSON object stored in ``path`` or None if missing/unreadable/not an object."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # missing, unreadable, bad UTF-8, invalid JSON
        return None
    return data if isinstance(data, dict) else None


def _valid_ident(data: dict | None) -> bool:
    return bool(data) and isinstance(data.get("device_id"), str) and bool(DEVICE_ID_RE.match(data["device_id"]))


def load_identity(paths: Paths) -> Identity | None:
    ident = _read_json(paths.identity_file)
    cred = _read_json(paths.credentials_file)
    if not _valid_ident(ident) or cred is None:
        return None
    secret = cred.get("device_secret")
    if not isinstance(secret, str) or len(secret) < 32:
        return None
    return Identity(ident["device_id"], secret, str(ident.get("created_at", "")))


def load_or_create_identity(paths: Paths) -> Identity:
    """Return the persistent identity, creating it exactly once."""
    existing = load_identity(paths)
    if existing:
        return existing
    backup = paths.backups / "identity.json"
    ident = _read_json(paths.identity_file)
    if not _valid_ident(ident):
        # identity.json missing *or* corrupt: prefer the backup over minting a new ID, so a
        # damaged file never silently changes the device's identity.
        data = _read_json(backup)
        if _valid_ident(data):
            _write_private(paths.identity_file, data)
            ident = data
    if not _valid_ident(ident):
        ident = {"device_id": new_device_id(),
                 "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")}
        _write_private(paths.identity_file, ident)
    # A lost secret is regenerated; the cloud will reject it (409) until the owner removes the
    # device in LYRA Web, after which it re-registers under the same ID.
    if load_identity(paths) is None:
        _write_private(paths.credentials_file, {"device_secret": new_device_secret()})
    result = load_identity(paths)
    assert result is not None
    return result
