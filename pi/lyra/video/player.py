"""Panel video player (runs inside lyra-video.service).

Pipeline per playback "session" (one continuous run from a position until pause/seek/stop/end)::

    ready/<id>.mp4 --ffmpeg -ss POS ... -pix_fmt rgb565le -f rawvideo pipe:1--> 307 200-byte frames
        --FramePacer (monotonic clock, drop when > 1 frame late)--> overlay bands --> /dev/fbN
    ready/<id>.mp4 --ffmpeg -ss POS -map 0:a:0 -af volume=V -f alsa <current LYRA output>

* Frames are full 480x320 RGB565 frames (no dirty bands: video changes everywhere), written with
  ``pwrite`` at offset 0. On fbtft panels the write is followed by ``fsync`` (fbdev deferred-I/O
  flush) so that "frames written" means "frames sent over SPI"; where fsync is not supported it is
  skipped. The pacer then drops frames the panel cannot take and A/V stays in sync.
* Audio goes to the output lyra-core uses (``GET /api/audio``): analog ->
  ``plughw:CARD=Headphones,DEV=0``, Bluetooth -> ``bluealsa:DEV=<addr>,PROFILE=a2dp``. The ALSA
  device paces the audio; the video is paced against the same start instant plus the A/V offset
  (``video.av_offset_ms``; > 0 delays the picture, < 0 delays the sound with ``adelay``).
* Pause stops both processes and remembers the position; resume/seek restart them at the
  position (SIGSTOP would leave ALSA/bluez-alsa in an underrun state and drift; restarting is
  exact because ffmpeg's input seeking is frame accurate when decoding).
* Volume changes restart only the audio process at the current position.
* Music: before the first frame the player pauses MPD via lyra-core and remembers whether music
  was playing (``music_was_playing`` in the status; the UIs offer "Resume music?").
* Overlay (tap toggles; back, -10 s, play/pause, +10 s, seek bar, volume -/+; hides after 4 s
  while playing) is drawn with pygame + the Lucide icon font into top/bottom row bands that
  replace those rows of each frame.
* HDMI (setting ``video.output = hdmi`` and an HDMI framebuffer exists): the original file is
  decoded at the HDMI framebuffer's resolution and written there (best effort); the panel then
  shows the controls permanently.
"""
from __future__ import annotations

import collections
import glob
import logging
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from ..screen.display import SPI_FB_HINTS, FbInfo, fb_info
from .core_client import CoreUnavailable, alsa_device_for
from .store import VideoStore

log = logging.getLogger("lyra.video.player")

CONTROLS_HIDE_S = 4.0
SEEK_STEP_MS = 10_000
HDMI_MAX_FPS = 30
FPS_WINDOW_S = 2.0
FPS_LOG_S = 10.0


# ---- framebuffer sink ---------------------------------------------------------------------------
class FramebufferSink:
    """Writes full frames (tightly packed rows) to a framebuffer device - or any file (tests)."""

    def __init__(self, info: FbInfo, sync: Optional[bool] = None):
        self.info = info
        self.bytespp = info.bpp // 8
        self.row_bytes = info.width * self.bytespp
        self.frame_bytes = self.row_bytes * info.height
        self.fd = os.open(info.path, os.O_RDWR | getattr(os, "O_BINARY", 0))
        # fsync = flush fbdev deferred I/O (fbtft). Default: only for SPI panels.
        self.sync = (info.name.lower().startswith("fb_") if sync is None else sync)
        self.frames = 0
        self.sync_ok = True

    def write(self, frame: bytes) -> None:
        info = self.info
        if info.stride == self.row_bytes:
            self._pwrite(frame[:self.frame_bytes], 0)
        else:
            for y in range(info.height):
                self._pwrite(frame[y * self.row_bytes:(y + 1) * self.row_bytes], y * info.stride)
        if self.sync and self.sync_ok:
            try:
                os.fsync(self.fd)
            except OSError:
                self.sync_ok = False       # driver without deferred-I/O fsync: plain writes
        self.frames += 1

    def _pwrite(self, data: bytes, offset: int) -> None:
        if hasattr(os, "pwrite"):
            os.pwrite(self.fd, data, offset)
        else:                                   # Windows dev machines (tests)
            os.lseek(self.fd, offset, os.SEEK_SET)
            os.write(self.fd, data)

    def clear(self) -> None:
        self.write(bytes(self.frame_bytes))

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass


