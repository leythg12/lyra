"""LYRA OS configuration: filesystem layout, static config file and default settings.

Everything is relative to ``LYRA_ROOT`` (default ``/var/lib/lyra``) so tests and simulations can
run on any OS with a temporary directory. ``LYRA_CONFIG`` overrides ``/etc/lyra/lyra.conf``.
"""
from __future__ import annotations

import configparser
import os
from dataclasses import dataclass, field
from pathlib import Path

VERSION = "1.0.0"

DEFAULT_SETTINGS: dict[str, object] = {
    "audio.output": "analog",            # "analog" | "bluetooth"
    "audio.bt_address": None,            # preferred bluetooth sink address
    "audio.fallback_to_analog": True,
    "player.volume": 60,
    "player.shuffle": False,
    "player.repeat": "off",              # off | all | one
    "player.crossfade_s": 0,
    "player.resume_autoplay": False,
    "sync.deletion_policy": "keep",      # keep | mirror (cloud value wins when claimed)
    "device.name": "LYRA",
}


@dataclass(frozen=True)
class Paths:
    root: Path

    @property
    def device(self) -> Path: return self.root / "device"
    @property
    def identity_file(self) -> Path: return self.device / "identity.json"
    @property
    def credentials_file(self) -> Path: return self.device / "credentials.json"
    @property
    def music(self) -> Path: return self.root / "music"
    @property
    def music_cloud(self) -> Path: return self.music / "cloud"
    @property
    def music_local(self) -> Path: return self.music / "local"
    @property
    def playlists(self) -> Path: return self.root / "playlists"
    @property
    def artwork(self) -> Path: return self.root / "artwork"
    @property
    def database_dir(self) -> Path: return self.root / "database"
    @property
    def database(self) -> Path: return self.database_dir / "lyra.db"
    @property
    def cache(self) -> Path: return self.root / "cache"
    @property
    def logs(self) -> Path: return self.root / "logs"
    @property
    def backups(self) -> Path: return self.root / "backups"

    def all_dirs(self) -> list[Path]:
        return [self.device, self.music, self.music_cloud, self.music_local, self.playlists,
                self.artwork, self.database_dir, self.cache, self.logs, self.backups]

    def ensure(self) -> None:
        for d in self.all_dirs():
            d.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.device, 0o700)
        except OSError:
            pass


@dataclass(frozen=True)
class Config:
    paths: Paths
    cloud_url: str = "https://music.leyth.dev"
    local_api_host: str = "0.0.0.0"
    local_api_port: int = 80
    mpd_host: str = "127.0.0.1"
    mpd_port: int = 6600
    heartbeat_interval_s: int = 15
    sync_interval_s: int = 300
    bluetooth_backend: str = "bluetoothctl"   # "bluetoothctl" | "fake"
    mpd_backend: str = "mpd"                  # "mpd" | "fake"
    # Optional PIN for LAN requests to the local API (header X-Lyra-Pin); None/empty = no PIN.
    local_api_pin: str | None = None
    extra: dict[str, str] = field(default_factory=dict)

    @property
    def api_base(self) -> str:
        return self.cloud_url.rstrip("/") + "/api/v1"

    @property
    def local_api_url(self) -> str:
        host = "127.0.0.1" if self.local_api_host in ("0.0.0.0", "::") else self.local_api_host
        return f"http://{host}:{self.local_api_port}"


def load_config(config_file: str | os.PathLike[str] | None = None) -> Config:
    root = Path(os.environ.get("LYRA_ROOT", "/var/lib/lyra"))
    cfg_path = Path(config_file or os.environ.get("LYRA_CONFIG", "/etc/lyra/lyra.conf"))
    parser = configparser.ConfigParser()
    if cfg_path.exists():
        parser.read(cfg_path, encoding="utf-8")
    s = parser["lyra"] if parser.has_section("lyra") else {}

    def get(key: str, default: str) -> str:
        env = os.environ.get("LYRA_" + key.upper())
        if env is not None:
            return env
        return s.get(key, default) if s else default

    if get("root", "") and "LYRA_ROOT" not in os.environ:
        root = Path(get("root", str(root)))
    return Config(
        paths=Paths(root),
        cloud_url=get("cloud_url", "https://music.leyth.dev"),
        local_api_host=get("local_api_host", "0.0.0.0"),
        local_api_port=int(get("local_api_port", "80")),
        mpd_host=get("mpd_host", "127.0.0.1"),
        mpd_port=int(get("mpd_port", "6600")),
        heartbeat_interval_s=int(get("heartbeat_interval_s", "15")),
        sync_interval_s=int(get("sync_interval_s", "300")),
        bluetooth_backend=get("bluetooth_backend", "bluetoothctl"),
        mpd_backend=get("mpd_backend", "mpd"),
        local_api_pin=get("local_api_pin", "").strip() or None,
    )
