"""lyra-screen entry point: ``python3 -m lyra.screen``.

Options (for development; the systemd unit uses none):
  --api URL           lyra-core local API (default: from /etc/lyra/lyra.conf, loopback)
  --headless          no framebuffer / touch (render into memory only)
  --screenshots DIR   headless: render each screen once to PNG files in DIR and exit
  --calibrate         force touch calibration on start
  --idle SECONDS      blank the screen after SECONDS without touch (0 = never)

Environment: LYRA_SCREEN_FBDEV / SDL_FBDEV (framebuffer override), LYRA_TOUCH_DEVICE (input
override), LYRA_SCREEN_STATE (calibration dir, default $STATE_DIRECTORY or /var/lib/lyra-screen).
"""
from __future__ import annotations

import argparse
import configparser
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger("lyra.screen")


def _prepare_sdl() -> None:
    # pygame 2 / SDL2 has no fbcon driver; we only use SDL for software surfaces + fonts and copy
    # pixels to the framebuffer ourselves (lyra.screen.display). Never let SDL open a display or
    # an audio device: ALSA belongs to MPD.
    wanted = os.environ.get("SDL_VIDEODRIVER", "")
    if wanted and wanted != "dummy":
        log.info("SDL_VIDEODRIVER=%s ignored: rendering off-screen and writing the framebuffer directly", wanted)
    os.environ["SDL_VIDEODRIVER"] = "dummy"
    os.environ["SDL_AUDIODRIVER"] = "dummy"
    os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")


def _screen_config() -> configparser.SectionProxy | dict:
    parser = configparser.ConfigParser()
    path = os.environ.get("LYRA_CONFIG", "/etc/lyra/lyra.conf")
    try:
        parser.read(path, encoding="utf-8")
    except (OSError, configparser.Error):
        return {}
    return parser["screen"] if parser.has_section("screen") else {}


def _state_dir() -> Path:
    d = os.environ.get("LYRA_SCREEN_STATE") or os.environ.get("STATE_DIRECTORY") or "/var/lib/lyra-screen"
    return Path(d.split(":")[0])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lyra.screen", description="LYRA touchscreen UI")
    ap.add_argument("--api")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--screenshots")
    ap.add_argument("--calibrate", action="store_true")
    ap.add_argument("--idle", type=float)
    ap.add_argument("--render-splash", metavar="PATH",
                    help="write the boot logo as raw RGB565 (480x320) - or PNG if PATH ends in .png - and exit")
    args = ap.parse_args(argv)
    logging.basicConfig(level=os.environ.get("LYRA_LOG_LEVEL", "INFO"),
                        format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    _prepare_sdl()

    from ..config import load_config
    cfg = load_config()
    scfg = _screen_config()
    api_url = args.api or cfg.local_api_url
    idle = args.idle if args.idle is not None else float(scfg.get("idle_timeout_s", "0") or 0)

    try:
        import pygame  # noqa: F401
    except ImportError:
        log.error("pygame is not installed (apt install python3-pygame)")
        return 1

    from . import display, touch
    from .api_client import LocalApi
    from .ui import App, W, H

    if args.render_splash:
        return _render_splash(Path(args.render_splash))

    headless = args.headless or bool(args.screenshots)
    if headless:
        writer = display.NullWriter(W, H)
    else:
        info = display.wait_for_framebuffer(float(scfg.get("framebuffer_wait_s", "30") or 30))
        if info is None:
            # No panel attached (or overlay missing): exit cleanly so systemd does not restart us
            # in a loop on a headless LYRA.
            log.warning("no SPI framebuffer found (dtoverlay=piscreen missing or no display "
                        "attached) - lyra-screen not started")
            return 0
        if (info.width, info.height) != (W, H):
            log.warning("framebuffer %s is %dx%d, UI is designed for %dx%d (check rotate= in config.txt)",
                        info.path, info.width, info.height, W, H)
        log.info("display %s (%s) %dx%d %dbpp", info.path, info.name, info.width, info.height, info.bpp)
        writer = display.FramebufferWriter(info)

    cal_path = _state_dir() / "touch-calibration.json"
    calibration = None if args.calibrate else touch.Calibration.load(cal_path)
    if calibration is None and headless:
        calibration = touch.Calibration.default(W, H)

    app = App(LocalApi(api_url), writer, calibration=calibration, calibration_path=cal_path,
              idle_timeout_s=idle)

    if args.screenshots:
        return _screenshots(app, Path(args.screenshots))

    if not headless:
        def attach_touch() -> None:
            while True:
                dev = touch.find_touch_device()
                if dev:
                    log.info("touch input %s", dev)
                    touch.TouchReader(dev, app.feed_raw).start()
                    return
                log.warning("touch controller not found (ADS7846); retrying in 10 s")
                time.sleep(10)
        threading.Thread(target=attach_touch, name="lyra-touch-attach", daemon=True).start()

    def on_term(signum, frame):
        app.stop()
    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    try:
        app.run()
    finally:
        try:
            app.final_frame()           # "Shutting down…" / "Restarting…" / "Updating…", never a frozen UI
        except Exception:  # noqa: BLE001
            pass
        writer.close()
    return 0


def _render_splash(path: Path) -> int:
    """Pre-render the early boot splash (used by lyra-splash.service and the Plymouth theme)."""
    import pygame
    from . import extras
    from .ui import Fonts, W, H
    surf = extras.render_static_splash(Fonts(), (W, H))
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() == ".png":
        pygame.image.save(surf, str(path))
    else:
        out = pygame.Surface((W, H), 0, 16, (0xF800, 0x07E0, 0x001F, 0))
        out.blit(surf, (0, 0))
        data = out.get_buffer().raw
        pitch = out.get_pitch()
        rows = b"".join(data[y * pitch:y * pitch + W * 2] for y in range(H))
        path.write_bytes(rows)
    log.info("wrote %s", path)
    return 0


def _screenshots(app, out: Path) -> int:
    """Render every screen once (headless) for docs / visual review."""
    import pygame
    from .ui import Keyboard, LetterPicker, Dialog

    out.mkdir(parents=True, exist_ok=True)
    app.start_poller()
    deadline = time.monotonic() + 8
    while not app.connected and time.monotonic() < deadline:
        time.sleep(0.2)

    def settle(seconds: float = 1.5) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            app.process_results()
            app.render()
            time.sleep(0.05)

    def shot(name: str) -> None:
        settle()
        pygame.image.save(app.render(), str(out / f"{name}.png"))
        log.info("wrote %s", out / f"{name}.png")

    shot("01-now-playing" if app.connected else "00-connecting")
    if not app.connected:
        return 1
    lib = app.screens["library"]
    app.goto("library")
    shot("02-library-artists")
    lib.set_root("albums")
    shot("03-library-albums")
    lib.set_root("artists")
    settle()
    rows = lib.stack[-1].list.rows
    if rows:
        lib.open_artist(rows[0].data["artist"])
        shot("04-library-artist")
    app.push_overlay(LetterPicker(lambda p: None))
    shot("05-letter-picker")
    app.overlays.clear()
    app.push_overlay(Keyboard("Password for Home-WiFi", lambda t: None, masked=True, initial="secret"))
    shot("06-keyboard")
    app.overlays.clear()
    st = app.screens["settings"]
    app.goto("settings")
    for tab in ("wifi", "bt", "system"):
        st.set_tab(tab)
        shot(f"07-settings-{tab}")
    app.push_overlay(Dialog("Shut down LYRA?", "Wait for the green LED to stop before unplugging the battery.",
                            [("Cancel", None, "ghost"), ("Shut down", None, "danger")]))
    shot("08-dialog")
    app.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
