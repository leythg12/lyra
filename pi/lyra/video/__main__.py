"""``python3 -m lyra.video`` - lyra-video.service: transcoder worker + panel player + control socket.

Other modes (for the device owner / the lead's on-device checks)::

    python3 -m lyra.video --bench [N] [--fb /dev/fb1] [--no-sync]   write N full frames, print fps
    python3 -m lyra.video --reset-pin                              remove the video PIN
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from typing import Any


def _handler(player: Any, transcoder: Any, store: Any):
    from .control import VideoServiceError

    def num(args: dict, key: str) -> Any:
        v = args.get(key)
        if v is None:
            return None
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise VideoServiceError(f"{key} must be a number", "validation_failed")
        return int(v)

    def handle(op: str, args: dict) -> Any:
        if op == "status":
            return player.status()
        if op == "play":
            try:
                return player.play(str(args.get("video_id")), num(args, "position_ms") or 0)
            except LookupError:
                raise VideoServiceError("no such video", "not_found") from None
            except ValueError as e:
                raise VideoServiceError(str(e), "conflict") from None
            except RuntimeError as e:
                raise VideoServiceError(str(e), "unavailable") from None
            except Exception as e:  # noqa: BLE001 - store.require raises VideoError
                if getattr(e, "code", None) == "not_found":
                    raise VideoServiceError("no such video", "not_found") from None
                raise
        if op == "pause":
            return player.pause()
        if op == "resume":
            return player.resume()
        if op == "stop":
            return player.stop()
        if op == "seek":
            return player.seek(num(args, "position_ms"), num(args, "delta_ms"))
        if op == "volume":
            return player.set_volume(num(args, "volume"), num(args, "delta"))
        if op == "tap":
            return player.tap(num(args, "x") or 0, num(args, "y") or 0)
        if op == "music":
            return player.music(bool(args.get("resume")))
        if op == "kick":                       # a new original is waiting (upload / sync)
            transcoder.wake.set()
            return {"queued": len(store.pending_transcodes())}
        if op == "transcoder":
            return transcoder.status()
        raise VideoServiceError(f"unknown op {op!r}", "bad_request")
    return handle


def run_daemon() -> int:
    log = logging.getLogger("lyra.video")
    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
    os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
    from ..config import load_config
    from ..db import Database
    from ..screen.display import find_spi_framebuffer
    from .control import ControlServer, socket_address
    from .core_client import CoreClient
    from .player import Player
    from .store import VideoStore
    from .transcode import Transcoder

    config = load_config()
    while True:
        try:
            config.paths.ensure()
            db = Database.open(config.paths)
            store = VideoStore(db, config.paths.root)
            break
        except Exception:  # noqa: BLE001
            log.exception("startup failed; retrying in 10 s")
            time.sleep(10)
    core = CoreClient(config.local_api_url)
    transcoder = Transcoder(store, music_playing=core.music_playing)
    panel = find_spi_framebuffer()
    if panel is None:
        log.warning("no SPI panel framebuffer found: panel playback unavailable (transcoding still runs)")
    else:
        log.info("panel framebuffer %s (%s, %dx%d, %d bpp)", panel.path, panel.name, panel.width,
                 panel.height, panel.bpp)
    player = Player(store, core, panel=panel, transcoder=transcoder)
    stop = threading.Event()
    server = ControlServer(socket_address(), _handler(player, transcoder, store)).start()
    log.info("lyra-video listening on %s", server.bound)
    worker = threading.Thread(target=transcoder.run_forever, args=(stop,), name="lyra-video-transcode",
                              daemon=True)
    worker.start()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, lambda *_: stop.set())
        except (ValueError, OSError):
            pass
    try:
        while not stop.wait(1.0):
            pass
    finally:
        log.info("stopping lyra-video")
        transcoder.wake.set()
        try:
            player.close()
        finally:
            server.stop()
            transcoder.resume()
            db.close()
    return 0


def run_bench(frames: int, fb: str | None, sync: bool | None) -> int:
    from ..screen.display import fb_info, find_spi_framebuffer
    from .player import bench
    info = fb_info(fb) if fb else find_spi_framebuffer()
    if info is None:
        print("no framebuffer found (use --fb /dev/fbN)", file=sys.stderr)
        return 2
    results = []
    modes = [sync] if sync is not None else [False, True]
    for m in modes:
        r = bench(info, frames, m)
        results.append(r)
        what = ("write + fsync (flushed to the panel)" if r["fsync"] else
                "write only (fsync unsupported: writes may be coalesced by the driver)"
                if m else "write only (driver may coalesce frames)")
        print(f"{info.path} {info.name} {info.width}x{info.height} {info.bpp} bpp: "
              f"{r['frames']} frames in {r['seconds']:.2f} s = {r['fps']:.2f} fps, "
              f"{r['mb_per_s']:.2f} MB/s - {what}")
    print(json.dumps(results))
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(stream=sys.stderr, level=os.environ.get("LYRA_LOG_LEVEL", "INFO").upper(),
                        format="%(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(prog="python3 -m lyra.video")
    ap.add_argument("--bench", nargs="?", type=int, const=60, metavar="N",
                    help="write N full frames to the panel framebuffer and print the achieved fps")
    ap.add_argument("--fb", help="framebuffer device for --bench (default: the SPI panel)")
    ap.add_argument("--no-sync", action="store_true", help="--bench: only the plain write() mode")
    ap.add_argument("--sync", action="store_true", help="--bench: only the write()+fsync() mode")
    ap.add_argument("--reset-pin", action="store_true", help="remove the video PIN")
    a = ap.parse_args(argv)
    if a.bench is not None:
        sync = False if a.no_sync else (True if a.sync else None)
        return run_bench(max(1, a.bench), a.fb, sync)
    if a.reset_pin:
        from ..config import load_config
        from ..db import Database
        from .store import VideoStore
        cfg = load_config()
        db = Database.open(cfg.paths)
        VideoStore(db, cfg.paths.root).set_setting("video.pin_hash", None)
        db.close()
        print("video PIN removed (restart lyra-core to log out open sessions: sudo systemctl restart lyra-core)")
        return 0
    return run_daemon()


if __name__ == "__main__":
    sys.exit(main())
