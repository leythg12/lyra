"""Minimal, thread-safe MPD text-protocol client (stdlib only).

Protocol summary (https://mpd.readthedocs.io/en/latest/protocol.html):

* On connect the server greets with ``OK MPD <version>\\n``.
* A command is one line: ``name arg1 "arg 2"\\n``. Arguments are always sent double-quoted here,
  with ``\\`` and ``"`` backslash-escaped, so any string (spaces, quotes, unicode) is safe.
  Newlines are rejected because the protocol cannot carry them.
* A response is a series of ``key: value`` lines terminated by ``OK`` or by
  ``ACK [error@command_listNum] {current_command} message_text``.
* Lists (playlistinfo, outputs, ...) are flat ``key: value`` streams; a new object starts whenever
  a key repeats (or a known "object start" key such as ``file`` / ``outputid`` appears).

The client keeps one command connection (guarded by a lock, connected lazily, re-established once
transparently if the socket broke) and a separate dedicated connection for ``idle`` so a monitor
thread can block in ``idle`` while other threads keep sending commands.
"""
from __future__ import annotations

import re
import select
import socket
import threading
import time
from typing import Iterable

_ACK_RE = re.compile(r"^ACK \[(\d+)@(\d+)\] \{([^}]*)\} ?(.*)$")
# Keys that always start a new object in list responses.
_OBJECT_START_KEYS = {"file", "directory", "playlist", "outputid", "partition", "mount", "neighbor"}
# Keys that may legitimately repeat inside one object (joined with "\n").
_MULTI_KEYS = {"attribute"}

ACK_ERROR_NOT_LIST = 1
ACK_ERROR_ARG = 2
ACK_ERROR_PASSWORD = 3
ACK_ERROR_PERMISSION = 4
ACK_ERROR_UNKNOWN = 5
ACK_ERROR_NO_EXIST = 50
ACK_ERROR_PLAYLIST_MAX = 51
ACK_ERROR_SYSTEM = 52
ACK_ERROR_PLAYLIST_LOAD = 53
ACK_ERROR_UPDATE_ALREADY = 54
ACK_ERROR_PLAYER_SYNC = 55
ACK_ERROR_EXIST = 56


class MPDError(Exception):
    """Any MPD failure. ``code``/``index``/``command`` are set for protocol ``ACK`` errors."""

    def __init__(self, message: str, code: int | None = None, index: int | None = None,
                 command: str | None = None):
        super().__init__(message)
        self.code = code
        self.index = index
        self.command = command


class MPDConnectionError(MPDError):
    """MPD is unreachable or the connection broke."""


def quote_arg(arg: object) -> str:
    if isinstance(arg, bool):
        arg = int(arg)
    if isinstance(arg, float):
        s = f"{arg:.3f}"
    else:
        s = str(arg)
    if "\n" in s or "\r" in s or "\0" in s:
        raise MPDError("MPD arguments must not contain newlines or NUL")
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_command(name: str, *args: object) -> bytes:
    if not re.fullmatch(r"[a-z_]+", name):
        raise MPDError(f"invalid MPD command name {name!r}")
    parts = [name] + [quote_arg(a) for a in args if a is not None]
    return (" ".join(parts) + "\n").encode("utf-8")


def parse_pairs(lines: Iterable[str]) -> list[dict[str, str]]:
    """Group ``key: value`` lines into objects (see module docstring)."""
    out: list[dict[str, str]] = []
    cur: dict[str, str] | None = None
    for line in lines:
        key, sep, value = line.partition(": ")
        if not sep:
            continue
        if key in _MULTI_KEYS and cur is not None:
            cur[key] = cur[key] + "\n" + value if key in cur else value
            continue
        if cur is None or key in cur or (key in _OBJECT_START_KEYS and cur):
            cur = {}
            out.append(cur)
        cur[key] = value
    return out


def parse_ack(line: str) -> MPDError:
    m = _ACK_RE.match(line)
    if not m:
        return MPDError(line)
    return MPDError(m.group(4) or line, code=int(m.group(1)), index=int(m.group(2)),
                    command=m.group(3))


