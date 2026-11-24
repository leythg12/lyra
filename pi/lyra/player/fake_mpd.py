"""In-process fake MPD (and a tiny TCP server speaking the MPD protocol on top of it).

``FakeMPD`` has the same public surface as :class:`lyra.player.mpd_client.MPDClient` and
simulates playback time with an injectable clock, two outputs (``analog`` id 0 enabled,
``bluetooth`` id 1 disabled), ``random``/``repeat``/``single`` semantics, and error injection:

* ``missing_uris`` — ``add`` fails with ``ACK [50@0] {add} No such directory`` (not in MPD's DB).
* ``corrupt_uris`` — when playback reaches the song, MPD's decoder "fails": ``status`` reports
  ``error: Failed to decode <uri>`` and the fake skips to the next song (like MPD does).
* ``down = True`` — every call raises :class:`MPDConnectionError` (MPD stopped/restarting);
  :meth:`restart` simulates a fresh MPD process (empty queue, stopped).

``FakeMPDServer`` exposes a ``FakeMPD`` over TCP so the real client's protocol code can be tested,
and so ``lyra-core`` can run against it in development (``mpd_backend = fake`` uses the
in-process fake directly).
"""
from __future__ import annotations

import random as _random
import select
import socket
import threading
import time
from pathlib import Path
from typing import Callable

from .mpd_client import MPDConnectionError, MPDError

DEFAULT_DURATION_S = 180.0


