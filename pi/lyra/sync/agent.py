"""lyra-sync main loop: registration, heartbeat, remote commands, sync scheduling.

Two worker threads share one :class:`~lyra.db.Database` (serialized by its lock):

* **heartbeat thread** – register on start, heartbeat every ``heartbeat_interval_s`` (15 s;
  3 s for 2 min after a command arrived; exponential backoff up to 5 min while offline; ±10 %
  jitter), executes + acks commands, renews expired claim codes, triggers syncs.
* **sync thread** – runs :meth:`SyncEngine.run_once` when triggered (library revision changed,
  ``sync_now``, newly claimed) or every ``sync_interval_s``; backs off while offline.

Network failures are always caught. The daemon only exits on SIGTERM/SIGINT.
All step methods (:meth:`register`, :meth:`heartbeat_once`, :meth:`sync_once`,
:meth:`next_heartbeat_delay`) are public so tests can drive the agent deterministically.
"""
from __future__ import annotations

import collections
import logging
import os
import platform
import random
import shutil
import signal
import socket
import threading
import time
from datetime import datetime
from typing import Any, Callable, Optional

from ..config import VERSION, Config
from ..db import Database
from .client import CloudClient, CloudError, Conflict, Forbidden, NotFound, RateLimited, Unauthorized
from .common import K, Clock, clip, iso, parse_iso, system_now, valid_entity_id
from .downloader import Downloader
from .engine import SyncEngine, SyncResult
from .local import LocalCoreClient

log = logging.getLogger("lyra.sync.agent")

FAST_INTERVAL_S = 3.0
FAST_WINDOW_S = 120.0
MAX_OFFLINE_DELAY_S = 300.0
REGISTRATION_RETRY_S = 3600.0
SYNC_OFFLINE_BASE_S = 30.0
JITTER = 0.10
MAX_PLAYS_PER_HEARTBEAT = 200
PLAYER_COMMANDS = frozenset({"play", "pause", "toggle", "stop", "next", "previous", "set_volume", "seek",
                             "play_playlist", "set_shuffle", "set_repeat", "set_output"})


def _default_system_metrics() -> dict:
    try:
        from ..device import system as _system  # Agent 2; may not exist yet
        return _system.system_metrics()
    except Exception:  # noqa: BLE001 - fall back to a minimal portable implementation
        pass
    out: dict[str, Any] = {"cpu_temp_c": None, "mem_used_bytes": 0, "mem_total_bytes": 0,
                           "uptime_s": 0, "load_1m": 0.0}
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", encoding="ascii") as f:
            out["cpu_temp_c"] = round(int(f.read().strip()) / 1000.0, 1)
    except (OSError, ValueError):
        pass
    try:
        mem = {}
        with open("/proc/meminfo", encoding="ascii") as f:
            for line in f:
                k, _, v = line.partition(":")
                mem[k] = int(v.split()[0]) * 1024
        out["mem_total_bytes"] = mem.get("MemTotal", 0)
        out["mem_used_bytes"] = max(0, mem.get("MemTotal", 0) - mem.get("MemAvailable", 0))
    except (OSError, ValueError, IndexError):
        pass
    try:
        with open("/proc/uptime", encoding="ascii") as f:
            out["uptime_s"] = int(float(f.read().split()[0]))
    except (OSError, ValueError, IndexError):
        pass
    try:
        out["load_1m"] = round(os.getloadavg()[0], 2)
    except (OSError, AttributeError):
        pass
    return out


def _model() -> str:
    try:
        with open("/proc/device-tree/model", "rb") as f:
            return f.read().rstrip(b"\x00").decode("utf-8", "replace")[:100]
    except OSError:
        return platform.machine() or "unknown"


