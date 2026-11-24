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
import shutil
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


def load_identity(paths: Paths) -> Identity | None:
    try:
        ident = json.loads(paths.identity_file.read_text(encoding="utf-8"))
        cred = json.loads(paths.credentials_file.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    if not DEVICE_ID_RE.match(ident.get("device_id", "")) or len(cred.get("device_secret", "")) < 32:
        return None
    return Identity(ident["device_id"], cred["device_secret"], ident.get("created_at", ""))


def load_or_create_identity(paths: Paths) -> Identity:
    """Return the persistent identity, creating it exactly once."""
    existing = load_identity(paths)
    if existing:
        return existing
    backup = paths.backups / "identity.json"
    if not paths.identity_file.exists() and backup.exists():
        try:
            data = json.loads(backup.read_text(encoding="utf-8"))
            if DEVICE_ID_RE.match(data.get("device_id", "")):
                shutil.copy2(backup, paths.identity_file)
                os.chmod(paths.identity_file, 0o600)
        except (OSError, json.JSONDecodeError):
            pass
    ident = None
    if paths.identity_file.exists():
        try:
            ident = json.loads(paths.identity_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            ident = None
    if not ident or not DEVICE_ID_RE.match(ident.get("device_id", "")):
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