class FakeMPD:
    def __init__(self, clock: Callable[[], float] = time.monotonic, music_root: Path | str | None = None,
                 durations: dict[str, float] | None = None, seed: int = 1234):
        self.clock = clock
        self.music_root = Path(music_root) if music_root else None
        self.durations: dict[str, float] = dict(durations or {})
        self.default_duration = DEFAULT_DURATION_S
        self.missing_uris: set[str] = set()
        self.corrupt_uris: set[str] = set()
        self.down = False
        self.calls: list[tuple] = []
        self.rng = _random.Random(seed)
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._pending: set[str] = set()
        self.outputs_list = [
            {"outputid": "0", "outputname": "analog", "plugin": "alsa", "outputenabled": "1"},
            {"outputid": "1", "outputname": "bluetooth", "plugin": "alsa", "outputenabled": "0"},
        ]
        self.volume = 100
        self.xfade = 0
        self.update_jobs = 0
        self._reset_player()

    # ---- simulation helpers ------------------------------------------------------------
    def _reset_player(self) -> None:
        self.queue: list[dict] = []
        self.state = "stop"
        self.pos: int | None = None
        self.elapsed = 0.0
        self._last = self.clock()
        self.random_on = 0
        self.repeat_on = 0
        self.single_on = 0
        self.consume_on = 0
        self.error: str | None = None
        self.playlist_version = 1
        self._next_id = 1
        self._history: list[int] = []
        self._played: set[int] = set()

    def restart(self) -> None:
        """Simulate an MPD restart that lost its queue (no state_file)."""
        with self._lock:
            self._reset_player()
            self.down = False
            self._changed("playlist", "player", "options")

    def _check(self, name: str, *args) -> None:
        if self.down:
            raise MPDConnectionError("fake MPD is down")
        self.calls.append((name,) + args)

    def _changed(self, *subs: str) -> None:
        self._pending.update(subs)
        self._cond.notify_all()

    def duration_of(self, uri: str) -> float:
        return float(self.durations.get(uri, self.default_duration))

    def _advance(self) -> None:
        now = self.clock()
        dt, self._last = now - self._last, now
        if self.state != "play" or self.pos is None:
            return
        self.elapsed += max(0.0, dt)
        guard = 0
        while self.state == "play" and self.pos is not None and guard < 10000:
            guard += 1
            dur = self.queue[self.pos]["duration"]
            if self.elapsed < dur:
                break
            over = self.elapsed - dur
            self._auto_next()
            self.elapsed = over if self.state == "play" else 0.0

    def _start(self, pos: int) -> None:
        """Begin playing queue entry ``pos`` (handles corrupt-file injection)."""
        guard = 0
        while guard <= len(self.queue):
            guard += 1
            self.pos = pos
            self.elapsed = 0.0
            self.state = "play"
            self._history.append(pos)
            self._played.add(pos)
            uri = self.queue[pos]["file"]
            if uri not in self.corrupt_uris:
                break
            self.error = f"Failed to decode {uri}"
            nxt = self._choose_next(user=True)
            if nxt is None:
                self.state = "stop"
                break
            pos = nxt
        self._changed("player")

    def _choose_next(self, user: bool) -> int | None:
        if not self.queue or self.pos is None:
            return None
        n = len(self.queue)
        if not user and self.single_on:
            return self.pos if self.repeat_on else None
        if self.random_on:
            left = [i for i in range(n) if i not in self._played]
            if not left:
                if not self.repeat_on:
                    return None
                self._played = set()
                left = [i for i in range(n) if i != self.pos] or [self.pos]
            return self.rng.choice(left)
        if self.pos + 1 < n:
            return self.pos + 1
        return 0 if self.repeat_on else None

    def _auto_next(self) -> None:
        nxt = self._choose_next(user=False)
        if nxt is None:
            self.state = "stop"
            self.elapsed = 0.0
            self._changed("player")
            return
        self._start(nxt)

    # ---- MPDClient-compatible API ------------------------------------------------------
    def command(self, name: str, *args) -> list[dict[str, str]]:
        fn = getattr(self, name, None)
        if fn is None or name.startswith("_") or name in ("command", "close", "restart", "idle"):
            raise MPDError(f'unknown command "{name}"', code=5, command=name)
        res = fn(*args)
        if res is None:
            return []
        if isinstance(res, dict):
            return [res] if res else []
        if isinstance(res, list):
            return res
        return [{"value": str(res)}]

    def ping(self) -> None:
        with self._lock:
            self._check("ping")

    def status(self) -> dict:
        with self._lock:
            self._check("status")
            self._advance()
            st = {
                "volume": str(self.volume), "repeat": str(self.repeat_on), "random": str(self.random_on),
                "single": str(self.single_on), "consume": str(self.consume_on),
                "playlist": str(self.playlist_version), "playlistlength": str(len(self.queue)),
                "xfade": str(self.xfade), "state": self.state,
            }
            if self.pos is not None and self.queue:
                song = self.queue[self.pos]
                st["song"] = str(self.pos)
                st["songid"] = str(song["id"])
                if self.state != "stop":
                    st["elapsed"] = f"{self.elapsed:.3f}"
                    st["duration"] = f"{song['duration']:.3f}"
                    st["time"] = f"{int(self.elapsed)}:{int(song['duration'])}"
            if self.update_jobs:
                st["updating_db"] = str(self.update_jobs)
            if self.error:
                st["error"] = self.error
            return st

    def currentsong(self) -> dict:
        with self._lock:
            self._check("currentsong")
            self._advance()
            if self.pos is None or not self.queue:
                return {}
            return self._song_dict(self.pos)

    def _song_dict(self, pos: int) -> dict:
        s = self.queue[pos]
        return {"file": s["file"], "Time": str(int(s["duration"])), "duration": f"{s['duration']:.3f}",
                "Pos": str(pos), "Id": str(s["id"])}

    def stats(self) -> dict:
        with self._lock:
            self._check("stats")
            return {"uptime": "1", "songs": str(len(self.queue))}

    def outputs(self) -> list[dict]:
        with self._lock:
            self._check("outputs")
            return [dict(o) for o in self.outputs_list]

    def _output(self, id: int) -> dict:
        for o in self.outputs_list:
            if int(o["outputid"]) == int(id):
                return o
        raise MPDError("No such audio output", code=50, command="enableoutput")

    def enableoutput(self, id: int) -> None:
        with self._lock:
            self._check("enableoutput", int(id))
            self._output(id)["outputenabled"] = "1"
            self._changed("output")

    def disableoutput(self, id: int) -> None:
        with self._lock:
            self._check("disableoutput", int(id))
            self._output(id)["outputenabled"] = "0"
            self._changed("output")

    def play(self, pos: int | None = None) -> None:
        with self._lock:
            self._check("play", pos)
            self._advance()
            if pos is None:
                if self.state == "pause":
                    self.state = "play"
                    self._changed("player")
                    return
                if self.state == "play":
                    return
                pos = self.pos if self.pos is not None else 0
            pos = int(pos)
            if not 0 <= pos < len(self.queue):
                raise MPDError("Bad song index", code=2, command="play")
            self._start(pos)

    def pause(self, state: int) -> None:
        with self._lock:
            self._check("pause", state)
            self._advance()
            if state and self.state == "play":
                self.state = "pause"
            elif not state and self.state == "pause":
                self.state = "play"
            self._changed("player")

    def stop(self) -> None:
        with self._lock:
            self._check("stop")
            self._advance()
            self.state = "stop"
            self.elapsed = 0.0
            self._changed("player")

    def next(self) -> None:
        with self._lock:
            self._check("next")
            self._advance()
            if self.state == "stop":
                return
            nxt = self._choose_next(user=True)
            if nxt is None:
                self.state = "stop"
                self.elapsed = 0.0
                self._changed("player")
            else:
                self._start(nxt)

    def previous(self) -> None:
        with self._lock:
            self._check("previous")
            self._advance()
            if self.state == "stop" or self.pos is None:
                return
            if self.random_on and len(self._history) >= 2:
                self._history.pop()
                prev = self._history.pop()
            elif self.pos > 0:
                prev = self.pos - 1
            else:
                prev = len(self.queue) - 1 if self.repeat_on else 0
            self._start(prev)

    def seek(self, pos: int, seconds: float) -> None:
        with self._lock:
            self._check("seek", pos, seconds)
            pos = int(pos)
            if not 0 <= pos < len(self.queue):
                raise MPDError("Bad song index", code=2, command="seek")
            self._advance()
            self._start(pos)
            if self.pos == pos and self.state == "play":
                self.elapsed = max(0.0, min(float(seconds), self.queue[pos]["duration"]))

    def seekcur(self, seconds: float) -> None:
        with self._lock:
            self._check("seekcur", seconds)
            self._advance()
            if self.state == "stop" or self.pos is None:
                raise MPDError("Not playing", code=55, command="seekcur")
            self.elapsed = max(0.0, min(float(seconds), self.queue[self.pos]["duration"]))
            self._changed("player")

    def setvol(self, v: int) -> None:
        with self._lock:
            self._check("setvol", v)
            self.volume = max(0, min(100, int(v)))
            self._changed("mixer")

    def random(self, on: int) -> None:
        with self._lock:
            self._check("random", on)
            self.random_on = 1 if int(on) else 0
            self._played = {self.pos} if self.pos is not None else set()
            self._changed("options")

    def repeat(self, on: int) -> None:
        with self._lock:
            self._check("repeat", on)
            self.repeat_on = 1 if int(on) else 0
            self._changed("options")

    def single(self, on: int) -> None:
        with self._lock:
            self._check("single", on)
            self.single_on = 1 if int(on) else 0
            self._changed("options")

    def consume(self, on: int) -> None:
        with self._lock:
            self._check("consume", on)
            self.consume_on = 1 if int(on) else 0
            self._changed("options")

    def crossfade(self, s: int) -> None:
        with self._lock:
            self._check("crossfade", s)
            self.xfade = max(0, int(s))
            self._changed("options")

    def clearerror(self) -> None:
        with self._lock:
            self._check("clearerror")
            self.error = None

    def clear(self) -> None:
        with self._lock:
            self._check("clear")
            self.queue = []
            self.state = "stop"
            self.pos = None
            self.elapsed = 0.0
            self._history = []
            self._played = set()
            self.playlist_version += 1
            self._changed("playlist", "player")

    def _known(self, uri: str) -> bool:
        if uri in self.missing_uris:
            return False
        if self.music_root is not None:
            return (self.music_root / uri).is_file()
        return True

    def add(self, uri: str) -> None:
        with self._lock:
            self._check("add", uri)
            if not self._known(uri):
                raise MPDError("No such directory", code=50, command="add")
            self.queue.append({"file": uri, "id": self._next_id, "duration": self.duration_of(uri)})
            self._next_id += 1
            self.playlist_version += 1
            self._changed("playlist")

    def add_many(self, uris: list[str], chunk: int = 200) -> list[int]:
        failed = []
        for i, u in enumerate(uris):
            try:
                self.add(u)
            except MPDConnectionError:
                raise
            except MPDError:
                failed.append(i)
        return failed

    def command_list(self, commands: list[tuple]) -> None:
        for i, c in enumerate(commands):
            try:
                self.command(c[0], *c[1:])
            except MPDConnectionError:
                raise
            except MPDError as e:
                e.index = i
                raise

    def delete(self, pos: int) -> None:
        with self._lock:
            self._check("delete", pos)
            pos = int(pos)
            if not 0 <= pos < len(self.queue):
                raise MPDError("Bad song index", code=2, command="delete")
            self._advance()
            del self.queue[pos]
            self.playlist_version += 1
            self._history = [h if h < pos else h - 1 for h in self._history if h != pos]
            self._played = {h if h < pos else h - 1 for h in self._played if h != pos}
            if self.pos is not None:
                if pos < self.pos:
                    self.pos -= 1
                elif pos == self.pos:
                    if self.pos >= len(self.queue):
                        self.pos = None if not self.queue else len(self.queue) - 1
                        self.state = "stop"
                        self.elapsed = 0.0
                    elif self.state != "stop":
                        self._start(self.pos)
            self._changed("playlist", "player")

    def playlistinfo(self) -> list[dict]:
        with self._lock:
            self._check("playlistinfo")
            return [self._song_dict(i) for i in range(len(self.queue))]

    def update(self, uri: str | None = None) -> str | None:
        with self._lock:
            self._check("update", uri)
            self._changed("update", "database")
            return "1"

    def idle(self, *subsystems: str, timeout: float | None = None) -> list[str]:
        wanted = set(subsystems) or {"database", "update", "playlist", "player", "mixer", "output",
                                     "options", "stored_playlist", "sticker", "subscription",
                                     "message", "partition", "neighbor", "mount"}
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while True:
                if self.down:
                    raise MPDConnectionError("fake MPD is down")
                self._advance()
                hit = self._pending & wanted
                if hit:
                    self._pending -= hit
                    return sorted(hit)
                if deadline is None:
                    self._cond.wait(0.5)
                else:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        return []
                    self._cond.wait(min(left, 0.5))

    def close(self) -> None:
        with self._cond:
            self._cond.notify_all()


