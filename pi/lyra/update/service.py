"""lyra-update state machine: check, download, verify, install, health check, commit or roll back.

Every step is recorded in ``/var/lib/lyra-update/state.json`` (atomic + fsync) *before* it runs,
so a power loss at any point resolves on the next start (:meth:`UpdateService.recover_on_start`):

=============  ==============================================  =====================================
phase          what happens                                    after a power loss
=============  ==============================================  =====================================
queued         job accepted                                    abort (nothing changed)
wait_idle      waiting until nothing plays (unless ``now``)    abort
download       bundle -> downloads/*.part (Range resume)       abort, partial download removed
verify         signature, hashes, safe unpack -> <v>.partial   abort, .partial / new release removed
packages       apt-get install missing required_packages       abort
backup         VACUUM INTO + files touched by migrations       abort
activate       ``installation/install.sh --activate``          roll back (re-activate the old one)
switch         ``current`` -> new, ``previous`` -> old         new current: re-check, else roll back
restart        restart LYRA services                           same
health         lyra-core /api/status, mpd, lyra-net, screen    same
self_test      ``python3 -m lyra.update --self-test`` (new)    same
commit         trust rotated key, prune, record result         finish the commit
rollback       links back, activate old, restore DB, restart   finish the rollback
=============  ==============================================  =====================================

A manual rollback is the same job (kind ``rollback``) targeting the installed ``previous``
release, so it is health-checked and itself reverted when it fails.
"""
from __future__ import annotations

import logging
import os
import random
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .. import db as lyra_db
from . import DB_SERVICES, LYRA_SERVICES, UpdatePaths
from .bundle import MAX_BUNDLE_BYTES, VerifiedBundle, check_versions, verify_bundle
from .keys import TrustedKeys, add_trusted_key
from .layout import Layout
from .system import HealthChecker
from .util import (UpdateError, atomic_write_json, cmp_versions, free_bytes, is_version, read_json,
                   read_source_version, rmtree, sha256_file, utc_now_iso)

log = logging.getLogger("lyra.update.service")

PRE_ACTIVATE = ("queued", "wait_idle", "download", "verify", "packages", "backup")
POST_ACTIVATE = ("activate", "switch", "restart", "health", "self_test")
PUBLIC_PHASE = {"queued": "idle", "wait_idle": "idle", "download": "downloading", "verify": "verifying",
                "packages": "installing", "backup": "installing", "activate": "installing",
                "switch": "installing", "restart": "restarting", "health": "health_check",
                "self_test": "health_check", "commit": "health_check", "rollback": "rolling_back"}
PROGRESS = {"queued": 0, "wait_idle": 0, "download": 0, "verify": 40, "packages": 50, "backup": 55,
            "activate": 60, "switch": 70, "restart": 75, "health": 85, "self_test": 92, "commit": 97,
            "rollback": 50}
DEFAULT_CONFIG = {"channel": "stable", "auto": False}
PROBATION_S = 180.0            # the new updater must run this long before recover stops applying
QUIET_START_H, QUIET_END_H = 3, 5
AUTO_REBOOT_MIN_GAP_S = 20 * 3600
DOWNLOAD_RETRIES = 6
FREE_RESERVE = 64 * 1024 * 1024


def in_quiet_window(ts: float) -> bool:
    return QUIET_START_H <= time.localtime(ts).tm_hour < QUIET_END_H


class StateStore:
    def __init__(self, path: Path):
        self.path = Path(path)

    def load(self) -> dict:
        d = read_json(self.path, {})
        return d if isinstance(d, dict) else {}

    def save(self, state: dict) -> None:
        atomic_write_json(self.path, state, 0o600, durable=True)


