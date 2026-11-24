"""LYRA Player engine: logical queue mirrored into MPD, history, resume, sleep timer.

Model
-----
* ``self.queue`` is the logical queue (list of track ids, duplicates allowed) for ``self.context``.
  It is mirrored 1:1 into MPD's queue (URI = ``tracks.rel_path``), so MPD queue position ``i`` is
  always logical entry ``i``. Entries MPD rejects (file not in its database) are dropped from both.
* Shuffle = MPD ``random``; repeat ``off|all|one`` = MPD ``repeat``/``single``; ``consume`` is
  always off; crossfade = MPD ``crossfade``.
* MPD decoder errors (``status.error``) mark the failing track ``corrupt`` and remove it from the
  queue; MPD itself already skips to the next song.
* History: a play is recorded once the track has been *listened to* (wall-clock time while
  playing) for ≥ 30 s or ≥ 50 % of its duration; the row is inserted when the threshold is crossed
  and its ``duration_played_ms`` updated when the play ends.
* Resume: state is persisted to settings ``player.state`` (small, every 10 s while playing and on
  every change) and ``player.queue`` (only when the queue changes). After a restart the queue and
  position are restored *paused* (MPD stays stopped, nothing plays) unless
  ``player.resume_autoplay`` is true and the device was playing.
* Sleep timer: the last 10 s fade the volume linearly, then playback pauses and the volume is
  restored.
* A monitor thread blocks in MPD ``idle`` (dedicated connection, 1 s timeout) and calls
  :meth:`tick`; if MPD goes away it backs off (1 s → 30 s) and re-synchronises when it returns
  (including re-pushing the queue if MPD restarted empty).

The engine never opens a network connection other than the (local) MPD socket.
"""
from __future__ import annotations

import logging
import random
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from ..config import Paths
from ..db import Database
from .library import Library, LibraryError, NotFound, ValidationFailed
from .mpd_client import MPDConnectionError, MPDError

log = logging.getLogger("lyra.player.engine")

HISTORY_MIN_MS = 30_000
HISTORY_FRACTION = 0.5
PERSIST_INTERVAL_S = 10.0
PREVIOUS_RESTART_S = 3.0
FADE_S = 10.0
MAX_SLEEP_MIN = 720
MAX_CROSSFADE_S = 12
REPEAT_MODES = ("off", "all", "one")
STATE_MAP = {"play": "playing", "pause": "paused", "stop": "stopped"}
IDLE_SUBSYSTEMS = ("player", "mixer", "options", "playlist")


class PlayerError(Exception):
    code = "conflict"
    status = 409


class InvalidRequest(PlayerError, ValueError):
    code = "validation_failed"
    status = 422


class Conflict(PlayerError):
    code = "conflict"
    status = 409


class MPDUnavailable(PlayerError):
    code = "mpd_unavailable"
    status = 503


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _strict_int(v: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, int):
        if isinstance(v, float) and v.is_integer():
            v = int(v)
        else:
            raise InvalidRequest(f"{name} must be an integer")
    if not lo <= v <= hi:
        raise InvalidRequest(f"{name} must be between {lo} and {hi}")
    return v