class SyncAgent:
    def __init__(self, config: Config, db: Database, identity: Any, *,
                 client: Optional[CloudClient] = None,
                 local_core: Any = None,
                 system_metrics: Optional[Callable[[], dict]] = None,
                 storage_metrics: Optional[Callable[[Any], dict]] = None,
                 now: Clock = system_now,
                 monotonic: Callable[[], float] = time.monotonic,
                 rand: Callable[[], float] = random.random,
                 engine: Optional[SyncEngine] = None,
                 downloader: Optional[Downloader] = None):
        self.config = config
        self.paths = config.paths
        self.db = db
        self.identity = identity
        self.client = client or CloudClient(config.api_base, identity.token, version=VERSION)
        self.local_core = local_core if local_core is not None else LocalCoreClient(config.local_api_url)
        self._system_metrics = system_metrics or _default_system_metrics
        self._storage_metrics = storage_metrics
        self.now = now
        self.monotonic = monotonic
        self.rand = rand
        self.downloader = downloader or Downloader(db, self.client, self.paths, now=now)
        self.engine = engine or SyncEngine(db, self.client, self.paths, downloader=self.downloader,
                                           local_core=self.local_core, now=now)
        self.stop_event = threading.Event()
        self.sync_event = threading.Event()

        self.registered = False
        self.heartbeat_interval = float(config.heartbeat_interval_s)
        self.sync_interval = float(config.sync_interval_s)
        self.hb_failures = 0
        self.sync_failures = 0
        self.fast_until = -1.0
        self.retry_at = -1.0            # registration error / rate limit: no heartbeat before this
        self.claim_retry_at = -1.0
        self.pending_acks: list[tuple[str, dict]] = []
        self.handled_commands: collections.OrderedDict[str, dict] = collections.OrderedDict()
        self.errors: collections.deque[tuple[str, str]] = collections.deque(maxlen=10)

    # ---- helpers -------------------------------------------------------------------------------
    def _error(self, msg: str) -> None:
        """Remember a recent device-level error (max 10; a repeated message keeps one entry)."""
        msg = clip(msg, 270)
        for i, (_, m) in enumerate(self.errors):
            if m == msg:
                del self.errors[i]
                break
        self.errors.append((iso(self.now()), msg))

    def recent_errors(self) -> list[str]:
        return [clip(f"{ts} {m}") for ts, m in self.errors][-10:]

    @property
    def claimed(self) -> bool:
        return bool(self.db.get_state(K.CLAIMED, False))

    def _set(self, key: str, value: Any) -> None:
        if self.db.get_state(key, None) != value:
            self.db.set_state(key, value)

    def _claim_url(self, code: str) -> str:
        return f"{self.config.cloud_url.rstrip('/')}/devices/claim?code={code}"

    def request_sync(self) -> None:
        self.sync_event.set()

    def stop(self) -> None:
        self.stop_event.set()
        self.sync_event.set()

    # ---- registration -------------------------------------------------------------------------
    def register(self) -> bool:
        body = {"device_id": self.identity.device_id, "device_secret": self.identity.device_secret,
                "info": {"hostname": socket.gethostname()[:64], "version": VERSION, "model": _model()}}
        self._set(K.AGENT_STATE, "registering")
        try:
            r = self.client.post_json("/device/register", body, auth=False)
        except Conflict as e:
            msg = ("REGISTRATION CONFLICT: the cloud knows device %s with a different secret. Remove the "
                   "device in LYRA Web (Devices) so it can register again; retrying hourly." % self.identity.device_id)
            log.error("%s (%s)", msg, e)
            self._error("registration conflict (409): remove this device in LYRA Web")
            self._set(K.REGISTRATION_ERROR, clip(msg))
            self._set(K.AGENT_STATE, "registration_error")
            self.registered = False
            self.retry_at = self.monotonic() + REGISTRATION_RETRY_S
            self._mark_online(True)
            return False
        except RateLimited as e:
            self.retry_at = self.monotonic() + e.retry_after
            self._error(f"registration rate limited ({e.retry_after:.0f}s)")
            self._mark_online(True)
            return False
        except CloudError as e:
            self._offline(f"registration failed: {e}")
            return False
        if not isinstance(r, dict):
            self._offline("registration: invalid response")
            return False
        self.registered = True
        self.hb_failures = 0
        self._mark_online(True)
        self._set(K.REGISTERED, True)
        self._set(K.REGISTRATION_ERROR, None)
        claimed = r.get("status") == "claimed"
        self._apply_claim(claimed, r.get("claim_code"), r.get("claim_expires_at"), r.get("claim_url"))
        log.info("registered with cloud as %s (%s)", self.identity.short_id,
                 "claimed" if claimed else f"unclaimed, claim code {r.get('claim_code')}")
        return True

    def _apply_claim(self, claimed: bool, code: Any, expires: Any, url: Any = None) -> None:
        was = self.claimed
        self._set(K.CLAIMED, claimed)
        self._set(K.AGENT_STATE, "claimed" if claimed else "unclaimed")
        if claimed:
            self._set(K.CLAIM_CODE, None)
            self._set(K.CLAIM_EXPIRES_AT, None)
            self._set(K.CLAIM_URL, None)
            if not was:
                log.info("device is claimed; starting sync")
                self.request_sync()
        else:
            if was:
                self._unclaimed_locally("cloud reports the device as unclaimed")
            code = code if isinstance(code, str) and code else None
            self._set(K.CLAIM_CODE, code)
            self._set(K.CLAIM_EXPIRES_AT, expires if isinstance(expires, str) else None)
            if code:
                ok = isinstance(url, str) and url.startswith(("https://", "http://"))
                self._set(K.CLAIM_URL, url if ok else self._claim_url(code))
            else:
                self._set(K.CLAIM_URL, None)

    def _unclaimed_locally(self, why: str) -> None:
        """Forget the claim. Local music, playlists and history stay; the next owner's first full
        snapshot is reconciled in 'safe' mode (nothing deleted)."""
        log.warning("%s: clearing claimed state (local music is kept)", why)
        self._error(why)
        self._set(K.CLAIMED, False)
        self._set(K.OWNER_NAME, None)
        self._set(K.CURSOR, 0)
        self._set(K.SAFE_RECONCILE, True)
        self._set(K.LIBRARY_REVISION, None)

    def _device_removed(self, e: CloudError) -> None:
        if self.claimed:
            self._unclaimed_locally(f"device was removed in the cloud ({e.status})")
        else:
            log.warning("cloud rejected device token (%s); re-registering", e.status)
        self._set(K.CLAIM_CODE, None)
        self._set(K.CLAIM_URL, None)
        self._set(K.CLAIM_EXPIRES_AT, None)
        self._set(K.AGENT_STATE, "unregistered")
        self.registered = False

    def _request_claim_code(self) -> None:
        if self.monotonic() < self.claim_retry_at:
            return
        try:
            r = self.client.post_json("/device/claim-code", {})
        except Conflict:
            return  # already claimed; the next heartbeat says so
        except (Unauthorized, Forbidden) as e:
            self._device_removed(e)
            return
        except CloudError as e:
            self.claim_retry_at = self.monotonic() + 60
            log.info("claim code renewal failed: %s", e)
            return
        if isinstance(r, dict) and isinstance(r.get("claim_code"), str):
            self._set(K.CLAIM_CODE, r["claim_code"])
            self._set(K.CLAIM_EXPIRES_AT, r.get("claim_expires_at"))
            url = r.get("claim_url")
            self._set(K.CLAIM_URL, url if isinstance(url, str) else self._claim_url(r["claim_code"]))
            log.info("new claim code %s", r["claim_code"])

    def _claim_code_expired(self) -> bool:
        code = self.db.get_state(K.CLAIM_CODE, None)
        if not code:
            return True
        exp = parse_iso(self.db.get_state(K.CLAIM_EXPIRES_AT, None))
        return exp is not None and exp <= self.now()

    # ---- online / offline ---------------------------------------------------------------------
    def _mark_online(self, online: bool) -> None:
        self._set(K.CLOUD_ONLINE, online)

    def _offline(self, msg: str) -> None:
        self.hb_failures += 1
        self._mark_online(False)
        if self.hb_failures == 1:
            log.warning("cloud unreachable: %s (will keep retrying with backoff)", msg)
        else:
            log.debug("still offline (%d): %s", self.hb_failures, msg)
        self._error(msg if self.hb_failures == 1 else "cloud unreachable")

    # ---- device state -------------------------------------------------------------------------
    def build_state(self) -> dict:
        rep = None
        try:
            rep = self.local_core.report() if self.local_core is not None else None
        except Exception as e:  # noqa: BLE001
            log.info("local report failed: %s", e)
        if rep is None:
            self._error("lyra-core unreachable")
        rep = rep if isinstance(rep, dict) else {}
        return {
            "playback": self._playback(rep.get("playback")),
            "audio": self._audio(rep.get("audio")),
            "storage": self._storage(),
            "system": self._system(),
            "sync": self._sync_status(),
            "errors": self.recent_errors(),
        }

    def _playback(self, p: Any) -> dict:
        p = p if isinstance(p, dict) else {}
        vol = _int(p.get("volume"), _int(self.db.get_setting("player.volume", 60), 60))
        repeat = p.get("repeat") if p.get("repeat") in ("off", "all", "one") else "off"
        return {
            "state": p.get("state") if p.get("state") in ("playing", "paused", "stopped") else "stopped",
            "track_id": p.get("track_id") if isinstance(p.get("track_id"), str) else None,
            "position_ms": max(0, _int(p.get("position_ms"), 0)),
            "duration_ms": _int(p.get("duration_ms"), None) if p.get("duration_ms") is not None else None,
            "volume": max(0, min(100, vol)),
            "shuffle": bool(p.get("shuffle", False)),
            "repeat": repeat,
            "context": p.get("context") if isinstance(p.get("context"), str) else None,
        }

    def _audio(self, a: Any) -> dict:
        a = a if isinstance(a, dict) else {}
        out = a.get("output")
        if out not in ("analog", "bluetooth"):
            out = self.db.get_setting("audio.output", "analog")
            out = out if out in ("analog", "bluetooth") else "analog"
        bt = a.get("bluetooth")
        if isinstance(bt, dict) and isinstance(bt.get("address"), str):
            bt = {"address": bt["address"], "name": str(bt.get("name") or bt["address"]),
                  "connected": bool(bt.get("connected"))}
        else:
            bt = None
        return {"output": out, "bluetooth": bt}

    def _storage(self) -> dict:
        m = None
        try:
            if self._storage_metrics is not None:
                m = self._storage_metrics(self.paths)
            else:
                from ..device import system as _system  # Agent 2; may not exist yet
                m = _system.storage_metrics(self.paths)
        except Exception:  # noqa: BLE001
            m = None
        if not isinstance(m, dict):
            m = {}
            try:
                u = shutil.disk_usage(str(self.paths.root))
                m["total_bytes"], m["free_bytes"] = u.total, u.free
            except OSError:
                pass
            row = self.db.one("SELECT COALESCE(SUM(size_bytes),0) AS n FROM tracks WHERE available=1")
            m["music_bytes"] = int(row["n"]) if row else 0
        return {k: max(0, _int(m.get(k), 0)) for k in ("total_bytes", "free_bytes", "music_bytes")}

    def _system(self) -> dict:
        try:
            m = self._system_metrics()
        except Exception:  # noqa: BLE001
            m = {}
        m = m if isinstance(m, dict) else {}
        temp = m.get("cpu_temp_c")
        load = m.get("load_1m")
        return {
            "cpu_temp_c": float(temp) if isinstance(temp, (int, float)) and not isinstance(temp, bool) else None,
            "mem_used_bytes": max(0, _int(m.get("mem_used_bytes"), 0)),
            "mem_total_bytes": max(0, _int(m.get("mem_total_bytes"), 0)),
            "uptime_s": max(0, _int(m.get("uptime_s"), 0)),
            "load_1m": float(load) if isinstance(load, (int, float)) and not isinstance(load, bool) else 0.0,
            # additive (optional in DeviceState): firmware throttling right now, None if unknown
            "throttled": m.get("throttled") if isinstance(m.get("throttled"), bool) else None,
        }

    def _sync_status(self) -> dict:
        res = self.db.get_state(K.LAST_RESULT, "never")
        errs = self.db.get_state(K.LAST_ERRORS, []) or []
        return {
            "last_sync_at": self.db.get_state(K.LAST_SYNC_AT, None),
            "last_result": res if res in ("ok", "partial", "failed", "never") else "never",
            "pending_downloads": self.downloader.pending_count(),
            "cursor": self.engine.cursor(),
            "errors": [clip(e) for e in errs][:10] if isinstance(errs, list) else [],
        }

    def _unreported_plays(self) -> tuple[list[int], list[dict]]:
        rows = self.db.query(
            "SELECT h.id, h.track_id, h.played_at, h.duration_played_ms, t.source FROM play_history h "
            "LEFT JOIN tracks t ON t.id = h.track_id WHERE h.reported=0 ORDER BY h.id LIMIT ?",
            (MAX_PLAYS_PER_HEARTBEAT,))
        ids, plays = [], []
        for r in rows:
            ids.append(r["id"])
            # local-only tracks are unknown to the cloud: marked as handled but never sent
            if r["source"] == "cloud" or (r["source"] is None and str(r["track_id"]).startswith("trk_")):
                plays.append({"track_id": r["track_id"], "played_at": r["played_at"],
                              "duration_played_ms": max(0, _int(r["duration_played_ms"], 0))})
        return ids, plays

    # ---- heartbeat ------------------------------------------------------------------------------
    def heartbeat_once(self) -> bool:
        """One registration-or-heartbeat step. Returns True if the cloud answered successfully."""
        if not self.registered:
            if self.monotonic() < self.retry_at:
                return False
            if not self.register():
                return False
        self._flush_acks()
        state = self.build_state()
        claimed_before = self.claimed
        ids, plays = self._unreported_plays() if claimed_before else ([], [])
        try:
            r = self.client.post_json("/device/heartbeat", {"state": state, "recent_plays": plays})
        except (Unauthorized, Forbidden) as e:
            self._device_removed(e)
            return False
        except RateLimited as e:
            self.retry_at = self.monotonic() + e.retry_after
            self._error(f"heartbeat rate limited ({e.retry_after:.0f}s)")
            return False
        except CloudError as e:
            self._offline(f"heartbeat failed: {e}")
            return False
        if ids:
            with self.db.transaction() as c:
                c.executemany("UPDATE play_history SET reported=1 WHERE id=?", [(i,) for i in ids])
        if self.hb_failures:
            log.info("cloud reachable again after %d failed attempts", self.hb_failures)
        self.hb_failures = 0
        self._mark_online(True)
        self._set(K.LAST_HEARTBEAT_AT, iso(self.now()))
        if isinstance(r, dict):
            self._apply_heartbeat(r)
        return True

    def _apply_heartbeat(self, r: dict) -> None:
        claimed = bool(r.get("claimed"))
        code = r.get("claim_code")
        old_code = self.db.get_state(K.CLAIM_CODE, None)
        url = self.db.get_state(K.CLAIM_URL, None) if code == old_code else None
        self._apply_claim(claimed, code, r.get("claim_expires_at"), url)
        self._set(K.OWNER_NAME, r.get("owner_name") if claimed and isinstance(r.get("owner_name"), str) else None)
        hb = r.get("heartbeat_interval_s")
        if isinstance(hb, (int, float)) and not isinstance(hb, bool):
            self.heartbeat_interval = float(max(5, min(300, hb)))
        si = r.get("sync_interval_s")
        if isinstance(si, (int, float)) and not isinstance(si, bool):
            self.sync_interval = float(max(30, min(86400, si)))
        settings = r.get("settings") if isinstance(r.get("settings"), dict) else {}
        pol = settings.get("deletion_policy")
        if pol in ("keep", "mirror"):
            self._set(K.DELETION_POLICY, pol)
            if self.db.get_setting("sync.deletion_policy", "keep") != pol:
                log.info("deletion policy set from cloud: %s", pol)
                self.db.set_setting("sync.deletion_policy", pol)
        name = settings.get("device_name")
        if isinstance(name, str) and name.strip():
            name = name.strip()[:64]
            self._set(K.DEVICE_NAME, name)
            if self.db.get_setting("device.name", "LYRA") != name:
                self.db.set_setting("device.name", name)
        if claimed:
            rev = r.get("library_revision")
            if isinstance(rev, int) and not isinstance(rev, bool):
                self._set(K.LIBRARY_REVISION, rev)
                if rev != self.engine.cursor():
                    self.request_sync()
        elif self._claim_code_expired():
            self._request_claim_code()
        cmds = r.get("commands")
        if isinstance(cmds, list) and cmds:
            self.fast_until = self.monotonic() + FAST_WINDOW_S
            for cmd in cmds:
                self._execute(cmd)

    # ---- commands -------------------------------------------------------------------------------
    def _execute(self, cmd: Any) -> None:
        if not isinstance(cmd, dict) or not valid_entity_id(cmd.get("id")):
            log.warning("ignoring malformed command %r", cmd)
            return
        cid = cmd["id"]
        if cid in self.handled_commands:     # re-delivered (e.g. our ack was lost): just re-ack
            self._ack(cid, self.handled_commands[cid])
            return
        ctype = cmd.get("type")
        if ctype == "sync_now":
            self.request_sync()
            result = {"status": "done"}
        elif ctype in PLAYER_COMMANDS:
            try:
                result = self.local_core.command(cmd)
            except Exception as e:  # noqa: BLE001
                result = {"status": "failed", "error": f"lyra-core error: {e}"[:300]}
        else:
            result = {"status": "failed", "error": f"unsupported command type: {str(ctype)[:40]}"}
        log.info("command %s %s -> %s", cid, ctype, result.get("status"))
        self.handled_commands[cid] = result
        while len(self.handled_commands) > 100:
            self.handled_commands.popitem(last=False)
        self._ack(cid, result)

    def _ack(self, cid: str, result: dict) -> None:
        body = {"status": result.get("status", "failed")}
        if body["status"] == "failed":
            body["error"] = clip(result.get("error") or "failed")
        try:
            self.client.post_json(f"/device/commands/{cid}/ack", body)
        except (NotFound, Conflict):
            pass  # expired/unknown on the cloud side; nothing to retry
        except CloudError as e:
            log.info("ack for %s failed (%s); will retry", cid, e)
            if all(c != cid for c, _ in self.pending_acks):
                self.pending_acks.append((cid, result))
                del self.pending_acks[:-50]

    def _flush_acks(self) -> None:
        pending, self.pending_acks = self.pending_acks, []
        for cid, result in pending:
            self._ack(cid, result)

    # ---- sync -------------------------------------------------------------------------------------
    def sync_once(self) -> Optional[SyncResult]:
        if not self.registered or not self.claimed:
            return None
        # downloads yield (between files) when a new sync is requested meanwhile
        res = self.engine.run_once(self.stop_event.is_set, should_yield=self.sync_event.is_set)
        if isinstance(res.auth_error, Unauthorized):
            self._device_removed(res.auth_error)
        if res.network_error:
            self.sync_failures += 1
        else:
            self.sync_failures = 0
        return res

    def next_sync_delay(self) -> float:
        if self.sync_failures:
            return min(MAX_OFFLINE_DELAY_S, SYNC_OFFLINE_BASE_S * (2 ** min(self.sync_failures - 1, 10)))
        delay = self.sync_interval
        row = self.db.one("SELECT MIN(next_attempt_at) AS t FROM download_queue")
        due = parse_iso(row["t"]) if row and row["t"] else None
        if due is not None:
            delay = min(delay, max(5.0, (due - self.now()).total_seconds()))
        videos = getattr(self.engine, "videos", None)
        vdue = videos.next_due_at() if videos is not None else None
        if vdue is not None:
            delay = min(delay, max(5.0, (vdue - self.now()).total_seconds()))
        return delay

    def next_heartbeat_delay(self) -> float:
        mono = self.monotonic()
        if self.retry_at > mono:
            return self.retry_at - mono
        if self.hb_failures:
            base = min(MAX_OFFLINE_DELAY_S, self.heartbeat_interval * (2 ** min(self.hb_failures, 10)))
        elif mono < self.fast_until:
            base = FAST_INTERVAL_S
        else:
            base = self.heartbeat_interval
        return max(1.0, base * (1 - JITTER + 2 * JITTER * self.rand()))

    # ---- threads ---------------------------------------------------------------------------------
    def _heartbeat_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.heartbeat_once()
                delay = self.next_heartbeat_delay()
            except Exception:  # noqa: BLE001 - a bug must never kill the daemon
                log.exception("heartbeat loop error")
                delay = 30.0
            self.stop_event.wait(delay)

    def _sync_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                delay = self.next_sync_delay()
            except Exception:  # noqa: BLE001
                delay = 60.0
            self.sync_event.wait(delay)
            self.sync_event.clear()
            if self.stop_event.is_set():
                break
            try:
                self.sync_once()
            except Exception:  # noqa: BLE001
                log.exception("sync loop error")
                self.stop_event.wait(30.0)

    def run(self, install_signals: bool = True) -> None:
        if install_signals and threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, signal.SIGINT):
                try:
                    signal.signal(sig, lambda *_: self.stop())
                except (ValueError, OSError):
                    pass
        try:
            removed = self.downloader.cleanup_orphan_parts()
            videos = getattr(self.engine, "videos", None)
            if videos is not None:
                removed += videos.cleanup_orphan_parts()
            if removed:
                log.info("removed %d orphan partial downloads", removed)
        except Exception:  # noqa: BLE001
            log.exception("cache cleanup failed")
        self._set(K.AGENT_STATE, "starting")
        log.info("lyra-sync %s starting for %s (cloud %s)", VERSION, self.identity.short_id, self.config.api_base)
        threads = [threading.Thread(target=self._heartbeat_loop, name="lyra-heartbeat", daemon=True),
                   threading.Thread(target=self._sync_loop, name="lyra-sync", daemon=True)]
        for t in threads:
            t.start()
        while not self.stop_event.wait(1.0):
            pass
        log.info("stopping lyra-sync")
        for t in threads:
            t.join(timeout=10)


def _int(v: Any, default: Any) -> Any:
    if isinstance(v, bool):
        return default
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v)
    return default
