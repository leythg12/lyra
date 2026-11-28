"""Update checks and bundle downloads with the device identity (``lyra.sync.client.CloudClient``).

Endpoints (docs/V04_CONTRACTS.md, "Cloud update endpoints"):

* ``GET /api/v1/device/updates/latest?channel=&current=`` -> ``{available, release|null}``
* ``GET /api/v1/device/updates/<version>/bundle`` (Range/206 resume, ``ETag: "<sha256>"``)

The root updater reads the device credentials from ``/var/lib/lyra/device`` (same files lyra-sync
uses). The download URL from the cloud is only accepted as a path below the configured API base
for exactly that version; it can never point the device at another host.
"""
from __future__ import annotations

import logging
import re
from typing import Any, BinaryIO, Callable, Optional

from ..config import Config, load_config
from ..device.identity import load_identity
from ..sync.client import CloudClient, CloudError, Forbidden, NetworkError, NotFound, Unauthorized
from .util import SHA256_RE, UpdateError, is_version

log = logging.getLogger("lyra.update.cloud")
BUNDLE_PATH_RE = re.compile(r"^/device/updates/(\d+\.\d+\.\d+)/bundle$")


def _err(e: CloudError) -> UpdateError:
    if isinstance(e, NetworkError):
        return UpdateError(f"cloud not reachable: {e}", "offline")
    if isinstance(e, (Unauthorized, Forbidden)):
        return UpdateError("this LYRA is not claimed or its credentials were rejected by the cloud", "not_claimed")
    if isinstance(e, NotFound):
        return UpdateError(f"not found on the cloud: {e}", "not_found")
    return UpdateError(f"cloud error: {e}", "cloud_error")


def validate_release(rel: Any) -> dict:
    if not isinstance(rel, dict):
        raise UpdateError("invalid release info from the cloud", "cloud_error")
    v = rel.get("version")
    if not is_version(v):
        raise UpdateError("invalid release version from the cloud", "cloud_error")
    if rel.get("channel") not in ("stable", "beta"):
        raise UpdateError("invalid release channel from the cloud", "cloud_error")
    sha = rel.get("sha256")
    if not isinstance(sha, str) or not SHA256_RE.match(sha.lower()):
        raise UpdateError("invalid release sha256 from the cloud", "cloud_error")
    size = rel.get("size_bytes")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise UpdateError("invalid release size from the cloud", "cloud_error")
    out = {"version": v, "channel": rel["channel"], "sha256": sha.lower(), "size_bytes": size,
           "min_compatible_version": rel.get("min_compatible_version") if is_version(rel.get("min_compatible_version")) else None,
           "requires_reboot": bool(rel.get("requires_reboot")),
           "changelog": rel.get("changelog") if isinstance(rel.get("changelog"), str) else "",
           "published_at": rel.get("published_at") if isinstance(rel.get("published_at"), str) else None,
           "url": rel.get("url") if isinstance(rel.get("url"), str) else f"/api/v1/device/updates/{v}/bundle"}
    return out


class UpdateCloud:
    def __init__(self, client: CloudClient):
        self.client = client

    @classmethod
    def from_device(cls, config: Config | None = None) -> "UpdateCloud":
        config = config or load_config()
        ident = load_identity(config.paths)
        if ident is None:
            raise UpdateError("device identity missing (first boot not finished?)", "not_claimed")
        from ..config import VERSION
        return cls(CloudClient(config.api_base, ident.token, version=VERSION, read_timeout=60.0))

    def latest(self, channel: str, current: str) -> dict:
        try:
            r = self.client.get_json("/device/updates/latest", {"channel": channel, "current": current})
        except CloudError as e:
            raise _err(e) from None
        if not isinstance(r, dict) or not isinstance(r.get("available"), bool):
            raise UpdateError("invalid update response from the cloud", "cloud_error")
        rel = r.get("release")
        if not r["available"] or rel is None:
            return {"available": False, "release": None}
        return {"available": True, "release": validate_release(rel)}

    def bundle_path(self, release: dict) -> str:
        url = release.get("url") or ""
        base = self.client.base_path  # e.g. "/api/v1"
        path = url[len(base):] if base and url.startswith(base + "/") else url
        m = BUNDLE_PATH_RE.match(path)
        if not m or m.group(1) != release["version"]:
            raise UpdateError(f"refusing unexpected bundle URL {url!r}", "cloud_error")
        return path

    def download(self, release: dict, fileobj: BinaryIO, offset: int, *,
                 on_chunk: Optional[Callable[[bytes], None]] = None,
                 should_stop: Optional[Callable[[], bool]] = None) -> None:
        try:
            self.client.download(self.bundle_path(release), fileobj, offset=offset, on_chunk=on_chunk,
                                 should_stop=should_stop, max_bytes=release["size_bytes"])
        except CloudError as e:
            raise _err(e) from None