class PlayerEngine:
    def __init__(self, db: Database, mpd: Any, library: Library, paths: Paths,
                 clock: Callable[[], float] = time.monotonic,
                 wall_clock: Callable[[], datetime] | None = None, rng: random.Random | None = None):
        self.db = db
        self.mpd = mpd
        self.library = library
        self.paths = paths
        self.clock = clock
        self.wall_clock = wall_clock or (lambda: datetime.now(timezone.utc))
        self.rng = rng or random.Random()
        self._lock = threading.RLock()
        # logical queue
        self.queue: list[str] = []
        self._uris: list[str] = []
        self.context: str | None = None
        self.index: int | None = None
        # options (persisted as individual settings)
        self.volume = self._setting_int("player.volume", 60, 0, 100)
        self.shuffle = bool(db.get_setting("player.shuffle"))
        rep = db.get_setting("player.repeat")
        self.repeat = rep if rep in REPEAT_MODES else "off"
        self.crossfade_s = self._setting_int("player.crossfade_s", 0, 0, MAX_CROSSFADE_S)
        # MPD connection state
        self._status: dict = {}
        self._mpd_ok = False
        self._mpd_synced = False
        self._pending_resume: tuple[int, float] | None = None  # (index, seconds) while MPD is stopped
        self._autoplay = False
        self._last_pos_s = 0.0
        # history accounting
        self._cur_songid: str | None = None
        self._cur_tid: str | None = None
        self._acc_ms = 0.0
        self._hist_id: int | None = None
        self._last_tick: float | None = None
        self._prev_state = "stop"
        self._last_elapsed = 0.0
        self._user_seek = False
        # sleep timer
        self._sleep_end: float | None = None
        self._sleep_end_wall: str | None = None
        self._fade_vol: int | None = None
        # persistence
        self._dirty = False
        self._queue_dirty = False
        self._last_persist = -1e18
        self.output_lost = False
        self._thread: threading.Thread | None = None
        self._stop_evt = threading.Event()
        self.on_state_change: Callable[[], None] | None = None

    def _setting_int(self, key: str, default: int, lo: int, hi: int) -> int:
        v = self.db.get_setting(key)
        if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
            return default
        return v

    # ==== lifecycle ========================================================================
    def start(self, monitor: bool = True) -> None:
        with self._lock:
            self._load_persisted()
            try:
                self._sync_mpd()
            except MPDError as e:
                log.warning("MPD not reachable at startup (%s); will retry in background", e)
        if monitor:
            self._stop_evt.clear()
            self._thread = threading.Thread(target=self._monitor, name="player-monitor", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """Lifecycle: stop the monitor thread and persist state (playback is left as is).
        The transport "stop" action is :meth:`stop_playback`."""
        self._stop_evt.set()
        t = self._thread
        if t is not None:
            t.join(timeout=5)
        with self._lock:
            try:
                self._refresh()
            except Exception:  # noqa: BLE001 - best effort on shutdown
                pass
            self._finish_history()
            self._persist(force=True)

    @property
    def monitor_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _monitor(self) -> None:
        backoff = 1.0
        while not self._stop_evt.is_set():
            try:
                if self._mpd_synced and self._mpd_ok:
                    self.mpd.idle(*IDLE_SUBSYSTEMS, timeout=1.0)
                self.tick()
                if self._mpd_ok:
                    backoff = 1.0
                else:
                    self._stop_evt.wait(backoff)
                    backoff = min(backoff * 2, 30.0)
            except MPDError as e:
                with self._lock:
                    if self._mpd_ok:
                        log.warning("lost MPD connection: %s", e)
                    self._mpd_ok = False
                    self._mpd_synced = False
                self._stop_evt.wait(backoff)
                backoff = min(backoff * 2, 30.0)
            except Exception:  # noqa: BLE001 - the monitor must never die
                log.exception("player monitor error")
                self._stop_evt.wait(1.0)

    # ==== persistence ======================================================================
    def _load_persisted(self) -> None:
        st = self.db.get_setting("player.state")
        q = self.db.get_setting("player.queue")
        if not isinstance(st, dict):
            return
        queue = [t for t in (q if isinstance(q, list) else []) if isinstance(t, str)]
        idx = st.get("index")
        tid = st.get("track_id")
        ctx = st.get("context")
        self.context = ctx if isinstance(ctx, str) else None
        avail = self.library.available_ids(queue)
        if isinstance(idx, int) and 0 <= idx < len(queue) and queue[idx] != tid and tid in queue:
            idx = queue.index(tid)
        new_q, new_idx, kept = self._filtered(queue, idx if isinstance(idx, int) else None,
                                              lambda t: t in avail)
        self.queue = new_q
        self._uris = []
        self.index = new_idx
        pos = st.get("position_ms")
        pos_s = (pos / 1000.0) if isinstance(pos, (int, float)) and not isinstance(pos, bool) and pos > 0 else 0.0
        if not kept:
            pos_s = 0.0
        if self.queue and self.index is not None:
            self._pending_resume = (self.index, pos_s)
            self._last_pos_s = pos_s
        self._autoplay = bool(st.get("state") == "playing" and self.db.get_setting("player.resume_autoplay"))
        log.info("restored player state: context=%s queue=%d index=%s position=%.1fs autoplay=%s",
                 self.context, len(self.queue), self.index, pos_s, self._autoplay)

    def _snapshot(self) -> dict:
        idx, pos_s, state = self._current_position()
        return {"version": 1, "context": self.context, "index": idx,
                "track_id": self.queue[idx] if idx is not None and 0 <= idx < len(self.queue) else None,
                "position_ms": int(pos_s * 1000), "state": state, "queue_length": len(self.queue),
                "saved_at": _iso(self.wall_clock())}

    def _persist(self, force: bool = False) -> None:
        now = self.clock()
        playing = self._status.get("state") == "play"
        if not (force or self._dirty or (playing and now - self._last_persist >= PERSIST_INTERVAL_S)):
            return
        if not force and not self._dirty and now - self._last_persist < PERSIST_INTERVAL_S:
            return
        try:
            if self._queue_dirty or force:
                self.db.set_setting("player.queue", self.queue)
                self._queue_dirty = False
            self.db.set_setting("player.state", self._snapshot())
            if self._hist_id is not None:
                self.library.update_play(self._hist_id, int(self._acc_ms))
            self._dirty = False
            self._last_persist = now
        except Exception as e:  # noqa: BLE001 - e.g. database locked; retry next tick
            log.warning("could not persist player state: %s", e)

    def _changed(self, queue: bool = False) -> None:
        self._dirty = True
        if queue:
            self._queue_dirty = True
        self._persist()
        cb = self.on_state_change
        if cb:
            try:
                cb()
            except Exception:  # noqa: BLE001
                log.exception("on_state_change callback failed")

    # ==== MPD synchronisation ==============================================================
    @staticmethod
    def _filtered(queue: list[str], index: int | None, keep: Callable[[str], bool]):
        """Filter ``queue``; return (new_queue, new_index, current_entry_kept). The new index
        points at the current entry if kept, else at the next kept entry (or the last one)."""
        new_q: list[str] = []
        new_idx: int | None = None
        kept = False
        for i, t in enumerate(queue):
            if keep(t):
                if index is not None and new_idx is None and i >= index:
                    new_idx, kept = len(new_q), i == index
                new_q.append(t)
        if new_idx is None and new_q:
            new_idx = 0 if index is None else len(new_q) - 1
        return new_q, new_idx, kept

    def _mpd(self, fn: Callable, *args):
        try:
            return fn(*args)
        except MPDConnectionError as e:
            self._mpd_ok = False
            self._mpd_synced = False
            raise MPDUnavailable(f"MPD is not reachable: {e}") from e

    def _ensure_mpd(self) -> None:
        if not self._mpd_synced:
            try:
                self._sync_mpd()
            except MPDConnectionError as e:
                raise MPDUnavailable(f"MPD is not reachable: {e}") from e

    def _push_options(self) -> None:
        self.mpd.consume(0)
        self.mpd.random(1 if self.shuffle else 0)
        self.mpd.repeat(0 if self.repeat == "off" else 1)
        self.mpd.single(1 if self.repeat == "one" else 0)
        self.mpd.crossfade(self.crossfade_s)
        try:
            self.mpd.setvol(self._effective_volume())
        except MPDConnectionError:
            raise
        except MPDError as e:  # no mixer on this output
            log.info("MPD has no usable mixer: %s", e)

    def _sync_mpd(self) -> None:
        """(Re)establish MPD state after connect / restart."""
        self._push_options()
        rel = self.library.rel_paths(self.queue)
        want = [rel[t] for t in self.queue if t in rel]
        have = [s.get("file") for s in self.mpd.playlistinfo()]
        st = self.mpd.status()
        if want and have == want and len(want) == len(self.queue):
            self._uris = want
            mstate = st.get("state")
            if mstate in ("play", "pause") and "song" in st:
                # MPD restored itself (state_file) at the right place: trust its position.
                self.index = int(st["song"])
                self._pending_resume = None
                if mstate == "play" and not self._autoplay:
                    self.mpd.pause(1)
                    log.info("MPD resumed playback by itself; paused (resume_autoplay is off)")
        else:
            if have or not self.queue:
                self.mpd.clear()
            if self.queue:
                self._mirror()
                if self._pending_resume is None and self.index is not None:
                    self._pending_resume = (self.index, self._last_pos_s)
        self._mpd_ok = True
        self._mpd_synced = True
        if self._autoplay and self._pending_resume is not None:
            self._autoplay = False
            log.info("resume_autoplay: continuing playback")
            self._resume()
        self._autoplay = False
        self._status = self.mpd.status()

    def _mirror(self) -> None:
        """Replace MPD's queue with the logical queue (dropping entries MPD cannot play)."""
        rel = self.library.rel_paths(self.queue)
        idx = self.index
        cand = [(i, t) for i, t in enumerate(self.queue) if t in rel]
        self.mpd.clear()
        failed = set(self.mpd.add_many([rel[t] for _, t in cand]))
        update_needed = False
        keep_positions = set()
        for k, (i, t) in enumerate(cand):
            if k in failed:
                try:
                    exists = self.library.safe_music_path(rel[t]).is_file()
                except ValidationFailed:
                    exists = False
                if exists:
                    update_needed = True  # file is there, MPD's database is just behind
                    log.warning("MPD does not know %s yet; skipping it for now", rel[t])
                else:
                    self.library.mark_missing(t)
                    log.warning("track %s file missing; marked missing", t)
            else:
                keep_positions.add(i)
        # rebuild by position (duplicates make a value-based filter ambiguous)
        new_q, new_idx = [], None
        for i, t in enumerate(self.queue):
            if i in keep_positions:
                if idx is not None and new_idx is None and i >= idx:
                    new_idx = len(new_q)
                new_q.append(t)
        if new_idx is None and new_q:
            new_idx = len(new_q) - 1 if idx is not None else 0
        if len(new_q) != len(self.queue):
            self._queue_dirty = True
        self.queue = new_q
        self._uris = [rel[t] for t in new_q]
        self.index = new_idx
        if update_needed:
            try:
                self.mpd.update()
            except MPDError as e:
                log.warning("MPD update failed: %s", e)

    def _drop_unavailable(self) -> bool:
        """Remove entries whose track became unavailable, without interrupting playback."""
        if not self.queue:
            return False
        avail = self.library.available_ids(self.queue)
        drop = [i for i, t in enumerate(self.queue) if t not in avail]
        if not drop:
            return False
        cur = self.index
        if self._mpd_synced and len(self._uris) == len(self.queue):
            for i in reversed(drop):
                try:
                    self.mpd.delete(i)
                except MPDConnectionError:
                    raise
                except MPDError as e:
                    log.warning("MPD delete %d failed: %s", i, e)
        dropset = set(drop)
        new_q, new_u, new_idx = [], [], None
        for i, t in enumerate(self.queue):
            if i in dropset:
                continue
            if cur is not None and new_idx is None and i >= cur:
                new_idx = len(new_q)
            new_q.append(t)
            if i < len(self._uris):
                new_u.append(self._uris[i])
        if new_idx is None and new_q:
            new_idx = len(new_q) - 1
        self.queue, self._uris, self.index = new_q, new_u, new_idx
        if self._pending_resume is not None:
            if new_idx is None:
                self._pending_resume = None
            else:
                kept = cur is not None and cur not in dropset
                self._pending_resume = (new_idx, self._pending_resume[1] if kept else 0.0)
        log.info("removed %d unavailable entries from the queue", len(drop))
        self._queue_dirty = True
        self._dirty = True
        return True

    # ==== periodic refresh =================================================================
    def tick(self) -> None:
        with self._lock:
            self._refresh()
            self._persist()

    def _refresh(self) -> dict:
        now = self.clock()
        try:
            if not self._mpd_synced:
                self._sync_mpd()
            st = self.mpd.status()
        except MPDError as e:
            if self._mpd_ok:
                log.warning("MPD unavailable: %s", e)
            self._mpd_ok = False
            self._mpd_synced = False
            self._last_tick = now
            if self._prev_state == "play":
                self._prev_state = "stop"
            return self._status
        self._mpd_ok = True
        if self.queue and st.get("playlistlength") == "0":
            log.warning("MPD queue is empty (MPD restarted?); restoring queue paused")
            if self._pending_resume is None and self.index is not None:
                self._pending_resume = (self.index, self._last_pos_s)
            self._mirror()
            st = self.mpd.status()
        if st.get("error"):
            self._handle_mpd_error(st)
            st = self.mpd.status()
        self._account(st, now)
        if "song" in st:
            try:
                song = int(st["song"])
                if 0 <= song < len(self.queue) and self._pending_resume is None:
                    if song != self.index:
                        self.index = song
                        self._dirty = True
            except ValueError:
                pass
        if st.get("state") in ("play", "pause"):
            try:
                self._last_pos_s = float(st.get("elapsed", 0.0))
            except ValueError:
                pass
        if st.get("state") != self._status.get("state"):
            self._dirty = True
        self._status = st
        self._sleep_step(st, now)
        return st

    def _handle_mpd_error(self, st: dict) -> None:
        msg = st.get("error", "")
        tid = None
        for i, uri in enumerate(self._uris):
            if uri and uri in msg:
                tid = self.queue[i] if i < len(self.queue) else None
                break
        if tid is None:
            m_uri = msg.rsplit(" ", 1)[-1].strip('"')
            tid = self.library.track_id_for_uri(m_uri)
        log.error("MPD playback error: %s", msg)
        try:
            self.mpd.clearerror()
        except MPDConnectionError:
            raise
        except MPDError:
            pass
        if tid is None:
            return
        log.warning("marking track %s corrupt and skipping it", tid)
        self.library.mark_corrupt(tid)
        was_stopped = st.get("state") == "stop"
        song = int(st["song"]) if st.get("song", "").isdigit() else None
        self._drop_unavailable()
        if was_stopped and song is not None and self.queue and self._pending_resume is None:
            # MPD gave up on the song; continue with what is now at that position (if any)
            if song < len(self.queue):
                self.mpd.play(song)

    def _account(self, st: dict, now: float) -> None:
        """History accounting (time actually listened, per play instance)."""
        state = st.get("state", "stop")
        songid = st.get("songid") if state != "stop" else None
        try:
            elapsed = float(st.get("elapsed", 0.0))
        except ValueError:
            elapsed = 0.0
        dt = 0.0 if self._last_tick is None else max(0.0, min(now - self._last_tick, 10.0))
        restarted = (songid is not None and songid == self._cur_songid and not self._user_seek
                     and elapsed + 2.0 < self._last_elapsed)
        if songid != self._cur_songid or restarted:
            # the new song started `elapsed` seconds ago (if we were playing through)
            carry = min(elapsed, dt) if (self._prev_state == "play" and state == "play") else 0.0
            if self._prev_state == "play" and self._cur_tid is not None:
                self._acc_ms += (dt - carry) * 1000.0
                self._check_history()
            self._finish_history()
            self._cur_songid = songid
            idx = None
            if "song" in st:
                try:
                    idx = int(st["song"])
                except ValueError:
                    idx = None
            self._cur_tid = self.queue[idx] if songid is not None and idx is not None and 0 <= idx < len(self.queue) else None
            self._acc_ms = carry * 1000.0
        elif self._prev_state == "play" and self._cur_tid is not None:
            self._acc_ms += dt * 1000.0
        self._check_history()
        self._prev_state = state
        self._last_tick = now
        self._last_elapsed = elapsed
        self._user_seek = False

    def _check_history(self) -> None:
        if self._hist_id is not None or self._cur_tid is None:
            return
        dur = None
        t = self.library.get_track(self._cur_tid)
        if t and t.get("duration_ms"):
            dur = t["duration_ms"]
        elif self._status.get("duration"):
            try:
                dur = float(self._status["duration"]) * 1000.0
            except ValueError:
                dur = None
        if self._acc_ms >= HISTORY_MIN_MS or (dur and self._acc_ms >= dur * HISTORY_FRACTION):
            self._hist_id = self.library.record_play(self._cur_tid, int(self._acc_ms), self.context)
            log.debug("history: recorded %s", self._cur_tid)

    def _finish_history(self) -> None:
        if self._hist_id is not None:
            try:
                self.library.update_play(self._hist_id, int(self._acc_ms))
            except Exception as e:  # noqa: BLE001
                log.warning("history update failed: %s", e)
        self._hist_id = None
        self._acc_ms = 0.0
        self._cur_tid = None
        self._cur_songid = None

    # ==== sleep timer ======================================================================
    def _effective_volume(self) -> int:
        return self.volume if self._fade_vol is None else self._fade_vol

    def _sleep_step(self, st: dict, now: float) -> None:
        if self._sleep_end is None:
            return
        rem = self._sleep_end - now
        playing = st.get("state") == "play"
        if rem <= 0:
            log.info("sleep timer fired: pausing")
            try:
                if playing:
                    self.mpd.pause(1)
                if self._fade_vol is not None:
                    self._fade_vol = None
                    self.mpd.setvol(self.volume)
            except MPDError as e:
                log.warning("sleep timer: MPD error %s", e)
            self._fade_vol = None
            self._sleep_end = None
            self._sleep_end_wall = None
            self._dirty = True
            try:
                self._status = self.mpd.status()
            except MPDError:
                pass
            return
        if rem <= FADE_S and playing:
            target = int(round(self.volume * rem / FADE_S))
            if target != self._fade_vol:
                try:
                    self.mpd.setvol(target)
                    self._fade_vol = target
                except MPDError as e:
                    log.debug("fade setvol failed: %s", e)

    # ==== helpers for state ================================================================
    def _current_position(self) -> tuple[int | None, float, str]:
        if self._pending_resume is not None:
            return self._pending_resume[0], self._pending_resume[1], "paused"
        st = self._status
        state = STATE_MAP.get(st.get("state", "stop"), "stopped")
        idx = self.index
        if "song" in st:
            try:
                s = int(st["song"])
                if 0 <= s < len(self.queue):
                    idx = s
            except ValueError:
                pass
        pos = 0.0
        if state != "stopped":
            try:
                pos = float(st.get("elapsed", 0.0))
            except ValueError:
                pos = 0.0
        return idx, pos, state

    def _status_now(self) -> dict:
        return self._refresh()

    # ==== public API =======================================================================
    def state(self) -> dict:
        with self._lock:
            self._refresh()
            idx, pos_s, state = self._current_position()
            track = None
            if idx is not None and 0 <= idx < len(self.queue):
                track = self.library.get_track(self.queue[idx])
            dur = track.get("duration_ms") if track else None
            if dur is None and self._status.get("duration") and self._pending_resume is None:
                try:
                    dur = int(float(self._status["duration"]) * 1000)
                except ValueError:
                    dur = None
            return {
                "state": state, "track": track, "position_ms": int(pos_s * 1000),
                "duration_ms": dur, "volume": self.volume, "shuffle": self.shuffle,
                "repeat": self.repeat, "context": self.context, "queue_length": len(self.queue),
                "queue_index": idx if self.queue else None, "crossfade_s": self.crossfade_s,
                "sleep_timer_ends_at": self._sleep_end_wall, "mpd_connected": self._mpd_ok,
            }

    def report(self) -> dict:
        s = self.state()
        return {"state": s["state"], "track_id": s["track"]["id"] if s["track"] else None,
                "position_ms": s["position_ms"], "duration_ms": s["duration_ms"], "volume": s["volume"],
                "shuffle": s["shuffle"], "repeat": s["repeat"], "context": s["context"]}

    def queue_info(self) -> dict:
        with self._lock:
            tracks = self.library.get_tracks(self.queue)
            idx, _, _ = self._current_position()
            return {"context": self.context, "index": idx,
                    "items": [tracks.get(t) or {"id": t, "available": False} for t in self.queue]}

    def play(self, context: str | None = None, start_index: int | None = None,
             track_id: str | None = None, shuffle: bool | None = None) -> dict:
        """Resume (no arguments) or start playing ``context``.

        ``start_index`` is the position in the context's full order (for playlists: including
        unavailable entries); if that entry is unavailable playback starts at the next
        available one. ``track_id`` starts at that track's first occurrence. Without either,
        playback starts at the first entry (or a random one when shuffle is on)."""
        if shuffle is not None and not isinstance(shuffle, bool):
            raise InvalidRequest("shuffle must be a boolean")
        if track_id is not None and not isinstance(track_id, str):
            raise InvalidRequest("track_id must be a string")
        with self._lock:
            self._refresh()
            self._ensure_mpd()
            if context is None and track_id is None and start_index is None:
                if shuffle is not None:
                    self.set_shuffle(shuffle)
                self._resume()
                self.output_lost = False
                self._changed()
                return self.state()
            if context is None:
                context = self.context or "library"
            try:
                entries, total = self.library.resolve_context_positions(context)
            except LibraryError:
                raise
            if not entries:
                raise Conflict("nothing playable in this context")
            if track_id is not None:
                cands = [k for k, (_, t) in enumerate(entries) if t == track_id]
                if not cands:
                    raise InvalidRequest("track_id is not playable in this context")
                start = cands[0]
                if start_index is not None:
                    _strict_int(start_index, "start_index", 0, max(0, total - 1))
                    exact = [k for k in cands if entries[k][0] == start_index]
                    start = exact[0] if exact else start
            elif start_index is not None:
                _strict_int(start_index, "start_index", 0, max(0, total - 1))
                start = next((k for k, (p, _) in enumerate(entries) if p >= start_index), 0)
            else:
                use_shuffle = self.shuffle if shuffle is None else shuffle
                start = self.rng.randrange(len(entries)) if use_shuffle else 0
            if shuffle is not None and shuffle != self.shuffle:
                self.shuffle = shuffle
                self._mpd(self.mpd.random, 1 if shuffle else 0)
                self.db.set_setting("player.shuffle", shuffle)
            self._finish_history()
            self.queue = [t for _, t in entries]
            self.context = context
            self.index = start
            self._pending_resume = None
            self._last_pos_s = 0.0
            try:
                self._mirror()
                if not self.queue:
                    raise Conflict("no track in this context could be queued")
                self.mpd.play(self.index)
            except MPDConnectionError as e:
                self._mpd_ok = self._mpd_synced = False
                raise MPDUnavailable(f"MPD is not reachable: {e}") from e
            except MPDError as e:
                raise Conflict(f"MPD refused to play: {e}") from e
            self.output_lost = False
            self._refresh()
            self._changed(queue=True)
            return self.state()

    def _resume(self) -> None:
        if self._pending_resume is not None:
            idx, secs = self._pending_resume
            if len(self._uris) != len(self.queue):
                self._mirror()
                idx = self.index if self.index is not None else 0
            if not self.queue:
                self._pending_resume = None
                raise Conflict("the queue is empty")
            self._pending_resume = None
            self._user_seek = True
            try:
                if secs > 0.5:
                    self.mpd.seek(idx, secs)
                else:
                    self.mpd.play(idx)
            except MPDConnectionError as e:
                raise MPDUnavailable(str(e)) from e
            except MPDError as e:
                raise Conflict(f"MPD refused to play: {e}") from e
            self._refresh()
            return
        state = self._status.get("state", "stop")
        if state == "pause":
            self._mpd(self.mpd.play)
        elif state == "stop":
            if not self.queue:
                raise Conflict("the queue is empty")
            idx = self.index if self.index is not None and 0 <= self.index < len(self.queue) else 0
            try:
                self._mpd(self.mpd.play, idx)
            except MPDError as e:
                raise Conflict(f"MPD refused to play: {e}") from e
        self._refresh()

    def pause(self) -> dict:
        with self._lock:
            self._refresh()
            if self._pending_resume is None:
                self._ensure_mpd()
                if self._status.get("state") == "play":
                    self._mpd(self.mpd.pause, 1)
            self._refresh()
            self._changed()
            return self.state()

    def toggle(self) -> dict:
        with self._lock:
            self._refresh()
            if self._pending_resume is None and self._status.get("state") == "play":
                return self.pause()
            return self.play()

    def stop_playback(self) -> dict:
        with self._lock:
            self._refresh()
            self._pending_resume = None
            self._ensure_mpd()
            self._mpd(self.mpd.stop)
            self._refresh()
            self._finish_history()
            self._changed()
            return self.state()

    def next(self) -> dict:
        with self._lock:
            self._refresh()
            if self._pending_resume is not None:
                idx = self._pending_resume[0] + 1
                if idx >= len(self.queue):
                    idx = 0 if self.repeat == "all" else len(self.queue) - 1
                self._pending_resume = (idx, 0.0)
            else:
                self._ensure_mpd()
                if self._status.get("state") == "stop":
                    if self.queue and self.index is not None and self.index + 1 < len(self.queue):
                        self.index += 1
                else:
                    self._mpd(self.mpd.next)
            self._refresh()
            self._changed()
            return self.state()

    def previous(self) -> dict:
        with self._lock:
            self._refresh()
            if self._pending_resume is not None:
                idx, secs = self._pending_resume
                self._pending_resume = (idx if secs > PREVIOUS_RESTART_S else max(0, idx - 1), 0.0)
            else:
                self._ensure_mpd()
                st = self._status
                elapsed = float(st.get("elapsed", 0.0) or 0.0)
                if st.get("state") == "stop":
                    if self.index:
                        self.index -= 1
                elif elapsed > PREVIOUS_RESTART_S:
                    self._user_seek = True
                    self._mpd(self.mpd.seekcur, 0.0)
                else:
                    self._mpd(self.mpd.previous)
            self._refresh()
            self._changed()
            return self.state()

    def seek(self, ms: Any) -> dict:
        ms = _strict_int(ms, "position_ms", 0, 24 * 3600 * 1000)
        with self._lock:
            self._refresh()
            idx, _, state = self._current_position()
            if idx is None or not self.queue:
                raise Conflict("nothing to seek in")
            track = self.library.get_track(self.queue[idx])
            dur = track.get("duration_ms") if track else None
            if dur:
                ms = min(ms, max(0, dur - 1))
            self._user_seek = True
            if self._pending_resume is not None:
                self._pending_resume = (idx, ms / 1000.0)
            else:
                self._ensure_mpd()
                if state == "stopped":
                    self._mpd(self.mpd.seek, idx, ms / 1000.0)
                else:
                    self._mpd(self.mpd.seekcur, ms / 1000.0)
            self._refresh()
            self._user_seek = True
            self._changed()
            return self.state()

    def set_volume(self, v: Any) -> dict:
        v = _strict_int(v, "volume", 0, 100)
        with self._lock:
            self.volume = v
            self.db.set_setting("player.volume", v)
            if self._fade_vol is not None and self._sleep_end is not None:
                rem = max(0.0, self._sleep_end - self.clock())
                self._fade_vol = int(round(v * min(1.0, rem / FADE_S)))
            try:
                self.mpd.setvol(self._effective_volume())
            except MPDConnectionError as e:
                self._mpd_ok = self._mpd_synced = False
                log.warning("volume stored, MPD unreachable: %s", e)
            except MPDError as e:
                log.warning("volume stored, MPD could not apply it: %s", e)
            self._changed()
            return self.state()

    def set_shuffle(self, b: Any) -> dict:
        if not isinstance(b, bool):
            raise InvalidRequest("shuffle must be a boolean")
        with self._lock:
            self.shuffle = b
            self.db.set_setting("player.shuffle", b)
            try:
                self.mpd.random(1 if b else 0)
            except MPDConnectionError:
                self._mpd_ok = self._mpd_synced = False
            self._changed()
            return self.state()

    def set_repeat(self, m: Any) -> dict:
        if m not in REPEAT_MODES:
            raise InvalidRequest("repeat must be off, all or one")
        with self._lock:
            self.repeat = m
            self.db.set_setting("player.repeat", m)
            try:
                self.mpd.repeat(0 if m == "off" else 1)
                self.mpd.single(1 if m == "one" else 0)
            except MPDConnectionError:
                self._mpd_ok = self._mpd_synced = False
            self._changed()
            return self.state()

    def set_crossfade(self, s: Any) -> dict:
        s = _strict_int(s, "seconds", 0, MAX_CROSSFADE_S)
        with self._lock:
            self.crossfade_s = s
            self.db.set_setting("player.crossfade_s", s)
            try:
                self.mpd.crossfade(s)
            except MPDConnectionError:
                self._mpd_ok = self._mpd_synced = False
            self._changed()
            return self.state()

    def set_sleep_timer(self, minutes: Any) -> dict:
        minutes = _strict_int(minutes, "minutes", 0, MAX_SLEEP_MIN)
        with self._lock:
            if minutes == 0:
                self._sleep_end = None
                self._sleep_end_wall = None
                if self._fade_vol is not None:
                    self._fade_vol = None
                    try:
                        self.mpd.setvol(self.volume)
                    except MPDError as e:
                        log.warning("could not restore volume: %s", e)
            else:
                self._sleep_end = self.clock() + minutes * 60.0
                self._sleep_end_wall = _iso(self.wall_clock() + timedelta(minutes=minutes))
            self._changed()
            return self.state()

    # ==== integration hooks ================================================================
    def pause_for_output_loss(self) -> None:
        """Called by the audio OutputManager when the active output disappears (BT dropped).
        Never raises: it runs on the Bluetooth event thread."""
        with self._lock:
            try:
                st = self.mpd.status()
                if st.get("state") == "play":
                    self.mpd.pause(1)
                    self.output_lost = True
                    log.warning("audio output lost: playback paused")
                self._refresh()
                self._changed()
            except Exception as e:  # noqa: BLE001
                log.error("pause_for_output_loss failed: %s", e)

    def on_library_changed(self) -> dict:
        """lyra-sync finished a sync (or a local rescan happened): refresh MPD's database,
        re-export playlists and drop queue entries that are no longer playable (keeping the
        current position)."""
        with self._lock:
            try:
                self.mpd.update()
            except MPDError as e:
                log.warning("MPD update failed: %s", e)
            try:
                self.library.export_playlists()
            except Exception as e:  # noqa: BLE001
                log.warning("playlist export failed: %s", e)
            changed = False
            try:
                changed = self._drop_unavailable()
            except MPDConnectionError:
                self._mpd_ok = self._mpd_synced = False
            if changed:
                self._changed(queue=True)
            return {"queue_changed": changed, "queue_length": len(self.queue)}

