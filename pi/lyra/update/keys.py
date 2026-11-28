"""Ed25519 release keys (``python3-cryptography`` on the device).

* Trusted public keys: every ``*.pub`` file (PEM SubjectPublicKeyInfo) in the keys directory
  (``/etc/lyra/update-keys``). A bundle is accepted when its manifest signature verifies with any
  of them.
* Key rotation: a release signed with a trusted key may introduce a new key
  (``key_rotation.new_public_key`` + ``signature_by_old`` = signature over the exact PEM bytes by
  the same key that signed the manifest). After that release installs successfully the new key is
  written to ``rotated-<fingerprint>.pub`` in the keys directory.
* Private key (developer machine only): PEM PKCS#8 at ``$LYRA_SIGNING_KEY``.

``cryptography`` is imported lazily so the rest of the updater (and lyra-core) loads without it.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .util import UpdateError, atomic_write_bytes

log = logging.getLogger("lyra.update.keys")
MAX_KEY_FILE = 16 * 1024
FINGERPRINT_RE = re.compile(r"^[0-9a-f]{16}$")


def _crypto() -> Any:
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519
    except ImportError as e:  # pragma: no cover - depends on the host
        raise UpdateError("python3-cryptography is not installed (apt install python3-cryptography)",
                          "unavailable") from e
    return serialization, ed25519, InvalidSignature


def crypto_available() -> bool:
    try:
        _crypto()
        return True
    except UpdateError:
        return False


def raw_public_bytes(key: Any) -> bytes:
    serialization, _, _ = _crypto()
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def fingerprint(key: Any) -> str:
    return hashlib.sha256(raw_public_bytes(key)).hexdigest()[:16]


def parse_public_pem(data: bytes | str) -> Any:
    serialization, ed25519, _ = _crypto()
    if isinstance(data, str):
        data = data.encode("utf-8")
    if len(data) > MAX_KEY_FILE:
        raise UpdateError("public key too large", "validation_failed")
    try:
        key = serialization.load_pem_public_key(data)
    except (ValueError, TypeError) as e:
        raise UpdateError(f"invalid public key: {e}", "validation_failed") from None
    if not isinstance(key, ed25519.Ed25519PublicKey):
        raise UpdateError("public key is not Ed25519", "validation_failed")
    return key


def public_pem(key: Any) -> str:
    serialization, _, _ = _crypto()
    return key.public_bytes(serialization.Encoding.PEM,
                            serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")


def decode_signature(text: bytes | str) -> bytes:
    if isinstance(text, str):
        text = text.encode("ascii", "replace")
    try:
        sig = base64.b64decode(b"".join(text.split()), validate=True)
    except (binascii.Error, ValueError):
        raise UpdateError("signature is not valid base64", "verify_failed") from None
    if len(sig) != 64:
        raise UpdateError("signature has the wrong length (expected 64 bytes Ed25519)", "verify_failed")
    return sig


def encode_signature(sig: bytes) -> str:
    return base64.b64encode(sig).decode("ascii")


@dataclass
class TrustedKey:
    fingerprint: str
    key: Any
    source: str


class TrustedKeys:
    def __init__(self, keys: list[TrustedKey]):
        self.keys = keys

    @classmethod
    def load(cls, *dirs: Path) -> "TrustedKeys":
        out: list[TrustedKey] = []
        seen: set[str] = set()
        for d in dirs:
            d = Path(d)
            if not d.is_dir():
                continue
            for p in sorted(d.glob("*.pub")):
                if p.is_symlink() or not p.is_file():
                    log.warning("ignoring non-regular key file %s", p)
                    continue
                try:
                    k = parse_public_pem(p.read_bytes())
                except UpdateError as e:
                    if e.code == "unavailable":
                        raise
                    log.warning("ignoring invalid key %s: %s", p, e)
                    continue
                fp = fingerprint(k)
                if fp not in seen:
                    seen.add(fp)
                    out.append(TrustedKey(fp, k, p.name))
        return cls(out)

    def __len__(self) -> int:
        return len(self.keys)

    def fingerprints(self) -> list[str]:
        return [k.fingerprint for k in self.keys]

    def verify(self, data: bytes, signature: bytes) -> TrustedKey | None:
        _, _, InvalidSignature = _crypto()
        for k in self.keys:
            try:
                k.key.verify(signature, data)
                return k
            except InvalidSignature:
                continue
        return None


def verify_with(key: Any, data: bytes, signature: bytes) -> bool:
    _, _, InvalidSignature = _crypto()
    try:
        key.verify(signature, data)
        return True
    except InvalidSignature:
        return False


def add_trusted_key(keys_dir: Path, pem: str) -> Path | None:
    """Install a rotated key (after the release that introduced it installed). Idempotent."""
    key = parse_public_pem(pem)
    fp = fingerprint(key)
    existing = TrustedKeys.load(keys_dir)
    if fp in existing.fingerprints():
        return None
    path = Path(keys_dir) / f"rotated-{fp}.pub"
    atomic_write_bytes(path, public_pem(key).encode("ascii"), 0o644)
    log.info("trusted new release key %s (key rotation)", fp)
    return path


# ---- developer side ---------------------------------------------------------------------------
def load_private_key(path: Path) -> Any:
    serialization, ed25519, _ = _crypto()
    p = Path(path)
    if not p.is_file():
        raise UpdateError(f"signing key not found: {p} (run deployment/keygen.sh)", "not_found")
    if os.name == "posix" and p.stat().st_mode & 0o077:
        raise UpdateError(f"signing key {p} is readable by others (chmod 600 {p})", "validation_failed")
    try:
        key = serialization.load_pem_private_key(p.read_bytes(), password=None)
    except (ValueError, TypeError) as e:
        raise UpdateError(f"cannot load signing key {p}: {e}", "validation_failed") from None
    if not isinstance(key, ed25519.Ed25519PrivateKey):
        raise UpdateError("signing key is not Ed25519", "validation_failed")
    return key


def generate_private_key() -> Any:
    _, ed25519, _ = _crypto()
    return ed25519.Ed25519PrivateKey.generate()


def private_pem(key: Any) -> bytes:
    serialization, _, _ = _crypto()
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())
