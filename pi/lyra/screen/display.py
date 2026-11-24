"""Linux framebuffer output for the SPI display (fbtft, e.g. ``fb_ili9486``).

pygame 2 (SDL2, what Debian ships) has no ``fbcon`` video driver any more, so lyra-screen renders
into an off-screen pygame Surface whose pixel format equals the framebuffer's (RGB565 for fbtft)
and copies it to ``/dev/fbN`` itself. Only rows that changed are written: fbtft's deferred I/O
then transfers just those pages over SPI, which keeps CPU and SPI traffic low on battery power.
"""
from __future__ import annotations

import glob
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("lyra.screen.display")

SPI_FB_HINTS = ("fb_ili9486", "fb_ili9488", "fb_ili9341", "fb_hx8357d", "fb_st7796", "fbtft", "fb_")
BAND_ROWS = 8


@dataclass
class FbInfo:
    path: str
    name: str
    width: int
    height: int
    bpp: int
    stride: int


def _read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def fb_info(fb_dev: str, sysfs_root: str = "/sys/class/graphics") -> FbInfo | None:
    node = Path(sysfs_root) / os.path.basename(fb_dev)
    size = _read(node / "virtual_size")
    bpp = _read(node / "bits_per_pixel")
    if not size or not bpp:
        return None
    try:
        w, h = (int(v) for v in size.split(","))
        b = int(bpp)
    except ValueError:
        return None
    stride_s = _read(node / "stride")
    stride = int(stride_s) if stride_s.isdigit() else w * (b // 8)
    return FbInfo(fb_dev, _read(node / "name"), w, h, b, stride)


def find_spi_framebuffer(sysfs_root: str = "/sys/class/graphics", dev_root: str = "/dev") -> FbInfo | None:
    """The SPI panel's framebuffer, identified by its fbtft driver name (not by number: it is
    fb1 when the HDMI firmware framebuffer exists and fb0 when it does not)."""
    override = os.environ.get("LYRA_SCREEN_FBDEV") or os.environ.get("SDL_FBDEV")
    if override:
        return fb_info(override, sysfs_root)
    best: tuple[int, FbInfo] | None = None
    for node in sorted(glob.glob(os.path.join(sysfs_root, "fb[0-9]*"))):
        name = _read(Path(node) / "name").lower()
        for rank, hint in enumerate(SPI_FB_HINTS):
            if name.startswith(hint) or hint in name:
                info = fb_info(os.path.join(dev_root, os.path.basename(node)), sysfs_root)
                if info and (best is None or rank < best[0]):
                    best = (rank, info)
                break
    return best[1] if best else None


def wait_for_framebuffer(timeout_s: float = 30.0) -> FbInfo | None:
    deadline = time.monotonic() + timeout_s
    while True:
        info = find_spi_framebuffer()
        if info or time.monotonic() >= deadline:
            return info
        time.sleep(1.0)


def surface_format(bpp: int) -> tuple[int, tuple[int, int, int, int]]:
    """pygame depth + masks matching the framebuffer memory layout (little-endian)."""
    if bpp == 16:
        return 16, (0xF800, 0x07E0, 0x001F, 0)
    if bpp == 32:
        return 32, (0x00FF0000, 0x0000FF00, 0x000000FF, 0)
    raise ValueError(f"unsupported framebuffer depth {bpp} bpp")


class FramebufferWriter:
    """Writes a pygame Surface (already in framebuffer format) to the device, dirty bands only."""

    def __init__(self, info: FbInfo):
        self.info = info
        self.fd = os.open(info.path, os.O_RDWR)
        self._prev: list[bytes] = []
        self.frames = self.bytes_written = 0

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass

    def push(self, surface, force: bool = False) -> int:
        """Copy changed row bands; returns bytes written."""
        info = self.info
        pitch = surface.get_pitch()
        buf = surface.get_buffer().raw
        row_bytes = min(pitch, info.stride)
        bands = (info.height + BAND_ROWS - 1) // BAND_ROWS
        if len(self._prev) != bands:
            self._prev = [b""] * bands
            force = True
        written = 0
        for band in range(bands):
            y0 = band * BAND_ROWS
            y1 = min(info.height, y0 + BAND_ROWS)
            if pitch == info.stride:
                chunk = buf[y0 * pitch:y1 * pitch]
            else:
                chunk = b"".join(buf[y * pitch:y * pitch + row_bytes].ljust(info.stride, b"\0")
                                 for y in range(y0, y1))
            if not force and chunk == self._prev[band]:
                continue
            if hasattr(os, "pwrite"):
                os.pwrite(self.fd, chunk, y0 * info.stride)
            else:                                   # non-POSIX dev machines (tests)
                os.lseek(self.fd, y0 * info.stride, os.SEEK_SET)
                os.write(self.fd, chunk)
            self._prev[band] = chunk
            written += len(chunk)
        if written:
            self.frames += 1
            self.bytes_written += written
        return written


class NullWriter:
    """Used for ``--headless`` runs / tests: keeps the last frame for screenshots."""

    def __init__(self, width: int = 480, height: int = 320, bpp: int = 16):
        self.info = FbInfo("(none)", "null", width, height, bpp, width * bpp // 8)
        self.last = None
        self.frames = 0

    def push(self, surface, force: bool = False) -> int:
        self.last = surface
        self.frames += 1
        return 0

    def close(self) -> None:
        pass