# ------------------------------------------------------------------------------------------
# TCP server speaking the MPD protocol on top of a FakeMPD
# ------------------------------------------------------------------------------------------

def tokenize(line: str) -> list[str]:
    """Split an MPD command line into tokens (handles double quotes and backslash escapes)."""
    out: list[str] = []
    i, n = 0, len(line)
    while i < n:
        c = line[i]
        if c in " \t":
            i += 1
            continue
        if c == '"':
            i += 1
            buf = []
            while i < n and line[i] != '"':
                if line[i] == "\\" and i + 1 < n:
                    i += 1
                buf.append(line[i])
                i += 1
            if i >= n:
                raise ValueError("unterminated quoted argument")
            i += 1
            out.append("".join(buf))
        else:
            j = i
            while j < n and line[j] not in " \t":
                j += 1
            out.append(line[i:j])
            i = j
    return out


class FakeMPDServer:
    INT_ARGS = {"play", "pause", "setvol", "random", "repeat", "single", "consume", "crossfade",
                "enableoutput", "disableoutput", "delete"}
    COMMANDS = {"ping", "status", "currentsong", "stats", "outputs", "enableoutput", "disableoutput",
                "play", "pause", "stop", "next", "previous", "seek", "seekcur", "setvol", "random",
                "repeat", "single", "consume", "crossfade", "clearerror", "clear", "add", "delete",
                "playlistinfo", "update"}

    def __init__(self, fake: FakeMPD | None = None, host: str = "127.0.0.1", port: int = 0,
                 version: str = "0.23.5"):
        self.fake = fake or FakeMPD()
        self.version = version
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind((host, port))
        self._srv.listen(16)
        self.host, self.port = self._srv.getsockname()[:2]
        self._stop = threading.Event()
        self._conns: list[socket.socket] = []
        self._thread: threading.Thread | None = None
        self.raw_handlers: dict[str, Callable[[list[str]], bytes]] = {}  # tests can inject raw replies

    def start(self) -> "FakeMPDServer":
        self._thread = threading.Thread(target=self._accept_loop, name="fake-mpd", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        for c in list(self._conns):
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            c.close()

    def drop_connections(self) -> None:
        """Abruptly close every client connection (simulates MPD restart)."""
        for c in list(self._conns):
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            c.close()
        self._conns.clear()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            self._conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        buf = b""

        def readline(block_timeout: float | None = None) -> str | None:
            nonlocal buf
            while b"\n" not in buf:
                if block_timeout is not None:
                    r, _, _ = select.select([conn], [], [], block_timeout)
                    if not r:
                        return ""
                data = conn.recv(4096)
                if not data:
                    return None
                buf += data
            line, _, buf = buf.partition(b"\n")
            return line.decode("utf-8")

        try:
            conn.sendall(f"OK MPD {self.version}\n".encode())
            while not self._stop.is_set():
                line = readline()
                if line is None:
                    break
                if line in ("command_list_begin", "command_list_ok_begin"):
                    ok_each = line == "command_list_ok_begin"
                    cmds = []
                    while True:
                        ln = readline()
                        if ln is None:
                            return
                        if ln == "command_list_end":
                            break
                        cmds.append(ln)
                    out = b""
                    failed = False
                    for idx, c in enumerate(cmds):
                        body, err = self._run(c, idx)
                        if err:
                            out += err
                            failed = True
                            break
                        out += body + (b"list_OK\n" if ok_each else b"")
                    conn.sendall(out if failed else out + b"OK\n")
                    continue
                toks = self._safe_tokens(line)
                if toks and toks[0] == "idle":
                    subs = toks[1:]
                    while True:
                        changed = self.fake.idle(*subs, timeout=0.05)
                        if changed:
                            conn.sendall(b"".join(f"changed: {c}\n".encode() for c in changed) + b"OK\n")
                            break
                        ln = readline(block_timeout=0.0)
                        if ln is None:
                            return
                        if ln == "noidle":
                            conn.sendall(b"OK\n")
                            break
                    continue
                if toks and toks[0] == "close":
                    break
                body, err = self._run(line, 0)
                conn.sendall(err if err else body + b"OK\n")
        except (OSError, MPDConnectionError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass
            if conn in self._conns:
                self._conns.remove(conn)

    @staticmethod
    def _safe_tokens(line: str) -> list[str]:
        try:
            return tokenize(line)
        except ValueError:
            return []

    def _run(self, line: str, idx: int) -> tuple[bytes, bytes | None]:
        try:
            toks = tokenize(line)
        except ValueError as e:
            return b"", f"ACK [2@{idx}] {{}} {e}\n".encode()
        if not toks:
            return b"", f"ACK [5@{idx}] {{}} No command given\n".encode()
        name, args = toks[0], toks[1:]
        if name in self.raw_handlers:
            return self.raw_handlers[name](args), None
        if name not in self.COMMANDS:
            return b"", f'ACK [5@{idx}] {{}} unknown command "{name}"\n'.encode()
        try:
            if name in self.INT_ARGS:
                conv = [int(a) for a in args]
            elif name in ("seekcur",):
                conv = [float(a) for a in args]
            elif name == "seek":
                conv = [int(args[0]), float(args[1])]
            else:
                conv = list(args)
        except (ValueError, IndexError):
            return b"", f"ACK [2@{idx}] {{{name}}} Integer expected\n".encode()
        try:
            res = getattr(self.fake, name)(*conv)
        except MPDConnectionError:
            raise
        except MPDError as e:
            return b"", f"ACK [{e.code or 5}@{idx}] {{{name}}} {e}\n".encode()
        except TypeError as e:
            return b"", f"ACK [2@{idx}] {{{name}}} wrong number of arguments: {e}\n".encode()
        lines: list[str] = []
        if name == "update" and res is not None:
            lines.append(f"updating_db: {res}")
        elif isinstance(res, dict):
            lines += [f"{k}: {v}" for k, v in res.items()]
        elif isinstance(res, list):
            for d in res:
                lines += [f"{k}: {v}" for k, v in d.items()]
        return "".join(ln + "\n" for ln in lines).encode("utf-8"), None