def find_hdmi_framebuffer(sysfs_root: str = "/sys/class/graphics", dev_root: str = "/dev") -> Optional[FbInfo]:
    """The first framebuffer that is not an SPI (fbtft) panel, e.g. vc4drmfb / BCM2708 FB."""
    for node in sorted(glob.glob(os.path.join(sysfs_root, "fb[0-9]*"))):
        try:
            name = Path(node, "name").read_text(encoding="utf-8", errors="replace").strip().lower()
        except OSError:
            continue
        if any(name.startswith(h) or h in name for h in SPI_FB_HINTS):
            continue
        info = fb_info(os.path.join(dev_root, os.path.basename(node)), sysfs_root)
        if info and info.bpp in (16, 32) and info.width >= 320:
            return info
    return None


def pix_fmt_for(bpp: int) -> str:
    return "rgb565le" if bpp == 16 else "bgr0"


# ---- decoders (ffmpeg subprocesses) -------------------------------------------------------------
def video_decode_cmd(path: str, position_ms: int, width: int, height: int, fps: float, bpp: int,
                     ffmpeg: str = "ffmpeg") -> list[str]:
    vf = (f"scale={width}:{height}:force_original_aspect_ratio=decrease:flags=bilinear,"
          f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,fps={fps:g}")
    return [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
            "-ss", f"{max(0, position_ms) / 1000:.3f}", "-i", path,
            "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", vf,
            "-pix_fmt", pix_fmt_for(bpp), "-f", "rawvideo", "pipe:1"]


def audio_play_cmd(path: str, position_ms: int, device: str, volume: int, delay_ms: int = 0,
                   ffmpeg: str = "ffmpeg") -> list[str]:
    af = []
    if delay_ms > 0:
        af.append(f"adelay={int(delay_ms)}:all=1")
    af.append(f"volume={max(0, min(100, volume)) / 100:.2f}")
    return [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
            "-ss", f"{max(0, position_ms) / 1000:.3f}", "-i", path,
            "-map", "0:a:0", "-vn", "-sn", "-dn", "-af", ",".join(af),
            "-ac", "2", "-f", "alsa", device]


class FfmpegFrameSource:
    def __init__(self, cmd: list[str], frame_bytes: int):
        self.frame_bytes = frame_bytes
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, bufsize=0)

    def read(self) -> Optional[bytes]:
        assert self.proc.stdout is not None
        buf = bytearray()
        while len(buf) < self.frame_bytes:
            chunk = self.proc.stdout.read(self.frame_bytes - len(buf))
            if not chunk:
                return None
            buf += chunk
        return bytes(buf)

    def close(self) -> None:
        _kill(self.proc)


class FfmpegAudio:
    """Audio process control; one process at a time."""

    def __init__(self, ffmpeg: str = "ffmpeg"):
        self.ffmpeg = ffmpeg
        self.proc: Optional[subprocess.Popen] = None
        self.last_cmd: Optional[list[str]] = None

    def start(self, path: str, position_ms: int, device: str, volume: int, delay_ms: int = 0) -> None:
        self.stop()
        self.last_cmd = audio_play_cmd(path, position_ms, device, volume, delay_ms, self.ffmpeg)
        self.proc = subprocess.Popen(self.last_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE)

    def error(self) -> Optional[str]:
        """Error text if the process died early (e.g. ALSA device busy), else None."""
        p = self.proc
        if p is None or p.poll() is None or p.returncode == 0:
            return None
        try:
            err = (p.stderr.read() if p.stderr else b"").decode("utf-8", "replace").strip()
        except (OSError, ValueError):
            err = ""
        return (err.splitlines() or [f"audio exited with code {p.returncode}"])[-1][:200]

    def stop(self) -> None:
        if self.proc is not None:
            _kill(self.proc)
            self.proc = None


def _kill(p: subprocess.Popen) -> None:
    if p.poll() is None:
        try:
            p.terminate()
            p.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            try:
                p.kill()
                p.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
    for s in (p.stdout, p.stderr):
        try:
            if s:
                s.close()
        except OSError:
            pass


# ---- frame pacing -------------------------------------------------------------------------------
class FramePacer:
    """Decides per decoded frame: write (after sleeping until its due time) or drop (late by more
    than one frame interval). Due time of frame i = t0 + offset + i / fps."""

    def __init__(self, fps: float, clock: Callable[[], float], offset_s: float = 0.0):
        self.fps = max(0.1, float(fps))
        self.period = 1.0 / self.fps
        self.clock = clock
        self.offset = max(0.0, offset_s)
        self.t0: Optional[float] = None

    def start(self) -> None:
        self.t0 = self.clock()

    def due(self, i: int) -> float:
        if self.t0 is None:
            self.start()
        return self.t0 + self.offset + i * self.period   # type: ignore[operator]

    def plan(self, i: int) -> tuple[str, float]:
        """('wait', seconds) | ('write', 0) | ('drop', lateness)."""
        now = self.clock()
        d = self.due(i)
        if now < d:
            return "wait", d - now
        late = now - d
        if late > self.period:
            return "drop", late
        return "write", 0.0