class UpdateService:
    def __init__(self, paths: UpdatePaths, system: Any, core: Any, *,
                 cloud_factory: Callable[[], Any] | None = None, health: HealthChecker | None = None,
                 running_version: str | None = None, clock: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 rand: Callable[[], float] = random.random, fault: Callable[[str], None] | None = None,
                 idle_poll_s: float = 10.0, retry_sleep_s: float = 10.0):
        self.paths = paths
        self.system = system
        self.core = core
        self.cloud_factory = cloud_factory
        self.health = health or HealthChecker(system, core, paths.panel_device, monotonic=monotonic, sleep=sleep)
        self.layout = Layout(paths.code_root)
        self.store = StateStore(paths.state_file)
        self.state: dict = self.store.load()
        self.config: dict = self._load_config()
        self.running_version = running_version
        self.clock = clock
        self.monotonic = monotonic
        self.sleep = sleep
        self.rand = rand
        self.fault = fault or (lambda point: None)
        self.idle_poll_s = idle_poll_s
        self.retry_sleep_s = retry_sleep_s
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._started_mono = monotonic()
        self.status: dict = {}
        for d in (paths.state_dir, paths.downloads, paths.offered, paths.backups):
            d.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(paths.state_dir, 0o700)
        except OSError:
            pass
        self._publish("idle", 0, "")

    # ---- persistence ------------------------------------------------------------------------
    def _load_config(self) -> dict:
        c = read_json(self.paths.config_file, {})
        out = dict(DEFAULT_CONFIG)
        if isinstance(c, dict):
            if c.get("channel") in ("stable", "beta"):
                out["channel"] = c["channel"]
            if isinstance(c.get("auto"), bool):
                out["auto"] = c["auto"]
        return out

    def _save(self) -> None:
        self.store.save(self.state)

    @property
    def job(self) -> dict | None:
        j = self.state.get("job")
        return j if isinstance(j, dict) else None

    def _phase(self, job: dict, phase: str, message: str = "") -> None:
        job["phase"] = phase
        job["phase_at"] = utc_now_iso(self.clock())
        self.state["job"] = job
        self._save()
        self._publish(PUBLIC_PHASE[phase], PROGRESS[phase], message or _phase_message(phase, job), job)
        self.fault(phase)

    # ---- public status (/run/lyra-update/status.json, read by lyra-screen) -------------------
    def os_reboot_required(self) -> bool:
        return self.paths.reboot_required.exists()

    def _publish(self, phase: str, progress: float, message: str, job: dict | None = None, **extra: Any) -> None:
        job = job if job is not None else self.job
        rr = bool(job.get("requires_reboot")) if job else bool(self.state.get("pending_reboot"))
        self.status = {"phase": phase, "progress": max(0, min(100, int(progress))),
                       "current": self.layout.current_version(), "target": job.get("target") if job else None,
                       "message": message, "requires_reboot": rr, "os_reboot_required": self.os_reboot_required(),
                       "updated_at": utc_now_iso(self.clock()), **extra}
        try:
            atomic_write_json(self.paths.status_file, self.status, 0o644, durable=False)
        except OSError as e:
            log.warning("cannot write %s: %s", self.paths.status_file, e)

    def busy(self) -> bool:
        return self.job is not None or (self._thread is not None and self._thread.is_alive())

    def full_status(self) -> dict:
        job = self.job
        pkgs: list[str] = []
        try:
            p = self.paths.reboot_required.with_name(self.paths.reboot_required.name + ".pkgs")
            pkgs = sorted({x.strip() for x in p.read_text(encoding="utf-8").splitlines() if x.strip()})[:50]
        except OSError:
            pass
        return {
            "status": dict(self.status), "config": dict(self.config),
            "current": self.layout.current_version(), "previous": self.layout.previous_version(),
            "installed": self.layout.installed_versions(),
            "busy": self.busy(),
            "job": {k: job.get(k) for k in ("kind", "phase", "target", "source", "now")} if job else None,
            "last_result": self.state.get("last_result"), "available": self.state.get("available"),
            "offered": _public_offer(self.state.get("offered")), "last_check_at": self.state.get("last_check_at"),
            "pending_reboot": self.state.get("pending_reboot"),
            "os_reboot_required": self.os_reboot_required(), "os_reboot_packages": pkgs,
            "running_version": self.running_version,
        }

    # ---- config ----------------------------------------------------------------------------
    def set_config(self, channel: Any = None, auto: Any = None) -> dict:
        with self.lock:
            if channel is not None:
                if channel not in ("stable", "beta"):
                    raise UpdateError("channel must be stable or beta", "validation_failed")
                self.config["channel"] = channel
            if auto is not None:
                if not isinstance(auto, bool):
                    raise UpdateError("auto must be a boolean", "validation_failed")
                self.config["auto"] = auto
            atomic_write_json(self.paths.config_file, self.config, 0o644, durable=True)
            return dict(self.config)

    def channel_accepts(self, release_channel: str) -> bool:
        return release_channel == "stable" or (release_channel == "beta" and self.config["channel"] == "beta")

    def current_version(self) -> str:
        cur = self.layout.current_version()
        if cur is None:
            raise UpdateError(f"no release layout at {self.paths.code_root} (reinstall with install.sh)", "unavailable")
        return cur

    # ---- online check ------------------------------------------------------------------------
    def check(self) -> dict:
        if self.cloud_factory is None:
            raise UpdateError("cloud updates are not configured", "unavailable")
        cur = self.current_version()
        idle = not self.busy()
        if idle:
            self._publish("checking", 0, "Checking for updates")
        try:
            r = self.cloud_factory().latest(self.config["channel"], cur)
        finally:
            if idle:
                self._publish("idle", 0, "")
        rel = r.get("release") if r.get("available") else None
        if rel is not None and (not self.channel_accepts(rel["channel"]) or cmp_versions(rel["version"], cur) <= 0
                                or (rel.get("min_compatible_version")
                                    and cmp_versions(rel["min_compatible_version"], cur) > 0)):
            rel = None
        with self.lock:
            self.state["available"] = rel
            self.state["last_check_at"] = utc_now_iso(self.clock())
            self._save()
        return {"available": rel is not None, "release": rel, "current": cur,
                "checked_at": self.state["last_check_at"]}

    # ---- offered bundles (web upload, USB stick) ------------------------------------------------
    def _trusted(self) -> TrustedKeys:
        return TrustedKeys.load(self.paths.keys_dir)

    def _allowed_source(self, path: Path, privileged: bool) -> Path:
        if path.is_symlink() or not path.is_file():
            raise UpdateError("not a regular file", "not_found")
        if privileged:
            return path
        real = path.resolve()
        for base in (self.paths.incoming, self.paths.usb_root):
            try:
                real.relative_to(base.resolve())
                return path
            except (ValueError, OSError):
                continue
        raise UpdateError("bundles are only accepted from the upload directory or a USB stick", "forbidden")

    def uploaded(self, path: str, origin: str = "upload", privileged: bool = False) -> dict:
        """Verify a bundle and keep it as the offered update (shown in the UI, never installed
        automatically). The file is copied into the updater's private directory first, so the
        verified bytes are exactly the bytes a later install uses."""
        if not isinstance(path, str) or not path:
            raise UpdateError("path required", "validation_failed")
        if origin not in ("upload", "usb", "cli"):
            raise UpdateError("invalid origin", "validation_failed")
        with self.lock:
            if self.busy():
                raise UpdateError("an update is in progress", "busy")
            src = self._allowed_source(Path(path), privileged)
            size = src.stat().st_size
            if size > MAX_BUNDLE_BYTES:
                raise UpdateError("bundle larger than 200 MB", "too_large")
            if free_bytes(self.paths.offered) < size * 2 + FREE_RESERVE:
                raise UpdateError("not enough free space for the update", "no_space")
            self._publish("verifying", 10, "Checking the update file")
            tmp = self.paths.offered / ".incoming.tmp"
            try:
                shutil.copyfile(src, tmp)
                if src.resolve().parent == self.paths.incoming.resolve():
                    src.unlink(missing_ok=True)
                vb = verify_bundle(tmp, self._trusted(), self.current_version(), allow_downgrade=True)
                downgrade = cmp_versions(vb.version, self.current_version()) <= 0
                final = self.paths.offered / f"lyra-{vb.version}.tar.gz"
                for old in self.paths.offered.glob("lyra-*.tar.gz"):
                    if old != final:
                        old.unlink(missing_ok=True)
                os.replace(tmp, final)
            except BaseException:
                tmp.unlink(missing_ok=True)
                self._publish("idle", 0, "")
                raise
            offer = {**vb.summary(), "origin": origin, "path": str(final), "downgrade": downgrade,
                     "offered_at": utc_now_iso(self.clock())}
            self.state["offered"] = offer
            self._save()
            self._publish("idle", 0, "")
            log.info("offered update %s from %s (verified, signed by %s)", vb.version, origin, vb.signer)
            return {"verified": True, "version": vb.version, "changelog": vb.manifest["changelog"],
                    "requires_reboot": vb.manifest["requires_reboot"], "downgrade": downgrade, "origin": origin}

    # ---- starting jobs -------------------------------------------------------------------------
    def _new_job(self, kind: str, **kw: Any) -> dict:
        cur = self.current_version()
        return {"id": uuid.uuid4().hex[:12], "kind": kind, "phase": "queued", "from": cur,
                "from_previous": self.layout.previous_version(), "target": None, "now": False, "reboot": False,
                "auto": False, "downgrade": False, "requires_reboot": False, "migrations": [],
                "started_at": utc_now_iso(self.clock()), **kw}

    def start_install(self, source: str = "online", path: str | None = None, now: bool = False,
                      reboot: bool = False, downgrade: bool = False, auto: bool = False,
                      privileged: bool = False, background: bool = True) -> dict:
        for name, v in (("now", now), ("reboot", reboot), ("downgrade", downgrade)):
            if not isinstance(v, bool):
                raise UpdateError(f"{name} must be a boolean", "validation_failed")
        if source not in ("online", "file"):
            raise UpdateError("source must be online or file", "validation_failed")
        with self.lock:
            if self.busy():
                raise UpdateError("an update is already in progress", "busy")
            if source == "file":
                if path:
                    self.uploaded(path, "cli" if privileged else "upload", privileged)
                offer = self.state.get("offered")
                if not offer or not Path(offer.get("path", "")).is_file():
                    raise UpdateError("no update file has been provided", "not_found")
                if offer.get("downgrade") and not downgrade:
                    raise UpdateError(f"{offer['version']} is not newer than the installed release; "
                                      "confirm the downgrade explicitly", "downgrade")
                job = self._new_job("install", source="file", bundle=offer["path"], target=offer["version"],
                                    sha256=offer.get("sha256"), now=now, reboot=reboot, downgrade=downgrade)
            else:
                rel = self.state.get("available")
                cur = self.current_version()
                if not rel or cmp_versions(rel["version"], cur) <= 0:
                    rel = self.check()["release"]
                if not rel:
                    raise UpdateError("LYRA is up to date", "up_to_date")
                job = self._new_job("install", source="online", release=rel, target=rel["version"],
                                    sha256=rel["sha256"], now=now, reboot=reboot, auto=auto)
            self.state["job"] = job
            self._save()
            waiting = not now and self._playing()
            self._publish("idle", 0, "Update queued", job, waiting=waiting)
            self._spawn(job, background)
            return {"started": True, "target": job["target"], "waiting_for_idle": waiting}

    def start_rollback(self, now: bool = False, background: bool = True) -> dict:
        with self.lock:
            if self.busy():
                raise UpdateError("an update is already in progress", "busy")
            prev = self.layout.previous_version()
            if not prev:
                raise UpdateError("there is no previous release to roll back to", "not_found")
            job = self._new_job("rollback", target=prev, now=now, downgrade=True)
            self.state["job"] = job
            self._save()
            self._spawn(job, background)
            return {"started": True, "target": prev}

    def _spawn(self, job: dict, background: bool) -> None:
        if not background:
            self._run_job(job)
            return
        self._thread = threading.Thread(target=self._run_job, args=(job,), name="lyra-update-job", daemon=True)
        self._thread.start()

    # ---- the job -------------------------------------------------------------------------------
    def _run_job(self, job: dict) -> None:
        try:
            if job["kind"] == "install":
                self._install_flow(job)
            else:
                self._rollback_flow(job)
        except Exception as e:  # noqa: BLE001 - every failure ends in abort or rollback
            reason = str(e) if isinstance(e, UpdateError) else f"internal error: {type(e).__name__}: {e}"
            if not isinstance(e, UpdateError):
                log.exception("update job failed")
            else:
                log.error("update to %s failed in phase %s: %s", job.get("target"), job.get("phase"), reason)
            if job.get("phase") in PRE_ACTIVATE:
                self._abort(job, reason)
            else:
                self._rollback(job, reason)

    def _install_flow(self, job: dict) -> None:
        self._wait_idle(job)
        if job["source"] == "online":
            self._phase(job, "download")
            bundle = self._download(job)
        else:
            bundle = Path(job["bundle"])
        self._phase(job, "verify")
        vb = self._unpack(job, bundle)
        self._phase(job, "packages")
        self._packages(vb.manifest["required_packages"])
        self._wait_idle(job)
        self._phase(job, "backup")
        self._backup(job)
        self._activate_and_switch(job)

    def _rollback_flow(self, job: dict) -> None:
        if not self.layout.release_dir(job["target"]).is_dir():
            raise UpdateError(f"release {job['target']} is not installed", "not_found")
        self._wait_idle(job)
        self._phase(job, "backup")
        self._backup(job)
        li = self.state.get("last_install") or {}
        # Going back across a release that migrated data: bring back the pre-update snapshot.
        if li.get("to") == job["from"] and li.get("from") == job["target"] and li.get("migrations") \
                and li.get("backup") and Path(li["backup"]).is_dir():
            job["restore_snapshot"] = li["backup"]
            self._save()
        self._activate_and_switch(job)

    def _activate_and_switch(self, job: dict) -> None:
        target = job["target"]
        new_dir = self.layout.release_dir(target)
        self._phase(job, "activate")
        self.system.activate(new_dir)
        self.fault("activated")
        job["db_touched"] = True     # from here on the new code may write the database
        self._phase(job, "switch")
        self.layout.set_links(target, job["from"])
        self.fault("switched")
        if job.get("restore_snapshot"):
            self._restore_backup(Path(job["restore_snapshot"]))
        self._verify_new_release(job)

    def _verify_new_release(self, job: dict) -> None:
        target = job["target"]
        self._phase(job, "restart")
        self.system.restart(self.system.wanted_units(LYRA_SERVICES))
        self._phase(job, "health")
        ok, why = self.health.check()
        if not ok:
            raise UpdateError(f"health check failed: {why}", "health_failed")
        self._phase(job, "self_test")
        ok, out = self.system.self_test(self.layout.release_dir(target), self.paths.keys_dir, target)
        if not ok:
            raise UpdateError(f"the new updater failed its self-test: {out}", "self_test_failed")
        self._commit(job)

    # ---- steps ---------------------------------------------------------------------------------
    def _playing(self) -> bool:
        try:
            return bool(self.core.playback_busy())
        except Exception:  # noqa: BLE001
            return False

    def _wait_idle(self, job: dict) -> None:
        if job.get("now"):
            return
        idle_polls = 0
        announced = False
        while True:
            if self.stop_event.is_set():
                raise UpdateError("updater is stopping", "cancelled")
            if not self._playing():
                idle_polls += 1
                if idle_polls >= 2:
                    return
            else:
                idle_polls = 0
                if not announced:
                    announced = True
                    if job.get("phase") != "wait_idle":
                        self._phase(job, "wait_idle")
                    self._publish("idle", 0, "Update ready: it installs when playback stops", job, waiting=True)
            self.sleep(self.idle_poll_s if idle_polls == 0 else min(self.idle_poll_s, 3.0))

    def _download(self, job: dict) -> Path:
        rel = job["release"]
        size, sha = rel["size_bytes"], rel["sha256"]
        if size > MAX_BUNDLE_BYTES:
            raise UpdateError("release larger than 200 MB", "too_large")
        final = self.paths.downloads / f"lyra-{rel['version']}.tar.gz"
        part = final.with_name(final.name + ".part")
        if final.is_file() and final.stat().st_size == size and sha256_file(final) == sha:
            job["bundle"] = str(final)
            return final
        have = part.stat().st_size if part.exists() else 0
        if free_bytes(self.paths.downloads) < (size - have) + size * 2 + FREE_RESERVE:
            raise UpdateError("not enough free space for the update", "no_space")
        cloud = self.cloud_factory() if self.cloud_factory else None
        if cloud is None:
            raise UpdateError("cloud updates are not configured", "unavailable")
        last_pct = [-1]

        def progress(_chunk: bytes) -> None:
            pct = int(part.stat().st_size * 100 / size) if size else 100
            if pct != last_pct[0]:
                last_pct[0] = pct
                self._publish("downloading", pct * 0.4, f"Downloading {rel['version']} ({pct}%)", job)

        for attempt in range(DOWNLOAD_RETRIES):
            offset = part.stat().st_size if part.exists() else 0
            if offset > size:
                part.unlink()
                offset = 0
            if offset == size:
                break
            try:
                with open(part, "r+b" if part.exists() else "w+b") as f:
                    cloud.download(rel, f, offset, on_chunk=progress, should_stop=self.stop_event.is_set)
                    f.flush()
                    os.fsync(f.fileno())
            except UpdateError as e:
                if e.code != "offline" or attempt == DOWNLOAD_RETRIES - 1:
                    raise
                log.warning("download interrupted (%s); retrying", e)
                self.sleep(self.retry_sleep_s * (attempt + 1))
                continue
            except Exception as e:  # noqa: BLE001 - e.g. DownloadCancelled
                raise UpdateError(f"download failed: {e}", "download_failed") from None
            if part.stat().st_size >= size:
                break
        if not part.exists() or part.stat().st_size != size:
            raise UpdateError("download incomplete", "download_failed")
        if sha256_file(part) != sha:
            part.unlink(missing_ok=True)
            raise UpdateError("downloaded bundle does not match the published SHA-256", "verify_failed")
        os.replace(part, final)
        job["bundle"] = str(final)
        self._save()
        return final

    def _unpack(self, job: dict, bundle: Path) -> VerifiedBundle:
        target_hint = job.get("target")
        cur = job["from"]
        if bundle.is_file() and free_bytes(self.paths.code_root) < bundle.stat().st_size * 4 + FREE_RESERVE:
            raise UpdateError("not enough free space to unpack the update", "no_space")
        self.layout.releases.mkdir(parents=True, exist_ok=True)
        partial = self.layout.partial_dir(target_hint) if is_version(target_hint) else \
            self.layout.releases / f"{job['id']}.partial"
        rmtree(partial)
        vb = verify_bundle(bundle, self._trusted(), cur, allow_downgrade=bool(job.get("downgrade")),
                           extract_to=partial,
                           on_progress=lambda f: self._publish("verifying", 40 + 10 * f, "Verifying the update", job))
        if job.get("sha256") and vb.sha256 != job["sha256"]:
            raise UpdateError("bundle changed since it was offered", "verify_failed")
        if vb.version != target_hint:
            rmtree(partial)
            raise UpdateError(f"bundle is version {vb.version}, expected {target_hint}", "verify_failed")
        if read_source_version(partial / "lyra") != vb.version:
            raise UpdateError("lyra/config.py VERSION does not match the manifest", "verify_failed")
        m = vb.manifest
        job.update(requires_reboot=m["requires_reboot"], migrations=m["migrations"],
                   rotation_key=vb.rotation_key, signed_by=vb.signer, manifest_channel=m["channel"])
        from .layout import finalize_tree
        finalize_tree(partial)
        final = self.layout.release_dir(vb.version)
        if final.exists():  # stale copy (or the old previous) of the same version: replace it
            rmtree(final)
        os.rename(partial, final)
        self._save()
        self.fault("unpacked")
        return vb

    def _packages(self, pkgs: list[str]) -> None:
        if not pkgs:
            return
        missing = self.system.missing_packages(pkgs)
        if missing:
            log.info("installing required packages: %s", " ".join(missing))
            self.system.apt_install(missing)

    def _backup(self, job: dict) -> None:
        d = self.paths.backups / job["id"]
        rmtree(d)
        d.mkdir(parents=True)
        os.chmod(d, 0o700)
        entries: list[dict] = []
        dbp = self.paths.database
        if dbp.exists():
            (d / "database").mkdir()
            conn = lyra_db.connect(dbp)
            try:
                conn.execute("VACUUM INTO ?", (str(d / "database" / "lyra.db"),))
            finally:
                conn.close()
            entries.append({"rel": "database/lyra.db", "kind": "sqlite", "present": True, **_owner(dbp)})
        seen = {"database/lyra.db"}
        for mig in job.get("migrations") or []:
            for rel in mig.get("touches", []):
                if rel in seen:
                    continue
                seen.add(rel)
                src = self.paths.lyra_root / rel
                dst = d / "files" / rel
                if src.is_symlink():
                    continue
                if src.is_dir():
                    shutil.copytree(src, dst, symlinks=True)
                    entries.append({"rel": rel, "kind": "dir", "present": True, **_owner(src)})
                elif src.is_file():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
                    entries.append({"rel": rel, "kind": "file", "present": True, **_owner(src)})
                else:
                    entries.append({"rel": rel, "kind": "file", "present": False})
        atomic_write_json(d / "backup.json", {"job": job["id"], "from": job["from"], "entries": entries}, 0o600)
        job["backup"] = str(d)
        self._save()

    def _restore_backup(self, d: Path) -> None:
        meta = read_json(d / "backup.json")
        if not isinstance(meta, dict):
            log.error("backup %s has no backup.json; database not restored", d)
            return
        self.system.stop([u for u in DB_SERVICES if self.system.unit_exists(u)])
        for e in meta.get("entries", []):
            rel = e["rel"]
            dst = self.paths.lyra_root / rel
            src = d / ("database/lyra.db" if e.get("kind") == "sqlite" else "files/" + rel)
            if not e.get("present"):
                rmtree(dst)
                continue
            if e.get("kind") == "dir":
                rmtree(dst)
                shutil.copytree(src, dst, symlinks=True)
                _chown(dst, e)
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(f".{dst.name}.restore")
            shutil.copy2(src, tmp)
            _chown(tmp, e)
            os.replace(tmp, dst)
            if e.get("kind") == "sqlite":
                for suffix in ("-wal", "-shm"):
                    Path(str(dst) + suffix).unlink(missing_ok=True)
        log.info("restored data from backup %s", d.name)

    # ---- commit / abort / rollback ----------------------------------------------------------
    def _commit(self, job: dict) -> None:
        self._phase(job, "commit")
        target, old = job["target"], job["from"]
        if job.get("rotation_key"):
            try:
                add_trusted_key(self.paths.keys_dir, job["rotation_key"])
            except Exception as e:  # noqa: BLE001 - never undo a healthy release for this
                log.error("could not install the rotated release key: %s", e)
        self.layout.set_links(target, old)
        self.layout.prune()
        self.layout.remove_partials()
        keep = {Path(job["backup"]).name} if job.get("backup") else set()
        for b in self.paths.backups.iterdir():
            if b.name not in keep:
                rmtree(b)
        now = utc_now_iso(self.clock())
        migrated = bool(job.get("migrations")) if job["kind"] == "install" else bool(job.get("restore_snapshot"))
        self.state["last_install"] = {"from": old, "to": target, "backup": job.get("backup"),
                                      "migrations": migrated, "from_previous": job.get("from_previous"), "at": now}
        self.state["last_result"] = {"ok": True, "action": job["kind"], "version": target, "from": old,
                                     "at": now, "requires_reboot": bool(job.get("requires_reboot"))}
        self.state["probation"] = {"version": target, "since": now}
        if job.get("requires_reboot"):
            self.state["pending_reboot"] = target
        offer = self.state.get("offered")
        if offer and offer.get("version") == target:
            Path(offer["path"]).unlink(missing_ok=True)
            self.state["offered"] = None
        avail = self.state.get("available")
        if avail and cmp_versions(avail["version"], target) <= 0:
            self.state["available"] = None
        for f in self.paths.downloads.glob("lyra-*"):
            f.unlink(missing_ok=True)
        self.state["job"] = None
        self._save()
        msg = f"LYRA {target} installed" if job["kind"] == "install" else f"Rolled back to LYRA {target}"
        if job.get("requires_reboot"):
            msg += " - restart to finish"
        self._publish("done", 100, msg)
        self.fault("committed")
        log.info("%s", msg)
        if job.get("requires_reboot") and (job.get("reboot") or (job.get("auto") and in_quiet_window(self.clock()))):
            self._reboot("update requires a reboot")
            return
        if self.running_version != target:
            self.system.restart_updater()   # run the updater code of the release that is now current

    def _cleanup_release(self, job: dict) -> None:
        target = job.get("target")
        keep = {job.get("from"), job.get("from_previous"), self.layout.current_version(),
                self.layout.previous_version()}
        if job.get("kind") in ("install", "recover") and is_version(target) and target not in keep:
            rmtree(self.layout.release_dir(target))
        self.layout.remove_partials()
        for f in self.paths.downloads.glob("*.part"):
            f.unlink(missing_ok=True)
        if job.get("backup"):
            li = self.state.get("last_install") or {}
            if li.get("backup") != job["backup"]:
                rmtree(Path(job["backup"]))

    def _abort(self, job: dict, reason: str) -> None:
        """Failure before anything on the system changed."""
        try:
            self._cleanup_release(job)
        except OSError as e:
            log.error("cleanup after failed update: %s", e)
        self.state["last_result"] = {"ok": False, "action": job.get("kind"), "version": job.get("target"),
                                     "reason": reason, "rolled_back_to": None, "changed": False,
                                     "at": utc_now_iso(self.clock())}
        self.state["job"] = None
        self._save()
        self._publish("failed", 0, f"Update failed: {reason}")

    def _rollback(self, job: dict, reason: str) -> None:
        """Return to ``job['from']``: links, system files, data, services. Idempotent, so a power
        loss during the rollback simply runs it again."""
        job.setdefault("reason", reason)
        self._phase(job, "rollback", "Update failed - restoring the previous version")
        reason = job["reason"]
        old, prev = job.get("from"), job.get("from_previous")
        errors: list[str] = []
        if old and self.layout.release_dir(old).is_dir():
            prev_ok = prev if prev and prev != job.get("target") and self.layout.release_dir(prev).is_dir() else None
            if job.get("kind") == "rollback":   # a failed manual rollback: previous stays the target
                prev_ok = job.get("target") if self.layout.release_dir(job["target"]).is_dir() else prev_ok
            try:
                self.layout.set_links(old, prev_ok)
            except Exception as e:  # noqa: BLE001
                errors.append(f"links: {e}")
            try:
                self.system.activate(self.layout.release_dir(old))
            except Exception as e:  # noqa: BLE001
                errors.append(f"activate {old}: {e}")
        else:
            errors.append(f"release {old} is missing")
        if job.get("db_touched") and job.get("backup") and Path(job["backup"]).is_dir():
            try:
                self._restore_backup(Path(job["backup"]))
            except Exception as e:  # noqa: BLE001
                errors.append(f"restore data: {e}")
        try:
            self.system.restart(self.system.wanted_units(LYRA_SERVICES))
        except Exception as e:  # noqa: BLE001
            errors.append(f"restart: {e}")
        try:
            healthy, why = self.health.check()
        except Exception as e:  # noqa: BLE001
            healthy, why = False, str(e)
        try:
            self._cleanup_release(job)
        except OSError as e:
            errors.append(f"cleanup: {e}")
        self.state["last_result"] = {"ok": False, "action": job.get("kind"), "version": job.get("target"),
                                     "reason": reason, "rolled_back_to": old, "changed": True,
                                     "healthy_after_rollback": healthy,
                                     "health": why, "rollback_errors": errors, "at": utc_now_iso(self.clock())}
        self.state["job"] = None
        self._save()
        self._publish("failed", 0, f"Update failed, LYRA {old} restored: {reason}")
        log.error("rolled back to %s (%s)%s", old, reason, f"; problems: {errors}" if errors else "")
        if self.running_version is not None and self.running_version != old:
            self.system.restart_updater()

    # ---- recovery ------------------------------------------------------------------------------
    def recover_on_start(self) -> None:
        job = self.job
        if job is None:
            self.layout.remove_partials()
            for f in self.paths.downloads.glob("*.part"):
                f.unlink(missing_ok=True)
            self._publish("idle", 0, "")
            return
        phase = job.get("phase")
        log.warning("resuming interrupted %s job (phase %s, target %s)", job.get("kind"), phase, job.get("target"))
        try:
            if phase in PRE_ACTIVATE:
                self._abort(job, f"interrupted during {phase} (power loss or restart); nothing was changed")
            elif phase == "commit":
                self._commit(job)
            elif phase == "rollback":
                self._rollback(job, job.get("reason") or "interrupted")
            elif self.layout.current_version() == job.get("target"):
                try:
                    self._verify_new_release(job)
                except Exception as e:  # noqa: BLE001
                    self._rollback(job, f"interrupted during {phase}, then: {e}")
            else:
                self._rollback(job, f"interrupted during {phase} (power loss or restart)")
        except Exception:  # noqa: BLE001 - last resort, never crash-loop on recovery
            log.exception("recovery failed")
            self.state["job"] = None
            self._save()

    # ---- background maintenance ------------------------------------------------------------------
    def tick(self) -> None:
        """Called about once a minute: probation, quiet-window reboots (only when auto updates are on)."""
        prob = self.state.get("probation")
        if prob and prob.get("version") == self.running_version and \
                self.monotonic() - self._started_mono >= PROBATION_S:
            self.state["probation"] = None
            self._save()
            log.info("lyra-update %s ran %ds without failing: probation over", self.running_version, PROBATION_S)
        if self.state.get("pending_reboot") and self.state["pending_reboot"] != self.layout.current_version():
            self.state["pending_reboot"] = None
            self._save()
        if not self.busy() and self.status.get("phase") in ("idle", "done", "failed"):
            if self.status.get("os_reboot_required") != self.os_reboot_required():
                self._publish(self.status["phase"], self.status.get("progress", 0), self.status.get("message", ""))
        if not self.config["auto"] or self.busy():
            return
        now = self.clock()
        if (self.state.get("pending_reboot") or self.os_reboot_required()) and in_quiet_window(now) \
                and not self._playing() and now - float(self.state.get("last_auto_reboot_at") or 0) > AUTO_REBOOT_MIN_GAP_S:
            self.state["last_auto_reboot_at"] = now
            self._save()
            self._reboot("quiet-window reboot (auto updates on)")

    def auto_check(self) -> dict:
        """Daily timer (lyra-update-check.timer): online check, install when auto is on."""
        if not self.config["auto"]:
            return {"auto": False, "started": False}
        if self.busy():
            return {"auto": True, "started": False, "reason": "busy"}
        r = self.check()
        rel = r.get("release")
        if not rel:
            return {"auto": True, "started": False, "available": False}
        out = self.start_install("online", auto=True)
        return {"auto": True, "available": True, **out}

    def _reboot(self, why: str) -> None:
        log.warning("rebooting: %s", why)
        self.state["pending_reboot"] = None
        self._save()
        self._publish("restarting", 100, "Restarting LYRA")
        self.system.reboot()

    def stop(self) -> None:
        self.stop_event.set()