class _Conn:
    """One socket connection to MPD."""

    def __init__(self, host: str, port: int, timeout: float):
        try:
            if host.startswith("/"):  # unix socket path
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # type: ignore[attr-defined]
                sock.settimeout(timeout)
                sock.connect(host)
            else:
                sock = socket.create_connection((host, port), timeout=timeout)
        except OSError as e:
            raise MPDConnectionError(f"cannot connect to MPD at {host}:{port}: {e}") from e
        self.sock = sock
        self.timeout = timeout
        self.rfile = sock.makefile("rb")
        greeting = self.readline()
        if not greeting.startswith("OK MPD "):
            self.close()
            raise MPDConnectionError(f"unexpected MPD greeting {greeting!r}")
        self.version = greeting[7:].strip()

    def readline(self) -> str:
        try:
            raw = self.rfile.readline()
        except (OSError, ValueError) as e:
            raise MPDConnectionError(f"MPD read failed: {e}") from e
        if not raw:
            raise MPDConnectionError("MPD closed the connection")
        if not raw.endswith(b"\n"):
            raise MPDConnectionError("truncated MPD response")
        return raw[:-1].decode("utf-8", errors="replace")

    def send(self, data: bytes) -> None:
        try:
            self.sock.sendall(data)
        except OSError as e:
            raise MPDConnectionError(f"MPD write failed: {e}") from e

    def read_response(self) -> list[str]:
        lines: list[str] = []
        while True:
            line = self.readline()
            if line == "OK":
                return lines
            if line.startswith("ACK "):
                raise parse_ack(line)
            if line == "list_OK":
                lines.append("\x00list_OK")
                continue
            lines.append(line)

    def close(self) -> None:
        for f in (self.rfile, self.sock):
            try:
                f.close()
            except OSError:
                pass


