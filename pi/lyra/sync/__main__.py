"""Entry point: ``python3 -m lyra.sync`` (systemd unit lyra-sync.service)."""
from __future__ import annotations

import logging
import os
import sys
import time


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        stream=sys.stderr,
        level=os.environ.get("LYRA_LOG_LEVEL", "INFO").upper(),
        format="%(levelname)s %(name)s: %(message)s",  # journald adds timestamps
    )
    log = logging.getLogger("lyra.sync")
    from ..config import load_config
    from ..db import Database
    from ..device.identity import load_or_create_identity
    from .agent import SyncAgent

    config = load_config()
    # The DB or the identity may be briefly unavailable (first boot still running, SD hiccup):
    # retry instead of exiting so systemd does not have to restart us in a tight loop.
    while True:
        try:
            config.paths.ensure()
            db = Database.open(config.paths)
            identity = load_or_create_identity(config.paths)
            break
        except Exception:  # noqa: BLE001
            log.exception("startup failed; retrying in 10 s")
            time.sleep(10)
    agent = SyncAgent(config, db, identity)
    try:
        agent.run()
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