def _phase_message(phase: str, job: dict) -> str:
    t = job.get("target") or ""
    return {"queued": "Update queued", "wait_idle": "Update ready: it installs when playback stops",
            "download": f"Downloading LYRA {t}", "verify": f"Verifying LYRA {t}",
            "packages": "Installing system packages", "backup": "Backing up your library",
            "activate": f"Installing LYRA {t}", "switch": f"Switching to LYRA {t}",
            "restart": "Restarting LYRA", "health": "Checking that everything works",
            "self_test": "Checking the updater", "commit": "Finishing",
            "rollback": "Restoring the previous version"}.get(phase, "")


def _public_offer(o: Any) -> Any:
    if not isinstance(o, dict):
        return None
    return {k: v for k, v in o.items() if k != "path"}


def _owner(p: Path) -> dict:
    st = p.stat()
    return {"uid": st.st_uid, "gid": st.st_gid, "mode": st.st_mode & 0o7777}


def _chown(p: Path, e: dict) -> None:
    if os.name == "posix" and os.geteuid() == 0 and "uid" in e:
        try:
            os.chown(p, e["uid"], e["gid"], follow_symlinks=False)
        except OSError:
            pass
    if "mode" in e and not p.is_dir():
        try:
            os.chmod(p, e["mode"])
        except OSError:
            pass


__all__ = ["UpdateService", "StateStore", "in_quiet_window", "check_versions"]
