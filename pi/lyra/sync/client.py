"""LYRA cloud HTTP client (stdlib ``http.client``), used only by lyra-sync.

* Bearer device token, ``User-Agent: LYRA-OS/<version>``, JSON helpers.
* Separate connect (10 s) and read (30 s) timeouts.
* HTTPS certificate verification is always on (``ssl.create_default_context()``); there is no
  option to disable it.
* Typed exceptions so callers can react: :class:`Unauthorized`, :class:`Forbidden`,
  :class:`Conflict`, :class:`RateLimited`, :class:`ServerError`, :class:`NetworkError`, ...
* :meth:`CloudClient.download` streams a body in 256 KiB chunks to a file object (constant
  memory) and resumes with ``Range: bytes=N-`` (206); if the server ignores the range (200) the
  file is truncated and the download restarts from byte 0.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import os
import re
import ssl
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Callable, Optional

try:
    from ..config import VERSION
except ImportError:  # pragma: no cover
    VERSION = "0.0.0"

log = logging.getLogger("lyra.sync.client")

CHUNK_SIZE = 256 * 1024
MAX_JSON_BYTES = 32 * 1024 * 1024


# ---- exceptions ---------------------------------------------------------------------------
class CloudError(Exception):
    """Base class for every failure talking to the cloud."""

    def __init__(self, message: str, status: Optional[int] = None, code: Optional[str] = None):
        super().__init__(message)
        self.status = status
        self.code = code


class NetworkError(CloudError):
    """DNS, connect, TLS, timeout, reset or truncated body. Always retryable."""


class BadResponse(CloudError):
    """2xx with an unusable body (invalid JSON, wrong Content-Range, too many bytes)."""


class HTTPError(CloudError):
    """Non-2xx response not covered by a more specific subclass."""


class Unauthorized(HTTPError):
    pass


class Forbidden(HTTPError):
    pass


class NotFound(HTTPError):
    pass


class Conflict(HTTPError):
    pass


class RangeNotSatisfiable(HTTPError):
    pass


class RateLimited(HTTPError):
    def __init__(self, message: str, retry_after: float, status: int = 429, code: Optional[str] = None):
        super().__init__(message, status, code)
        self.retry_after = retry_after


class ServerError(HTTPError):
    pass


class DownloadCancelled(Exception):
    """Raised by :meth:`CloudClient.download` when ``should_stop()`` returned True."""


def _error_for(status: int, raw: bytes, headers: Any) -> CloudError:
    code = None
    message = f"HTTP {status}"
    try:
        body = json.loads(raw.decode("utf-8")) if raw else None
        if isinstance(body, dict) and isinstance(body.get("error"), dict):
            code = body["error"].get("code")
            message = f"HTTP {status} {code}: {body['error'].get('message', '')}".strip()
    except (ValueError, UnicodeDecodeError):
        pass
    if status == 401:
        return Unauthorized(message, status, code)
    if status == 403:
        return Forbidden(message, status, code)
    if status == 404:
        return NotFound(message, status, code)
    if status == 409:
        return Conflict(message, status, code)
    if status == 416:
        return RangeNotSatisfiable(message, status, code)
    if status == 429:
        ra = 60.0
        try:
            ra = max(1.0, float(headers.get("Retry-After") or 60))
        except (TypeError, ValueError):
            pass
        return RateLimited(message, ra, status, code)
    if status >= 500:
        return ServerError(message, status, code)
    return HTTPError(message, status, code)


@dataclass
class DownloadResult:
    status: int
    restarted: bool             # server ignored Range -> file rewritten from byte 0
    start_offset: int           # offset the body started at
    written: int                # bytes written in this call
    total_size: Optional[int]   # full resource size if known
    content_type: Optional[str]
    headers: dict[str, str] = field(default_factory=dict)


INSECURE_ENV = "LYRA_ALLOW_INSECURE_HTTP"


def insecure_http_allowed(host: str) -> bool:
    """Plain HTTP is only for a local/dev cloud: loopback hosts, or an explicit env opt-in."""
    if os.environ.get(INSECURE_ENV) == "1":
        return True
    h = host.strip("[]").lower()
    if h == "localhost" or h.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$")


class CloudClient:
    def __init__(self, api_base: str, token: Optional[str] = None, *, version: str = VERSION,
                 connect_timeout: float = 10.0, read_timeout: float = 30.0,
                 ssl_context: Optional[ssl.SSLContext] = None):
        u = urllib.parse.urlsplit(api_base)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError(f"invalid api base url: {api_base!r}")
        if u.scheme == "http" and not insecure_http_allowed(u.hostname):
            # The device bearer token must never travel in clear text over a real network.
            raise ValueError(f"refusing plain http:// cloud URL for non-loopback host {u.hostname!r} "
                             f"(use https://, or set {INSECURE_ENV}=1 for a development cloud)")
        self.scheme = u.scheme
        self.host = u.hostname
        self.port = u.port
        self.base_path = u.path.rstrip("/")
        self.token = token
        self.user_agent = f"LYRA-OS/{version}"
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        # Certificate + hostname verification always on. A custom context (e.g. a pinned CA for
        # tests) may be passed, but it is never downgraded here.
        self._ssl = ssl_context or ssl.create_default_context()
        if self.scheme == "https":
            self._ssl.check_hostname = True
            self._ssl.verify_mode = ssl.CERT_REQUIRED

    # ---- low level ----------------------------------------------------------------------
    def _connection(self) -> http.client.HTTPConnection:
        if self.scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                self.host, self.port, timeout=self.connect_timeout, context=self._ssl)
        else:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=self.connect_timeout)
        conn.connect()
        if conn.sock is not None:
            conn.sock.settimeout(self.read_timeout)
        return conn

    def _headers(self, auth: bool, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
        h = {"User-Agent": self.user_agent, "Accept": "application/json"}
        if auth and self.token:
            h["Authorization"] = f"Bearer {self.token}"
        if extra:
            h.update(extra)
        return h

    def _send(self, method: str, path: str, body: Optional[bytes], headers: dict[str, str]):
        conn = None
        try:
            conn = self._connection()
            conn.request(method, self.base_path + path, body=body, headers=headers)
            resp = conn.getresponse()
            return conn, resp
        except (OSError, http.client.HTTPException) as e:
            if conn is not None:
                conn.close()
            raise NetworkError(f"{method} {path}: {type(e).__name__}: {e}") from e

    # ---- JSON ---------------------------------------------------------------------------
    def request(self, method: str, path: str, body: Any = None, *, auth: bool = True) -> Any:
        data = None
        extra = {}
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode("utf-8")
            extra["Content-Type"] = "application/json"
        conn, resp = self._send(method, path, data, self._headers(auth, extra))
        try:
            try:
                raw = resp.read(MAX_JSON_BYTES + 1)
            except (OSError, http.client.HTTPException) as e:
                raise NetworkError(f"{method} {path}: reading body: {e}") from e
            if resp.length:  # body truncated by a dropped connection
                raise NetworkError(f"{method} {path}: connection closed early")
        finally:
            conn.close()
        if len(raw) > MAX_JSON_BYTES:
            raise BadResponse(f"{method} {path}: response too large", resp.status)
        if 200 <= resp.status < 300:
            if not raw:
                return None
            try:
                return json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as e:
                raise BadResponse(f"{method} {path}: invalid JSON", resp.status) from e
        raise _error_for(resp.status, raw, resp.headers)

    def get_json(self, path: str, params: Optional[dict[str, Any]] = None, *, auth: bool = True) -> Any:
        if params:
            path = path + "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        return self.request("GET", path, auth=auth)

    def post_json(self, path: str, body: Any = None, *, auth: bool = True) -> Any:
        return self.request("POST", path, body if body is not None else {}, auth=auth)

    # ---- streaming download -----------------------------------------------------------------
    def download(self, path: str, fileobj: BinaryIO, *, offset: int = 0,
                 on_chunk: Optional[Callable[[bytes], None]] = None,
                 on_restart: Optional[Callable[[], None]] = None,
                 should_stop: Optional[Callable[[], bool]] = None,
                 max_bytes: Optional[int] = None) -> DownloadResult:
        """Stream ``path`` into ``fileobj`` starting at ``offset``.

        ``fileobj`` must be opened ``r+b``/``a+b``-like (seekable, truncatable). On 206 the body is
        appended at ``offset``; on 200 the file is truncated and ``on_restart`` is called so the
        caller can reset its hasher. Bytes already written stay in the file when a
        :class:`NetworkError` or :class:`DownloadCancelled` is raised, so the next call resumes.
        ``max_bytes`` caps the final file size (protects against a server sending too much).
        """
        extra = {"Accept": "*/*", "Accept-Encoding": "identity"}
        if offset > 0:
            extra["Range"] = f"bytes={offset}-"
        conn, resp = self._send("GET", path, None, self._headers(True, extra))
        try:
            if not (200 <= resp.status < 300):
                try:
                    raw = resp.read(64 * 1024)
                except (OSError, http.client.HTTPException):
                    raw = b""
                raise _error_for(resp.status, raw, resp.headers)
            headers = {k.lower(): v for k, v in resp.getheaders()}
            restarted = False
            total: Optional[int] = None
            if resp.status == 206:
                m = _CONTENT_RANGE_RE.match(headers.get("content-range", "").strip())
                if not m or int(m.group(1)) != offset:
                    raise BadResponse(f"GET {path}: unexpected Content-Range "
                                      f"{headers.get('content-range')!r} for offset {offset}", 206)
                if m.group(3) != "*":
                    total = int(m.group(3))
                start = offset
            else:
                if offset > 0:
                    restarted = True
                    log.info("server ignored Range for %s; restarting from 0", path)
                    if on_restart:
                        on_restart()
                start = 0
                if resp.length is not None:
                    total = resp.length
            fileobj.seek(start)
            fileobj.truncate()
            written = 0
            try:
                while True:
                    if should_stop and should_stop():
                        raise DownloadCancelled(path)
                    chunk = resp.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    if max_bytes is not None and start + written + len(chunk) > max_bytes:
                        raise BadResponse(f"GET {path}: more bytes than expected ({max_bytes})", resp.status)
                    fileobj.write(chunk)
                    written += len(chunk)
                    if on_chunk:
                        on_chunk(chunk)
            except (OSError, http.client.HTTPException) as e:
                raise NetworkError(f"GET {path}: {type(e).__name__}: {e}") from e
            finally:
                fileobj.flush()
            if resp.length:  # Content-Length not satisfied: connection dropped mid-body
                raise NetworkError(f"GET {path}: connection closed after {written} bytes "
                                   f"({resp.length} missing)")
            return DownloadResult(resp.status, restarted, start, written, total,
                                  headers.get("content-type"), headers)
        finally:
            conn.close()