class FpsMeter:
    def __init__(self, clock: Callable[[], float], window: float = FPS_WINDOW_S):
        self.clock, self.window = clock, window
        self.t: collections.deque[float] = collections.deque()

    def tick(self) -> None:
        now = self.clock()
        self.t.append(now)
        while self.t and now - self.t[0] > self.window:
            self.t.popleft()

    def fps(self) -> float:
        if len(self.t) < 2:
            return 0.0
        span = self.t[-1] - self.t[0]
        return round((len(self.t) - 1) / span, 2) if span > 0 else 0.0


# ---- overlay geometry (pure) + rendering (pygame) -------------------------------------------------
@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    w: int
    h: int

    def contains(self, px: float, py: float) -> bool:
        return self.x <= px < self.x + self.w and self.y <= py < self.y + self.h

    @property
    def center(self) -> tuple[int, int]:
        return self.x + self.w // 2, self.y + self.h // 2


class ControlsLayout:
    """Control positions for a W x H panel (480x320): top bar (back + title) and bottom panel
    (seek bar + buttons). All targets are >= 44 px."""

    def __init__(self, width: int = 480, height: int = 320):
        self.w, self.h = width, height
        self.top_h = 44
        self.bottom_y = height - 96
        by = height - 52
        self.buttons = {
            "back": Rect(0, 0, 60, 44),
            "rewind": Rect(32, by, 56, 44),
            "toggle": Rect(108, by, 64, 44),
            "forward": Rect(192, by, 56, 44),
            "vol_down": Rect(width - 172, by, 56, 44),
            "vol_up": Rect(width - 60, by, 56, 44),
        }
        self.seek_hit = Rect(0, self.bottom_y, width, 40)
        self.bar_x0, self.bar_x1 = 60, width - 60
        self.bar_y = self.bottom_y + 20

    def hit(self, x: float, y: float) -> Optional[str]:
        for name, r in self.buttons.items():
            if r.contains(x, y):
                return name
        if self.seek_hit.contains(x, y):
            return "seek"
        return None

    def seek_fraction(self, x: float) -> float:
        return min(1.0, max(0.0, (x - self.bar_x0) / max(1, self.bar_x1 - self.bar_x0)))


