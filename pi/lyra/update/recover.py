"""``python3 -m lyra.update.recover`` - lyra-update-rollback.service (``OnFailure=`` of
lyra-update.service), started with ``PYTHONPATH=/opt/lyra/previous``: the *old* updater code
rescues a device whose *new* updater cannot run.

It only acts when the failure belongs to a fresh update:

* an update job is still recorded (the new updater died before finishing it), or
* the current release is still on probation (committed less than ``PROBATION_S`` of updater
  run time ago).

Then it rolls back exactly like a failed health check (links, ``install.sh --activate`` of the
previous release, data restore when the update migrated data, service restarts) and starts
lyra-update again from the restored release. Otherwise it logs and exits: a long-running release
is never rolled back behind the user's back.
"""
from __future__ import annotations

import logging
import sys
import uuid


def main(argv: list[str] | None = None) -> int:
    from .__main__ import pin_code_paths
    pin_code_paths()
    from ..config import VERSION, load_config
    from . import UPDATER_UNIT, UpdatePaths
    from .service import UpdateService
    from .system import CoreProbe, HostSystem

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    log = logging.getLogger("lyra.update.recover")
    paths = UpdatePaths.from_env()
    system = HostSystem()
    args = sys.argv[1:] if argv is None else argv
    if "--force" not in args and system.run(["systemctl", "is-failed", "--quiet", UPDATER_UNIT], 30)[0] != 0:
        log.info("%s is not failed: nothing to recover", UPDATER_UNIT)
        return 0
    svc = UpdateService(paths, system, CoreProbe(load_config().local_api_url), running_version=VERSION)
    acted = recover(svc)
    if acted:
        system.run(["systemctl", "reset-failed", UPDATER_UNIT], 30)
        system.run(["systemctl", "--no-block", "start", UPDATER_UNIT], 30)
    else:
        log.warning("lyra-update failed, but no recent update is involved: nothing rolled back "
                    "(see: journalctl -u lyra-update)")
    return 0


def recover(svc: "object") -> bool:
    """Returns True when it rolled something back. ``svc`` is an UpdateService."""
    from .service import PRE_ACTIVATE
    from .util import utc_now_iso
    log = logging.getLogger("lyra.update.recover")
    st = svc.state  # type: ignore[attr-defined]
    lay = svc.layout  # type: ignore[attr-defined]
    cur = lay.current_version()
    job = st.get("job")
    if isinstance(job, dict):
        log.warning("recovering interrupted %s job (phase %s)", job.get("kind"), job.get("phase"))
        if job.get("phase") in PRE_ACTIVATE or job.get("phase") == "rollback" or cur != job.get("target"):
            svc.recover_on_start()  # type: ignore[attr-defined]
        else:
            # The new release is current and its updater died while finishing the job.
            svc._rollback(job, f"lyra-update failed while installing {cur}; "  # type: ignore[attr-defined]
                          f"recovery restored {job.get('from')}")
        return True
    prob = st.get("probation")
    cur = lay.current_version()
    if not (isinstance(prob, dict) and prob.get("version") == cur):
        return False
    li = st.get("last_install") or {}
    back_to = li.get("from") if li.get("to") == cur else lay.previous_version()
    if not back_to or not lay.release_dir(back_to).is_dir():
        log.error("release %s is on probation but no previous release is installed", cur)
        return False
    synthetic = {"id": uuid.uuid4().hex[:12], "kind": "recover", "phase": "rollback", "from": back_to,
                 "from_previous": li.get("from_previous") if li.get("to") == cur else None,
                 "target": cur, "backup": li.get("backup") if li.get("migrations") else None,
                 "db_touched": bool(li.get("migrations")), "started_at": utc_now_iso()}
    st["probation"] = None
    st["job"] = synthetic
    svc._save()  # type: ignore[attr-defined]
    svc._rollback(synthetic, f"lyra-update {cur} failed to run after the update; "  # type: ignore[attr-defined]
                  f"recovery restored {back_to}")
    return True


if __name__ == "__main__":
    sys.exit(main())