class MPDClient:
    """Thread-safe MPD client. All public methods raise :class:`MPDError` on failure."""

    def __init__(self, host: str = "127.0.0.1", port: int = 6600, timeout: float = 5.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self._lock = threading.RLock()
        self._conn: _Conn | None = None
        self._idle_lock = threading.Lock()
        self._idle_conn: _Conn | None = None
        self._closed = False
        # fail fast for a moment after a failed connect, so a down MPD does not make every
        # caller (UI polling every 2 s, several calls per request) wait for a connect timeout
        self.retry_interval = 1.0
        self._down_until = 0.0

    # ---- connection handling -------------------------------------------------------------
    @property
    def connected(self) -> bool:
        return self._conn is not None

    def _open(self) -> _Conn:
        now = time.monotonic()
        if now < self._down_until:
            raise MPDConnectionError(f"MPD at {self.host}:{self.port} unreachable (retrying shortly)")
        try:
            return _Conn(self.host, self.port, self.timeout)
        except MPDConnectionError:
            self._down_until = time.monotonic() + self.retry_interval
            raise

    def _ensure(self) -> _Conn:
        if self._conn is None:
            self._conn = self._open()
        return self._conn

    def _drop(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _roundtrip(self, payload: bytes) -> list[str]:
        """Send and read one response, reconnecting once if the socket turned out to be dead."""
        with self._lock:
            self._closed = False
            for attempt in (0, 1):
                fresh = self._conn is None
                conn = self._ensure()
                try:
                    conn.send(payload)
                    return conn.read_response()
                except MPDConnectionError:
                    self._drop()
                    if attempt == 1 or fresh:
                        raise
                except MPDError:
                    raise
                except socket.timeout as e:  # pragma: no cover - defensive
                    self._drop()
                    raise MPDConnectionError(f"MPD timed out: {e}") from e
            raise MPDConnectionError("unreachable")  # pragma: no cover

    def command(self, name: str, *args: object) -> list[dict[str, str]]:
        return parse_pairs(self._roundtrip(build_command(name, *args)))

    def command_lines(self, name: str, *args: object) -> list[str]:
        return self._roundtrip(build_command(name, *args))

    def command_dict(self, name: str, *args: object) -> dict[str, str]:
        """For single-object responses (status, currentsong, stats): one flat dict."""
        out: dict[str, str] = {}
        for line in self._roundtrip(build_command(name, *args)):
            key, sep, value = line.partition(": ")
            if sep:
                out[key] = value
        return out

    def command_list(self, commands: list[tuple]) -> None:
        """Run several commands atomically (``command_list_begin``). Raises on the first ACK
        with ``MPDError.index`` = position of the failing command in ``commands``."""
        if not commands:
            return
        body = b"command_list_begin\n" + b"".join(build_command(c[0], *c[1:]) for c in commands) \
            + b"command_list_end\n"
        self._roundtrip(body)

    # ---- typed helpers -------------------------------------------------------------------
    def ping(self) -> None:
        self.command("ping")

    def status(self) -> dict:
        return self.command_dict("status")

    def currentsong(self) -> dict:
        return self.command_dict("currentsong")

    def stats(self) -> dict:
        return self.command_dict("stats")

    def outputs(self) -> list[dict]:
        return self.command("outputs")

    def enableoutput(self, id: int) -> None:
        self.command("enableoutput", int(id))

    def disableoutput(self, id: int) -> None:
        self.command("disableoutput", int(id))

    def play(self, pos: int | None = None) -> None:
        self.command("play", *(() if pos is None else (int(pos),)))

    def pause(self, state: int) -> None:
        self.command("pause", 1 if state else 0)

    def stop(self) -> None:
        self.command("stop")

    def next(self) -> None:
        self.command("next")

    def previous(self) -> None:
        self.command("previous")

    def seek(self, pos: int, seconds: float) -> None:
        """Seek to ``seconds`` in queue entry ``pos`` (starts playback if stopped)."""
        self.command("seek", int(pos), float(max(0.0, seconds)))

    def seekcur(self, seconds: float) -> None:
        self.command("seekcur", float(max(0.0, seconds)))

    def setvol(self, v: int) -> None:
        self.command("setvol", max(0, min(100, int(v))))

    def random(self, on: int) -> None:
        self.command("random", 1 if on else 0)

    def repeat(self, on: int) -> None:
        self.command("repeat", 1 if on else 0)

    def single(self, on: int) -> None:
        self.command("single", 1 if on else 0)

    def consume(self, on: int) -> None:
        self.command("consume", 1 if on else 0)

    def crossfade(self, s: int) -> None:
        self.command("crossfade", max(0, int(s)))

    def clearerror(self) -> None:
        self.command("clearerror")

    def clear(self) -> None:
        self.command("clear")

    def add(self, uri: str) -> None:
        self.command("add", uri)

    def add_many(self, uris: list[str], chunk: int = 200) -> list[int]:
        """Add many URIs using command lists. Returns indices (into ``uris``) that MPD rejected;
        the others were added in order."""
        failed: list[int] = []
        i = 0
        while i < len(uris):
            batch = uris[i:i + chunk]
            try:
                self.command_list([("add", u) for u in batch])
                i += len(batch)
            except MPDConnectionError:
                raise
            except MPDError as e:
                bad = e.index if e.index is not None and 0 <= e.index < len(batch) else 0
                failed.append(i + bad)
                i += bad + 1
        return failed

    def delete(self, pos: int) -> None:
        self.command("delete", int(pos))

    def playlistinfo(self) -> list[dict]:
        return self.command("playlistinfo")

    def update(self, uri: str | None = None) -> str | None:
        return self.command_dict("update", *(() if uri is None else (uri,))).get("updating_db")

    # ---- idle (dedicated connection) -----------------------------------------------------
    def idle(self, *subsystems: str, timeout: float | None = None) -> list[str]:
        """Block until one of ``subsystems`` changes (all if empty) or ``timeout`` elapses.

        Returns the list of changed subsystems (empty on timeout). Uses its own connection so
        it never blocks regular commands. Raises :class:`MPDConnectionError` if MPD is down.
        """
        with self._idle_lock:
            if self._idle_conn is None:
                self._idle_conn = self._open()
            conn = self._idle_conn
            try:
                conn.send(build_command("idle", *subsystems))
                if timeout is not None:
                    ready, _, _ = select.select([conn.sock], [], [], max(0.0, timeout))
                    if not ready:
                        conn.send(b"noidle\n")
                conn.sock.settimeout(None if timeout is None else max(timeout, self.timeout))
                try:
                    lines = conn.read_response()
                finally:
                    conn.sock.settimeout(self.timeout)
            except (MPDConnectionError, OSError, ValueError) as e:
                self._close_idle()
                if isinstance(e, MPDConnectionError):
                    raise
                raise MPDConnectionError(f"MPD idle failed: {e}") from e
            return [ln.partition(": ")[2] for ln in lines if ln.startswith("changed: ")]

    def _close_idle(self) -> None:
        if self._idle_conn is not None:
            self._idle_conn.close()
            self._idle_conn = None

    def close(self) -> None:
        with self._lock:
            self._drop()
        # Do not wait for a blocked idle(): shut its socket down so it returns immediately.
        conn = self._idle_conn
        if conn is not None:
            try:
                conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()
        self._idle_conn = None