def _fmt(ms: Optional[float]) -> str:
    if ms is None or ms < 0:
        return "--:--"
    s = int(ms // 1000)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


class OverlayRenderer:
    """Renders the controls into bands of raw framebuffer bytes (cached per visible state)."""
    BG = (0x12, 0x12, 0x12)
    TEXT = (0xFF, 0xFF, 0xFF)
    TEXT2 = (0xB3, 0xB3, 0xB3)
    LINE = (0x3A, 0x3A, 0x3A)
    ACCENT = (0x1D, 0xB9, 0x54)
    FONT_DIRS = ("/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/dejavu", "C:/Windows/Fonts")

    def __init__(self, layout: ControlsLayout, bpp: int = 16):
        os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
        os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
        import pygame
        from ..screen.display import surface_format
        from ..screen.icons import IconFont
        self.pg = pygame
        pygame.font.init()
        self.layout = layout
        self.depth, self.masks = surface_format(bpp)
        self.icons = IconFont()
        path = None
        for d in self.FONT_DIRS:
            for n in ("DejaVuSans.ttf", "segoeui.ttf", "arial.ttf"):
                if os.path.exists(os.path.join(d, n)):
                    path = path or os.path.join(d, n)
        self.font = pygame.font.Font(path, 15) if path else pygame.font.Font(None, 20)
        self.small = pygame.font.Font(path, 12) if path else pygame.font.Font(None, 16)
        self._key: Any = None
        self._bands: tuple[bytes, bytes] = (b"", b"")

    def _surface(self, h: int):
        return self.pg.Surface((self.layout.w, h), 0, self.depth, self.masks)

    def _bytes(self, s) -> bytes:
        pitch = s.get_pitch()
        row = self.layout.w * (self.depth // 8)
        raw = s.get_buffer().raw
        if pitch == row:
            return bytes(raw)
        return b"".join(raw[y * pitch:y * pitch + row] for y in range(s.get_height()))

    def _text(self, s, text: str, font, color, pos, anchor: str = "midleft") -> None:
        t = font.render(text, True, color)
        r = t.get_rect(**{anchor: pos})
        s.blit(t, r)

    def bands(self, st: dict) -> tuple[bytes, bytes]:
        """(top band bytes, bottom band bytes) for the status ``st``."""
        pos_s = int((st.get("position_ms") or 0) // 1000)
        key = (st.get("title"), st.get("state"), pos_s, st.get("duration_ms"), st.get("volume"),
               st.get("note"))
        if key == self._key:
            return self._bands
        pg, L = self.pg, self.layout
        top = self._surface(L.top_h)
        top.fill(self.BG)
        self.icons.draw(top, "chevron-left", L.buttons["back"].center, 26, self.TEXT)
        title = st.get("title") or ""
        while title and self.font.size(title)[0] > L.w - 80:
            title = title[:-2]
        self._text(top, title if title == (st.get("title") or "") else title + "…", self.font, self.TEXT,
                   (64, L.top_h // 2))
        pg.draw.line(top, self.LINE, (0, L.top_h - 1), (L.w, L.top_h - 1))
        bh = L.h - L.bottom_y
        bot = self._surface(bh)
        bot.fill(self.BG)
        pg.draw.line(bot, self.LINE, (0, 0), (L.w, 0))
        dur = st.get("duration_ms") or 0
        pos = st.get("position_ms") or 0
        frac = min(1.0, max(0.0, pos / dur)) if dur else 0.0
        by = L.bar_y - L.bottom_y
        pg.draw.rect(bot, self.LINE, (L.bar_x0, by - 2, L.bar_x1 - L.bar_x0, 4))
        pg.draw.rect(bot, self.ACCENT, (L.bar_x0, by - 2, int((L.bar_x1 - L.bar_x0) * frac), 4))
        pg.draw.circle(bot, self.TEXT, (L.bar_x0 + int((L.bar_x1 - L.bar_x0) * frac), by), 7)
        self._text(bot, _fmt(pos), self.small, self.TEXT2, (L.bar_x0 - 8, by), "midright")
        self._text(bot, _fmt(dur or None), self.small, self.TEXT2, (L.bar_x1 + 8, by), "midleft")

        def c(name: str) -> tuple[int, int]:
            x, y = L.buttons[name].center
            return x, y - L.bottom_y
        for name, ic in (("rewind", "rotate-ccw"), ("forward", "rotate-cw")):
            self.icons.draw(bot, ic, c(name), 26, self.TEXT)
            self._text(bot, "10", self.small, self.TEXT2, (c(name)[0], c(name)[1] + 1), "center")
        pg.draw.circle(bot, self.ACCENT, c("toggle"), 21)
        self.icons.draw(bot, "pause" if st.get("state") == "playing" else "play", c("toggle"), 22, self.BG)
        self.icons.draw(bot, "minus", c("vol_down"), 22, self.TEXT)
        self.icons.draw(bot, "plus", c("vol_up"), 22, self.TEXT)
        vx = (L.buttons["vol_down"].x + L.buttons["vol_down"].w + L.buttons["vol_up"].x) // 2
        self.icons.draw(bot, "volume-2", (vx - 16, c("vol_up")[1]), 18, self.TEXT2)
        self._text(bot, f"{int(st.get('volume') or 0)}%", self.small, self.TEXT, (vx - 4, c("vol_up")[1]))
        if st.get("note"):
            self._text(bot, st["note"], self.small, self.TEXT2, (L.w - 8, 12), "midright")
        self._key = key
        self._bands = (self._bytes(top), self._bytes(bot))
        return self._bands

    def full_panel(self, st: dict, message: str) -> bytes:
        """Whole panel frame (HDMI mode / paused without a frame): controls + a message."""
        top, bot = self.bands(st)
        L = self.layout
        mid = self._surface(L.bottom_y - L.top_h)
        mid.fill((0, 0, 0))
        self._text(mid, message, self.font, self.TEXT2, (L.w // 2, mid.get_height() // 2), "center")
        return top + self._bytes(mid) + bot


# ---- the player ---------------------------------------------------------------------------------
class _Session:
    def __init__(self, row: Any, start_ms: int, single_frame: bool = False):
        self.row = row
        self.start_ms = start_ms
        self.single_frame = single_frame
        self.stop = threading.Event()
        self.thread: Optional[threading.Thread] = None


SourceFactory = Callable[[str, int, int, int, float, int], Any]


class Player:
    def __init__(self, store: VideoStore, core: Any, *, panel: Optional[FbInfo] = None,
                 sink_factory: Callable[[FbInfo], Any] = FramebufferSink,
                 hdmi_finder: Callable[[], Optional[FbInfo]] = find_hdmi_framebuffer,
                 source_factory: Optional[SourceFactory] = None, audio: Any = None,
                 overlay: Any = "auto", transcoder: Any = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Optional[Callable[[float, threading.Event], None]] = None,
                 threaded: bool = True, ffmpeg: str = "ffmpeg"):
        self.store = store
        self.core = core
        self.panel = panel
        self.sink_factory = sink_factory
        self.hdmi_finder = hdmi_finder
        self.ffmpeg = ffmpeg
        self.source_factory = source_factory or (
            lambda path, pos, w, h, fps, bpp: FfmpegFrameSource(
                video_decode_cmd(path, pos, w, h, fps, bpp, ffmpeg), w * h * (bpp // 8)))
        self.audio = audio if audio is not None else FfmpegAudio(ffmpeg)
        self.transcoder = transcoder
        self.clock = clock
        self.sleep = sleep or (lambda s, ev: ev.wait(s))
        self.threaded = threaded
        self.layout = ControlsLayout(panel.width if panel else 480, panel.height if panel else 320)
        self._overlay_cfg = overlay
        self._overlay: Any = None
        self._lock = threading.RLock()
        self._session: Optional[_Session] = None
        self._panel_sink: Any = None
        self._hdmi_sink: Any = None
        self.state = "idle"
        self.video_id: Optional[str] = None
        self.title: Optional[str] = None
        self.duration_ms: Optional[int] = None
        self.position_ms = 0
        self.music_was_playing = False
        self.controls_until = 0.0
        self.controls_visible = False
        self.output = "panel"
        self.audio_output: Optional[str] = None
        self.av_offset_ms = 0
        self.fps_target = 0.0
        self.frames_written = 0
        self.frames_dropped = 0
        self.error: Optional[str] = None
        self.audio_error: Optional[str] = None
        self.meter = FpsMeter(clock)
        self._last_frame: Optional[bytes] = None
        self._last_log = 0.0
        self._ended_threads: list[Optional[threading.Thread]] = []

    # ---- resources ----------------------------------------------------------------------------
    def overlay(self) -> Any:
        if self._overlay is None and self._overlay_cfg is not None:
            if self._overlay_cfg == "auto":
                try:
                    self._overlay = OverlayRenderer(self.layout, self.panel.bpp if self.panel else 16)
                except Exception as e:  # noqa: BLE001 - pygame missing: video without controls
                    log.warning("overlay disabled (pygame unavailable: %s)", e)
                    self._overlay_cfg = None
            else:
                self._overlay = self._overlay_cfg
        return self._overlay

    def panel_sink(self) -> Any:
        if self._panel_sink is None:
            if self.panel is None:
                raise RuntimeError("no panel framebuffer found")
            self._panel_sink = self.sink_factory(self.panel)
        return self._panel_sink

    def close(self) -> None:
        self.stop()
        self.join()
        for s in (self._panel_sink, self._hdmi_sink):
            if s is not None:
                s.close()
        self._panel_sink = self._hdmi_sink = None

    # ---- status -------------------------------------------------------------------------------
    def status(self) -> dict:
        with self._lock:
            self._update_controls()
            return {"state": self.state, "video_id": self.video_id, "title": self.title,
                    "position_ms": int(self.position_ms), "duration_ms": self.duration_ms,
                    "music_was_playing": self.music_was_playing,
                    "volume": int(self.store.setting("video.volume") or 0),
                    "output": self.output, "audio_output": self.audio_output,
                    "av_offset_ms": self.av_offset_ms, "controls_visible": self.controls_visible,
                    "fps_target": self.fps_target, "fps_actual": self.meter.fps(),
                    "frames_written": self.frames_written, "frames_dropped": self.frames_dropped,
                    "audio_error": self.audio_error, "error": self.error}

    def _overlay_state(self) -> dict:
        return {"title": self.title, "state": self.state, "position_ms": self.position_ms,
                "duration_ms": self.duration_ms, "volume": self.store.setting("video.volume"),
                "note": "HDMI" if self.output == "hdmi" else None}

    def _update_controls(self) -> None:
        if self.state == "playing" and self.output == "panel" and self.controls_visible \
                and self.clock() >= self.controls_until:
            self.controls_visible = False

    # ---- commands -----------------------------------------------------------------------------
    def play(self, video_id: str, position_ms: int = 0) -> dict:
        row = self.store.require(video_id)
        if row["state"] != "ready" or not self.store.abs(row["ready_path"]):
            raise ValueError("video is not ready yet")
        if self.panel is None and not (self.store.setting("video.output") == "hdmi" and self.hdmi_finder()):
            raise RuntimeError("no display for video: the SPI panel framebuffer was not found")
        with self._lock:
            fresh = self.state in ("idle", "ended", "error")
            self._stop_session()
            if fresh:
                # sticky until a UI answers "Resume music?" (music()): a second video after the
                # first one must not forget that music was playing before the first.
                self.music_was_playing = self._pause_music() or self.music_was_playing
            self.video_id, self.title = row["id"], row["title"]
            self.duration_ms = row["duration_ms"]
            self.frames_written = self.frames_dropped = 0
            self.error = self.audio_error = None
            self.position_ms = max(0, min(int(position_ms), int(self.duration_ms or 0) or int(position_ms)))
            self.controls_visible, self.controls_until = True, self.clock() + CONTROLS_HIDE_S
            self.state = "playing"
            self._start_session(row, self.position_ms)
        return self.status()

    def pause(self) -> dict:
        with self._lock:
            if self.state == "playing":
                self._stop_session()
                self.state = "paused"
                self.controls_visible = True
                self._refresh_still()
                if self.transcoder is not None:
                    self.transcoder.resume()
        return self.status()

    def resume(self) -> dict:
        with self._lock:
            if self.state == "paused" and self.video_id:
                row = self.store.require(self.video_id)
                self.state = "playing"
                self.controls_until = self.clock() + CONTROLS_HIDE_S
                self._start_session(row, self.position_ms)
            elif self.state == "ended" and self.video_id:
                return self.play(self.video_id, 0)
        return self.status()

    def music(self, resume: bool) -> dict:
        """Answer to "Resume music?": resume=True continues MPD via lyra-core. Clears the flag."""
        with self._lock:
            if self.state in ("playing", "paused"):
                self.stop()
            was = self.music_was_playing
            self.music_was_playing = False
        if resume and was:
            try:
                self.core.resume()
            except (CoreUnavailable, OSError) as e:
                log.warning("could not resume music: %s", e)
        return self.status()

    def toggle(self) -> dict:
        return self.pause() if self.state == "playing" else self.resume()

    def stop(self) -> dict:
        with self._lock:
            was = self.state
            self._stop_session()
            if was in ("playing", "paused", "ended"):
                self._blank()
            self.state = "idle"
            self.controls_visible = False
            if self.transcoder is not None:
                self.transcoder.resume()
        return self.status()

    def seek(self, position_ms: Optional[int] = None, delta_ms: Optional[int] = None) -> dict:
        with self._lock:
            if self.video_id is None or self.state not in ("playing", "paused", "ended"):
                return self.status()
            target = int(position_ms) if position_ms is not None else int(self.position_ms + (delta_ms or 0))
            dur = int(self.duration_ms or 0)
            target = max(0, min(target, max(0, dur - 500) if dur else target))
            row = self.store.require(self.video_id)
            self.controls_visible, self.controls_until = True, self.clock() + CONTROLS_HIDE_S
            if self.state == "playing":
                self._stop_session()
                self.position_ms = target
                self._start_session(row, target)
            else:
                self._stop_session()
                self.position_ms = target
                if self.state == "ended":
                    self.state = "paused"
                self._start_session(row, target, single_frame=True)
        return self.status()

    def set_volume(self, volume: Optional[int] = None, delta: Optional[int] = None) -> dict:
        with self._lock:
            cur = int(self.store.setting("video.volume") or 0)
            v = int(volume) if volume is not None else cur + int(delta or 0)
            v = max(0, min(100, v))
            if v != cur:
                self.store.set_setting("video.volume", v)
                sess = self._session
                if self.state == "playing" and sess is not None and not sess.single_frame \
                        and sess.row["has_audio"] != 0:
                    self._start_audio(sess.row, int(self.position_ms))
            self.controls_visible, self.controls_until = True, self.clock() + CONTROLS_HIDE_S
            if self.state != "playing":
                self._refresh_still()
        return self.status()

    def tap(self, x: float, y: float) -> dict:
        with self._lock:
            self._update_controls()
            action: Optional[str] = None
            if self.state not in ("playing", "paused"):
                return {**self.status(), "action": None}
            if not self.controls_visible:
                self.controls_visible = True
                self.controls_until = self.clock() + CONTROLS_HIDE_S
                action = "show"
            else:
                action = self.layout.hit(x, y)
                self.controls_until = self.clock() + CONTROLS_HIDE_S
                if action is None:
                    if self.state == "playing" and self.output == "panel":
                        self.controls_visible = False
                    action = "hide"
                elif action == "back":
                    self.stop()
                elif action == "toggle":
                    self.toggle()
                elif action == "rewind":
                    self.seek(delta_ms=-SEEK_STEP_MS)
                elif action == "forward":
                    self.seek(delta_ms=SEEK_STEP_MS)
                elif action == "vol_down":
                    self.set_volume(delta=-5)
                elif action == "vol_up":
                    self.set_volume(delta=5)
                elif action == "seek" and self.duration_ms:
                    self.seek(position_ms=int(self.layout.seek_fraction(x) * self.duration_ms))
            if self.state == "paused" and action in ("show", "hide"):
                self._refresh_still()
            return {**self.status(), "action": action}

    # ---- internals ----------------------------------------------------------------------------
    def _pause_music(self) -> bool:
        try:
            was = self.core.music_playing()
            if was:
                self.core.pause()
            return bool(was)
        except (CoreUnavailable, OSError) as e:
            log.warning("could not pause music via lyra-core: %s", e)
            return False

    def _audio_target(self) -> tuple[str, str]:
        try:
            return alsa_device_for(self.core.audio())
        except (CoreUnavailable, OSError):
            return alsa_device_for(None)

    def _start_audio(self, row: Any, position_ms: int) -> None:
        path = self.store.abs(row["ready_path"] if self.output == "panel" else row["original_path"])
        if path is None:
            return
        device, kind = self._audio_target()
        self.audio_output = kind
        self.av_offset_ms = self.store.av_offset_ms(kind)
        delay = -self.av_offset_ms if self.av_offset_ms < 0 else 0
        try:
            self.audio.start(str(path), position_ms, device, int(self.store.setting("video.volume") or 0),
                             delay)
        except OSError as e:
            self.audio_error = f"audio could not start: {e}"

    def _start_session(self, row: Any, start_ms: int, single_frame: bool = False) -> None:
        sess = _Session(row, start_ms, single_frame)
        self._session = sess
        want_hdmi = self.store.setting("video.output") == "hdmi"
        hdmi = self.hdmi_finder() if want_hdmi else None
        self.output = "hdmi" if hdmi is not None and self.store.abs(row["original_path"]) else "panel"
        if self.output == "hdmi" and (self._hdmi_sink is None or self._hdmi_sink.info.path != hdmi.path):
            if self._hdmi_sink is not None:
                self._hdmi_sink.close()
            self._hdmi_sink = self.sink_factory(hdmi)
        if not single_frame and self.transcoder is not None:
            self.transcoder.pause()
        if self.threaded:
            sess.thread = threading.Thread(target=self._run_guarded, args=(sess,), name="lyra-video-play",
                                           daemon=True)
            sess.thread.start()
        else:
            self._run_guarded(sess)

    def _stop_session(self) -> None:
        """Signal the running session to end. Not joined (we may hold the lock the session needs
        for its last bookkeeping); a stopped session never writes another frame because
        ``_write`` checks that it is still the current one."""
        sess = self._session
        self._session = None
        if sess is None:
            return
        sess.stop.set()
        self._ended_threads.append(sess.thread)
        self.audio.stop()

    def join(self, timeout: float = 5.0) -> None:
        """Wait for finished/stopped session threads (shutdown, tests)."""
        end = time.monotonic() + timeout
        cur = self._session
        threads = [t for t in self._ended_threads if t is not None]
        if cur is not None and cur.thread is not None:
            threads.append(cur.thread)
        for t in threads:
            if t is not threading.current_thread():
                t.join(max(0.0, end - time.monotonic()))
        self._ended_threads = [t for t in self._ended_threads if t is not None and t.is_alive()]

    def _run_guarded(self, sess: _Session) -> None:
        try:
            self._run(sess)
        except Exception as e:  # noqa: BLE001
            log.exception("playback failed")
            with self._lock:
                if self._session is sess:
                    self.audio.stop()
                    self.state, self.error = "error", str(e)[:200]
                    self._session = None
                    if self.transcoder is not None:
                        self.transcoder.resume()

    def _run(self, sess: _Session) -> None:
        row = sess.row
        if self.output == "hdmi":
            sink = self._hdmi_sink
            info = sink.info
            path = self.store.abs(row["original_path"])
            fps = min(float(row["fps"] or HDMI_MAX_FPS), HDMI_MAX_FPS) if row["fps"] else 25.0
        else:
            sink = self.panel_sink()
            info = self.panel
            path = self.store.abs(row["ready_path"])
            fps = float(row["fps"] or self.store.panel_fps())
        self.fps_target = fps
        src = self.source_factory(str(path), sess.start_ms, info.width, info.height, fps, info.bpp)
        try:
            if not sess.single_frame and row["has_audio"] != 0:
                with self._lock:
                    if self._session is sess:
                        self._start_audio(row, sess.start_ms)
            offset_s = max(0, self.av_offset_ms) / 1000.0 if not sess.single_frame else 0.0
            pacer = FramePacer(fps, self.clock, offset_s)
            i = 0
            ended = False
            last_panel_refresh = -1e9
            while not sess.stop.is_set():
                frame = src.read()
                if frame is None:
                    ended = True
                    break
                if i == 0:
                    pacer.start()
                if sess.single_frame:
                    self._write(sink, frame, sess)
                    break
                action, amount = pacer.plan(i)
                if action == "wait":
                    self.sleep(amount, sess.stop)
                    if sess.stop.is_set():
                        break
                    action = "write"
                if action == "write":
                    self._write(sink, frame, sess)
                else:
                    self.frames_dropped += 1
                i += 1
                self.position_ms = sess.start_ms + i * 1000.0 / fps
                if self.output == "hdmi" and self.clock() - last_panel_refresh >= 0.5:
                    last_panel_refresh = self.clock()
                    self._refresh_panel_controls()
                if i % 30 == 0 and self.audio_error is None and hasattr(self.audio, "error"):
                    err = self.audio.error()
                    if err:
                        self.audio_error = err
                        log.warning("video audio failed: %s", err)
                self._log_fps()
        finally:
            src.close()
        if ended and not sess.single_frame:
            with self._lock:
                if self._session is sess:
                    self._session = None
                    self.audio.stop()
                    self.state = "ended"
                    self.position_ms = self.duration_ms or self.position_ms
                    self.controls_visible = False
                    self._blank()
                    if self.transcoder is not None:
                        self.transcoder.resume()
                    log.info("video %s ended (%d frames written, %d dropped)", self.video_id,
                             self.frames_written, self.frames_dropped)

    def _compose(self, frame: bytes) -> bytes:
        self._update_controls()
        ov = self.overlay() if self.controls_visible else None
        if ov is None or self.output != "panel":
            return frame
        top, bottom = ov.bands(self._overlay_state())
        if not top or len(top) + len(bottom) > len(frame):
            return frame
        return top + frame[len(top):len(frame) - len(bottom)] + bottom

    def _write(self, sink: Any, frame: bytes, sess: _Session) -> None:
        if self._session is not sess and not sess.single_frame:
            return
        self._last_frame = frame if self.output == "panel" else None
        sink.write(self._compose(frame))
        self.frames_written += 1
        self.meter.tick()

    def _refresh_still(self) -> None:
        """Re-draw the paused frame with the current overlay (no decoding)."""
        try:
            if self.output == "hdmi":
                self._refresh_panel_controls()
            elif self._last_frame is not None and self.panel is not None:
                self.panel_sink().write(self._compose(self._last_frame))
        except (OSError, RuntimeError) as e:
            log.debug("still refresh failed: %s", e)

    def _refresh_panel_controls(self) -> None:
        ov = self.overlay()
        if ov is None or self.panel is None:
            return
        try:
            self.panel_sink().write(ov.full_panel(self._overlay_state(), "Playing on HDMI"))
        except (OSError, RuntimeError):
            pass

    def _blank(self) -> None:
        self._last_frame = None
        try:
            if self.panel is not None:
                self.panel_sink().clear()
            if self._hdmi_sink is not None and self.output == "hdmi":
                self._hdmi_sink.clear()
        except (OSError, RuntimeError):
            pass

    def _log_fps(self) -> None:
        now = self.clock()
        if now - self._last_log >= FPS_LOG_S:
            self._last_log = now
            log.info("video fps: %.1f written/s (target %.1f), %d written, %d dropped",
                     self.meter.fps(), self.fps_target, self.frames_written, self.frames_dropped)


# ---- benchmark --------------------------------------------------------------------------------------
def bench(info: FbInfo, frames: int = 60, sync: Optional[bool] = None,
          clock: Callable[[], float] = time.perf_counter, sink_factory: Callable[..., Any] = FramebufferSink) -> dict:
    """Write ``frames`` full frames as fast as possible; returns measured frames/s and MB/s."""
    sink = sink_factory(info, sync)
    try:
        size = sink.frame_bytes
        a = bytes([0x00, 0xF8]) * (size // 2)          # red / blue in RGB565 little-endian
        b = bytes([0x1F, 0x00]) * (size // 2)
        if info.bpp == 32:
            a, b = bytes([0, 0, 255, 0]) * (size // 4), bytes([255, 0, 0, 0]) * (size // 4)
        t0 = clock()
        for i in range(frames):
            sink.write(a if i % 2 == 0 else b)
        dt = max(1e-9, clock() - t0)
        sink.clear()
        return {"device": info.path, "name": info.name, "width": info.width, "height": info.height,
                "bpp": info.bpp, "frames": frames, "seconds": round(dt, 4),
                "fps": round(frames / dt, 2), "mb_per_s": round(frames * size / dt / 1e6, 2),
                "fsync": bool(sink.sync and sink.sync_ok)}
    finally:
        sink.close()
