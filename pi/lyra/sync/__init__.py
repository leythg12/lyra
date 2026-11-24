"""LYRA Sync: the only process on the Pi that talks to the cloud (see docs/SYNC.md).

Modules: ``client`` (HTTP), ``engine`` (change feed -> SQLite), ``downloader`` (queue),
``agent`` (registration, heartbeat, commands, scheduling), ``local`` (lyra-core internal API).
Run with ``python -m lyra.sync``.
"""
