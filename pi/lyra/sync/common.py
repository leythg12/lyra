"""Shared helpers for LYRA Sync: validation of server data, safe path building, time, state keys.

Everything that turns *server-supplied* strings into filesystem paths goes through this module.
Server data is untrusted: ids, sha256 values and extensions are validated against strict
patterns / whitelists before they are ever joined to a directory.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

# ---- validation ---------------------------------------------------------------------------
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# Cloud ids are `<prefix>_<20 base32 chars>`; we accept a slightly wider but still path-safe set.
ENTITY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
COMMAND_ID_RE = ENTITY_ID_RE

AUDIO_FORMATS = ("mp3", "flac", "wav", "aac", "ogg")
AUDIO_EXTS = frozenset({"mp3", "flac", "wav", "m4a", "aac", "ogg", "oga", "opus"})
ART_EXTS = frozenset({"jpg", "png", "webp"})

# format -> default extension (used when the mime type does not tell us more)
_FORMAT_EXT = {"mp3": "mp3", "flac": "flac", "wav": "wav", "aac": "m4a", "ogg": "ogg"}
# mime -> extension (only whitelisted results)
_MIME_EXT = {
    "audio/mpeg": "mp3", "audio/mp3": "mp3",
    "audio/flac": "flac", "audio/x-flac": "flac",
    "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav", "audio/vnd.wave": "wav",
    "audio/mp4": "m4a", "audio/m4a": "m4a", "audio/x-m4a": "m4a",
    "audio/aac": "aac", "audio/aacp": "aac", "audio/x-aac": "aac",
    "audio/ogg": "ogg", "audio/vorbis": "ogg", "audio/opus": "opus",
}
_ART_MIME_EXT = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/webp": "webp"}


def valid_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(SHA256_RE.match(value))


def valid_entity_id(value: Any) -> bool:
    return isinstance(value, str) and bool(ENTITY_ID_RE.match(value))


def audio_ext(fmt: Any, mime: Any = None) -> Optional[str]:
    """Return a whitelisted audio extension for (format, mime) or None if not acceptable."""
    if isinstance(mime, str):
        base = mime.split(";", 1)[0].strip().lower()
        if base == "audio/ogg" and "opus" in mime.lower():
            return "opus"
        ext = _MIME_EXT.get(base)
        if ext and ext in AUDIO_EXTS:
            # the mime must not contradict the declared format family
            if fmt is None or _ext_family(ext) == fmt:
                return ext
    if isinstance(fmt, str) and fmt in _FORMAT_EXT:
        return _FORMAT_EXT[fmt]
    return None


def _ext_family(ext: str) -> str:
    return {"m4a": "aac", "aac": "aac", "oga": "ogg", "opus": "ogg"}.get(ext, ext)


def art_ext(mime: Any) -> Optional[str]:
    if not isinstance(mime, str):
        return None
    return _ART_MIME_EXT.get(mime.split(";", 1)[0].strip().lower())


def _inside(root: Path, candidate: Path) -> Path:
    root_r = root.resolve()
    cand_r = candidate.resolve()
    if cand_r != root_r and root_r not in cand_r.parents:
        raise ValueError(f"unsafe path outside {root}: {candidate}")
    return candidate


def cloud_audio_relpath(sha256: str, ext: str) -> str:
    """Relative (to music/) content-addressed path; raises ValueError on unsafe input."""
    if not valid_sha256(sha256):
        raise ValueError("invalid sha256")
    if ext not in AUDIO_EXTS:
        raise ValueError(f"extension not allowed: {ext!r}")
    return f"cloud/{sha256[:2]}/{sha256}.{ext}"


def cloud_audio_path(music_dir: Path, sha256: str, ext: str) -> Path:
    return _inside(music_dir, music_dir / cloud_audio_relpath(sha256, ext))


def artwork_relpath(sha256: str, ext: str) -> str:
    """Relative (to LYRA_ROOT) artwork path."""
    if not valid_sha256(sha256):
        raise ValueError("invalid sha256")
    if ext not in ART_EXTS:
        raise ValueError(f"artwork extension not allowed: {ext!r}")
    return f"artwork/{sha256}.{ext}"


def part_path(cache_dir: Path, item_name: str) -> Path:
    if not valid_entity_id(item_name):
        raise ValueError("invalid id for cache file")
    return _inside(cache_dir, cache_dir / f"{item_name}.part")


# ---- time ---------------------------------------------------------------------------------
Clock = Callable[[], datetime]


def system_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_iso(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        v = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(v)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def add_seconds(dt: datetime, seconds: float) -> datetime:
    return dt + timedelta(seconds=seconds)


def clip(msg: Any, n: int = 300) -> str:
    s = str(msg)
    return s if len(s) <= n else s[: n - 1] + "…"


# ---- sync_state keys (read by lyra-core; see docs/SYNC.md) ---------------------------------
class K:
    CURSOR = "cursor"
    LAST_SYNC_AT = "last_sync_at"
    LAST_RESULT = "last_result"           # ok|partial|failed|never
    LAST_ERRORS = "last_errors"           # list[str] of the last sync run
    CLAIMED = "claimed"
    CLAIM_CODE = "claim_code"
    CLAIM_EXPIRES_AT = "claim_expires_at"
    CLAIM_URL = "claim_url"
    OWNER_NAME = "owner_name"
    CLOUD_ONLINE = "cloud_online"
    LAST_HEARTBEAT_AT = "last_heartbeat_at"
    DELETION_POLICY = "deletion_policy"
    DEVICE_NAME = "device_name"
    LIBRARY_REVISION = "library_revision"
    REGISTERED = "registered"
    REGISTRATION_ERROR = "registration_error"   # str|None
    AGENT_STATE = "agent_state"                 # see SyncAgent states
    PENDING_CORRUPT = "pending_corrupt_track_ids"
    MISMATCHES = "hash_mismatches"              # {track_id: n}
    SAFE_RECONCILE = "safe_reconcile"           # next full snapshot never deletes (after re-claim)
    STORAGE_FULL = "storage_full"
