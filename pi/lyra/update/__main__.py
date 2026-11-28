"""``python3 -m lyra.update``: the lyra-update daemon (root), or ``--self-test``.

Self-test (run by the *old* updater against the *new* release before committing, with
``PYTHONPATH=<new release>``): imports every updater module, loads the trusted keys, checks that
python3-cryptography works and binds a control socket in a temporary directory. Exit 0 = OK.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import tempfile
import threading
from pathlib import Path


def pin_code_paths() -> None:
    """Resolve ``/opt/lyra/current`` (a symlink that the updater itself switches) to the real
    release directory for this process, so modules imported later always come from the release
    this process started from - never half from the old and half from the new one."""
    sys.path[:] = [os.path.realpath(p) if p and os.path.islink(p) else p for p in sys.path]
    for name, mod in list(sys.modules.items()):
        if (name == "lyra" or name.startswith("lyra.")) and hasattr(mod, "__path__"):
            try:
                mod.__path__[:] = [os.path.realpath(p) for p in mod.__path__]  # type: ignore[index]
            except TypeError:
                pass


def self_test(keys_dir: Path, expect_version: str | None) -> int:
    report: dict = {"ok": False}
    try:
        from .. import config
        from . import bundle, cloud, ctl, keys, layout, recover, server, service, system, usb, util  # noqa: F401
        report["version"] = config.VERSION
        if expect_version and config.VERSION != expect_version:
            raise RuntimeError(f"release says {config.VERSION}, expected {expect_version}")
        if not keys.crypto_available():
            raise RuntimeError("python3-cryptography is not importable")
        trusted = keys.TrustedKeys.load(keys_dir)
        if len(trusted) == 0:
            raise RuntimeError(f"no trusted release keys in {keys_dir}")
        report["keys"] = trusted.fingerprints()
        if hasattr(__import__("socket"), "AF_UNIX"):
            with tempfile.TemporaryDirectory(prefix="lyra-update-selftest-") as d:
                srv = server.ControlServer(os.path.join(d, "t.sock"), lambda op, a, p: {"pong": True}, group=None)
                srv.server_close()
        report["ok"] = True
    except Exception as e:  # noqa: BLE001
        report["error"] = f"{type(e).__name__}: {e}"
    print(json.dumps(report))
    return 0 if report["ok"] else 1


def run_daemon() -> int:
    from ..config import VERSION, load_config
    from . import UpdatePaths
    from .cloud import UpdateCloud
    from .server import ControlServer, allowed_uids_for, make_handler
    from .service import UpdateService
    from .system import CoreProbe, HostSystem

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    log = logging.getLogger("lyra.update")
    cfg = load_config()
    paths = UpdatePaths.from_env()
    system = HostSystem()
    svc = UpdateService(paths, system, CoreProbe(cfg.local_api_url),
                        cloud_factory=lambda: UpdateCloud.from_device(cfg), running_version=VERSION)
    srv = ControlServer(str(paths.socket), make_handler(svc), allowed_uids=allowed_uids_for(("lyra",))).start()
    log.info("lyra-update %s listening on %s (current release %s)", VERSION, paths.socket,
             svc.layout.current_version())
    stop = threading.Event()

    def on_signal(signum: int, _frame: object) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    # Recovery runs as the first "job" so the socket already answers (busy) meanwhile.
    rec = threading.Thread(target=svc.recover_on_start, name="lyra-update-recover", daemon=True)
    svc._thread = rec
    rec.start()
    while not stop.wait(30):
        try:
            svc.tick()
        except Exception:  # noqa: BLE001
            log.exception("periodic tick failed")
    svc.stop()
    srv.shutdown()
    srv.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    pin_code_paths()
    ap = argparse.ArgumentParser(prog="python3 -m lyra.update")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--keys", type=Path, default=Path("/etc/lyra/update-keys"))
    ap.add_argument("--expect-version")
    a = ap.parse_args(argv)
    if a.self_test:
        return self_test(a.keys, a.expect_version)
    # Import everything the daemon may need while the code paths are pinned.
    from . import bundle, cloud, keys, layout, server, service, system, util  # noqa: F401
    return run_daemon()


if __name__ == "__main__":
    sys.exit(main())
