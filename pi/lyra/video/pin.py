"""Optional PIN for the video section (device side; the cloud has its own per-user PIN).

* The PIN (4-8 digits) is stored only as ``pbkdf2_sha256$<iterations>$<salt hex>$<hash hex>`` in
  the setting ``video.pin_hash``; it is compared in constant time.
* ``POST /api/videos/unlock {pin}`` returns a random token (32 bytes, urlsafe) valid for
  ``TOKEN_TTL_S`` after its last use (sliding). UIs send it as header ``X-Lyra-Videos-Token``.
  Tokens live in lyra-core's memory only: a restart or a PIN change logs every UI out.
* Brute force: per client, ``MAX_FAILURES`` wrong PINs lock that client for ``LOCKOUT_S``
  seconds, doubling with every further lockout (cap 1 h). Across all clients, ``GLOBAL_MAX``
  failures within ``GLOBAL_WINDOW_S`` lock everyone for ``GLOBAL_LOCKOUT_S`` (a LAN attacker can
  rotate addresses). 10 000 four-digit PINs at <= 5 guesses per lockout take days.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from typing import Callable, Optional

PIN_RE = re.compile(r"^[0-9]{4,8}$")
ITERATIONS = 120_000
TOKEN_TTL_S = 15 * 60
MAX_TOKENS = 64
MAX_FAILURES = 5
LOCKOUT_S = 60.0
LOCKOUT_MAX_S = 3600.0
GLOBAL_MAX = 30
GLOBAL_WINDOW_S = 600.0
GLOBAL_LOCKOUT_S = 300.0
TRACKED_CLIENTS = 1024


def valid_pin(pin: object) -> bool:
    return isinstance(pin, str) and bool(PIN_RE.match(pin))


def hash_pin(pin: str, *, iterations: int = ITERATIONS, salt: Optional[bytes] = None) -> str:
    if not valid_pin(pin):
        raise ValueError("PIN must be 4-8 digits")
    salt = salt if salt is not None else secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode("ascii"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${dk.hex()}"


def verify_pin(pin: object, stored: object) -> bool:
    if not isinstance(pin, str) or not isinstance(stored, str):
        return False
    try:
        algo, it, salt_hex, hash_hex = stored.split("$")
        iterations = int(it)
        salt, expected = bytes.fromhex(salt_hex), bytes.fromhex(hash_hex)
    except ValueError:
        return False
    if algo != "pbkdf2_sha256" or not 1000 <= iterations <= 10_000_000:
        return False
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8", "replace"), salt, iterations)
    return hmac.compare_digest(dk, expected)


class Locked(Exception):
    def __init__(self, retry_after: float):
        super().__init__(f"too many wrong PINs, try again in {int(retry_after) + 1} s")
        self.retry_after = retry_after


class PinGate:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self._lock = threading.Lock()
        self._tokens: dict[str, float] = {}               # token -> expires (monotonic)
        self._clients: dict[str, list[float]] = {}        # ip -> [failures, locked_until, lockouts]
        self._global: list[float] = []                    # timestamps of recent failures
        self._global_until = 0.0

    # ---- lockout ----------------------------------------------------------------------------
    def locked_for(self, client: str) -> float:
        now = self.clock()
        with self._lock:
            rec = self._clients.get(client)
            mine = max(0.0, rec[1] - now) if rec else 0.0
            return max(mine, max(0.0, self._global_until - now))

    def _failed(self, client: str) -> None:
        now = self.clock()
        with self._lock:
            rec = self._clients.setdefault(client, [0, 0.0, 0])
            rec[0] += 1
            if rec[0] >= MAX_FAILURES:
                rec[2] += 1
                rec[1] = now + min(LOCKOUT_MAX_S, LOCKOUT_S * (2 ** (rec[2] - 1)))
                rec[0] = 0
            self._global = [t for t in self._global if now - t < GLOBAL_WINDOW_S] + [now]
            if len(self._global) >= GLOBAL_MAX:
                self._global_until = now + GLOBAL_LOCKOUT_S
                self._global = []
            if len(self._clients) > TRACKED_CLIENTS:
                oldest = min(self._clients, key=lambda k: self._clients[k][1])
                self._clients.pop(oldest, None)

    def _succeeded(self, client: str) -> None:
        with self._lock:
            rec = self._clients.get(client)
            if rec is not None:
                rec[0] = 0

    # ---- unlock / tokens ----------------------------------------------------------------------
    def unlock(self, pin: object, stored_hash: Optional[str], client: str) -> str:
        """Token for a correct PIN; raises :class:`Locked` or ``PermissionError`` (wrong PIN)."""
        wait = self.locked_for(client)
        if wait > 0:
            raise Locked(wait)
        if not stored_hash or not verify_pin(pin, stored_hash):
            self._failed(client)
            wait = self.locked_for(client)
            if wait > 0:
                raise Locked(wait)
            raise PermissionError("wrong PIN")
        self._succeeded(client)
        return self.issue()

    def issue(self) -> str:
        tok = secrets.token_urlsafe(32)
        now = self.clock()
        with self._lock:
            self._tokens = {t: e for t, e in self._tokens.items() if e > now}
            while len(self._tokens) >= MAX_TOKENS:
                self._tokens.pop(min(self._tokens, key=self._tokens.get))
            self._tokens[tok] = now + TOKEN_TTL_S
        return tok

    def check(self, token: Optional[str]) -> bool:
        if not token:
            return False
        now = self.clock()
        with self._lock:
            for t, exp in list(self._tokens.items()):
                if exp <= now:
                    del self._tokens[t]
            match = next((t for t in self._tokens if hmac.compare_digest(t, token)), None)
            if match is None:
                return False
            self._tokens[match] = now + TOKEN_TTL_S
            return True

    def revoke_all(self) -> None:
        with self._lock:
            self._tokens.clear()

    def check_current_pin(self, pin: object, stored_hash: str, client: str) -> None:
        """Changing/removing the PIN needs the current one (same throttle as unlock)."""
        wait = self.locked_for(client)
        if wait > 0:
            raise Locked(wait)
        if not verify_pin(pin, stored_hash):
            self._failed(client)
            wait = self.locked_for(client)
            if wait > 0:
                raise Locked(wait)
            raise PermissionError("wrong current PIN")
        self._succeeded(client)
