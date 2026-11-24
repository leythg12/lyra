"""LYRA touchscreen UI: screens, widgets and the event/render loop (480x320, touch only).

Screens (swipe between them, or use the bottom bar):   Settings  <-  Now Playing  ->  Library

* Now Playing: artwork, title/artist/album, output toggle (Jack/Bluetooth), volume -/+,
  seekable progress bar, shuffle / previous / play-pause / next / repeat.
* Library: Artists | Albums | Playlists, drill down to tracks, tap to play; A-Z jump and search
  with the on-screen keyboard. Lists are paged from lyra-core (never the whole library in RAM).
* Settings: Wi-Fi (status, scan, connect with password, forget, radio on/off), Bluetooth (status
  + battery, scan, pair/trust/connect, disconnect, remove, on/off), System (name, ID, IP,
  version, restart LYRA, reboot, shut down, touch calibration).

Threading: the main thread owns pygame and all UI state. A poller thread refreshes player state
every second (every 5 s while lyra-core is unreachable, showing a "Connecting..." splash), and
slow actions (Wi-Fi connect, Bluetooth pairing, scans) run in worker threads whose results are
handed back through a queue. The progress bar is interpolated every 250 ms between polls.
"""
from __future__ import annotations

import io
import logging
import math
import os
import queue
import subprocess
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable

import pygame

from .api_client import PAGE_SIZE, ApiError, LocalApi, Unreachable
from .bluetooth import BluetoothControl, BtDevice, BtError, BtState, PairResult, SCAN_SECONDS
from .touch import Calibration, Gesture
from .wifi import Network, WifiError, WifiManager, WifiStatus, local_ip, signal_bars

log = logging.getLogger("lyra.screen.ui")

W, H = 480, 320
STATUS_H = 22
NAV_H = 44
NAV_Y = H - NAV_H
HEADER_H = 44
ROW_H = 48

BG = (0x1A, 0x1A, 0x1A)
SURFACE = (0x24, 0x24, 0x24)
SURFACE2 = (0x30, 0x30, 0x30)
LINE = (0x3A, 0x3A, 0x3A)
TEXT = (0xFF, 0xFF, 0xFF)
TEXT2 = (0xB3, 0xB3, 0xB3)
TEXT3 = (0x80, 0x80, 0x80)
ACCENT = (0x1D, 0xB9, 0x54)
ACCENT_DIM = (0x15, 0x6B, 0x35)
DANGER = (0xE5, 0x48, 0x4D)
WARN = (0xF5, 0xA6, 0x23)
SHADE = (0, 0, 0, 170)

POLL_S = 1.0
RETRY_S = 5.0
INTERP_S = 0.25
# Full-frame rewrite every minute: repairs anything the kernel console printed onto the panel
# when the SPI framebuffer is also the console (no HDMI attached).
FULL_REPAINT_S = 60.0
FONT_DIRS = ("/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/dejavu", "C:/Windows/Fonts")


def fmt_time(ms: int | float | None) -> str:
    if ms is None or ms < 0:
        return "--:--"
    s = int(ms // 1000)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# ---- fonts & text ----------------------------------------------------------------------------
class Fonts:
    def __init__(self) -> None:
        pygame.font.init()
        self._paths = {False: self._find(("DejaVuSans.ttf", "segoeui.ttf", "arial.ttf")),
                       True: self._find(("DejaVuSans-Bold.ttf", "segoeuib.ttf", "arialbd.ttf"))}
        self._fonts: dict[tuple[int, bool], pygame.font.Font] = {}
        self._cache: OrderedDict[tuple, pygame.Surface] = OrderedDict()

    @staticmethod
    def _find(names: tuple[str, ...]) -> str | None:
        for d in FONT_DIRS:
            for n in names:
                p = os.path.join(d, n)
                if os.path.exists(p):
                    return p
        return None

    def font(self, size: int, bold: bool = False) -> pygame.font.Font:
        key = (size, bold)
        f = self._fonts.get(key)
        if f is None:
            path = self._paths[bold] or self._paths[False]
            f = pygame.font.Font(path, size) if path else pygame.font.Font(None, int(size * 1.35))
            if not path and bold:
                f.set_bold(True)
            self._fonts[key] = f
        return f

    def render(self, text: str, size: int, color, bold: bool = False) -> pygame.Surface:
        key = (text, size, color, bold)
        s = self._cache.get(key)
        if s is not None:
            self._cache.move_to_end(key)
            return s
        s = self.font(size, bold).render(text, True, color)
        self._cache[key] = s
        if len(self._cache) > 400:
            self._cache.popitem(last=False)
        return s

    def fit(self, text: str, size: int, max_w: int, bold: bool = False) -> str:
        f = self.font(size, bold)
        if f.size(text)[0] <= max_w:
            return text
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if f.size(text[:mid] + "…")[0] <= max_w:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo].rstrip() + "…"

    def wrap(self, text: str, size: int, max_w: int, max_lines: int = 4) -> list[str]:
        f = self.font(size)
        lines: list[str] = []
        for para in text.split("\n"):
            cur = ""
            for word in para.split(" "):
                trial = (cur + " " + word).strip()
                if f.size(trial)[0] <= max_w or not cur:
                    cur = trial
                else:
                    lines.append(cur)
                    cur = word
            lines.append(cur)
        if len(lines) > max_lines:
            lines = lines[:max_lines]
            lines[-1] = self.fit(lines[-1] + " …", size, max_w)
        return lines


# ---- icons (vector, so they stay crisp and cost no image files) ------------------------------
def icon_play(s, c, center, r):
    x, y = center
    pygame.draw.polygon(s, c, [(x - r * 0.45, y - r * 0.6), (x - r * 0.45, y + r * 0.6), (x + r * 0.6, y)])


def icon_pause(s, c, center, r):
    x, y = center
    w, h = r * 0.28, r * 1.1
    pygame.draw.rect(s, c, (x - r * 0.42, y - h / 2, w, h), border_radius=2)
    pygame.draw.rect(s, c, (x + r * 0.14, y - h / 2, w, h), border_radius=2)


def icon_skip(s, c, center, r, forward: bool):
    x, y = center
    d = 1 if forward else -1
    h = r * 0.55
    pygame.draw.polygon(s, c, [(x - d * r * 0.5, y - h), (x - d * r * 0.5, y + h), (x + d * r * 0.25, y)])
    bx = x + d * r * 0.3
    pygame.draw.rect(s, c, (min(bx, bx + d * r * 0.16), y - h, r * 0.16, 2 * h))


def icon_shuffle(s, c, center, r):
    x, y = center
    a, b = r * 0.6, r * 0.35
    pygame.draw.line(s, c, (x - a, y - b), (x + a, y + b), 3)
    pygame.draw.line(s, c, (x - a, y + b), (x + a, y - b), 3)
    for ty in (-b, b):
        pygame.draw.polygon(s, c, [(x + a + 3, y + ty), (x + a - 5, y + ty - 5), (x + a - 5, y + ty + 5)])


def icon_repeat(s, c, center, r, one: bool, fonts: Fonts | None = None):
    x, y = center
    rect = pygame.Rect(0, 0, r * 1.3, r * 0.9)
    rect.center = (x, y)
    pygame.draw.rect(s, c, rect, 3, border_radius=6)
    pygame.draw.polygon(s, c, [(rect.right + 4, rect.top + 2), (rect.right - 6, rect.top - 4),
                               (rect.right - 6, rect.top + 8)])
    if one and fonts:
        t = fonts.render("1", 12, c, True)
        s.blit(t, t.get_rect(center=(x, y + 1)))


def icon_note(s, c, center, r):
    x, y = center
    pygame.draw.circle(s, c, (int(x - r * 0.3), int(y + r * 0.45)), max(2, int(r * 0.28)))
    pygame.draw.line(s, c, (x - r * 0.05, y + r * 0.45), (x - r * 0.05, y - r * 0.6), 3)
    pygame.draw.line(s, c, (x - r * 0.05, y - r * 0.6), (x + r * 0.5, y - r * 0.35), 3)


def icon_list(s, c, center, r):
    x, y = center
    for i in (-1, 0, 1):
        pygame.draw.line(s, c, (x - r * 0.6, y + i * r * 0.45), (x + r * 0.6, y + i * r * 0.45), 3)


def icon_gear(s, c, center, r):
    x, y = center
    for i in range(8):
        a = i * math.pi / 4
        pygame.draw.line(s, c, (x + math.cos(a) * r * 0.45, y + math.sin(a) * r * 0.45),
                         (x + math.cos(a) * r * 0.8, y + math.sin(a) * r * 0.8), 4)
    pygame.draw.circle(s, c, (int(x), int(y)), int(r * 0.5), 3)


def icon_back(s, c, center, r):
    x, y = center
    pygame.draw.lines(s, c, False, [(x + r * 0.25, y - r * 0.5), (x - r * 0.25, y), (x + r * 0.25, y + r * 0.5)], 3)


def icon_search(s, c, center, r):
    x, y = center
    pygame.draw.circle(s, c, (int(x - r * 0.15), int(y - r * 0.15)), int(r * 0.42), 3)
    pygame.draw.line(s, c, (x + r * 0.15, y + r * 0.15), (x + r * 0.55, y + r * 0.55), 4)


def icon_wifi(s, c, origin, bars: int, dim=TEXT3):
    x, y = origin                                   # bottom-left
    for i in range(4):
        h = 4 + i * 3
        pygame.draw.rect(s, c if i < bars else dim, (x + i * 5, y - h, 3, h))


def icon_bt(s, c, center, r):
    x, y = center
    t, b = y - r, y + r
    pygame.draw.lines(s, c, False, [(x - r * 0.5, y - r * 0.45), (x + r * 0.5, y + r * 0.45), (x, b),
                                    (x, t), (x + r * 0.5, y - r * 0.45), (x - r * 0.5, y + r * 0.45)], 2)


def icon_lock(s, c, center, r):
    x, y = center
    pygame.draw.rect(s, c, (x - r * 0.5, y - r * 0.05, r, r * 0.75), border_radius=2)
    pygame.draw.arc(s, c, (x - r * 0.35, y - r * 0.6, r * 0.7, r * 0.9), 0, math.pi, 2)


def icon_check(s, c, center, r):
    x, y = center
    pygame.draw.lines(s, c, False, [(x - r * 0.5, y), (x - r * 0.1, y + r * 0.4), (x + r * 0.55, y - r * 0.45)], 3)


def icon_cross(s, c, center, r):
    x, y = center
    pygame.draw.line(s, c, (x - r * 0.4, y - r * 0.4), (x + r * 0.4, y + r * 0.4), 3)
    pygame.draw.line(s, c, (x - r * 0.4, y + r * 0.4), (x + r * 0.4, y - r * 0.4), 3)


def icon_speaker(s, c, center, r):
    x, y = center
    pygame.draw.polygon(s, c, [(x - r * 0.6, y - r * 0.25), (x - r * 0.25, y - r * 0.25), (x + r * 0.15, y - r * 0.6),
                               (x + r * 0.15, y + r * 0.6), (x - r * 0.25, y + r * 0.25), (x - r * 0.6, y + r * 0.25)])
    pygame.draw.arc(s, c, (x - r * 0.1, y - r * 0.5, r * 0.8, r), -math.pi / 3, math.pi / 3, 2)


def icon_headphones(s, c, center, r):
    x, y = center
    pygame.draw.arc(s, c, (x - r * 0.7, y - r * 0.7, r * 1.4, r * 1.4), 0, math.pi, 3)
    pygame.draw.rect(s, c, (x - r * 0.75, y, r * 0.35, r * 0.6), border_radius=2)
    pygame.draw.rect(s, c, (x + r * 0.4, y, r * 0.35, r * 0.6), border_radius=2)


def spinner(s, c, center, r, t: float):
    a = (t * 5) % (2 * math.pi)
    rect = pygame.Rect(0, 0, 2 * r, 2 * r)
    rect.center = center
    pygame.draw.arc(s, c, rect, a, a + math.pi * 1.4, 4)


# ---- hit testing -----------------------------------------------------------------------------
@dataclass
class Hit:
    rect: pygame.Rect
    on_tap: Callable[[], None] | None = None
    on_long: Callable[[], None] | None = None
    on_drag: Callable[[Gesture], None] | None = None
    feedback: bool = True


# ---- lists -----------------------------------------------------------------------------------
@dataclass
class Row:
    title: str
    subtitle: str = ""
    right: str = ""
    data: Any = None
    kind: str = "item"          # item | action
    icon: str | None = None     # "lock", "wifi:<bars>", "bt", "check", "play"
    accent: bool = False


class ListView:
    """Vertically scrolling, lazily paged list. ``loader(offset) -> (rows, total)`` runs in a
    worker thread; pages are appended as the user scrolls near the end."""

    def __init__(self, app: "App", loader: Callable[[int], tuple[list[Row], int]] | None,
                 head: list[Row] | None = None, row_h: int = ROW_H, empty: str = "Nothing here"):
        self.app = app
        self.loader = loader
        self.head = list(head or [])
        self.rows: list[Row] = []
        self.total: int | None = None if loader else 0
        self.loading = False
        self.error: str | None = None
        self.scroll = 0.0
        self.row_h = row_h
        self.empty = empty
        self._gen = 0
        if loader:
            self.load_more()

    @property
    def all_rows(self) -> list[Row]:
        return self.head + self.rows

    def set_rows(self, rows: list[Row]) -> None:
        self.rows, self.total, self.loading, self.error = list(rows), len(rows), False, None

    def reload(self) -> None:
        self._gen += 1
        self.rows, self.total, self.scroll, self.error = [], None, 0.0, None
        self.loading = False
        self.load_more()

    def load_more(self) -> None:
        if self.loader is None or self.loading or (self.total is not None and len(self.rows) >= self.total):
            return
        self.loading = True
        gen, offset = self._gen, len(self.rows)

        def done(res):
            if gen != self._gen:
                return
            rows, total = res
            self.rows.extend(rows)
            self.total = total
            self.loading = False

        def fail(e):
            if gen != self._gen:
                return
            self.loading = False
            self.error = str(e) if not isinstance(e, Unreachable) else "LYRA core not responding"
            if self.total is None:
                self.total = len(self.rows)

        self.app.task(lambda: self.loader(offset), done, fail)

    def max_scroll(self, height: int) -> float:
        return max(0.0, len(self.all_rows) * self.row_h - height)

    def draw(self, s: pygame.Surface, rect: pygame.Rect) -> None:
        app, f = self.app, self.app.fonts
        self.scroll = max(0.0, min(self.scroll, self.max_scroll(rect.height)))
        rows = self.all_rows
        clip = s.get_clip()
        s.set_clip(rect)
        first = int(self.scroll // self.row_h)
        y = rect.top - (self.scroll - first * self.row_h)
        for i in range(first, len(rows)):
            if y >= rect.bottom:
                break
            r = rows[i]
            rr = pygame.Rect(rect.left, int(y), rect.width, self.row_h)
            self._draw_row(s, rr, r)
            app.hit(rr.clip(rect), on_tap=(lambda r=r: self.on_tap(r)),
                    on_long=(lambda r=r: self.on_long(r)), on_drag=self.on_drag)
            y += self.row_h
        if not rows:
            msg = "Loading…" if self.loading else (self.error or self.empty)
            t = f.render(f.fit(msg, 16, rect.width - 24), 16, TEXT3)
            s.blit(t, t.get_rect(center=rect.center))
            app.hit(rect, on_drag=self.on_drag, feedback=False)
        elif y < rect.bottom:
            app.hit(pygame.Rect(rect.left, int(y), rect.width, rect.bottom - int(y)), on_drag=self.on_drag,
                    feedback=False)
        # scrollbar
        content = len(rows) * self.row_h
        if content > rect.height:
            bar_h = max(24, rect.height * rect.height // content)
            bar_y = rect.top + (rect.height - bar_h) * (self.scroll / max(1.0, self.max_scroll(rect.height)))
            pygame.draw.rect(s, LINE, (rect.right - 4, int(bar_y), 3, bar_h), border_radius=2)
        s.set_clip(clip)
        # page in more when the last loaded row becomes visible
        if self.loader and not self.loading and self.total is not None and len(self.rows) < self.total:
            if (len(rows) * self.row_h - self.scroll) < rect.height + 3 * self.row_h:
                self.load_more()

    def _draw_row(self, s, rr: pygame.Rect, r: Row) -> None:
        f = self.app.fonts
        pygame.draw.line(s, LINE, (rr.left + 12, rr.bottom - 1), (rr.right - 12, rr.bottom - 1))
        x = rr.left + 14
        if r.icon:
            self._draw_icon(s, r.icon, (rr.left + 26, rr.centery), r.accent)
            x = rr.left + 48
        right_w = 0
        if r.right:
            rt = f.render(r.right, 13, TEXT3)
            right_w = rt.get_width() + 12
            s.blit(rt, rt.get_rect(midright=(rr.right - 14, rr.centery)))
        max_w = rr.right - 14 - right_w - x
        color = ACCENT if (r.accent or r.kind == "action") else TEXT
        if r.subtitle:
            t1 = f.render(f.fit(r.title, 16, max_w, r.kind == "action"), 16, color, r.kind == "action")
            t2 = f.render(f.fit(r.subtitle, 13, max_w), 13, TEXT2)
            s.blit(t1, (x, rr.top + 6))
            s.blit(t2, (x, rr.top + 27))
        else:
            t1 = f.render(f.fit(r.title, 16, max_w, r.kind == "action"), 16, color, r.kind == "action")
            s.blit(t1, t1.get_rect(midleft=(x, rr.centery)))

    def _draw_icon(self, s, icon: str, c, accent: bool) -> None:
        col = ACCENT if accent else TEXT2
        if icon == "play":
            pygame.draw.circle(s, ACCENT, c, 14)
            icon_play(s, BG, (c[0] + 1, c[1]), 11)
        elif icon == "shuffle":
            icon_shuffle(s, ACCENT, c, 13)
        elif icon.startswith("wifi:"):
            icon_wifi(s, col, (c[0] - 9, c[1] + 8), int(icon[5:]))
        elif icon == "bt":
            icon_bt(s, col, c, 10)
        elif icon == "check":
            icon_check(s, ACCENT, c, 12)
        elif icon == "note":
            icon_note(s, col, c, 12)

    # callbacks (overridden per list by the owner)
    def on_tap(self, row: Row) -> None:
        pass

    def on_long(self, row: Row) -> None:
        pass

    def on_drag(self, g: Gesture) -> None:
        if g.kind == "drag":
            self.scroll -= g.dy


# ---- overlays --------------------------------------------------------------------------------
class Overlay:
    modal_busy = False

    def draw(self, app: "App", s: pygame.Surface) -> None:
        raise NotImplementedError

    def animating(self) -> bool:
        return False


def _panel(s, rect) -> None:
    pygame.draw.rect(s, SURFACE, rect, border_radius=12)
    pygame.draw.rect(s, LINE, rect, 1, border_radius=12)


def _button(app: "App", s, rect, label: str, on_tap, style: str = "secondary", size: int = 16,
            enabled: bool = True) -> None:
    bg = {"primary": ACCENT, "danger": DANGER, "secondary": SURFACE2, "ghost": SURFACE}[style]
    fg = BG if style == "primary" else TEXT
    if not enabled:
        bg, fg = SURFACE2, TEXT3
    pygame.draw.rect(s, bg, rect, border_radius=10)
    t = app.fonts.render(app.fonts.fit(label, size, rect.width - 12, True), size, fg, True)
    s.blit(t, t.get_rect(center=rect.center))
    if enabled:
        app.hit(rect, on_tap=on_tap)


class Dialog(Overlay):
    """Message / confirmation. ``buttons``: list of (label, callback|None, style)."""

    def __init__(self, title: str, message: str = "", buttons: list[tuple[str, Callable | None, str]] | None = None):
        self.title, self.message = title, message
        self.buttons = buttons or [("OK", None, "primary")]

    def draw(self, app, s):
        f = app.fonts
        lines = f.wrap(self.message, 15, 360, 5) if self.message else []
        h = 70 + 21 * len(lines) + 60
        rect = pygame.Rect(0, 0, 400, h)
        rect.center = (W // 2, H // 2)
        _panel(s, rect)
        s.blit(f.render(f.fit(self.title, 18, 360, True), 18, TEXT, True), (rect.left + 20, rect.top + 16))
        for i, line in enumerate(lines):
            s.blit(f.render(line, 15, TEXT2), (rect.left + 20, rect.top + 48 + i * 21))
        n = len(self.buttons)
        bw = (rect.width - 40 - (n - 1) * 10) // n
        for i, (label, cb, style) in enumerate(self.buttons):
            br = pygame.Rect(rect.left + 20 + i * (bw + 10), rect.bottom - 56, bw, 44)
            _button(app, s, br, label, lambda cb=cb: app.close_overlay(self, cb), style)


class ActionSheet(Overlay):
    def __init__(self, title: str, actions: list[tuple[str, Callable, str]]):
        self.title, self.actions = title, actions

    def draw(self, app, s):
        f = app.fonts
        n = len(self.actions) + 1
        rect = pygame.Rect(0, 0, 360, 54 + n * 50)
        rect.center = (W // 2, H // 2)
        _panel(s, rect)
        s.blit(f.render(f.fit(self.title, 17, 320, True), 17, TEXT, True), (rect.left + 20, rect.top + 14))
        y = rect.top + 48
        for label, cb, style in self.actions + [("Cancel", None, "ghost")]:
            _button(app, s, pygame.Rect(rect.left + 16, y, rect.width - 32, 44), label,
                    lambda cb=cb: app.close_overlay(self, cb), style)
            y += 50
        app.hits.insert(0, Hit(pygame.Rect(0, 0, W, H), feedback=False))   # swallow outside taps


class Progress(Overlay):
    """Busy indicator for slow work; becomes a result dialog via :meth:`finish`."""

    def __init__(self, title: str, detail: str = "", steps: list[tuple[str, bool | None]] | None = None):
        self.title, self.detail, self.steps = title, detail, steps
        self.done = False
        self.ok = True
        self.started = time.monotonic()
        self.modal_busy = True

    def finish(self, ok: bool, detail: str, steps: list[tuple[str, bool | None]] | None = None) -> None:
        self.done, self.ok, self.detail, self.modal_busy = True, ok, detail, False
        if steps is not None:
            self.steps = steps

    def animating(self) -> bool:
        return not self.done

    def draw(self, app, s):
        f = app.fonts
        rect = pygame.Rect(0, 0, 400, 210 if self.steps else 170)
        rect.center = (W // 2, H // 2)
        _panel(s, rect)
        s.blit(f.render(f.fit(self.title, 18, 300, True), 18, TEXT, True), (rect.left + 20, rect.top + 16))
        c = (rect.right - 36, rect.top + 28)
        if not self.done:
            spinner(s, ACCENT, c, 12, time.monotonic() - self.started)
        elif self.ok:
            icon_check(s, ACCENT, c, 14)
        else:
            icon_cross(s, DANGER, c, 14)
        y = rect.top + 52
        if self.steps:
            for label, state in self.steps:
                col = ACCENT if state else (DANGER if state is False and self.done else TEXT3)
                if state:
                    icon_check(s, ACCENT, (rect.left + 32, y + 10), 9)
                elif state is False and self.done:
                    icon_cross(s, DANGER, (rect.left + 32, y + 10), 9)
                else:
                    pygame.draw.circle(s, TEXT3, (rect.left + 32, y + 10), 6, 2)
                s.blit(f.render(label, 15, col if state else TEXT2), (rect.left + 50, y))
                y += 26
        for i, line in enumerate(f.wrap(self.detail, 14, 360, 2)):
            s.blit(f.render(line, 14, TEXT2), (rect.left + 20, y + 4 + i * 19))
        if self.done:
            _button(app, s, pygame.Rect(rect.right - 120, rect.bottom - 56, 100, 44), "OK",
                    lambda: app.close_overlay(self), "primary")
        app.hits.insert(0, Hit(pygame.Rect(0, 0, W, H), feedback=False))


class Keyboard(Overlay):
    """QWERTY on-screen keyboard (Wi-Fi passwords, search). Keys are 48x52 px."""
    LOWER = ["1234567890", "qwertyuiop", "asdfghjkl", "zxcvbnm"]
    SYMBOLS = ["1234567890", "!@#$%^&*()", "-_=+[]{}\\|", "`~;:'\","]

    def __init__(self, title: str, on_done: Callable[[str], None], masked: bool = False,
                 initial: str = "", max_len: int = 63, ok_label: str = "OK"):
        self.title, self.on_done, self.masked = title, on_done, masked
        self.text, self.max_len, self.ok_label = initial, max_len, ok_label
        self.layer = "lower"
        self.reveal = False

    def _type(self, ch: str) -> None:
        if len(self.text) < self.max_len:
            self.text += ch
        if self.layer == "upper":
            self.layer = "lower"

    def draw(self, app, s):
        f = app.fonts
        s.fill(BG)
        s.blit(f.render(f.fit(self.title, 13, 300), 13, TEXT2), (10, 3))
        box = pygame.Rect(6, 20, W - 12 - (52 if self.masked else 0), 32)
        pygame.draw.rect(s, SURFACE2, box, border_radius=6)
        shown = ("•" * len(self.text)) if (self.masked and not self.reveal) else self.text
        shown_fit = shown
        while f.font(17).size(shown_fit)[0] > box.width - 20 and shown_fit:
            shown_fit = shown_fit[1:]
        t = f.render(shown_fit, 17, TEXT)
        s.blit(t, t.get_rect(midleft=(box.left + 8, box.centery)))
        if int(time.monotonic() * 2) % 2 == 0:
            cx = box.left + 9 + t.get_width()
            pygame.draw.line(s, ACCENT, (cx, box.top + 6), (cx, box.bottom - 6), 2)
        if self.masked:
            _button(app, s, pygame.Rect(W - 54, 12, 48, 44), "Hide" if self.reveal else "Show",
                    lambda: setattr(self, "reveal", not self.reveal), "secondary", 12)
        top, kh = 58, 52
        rows = self.SYMBOLS if self.layer == "symbols" else self.LOWER

        def key(rect, label, cb, style="secondary", size=18):
            pygame.draw.rect(s, {"secondary": SURFACE2, "primary": ACCENT, "ghost": SURFACE}[style],
                             rect.inflate(-4, -4), border_radius=7)
            fg = BG if style == "primary" else TEXT
            cx, cy = rect.center
            if label in ("SHIFT", "CAPS"):       # vector icons: no dependency on font glyph coverage
                pygame.draw.polygon(s, fg, [(cx, cy - 11), (cx - 11, cy + 1), (cx - 5, cy + 1), (cx - 5, cy + 9),
                                            (cx + 5, cy + 9), (cx + 5, cy + 1), (cx + 11, cy + 1)],
                                    0 if label == "CAPS" else 2)
            elif label == "BKSP":
                pts = [(cx - 14, cy), (cx - 6, cy - 9), (cx + 13, cy - 9), (cx + 13, cy + 9), (cx - 6, cy + 9)]
                pygame.draw.polygon(s, fg, pts, 2)
                icon_cross(s, fg, (cx + 3, cy), 9)
            else:
                t = f.render(label, size, fg, style != "secondary")
                s.blit(t, t.get_rect(center=rect.center))
            app.hit(rect, on_tap=cb)

        for ri in range(3):
            chars = rows[ri]
            x0 = (W - len(chars) * 48) // 2
            for i, ch in enumerate(chars):
                label = ch.upper() if self.layer == "upper" else ch
                key(pygame.Rect(x0 + i * 48, top + ri * kh, 48, kh), label, lambda c=label: self._type(c))
        y3 = top + 3 * kh
        if self.layer == "symbols":
            key(pygame.Rect(0, y3, 72, kh), "ABC", lambda: setattr(self, "layer", "lower"), "ghost", 14)
        else:
            key(pygame.Rect(0, y3, 72, kh), "SHIFT" if self.layer == "lower" else "CAPS",
                lambda: setattr(self, "layer", "upper" if self.layer == "lower" else "lower"),
                "primary" if self.layer == "upper" else "ghost")
        chars = rows[3]
        for i, ch in enumerate(chars):
            label = ch.upper() if self.layer == "upper" else ch
            key(pygame.Rect(72 + i * 48, y3, 48, kh), label, lambda c=label: self._type(c))
        bs = pygame.Rect(72 + 7 * 48, y3, 72, kh)
        key(bs, "BKSP", lambda: setattr(self, "text", self.text[:-1]), "ghost")
        app.hits[-1].on_long = lambda: setattr(self, "text", "")
        y4 = top + 4 * kh
        key(pygame.Rect(0, y4, 96, kh), "Cancel", lambda: app.close_overlay(self), "ghost", 14)
        if self.layer == "symbols":
            for i, ch in enumerate("<>./?"):
                key(pygame.Rect(96 + i * 48, y4, 48, kh), ch, lambda c=ch: self._type(c))
        else:
            key(pygame.Rect(96, y4, 72, kh), "#+=", lambda: setattr(self, "layer", "symbols"), "ghost", 14)
            key(pygame.Rect(168, y4, 168, kh), "space", lambda: self._type(" "), "secondary", 14)
        key(pygame.Rect(336, y4, 144, kh), self.ok_label,
            lambda: app.close_overlay(self, lambda: self.on_done(self.text)), "primary", 16)

    def animating(self) -> bool:
        return True                     # blinking caret


class LetterPicker(Overlay):
    LETTERS = ["All", "#"] + [chr(c) for c in range(ord("A"), ord("Z") + 1)]

    def __init__(self, on_pick: Callable[[str | None], None]):
        self.on_pick = on_pick

    def draw(self, app, s):
        f = app.fonts
        s.fill(BG)
        s.blit(f.render("Jump to letter", 17, TEXT, True), (14, 12))
        cols, top = 7, 44
        cw, ch = W // cols, (H - top) // 4
        for i, letter in enumerate(self.LETTERS):
            r = pygame.Rect((i % cols) * cw, top + (i // cols) * ch, cw, ch).inflate(-6, -6)
            pygame.draw.rect(s, SURFACE2, r, border_radius=8)
            t = f.render(letter, 20 if len(letter) == 1 else 16, TEXT, True)
            s.blit(t, t.get_rect(center=r.center))
            pick = None if letter == "All" else letter
            app.hit(r, on_tap=lambda p=pick: app.close_overlay(self, lambda: self.on_pick(p)))


class CalibrationOverlay(Overlay):
    TARGETS = [(32, 32), (W - 32, 32), (W - 32, H - 32), (32, H - 32)]

    def __init__(self, on_done: Callable[[Calibration], None]):
        self.on_done = on_done
        self.raw: list[tuple[float, float]] = []
        self._samples: list[tuple[int, int]] = []
        self.error: str | None = None

    def raw_sample(self, kind: str, rx: int, ry: int) -> bool:
        """Consumes raw touch samples. Returns True when calibration finished."""
        if kind in ("down", "move"):
            self._samples.append((rx, ry))
            return False
        if not self._samples:
            return False
        pts = self._samples[len(self._samples) // 3:] or self._samples   # skip the noisy first contact
        self._samples = []
        self.raw.append((sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)))
        if len(self.raw) < len(self.TARGETS):
            return False
        try:
            cal = Calibration.from_points(self.raw, [(float(x), float(y)) for x, y in self.TARGETS], W, H)
        except ValueError as e:
            self.error, self.raw = str(e), []
            return False
        self.on_done(cal)
        return True

    def draw(self, app, s):
        f = app.fonts
        s.fill(BG)
        n = len(self.raw)
        msg = self.error or "Touch calibration: tap the centre of each cross"
        t = f.render(msg, 16, WARN if self.error else TEXT)
        s.blit(t, t.get_rect(center=(W // 2, H // 2 - 12)))
        t2 = f.render(f"{n + 1} of {len(self.TARGETS)}", 14, TEXT2)
        s.blit(t2, t2.get_rect(center=(W // 2, H // 2 + 14)))
        x, y = self.TARGETS[min(n, len(self.TARGETS) - 1)]
        pygame.draw.line(s, ACCENT, (x - 16, y), (x + 16, y), 2)
        pygame.draw.line(s, ACCENT, (x, y - 16), (x, y + 16), 2)
        pygame.draw.circle(s, ACCENT, (x, y), 8, 2)


# ---- screens ---------------------------------------------------------------------------------
class Screen:
    name = ""

    def __init__(self, app: "App"):
        self.app = app

    def draw(self, s: pygame.Surface) -> None:
        raise NotImplementedError

    def on_show(self) -> None:
        pass


class NowPlaying(Screen):
    name = "now"

    def __init__(self, app):
        super().__init__(app)
        self.seek_preview: float | None = None

    def draw(self, s):
        app, f = self.app, self.app.fonts
        p = app.player or {}
        track = p.get("track") or {}
        art_rect = pygame.Rect(12, STATUS_H + 6, 120, 120)
        art = app.artwork_for(track.get("id"))
        if art is not None:
            s.blit(art, art_rect)
        else:
            pygame.draw.rect(s, SURFACE2, art_rect, border_radius=10)
            icon_note(s, TEXT3, art_rect.center, 34)
        x, tw = 146, W - 146 - 12
        if track:
            s.blit(f.render(f.fit(track.get("title") or "Unknown title", 21, tw, True), 21, TEXT, True), (x, STATUS_H + 6))
            s.blit(f.render(f.fit(track.get("artist") or "", 16, tw), 16, TEXT2), (x, STATUS_H + 36))
            s.blit(f.render(f.fit(track.get("album") or "", 14, tw), 14, TEXT3), (x, STATUS_H + 58))
        else:
            s.blit(f.render("Nothing playing", 21, TEXT, True), (x, STATUS_H + 6))
            s.blit(f.render("Pick music in the Library", 15, TEXT2), (x, STATUS_H + 38))
        # output toggle + volume
        audio = app.audio or {}
        out = audio.get("output") or "analog"
        bt = audio.get("bluetooth") or {}
        orect = pygame.Rect(x, STATUS_H + 82, 150, 44)
        pygame.draw.rect(s, SURFACE2, orect, border_radius=22)
        if out == "bluetooth":
            icon_headphones(s, ACCENT, (orect.left + 24, orect.centery - 2), 11)
            label = "Bluetooth"
            sub = bt.get("name") if bt.get("connected") else "not connected"
        else:
            icon_speaker(s, ACCENT, (orect.left + 24, orect.centery), 11)
            label, sub = "Jack", "3.5 mm"
        s.blit(f.render(label, 15, TEXT, True), (orect.left + 42, orect.top + 5))
        s.blit(f.render(f.fit(sub or "", 11, 100), 11, TEXT2), (orect.left + 42, orect.top + 25))
        app.hit(orect, on_tap=app.toggle_output)
        vol = int(app.volume_display())
        vm = pygame.Rect(W - 12 - 156, orect.top, 44, 44)
        vp = pygame.Rect(W - 12 - 44, orect.top, 44, 44)
        for r, sign in ((vm, -1), (vp, 1)):
            pygame.draw.rect(s, SURFACE2, r, border_radius=22)
            pygame.draw.line(s, TEXT, (r.centerx - 8, r.centery), (r.centerx + 8, r.centery), 3)
            if sign > 0:
                pygame.draw.line(s, TEXT, (r.centerx, r.centery - 8), (r.centerx, r.centery + 8), 3)
            app.hit(r, on_tap=lambda d=sign: app.step_volume(5 * d), on_long=lambda d=sign: app.step_volume(20 * d))
        vt = f.render(f"{vol}%", 15, TEXT, True)
        mid = (vm.right + vp.left) // 2
        s.blit(vt, vt.get_rect(center=(mid, orect.centery - 6)))
        bar = pygame.Rect(vm.right + 8, orect.centery + 10, vp.left - vm.right - 16, 4)
        pygame.draw.rect(s, LINE, bar, border_radius=2)
        pygame.draw.rect(s, ACCENT, (bar.left, bar.top, bar.width * vol // 100, 4), border_radius=2)
        # progress
        dur = p.get("duration_ms") or track.get("duration_ms")
        pos = app.position_ms() if self.seek_preview is None else self.seek_preview
        bar = pygame.Rect(12, 164, W - 24, 6)
        pygame.draw.rect(s, LINE, bar, border_radius=3)
        frac = min(1.0, max(0.0, pos / dur)) if dur else 0.0
        pygame.draw.rect(s, ACCENT, (bar.left, bar.top, int(bar.width * frac), bar.height), border_radius=3)
        pygame.draw.circle(s, TEXT, (bar.left + int(bar.width * frac), bar.centery), 7)
        s.blit(f.render(fmt_time(pos if dur else None), 12, TEXT2), (12, 175))
        tt = f.render(fmt_time(dur), 12, TEXT2)
        s.blit(tt, (W - 12 - tt.get_width(), 175))
        if dur:
            app.hit(pygame.Rect(0, 146, W, 44), on_drag=lambda g: self._seek(g, bar, dur), feedback=False)
        # transport
        cy = 228
        playing = p.get("state") == "playing"
        shuffle = bool(p.get("shuffle"))
        repeat = p.get("repeat") or "off"
        items = [
            (60, 22, lambda c: icon_shuffle(s, ACCENT if shuffle else TEXT2, c, 13), app.toggle_shuffle),
            (150, 26, lambda c: icon_skip(s, TEXT, c, 20, False), lambda: app.player_action("previous")),
            (240, 30, None, lambda: app.player_action("toggle")),
            (330, 26, lambda c: icon_skip(s, TEXT, c, 20, True), lambda: app.player_action("next")),
            (420, 22, lambda c: icon_repeat(s, ACCENT if repeat != "off" else TEXT2, c, 15, repeat == "one", f),
             app.cycle_repeat),
        ]
        for cx, r, draw_icon, cb in items:
            if draw_icon is None:
                pygame.draw.circle(s, ACCENT, (cx, cy), r)
                (icon_pause if playing else icon_play)(s, BG, (cx + (0 if playing else 2), cy), 22)
            else:
                draw_icon((cx, cy))
            app.hit(pygame.Rect(cx - max(r, 22), cy - max(r, 22), 2 * max(r, 22), 2 * max(r, 22)), on_tap=cb)

    def _seek(self, g: Gesture, bar: pygame.Rect, dur: int) -> None:
        frac = min(1.0, max(0.0, (g.x - bar.left) / bar.width))
        if g.kind == "drag":
            self.seek_preview = frac * dur
        elif g.kind in ("drag_end", "tap"):
            self.seek_preview = None
            self.app.seek(int(frac * dur))


class Library(Screen):
    name = "library"
    ROOTS = (("artists", "Artists"), ("albums", "Albums"), ("playlists", "Playlists"))

    @dataclass
    class Level:
        kind: str
        title: str
        list: ListView
        context: str | None = None

    def __init__(self, app):
        super().__init__(app)
        self.root = "artists"
        self.prefix: str | None = None
        self.stack: list[Library.Level] = []
        self._make_root()

    # ---- data ---------------------------------------------------------------------------
    def _make_root(self) -> None:
        api, kind, prefix = self.app.api, self.root, self.prefix
        if kind == "artists":
            def load(off):
                d = api.artists(off, PAGE_SIZE, prefix)
                return [Row(a["artist"], f"{a['track_count']} tracks", data=a, icon="note")
                        for a in d["items"]], d.get("total", len(d["items"]))
        elif kind == "albums":
            def load(off):
                d = api.albums(None, off, PAGE_SIZE, prefix)
                return [Row(a["album"], f"{a['artist']} · {a['track_count']} tracks", data=a)
                        for a in d["items"]], d.get("total", len(d["items"]))
        else:
            def load(off):
                items = api.playlists()["items"]
                return [Row(pl["name"], f"{pl.get('available_count', pl.get('track_count', 0))} tracks",
                            data=pl) for pl in items], len(items)
        lv = ListView(self.app, load, empty="No music yet - sync from music.leyth.dev")
        lv.on_tap = self._tap_root
        self.stack = [Library.Level(kind, dict(self.ROOTS)[kind], lv)]

    def _tap_root(self, row: Row) -> None:
        if self.root == "artists":
            self.open_artist(row.data["artist"])
        elif self.root == "albums":
            self.open_album(row.data["album"])
        else:
            self.open_playlist(row.data["id"], row.data["name"])

    def open_artist(self, artist: str) -> None:
        api = self.app.api
        head = [Row("Play all", artist, kind="action", icon="play", data="play"),
                Row("Shuffle all", artist, kind="action", icon="shuffle", data="shuffle")]

        def load(off):
            d = api.albums(artist, off, PAGE_SIZE)
            return [Row(a["album"], f"{a['track_count']} tracks", data=a) for a in d["items"]], \
                d.get("total", len(d["items"]))
        lv = ListView(self.app, load, head)
        ctx = f"artist:{artist}"

        def tap(row):
            if row.data == "play":
                self.app.play(context=ctx)
            elif row.data == "shuffle":
                self.app.play(context=ctx, shuffle=True)
            else:
                self.open_album(row.data["album"], artist)
        lv.on_tap = tap
        self.stack.append(Library.Level("artist", artist, lv, ctx))

    def open_album(self, album: str, artist: str | None = None) -> None:
        api = self.app.api
        ctx = f"album:{album}"
        head = [Row("Play album", album, kind="action", icon="play", data="play")]

        def load(off):
            d = api.tracks(off, PAGE_SIZE, album=album)
            return [Row(t["title"], t.get("artist") or "", fmt_time(t.get("duration_ms")), data=t)
                    for t in d["items"]], d.get("total", len(d["items"]))
        lv = ListView(self.app, load, head)
        lv.on_tap = lambda row: self.app.play(context=ctx) if row.data == "play" else \
            self.app.play(context=ctx, track_id=row.data["id"])
        self.stack.append(Library.Level("album", album, lv, ctx))

    def open_playlist(self, pid: str, name: str) -> None:
        api = self.app.api
        ctx = f"playlist:{pid}"
        head = [Row("Play playlist", name, kind="action", icon="play", data="play"),
                Row("Shuffle", name, kind="action", icon="shuffle", data="shuffle")]

        def load(off):
            pl = api.playlist(pid)
            # keep only what the rows need (a playlist can be long)
            rows = [Row(t.get("title") or "?", t.get("artist") or "",
                        fmt_time(t.get("duration_ms")) if t.get("available", True) else "missing",
                        data={"index": i, "available": t.get("available", True)})
                    for i, t in enumerate(pl.get("tracks", []))]
            return rows, len(rows)
        lv = ListView(self.app, load, head)

        def tap(row):
            if row.data == "play":
                self.app.play(context=ctx)
            elif row.data == "shuffle":
                self.app.play(context=ctx, shuffle=True)
            elif row.data.get("available"):
                self.app.play(context=ctx, start_index=row.data["index"])
            else:
                self.app.toast("That track is not on this device yet")
        lv.on_tap = tap
        self.stack.append(Library.Level("playlist", name, lv, ctx))

    def search(self, q: str) -> None:
        q = q.strip()
        if not q:
            return
        api = self.app.api

        def load(off):
            d = api.tracks(off, PAGE_SIZE, q=q)
            return [Row(t["title"], f"{t.get('artist') or ''} · {t.get('album') or ''}",
                        fmt_time(t.get("duration_ms")), data=t) for t in d["items"]], \
                d.get("total", len(d["items"]))
        lv = ListView(self.app, load, empty=f'No results for "{q}"')
        lv.on_tap = lambda row: self.app.play(context="library", track_id=row.data["id"])
        self.stack.append(Library.Level("search", f'"{q}"', lv))

    # ---- drawing ------------------------------------------------------------------------
    def draw(self, s):
        app, f = self.app, self.app.fonts
        level = self.stack[-1]
        hy = STATUS_H
        if len(self.stack) == 1:
            sw = 96
            for i, (key, label) in enumerate(self.ROOTS):
                r = pygame.Rect(6 + i * sw, hy + 2, sw - 4, HEADER_H - 6)
                active = key == self.root
                pygame.draw.rect(s, ACCENT if active else SURFACE2, r, border_radius=18)
                t = f.render(label, 14, BG if active else TEXT, True)
                s.blit(t, t.get_rect(center=r.center))
                app.hit(pygame.Rect(r.left, hy, r.width, HEADER_H), on_tap=lambda k=key: self.set_root(k))
            if self.root in ("artists", "albums"):
                az = pygame.Rect(W - 100, hy + 2, 46, HEADER_H - 6)
                pygame.draw.rect(s, ACCENT_DIM if self.prefix else SURFACE2, az, border_radius=18)
                t = f.render(self.prefix or "A–Z", 14, TEXT, True)
                s.blit(t, t.get_rect(center=az.center))
                app.hit(pygame.Rect(az.left, hy, az.width, HEADER_H),
                        on_tap=lambda: app.push_overlay(LetterPicker(self.set_prefix)))
        else:
            back = pygame.Rect(0, hy, 48, HEADER_H)
            icon_back(s, TEXT, back.center, 16)
            app.hit(back, on_tap=self.back)
            s.blit(f.render(f.fit(level.title, 17, W - 160, True), 17, TEXT, True), (50, hy + 12))
        sr = pygame.Rect(W - 50, hy + 2, 46, HEADER_H - 6)
        pygame.draw.rect(s, SURFACE2, sr, border_radius=18)
        icon_search(s, TEXT, sr.center, 14)
        app.hit(pygame.Rect(sr.left, hy, sr.width, HEADER_H), on_tap=lambda: app.push_overlay(Keyboard("Search tracks, artists, albums", self.search,
                                                             max_len=64, ok_label="Search")))
        level.list.draw(s, pygame.Rect(0, hy + HEADER_H, W, NAV_Y - hy - HEADER_H))

    def set_root(self, key: str) -> None:
        if key != self.root or len(self.stack) > 1:
            self.root, self.prefix = key, None
            self._make_root()

    def set_prefix(self, prefix: str | None) -> None:
        self.prefix = prefix
        self._make_root()

    def back(self) -> bool:
        if len(self.stack) > 1:
            self.stack.pop()
            return True
        return False


class Settings(Screen):
    name = "settings"
    TABS = (("wifi", "Wi-Fi"), ("bt", "Bluetooth"), ("system", "System"))

    def __init__(self, app):
        super().__init__(app)
        self.tab = "wifi"
        self.wifi_status: WifiStatus | None = None
        self.wifi_list = ListView(app, None, empty="Tap Scan to look for networks")
        self.wifi_list.on_tap = self._wifi_tap
        self.wifi_list.on_long = self._wifi_long
        self.wifi_scanning = False
        self.bt_state: BtState | None = None
        self.bt_list = ListView(app, None, empty="Tap Scan, then put your headphones in pairing mode")
        self.bt_list.on_tap = self._bt_tap
        self.bt_list.on_long = self._bt_long
        self.bt_scan_until = 0.0
        self._last_refresh = 0.0

    def on_show(self) -> None:
        self.refresh(force=True)

    def refresh(self, force: bool = False) -> None:
        now = time.monotonic()
        interval = 2.0 if (self.tab == "bt" and now < self.bt_scan_until) else 10.0
        if not force and now - self._last_refresh < interval:
            return
        self._last_refresh = now
        if self.tab == "wifi":
            self.app.task(self.app.wifi.status, self._set_wifi_status, lambda e: None)
        elif self.tab == "bt":
            self.app.task(self.app.bt.state, self._set_bt_state, lambda e: None)

    # ---- wifi ---------------------------------------------------------------------------
    def _set_wifi_status(self, st: WifiStatus) -> None:
        self.wifi_status = st
        self.app.set_wifi_status(st)

    def wifi_scan(self) -> None:
        if self.wifi_scanning:
            return
        self.wifi_scanning = True

        def done(nets: list[Network]):
            self.wifi_scanning = False
            self.wifi_list.set_rows([Row(n.ssid, ("Connected" if n.in_use else "Saved" if n.saved else
                                                  ("Secured" if n.secured else "Open")),
                                         f"{n.signal}%", data=n, icon=f"wifi:{n.bars}", accent=n.in_use)
                                     for n in nets])
            self.wifi_list.empty = "No networks found"

        def fail(e):
            self.wifi_scanning = False
            self.app.toast(str(e))
        self.app.task(self.app.wifi.scan, done, fail)

    def _wifi_connect(self, n: Network, password: str | None = None) -> None:
        prog = Progress(f"Connecting to {n.ssid}", "This can take up to 45 seconds")
        self.app.push_overlay(prog)

        def work():
            self.app.wifi.connect(n.ssid, password, None if password else (n.uuid if n.saved else None))
            return self.app.wifi.status()

        def done(st: WifiStatus):
            self._set_wifi_status(st)
            prog.finish(True, f"Connected · IP {st.ip or 'pending'}")
            self.wifi_scan()

        self.app.task(work, done, lambda e: prog.finish(False, str(e)))

    def _wifi_tap(self, row: Row) -> None:
        n: Network = row.data
        if n.in_use:
            self._wifi_long(row)
        elif n.saved:
            self._wifi_connect(n)
        elif n.secured:
            self.app.push_overlay(Keyboard(f"Password for {n.ssid}", lambda pw: self._wifi_connect(n, pw),
                                           masked=True, max_len=64, ok_label="Connect"))
        else:
            self._wifi_connect(n)

    def _wifi_long(self, row: Row) -> None:
        n: Network = row.data
        if not n.saved or not n.uuid:
            return
        def forget():
            self.app.task(lambda: self.app.wifi.forget(n.uuid),
                          lambda _r: (self.app.toast(f"Forgot {n.ssid}"), self.wifi_scan()),
                          lambda e: self.app.toast(str(e)))
        self.app.push_overlay(ActionSheet(n.ssid, [("Forget this network", forget, "danger")]))

    def _wifi_toggle(self) -> None:
        on = not (self.wifi_status and self.wifi_status.radio_on)
        self.app.task(lambda: (self.app.wifi.set_radio(on), self.app.wifi.status())[1], self._set_wifi_status,
                      lambda e: self.app.toast(str(e)))

    # ---- bluetooth ----------------------------------------------------------------------
    def _set_bt_state(self, st: BtState) -> None:
        self.bt_state = st
        self.bt_list.set_rows([Row(d.name, d.status_text, (f"{d.battery}%" if d.battery is not None else ""),
                                   data=d, icon="bt", accent=d.connected) for d in st.devices])
        if not st.available:
            self.bt_list.empty = st.error or "Bluetooth unavailable"
        elif not st.enabled:
            self.bt_list.empty = "Bluetooth is off"

    def bt_scan(self) -> None:
        self.bt_scan_until = time.monotonic() + SCAN_SECONDS + 1
        self.app.task(self.app.bt.scan, lambda _r: self.refresh(force=True), lambda e: self.app.toast(str(e)))

    def _bt_pair(self, d: BtDevice) -> None:
        prog = Progress(f"Adding {d.name}", "Keep the device in pairing mode",
                        [("Pair", None), ("Trust", None), ("Connect", None)])
        self.app.push_overlay(prog)

        def done(res: PairResult):
            prog.finish(res.connected, res.error or "Connected - audio now plays here",
                        [(k, v) for k, v in res.steps])
            self.app.poke()
            self.refresh(force=True)
        self.app.task(lambda: self.app.bt.pair(d.address), done, lambda e: prog.finish(False, str(e)))

    def _bt_action(self, label: str, fn: Callable[[], Any], ok: str) -> None:
        prog = Progress(label)
        self.app.push_overlay(prog)
        self.app.task(fn, lambda _r: (prog.finish(True, ok), self.app.poke(), self.refresh(force=True)),
                      lambda e: prog.finish(False, str(e)))

    def _bt_tap(self, row: Row) -> None:
        d: BtDevice = row.data
        if d.connected:
            self._bt_long(row)
        elif d.paired:
            self._bt_action(f"Connecting {d.name}", lambda: self.app.bt.connect(d.address), "Connected")
        else:
            self._bt_pair(d)

    def _bt_long(self, row: Row) -> None:
        d: BtDevice = row.data
        actions = []
        if d.connected:
            actions.append(("Disconnect", lambda: self._bt_action(
                f"Disconnecting {d.name}", lambda: self.app.bt.disconnect(d.address), "Disconnected"), "secondary"))
        elif d.paired:
            actions.append(("Connect", lambda: self._bt_action(
                f"Connecting {d.name}", lambda: self.app.bt.connect(d.address), "Connected"), "primary"))
        if d.paired:
            actions.append(("Remove device", lambda: self._bt_action(
                f"Removing {d.name}", lambda: self.app.bt.forget(d.address), "Removed"), "danger"))
        if actions:
            self.app.push_overlay(ActionSheet(d.name, actions))

    def _bt_toggle(self) -> None:
        on = not (self.bt_state and self.bt_state.enabled and self.bt_state.powered)
        self.app.task(lambda: (self.app.bt.set_power(on), self.app.bt.state())[1], self._set_bt_state,
                      lambda e: self.app.toast(str(e)))

    # ---- drawing ------------------------------------------------------------------------
    def draw(self, s):
        app, f = self.app, self.app.fonts
        self.refresh()
        tw = W // len(self.TABS)
        for i, (key, label) in enumerate(self.TABS):
            r = pygame.Rect(i * tw, STATUS_H, tw, HEADER_H)
            active = key == self.tab
            t = f.render(label, 15, ACCENT if active else TEXT2, True)
            s.blit(t, t.get_rect(center=r.center))
            if active:
                pygame.draw.rect(s, ACCENT, (r.left + 24, r.bottom - 3, r.width - 48, 3), border_radius=2)
            app.hit(r, on_tap=lambda k=key: self.set_tab(k))
        pygame.draw.line(s, LINE, (0, STATUS_H + HEADER_H), (W, STATUS_H + HEADER_H))
        body = pygame.Rect(0, STATUS_H + HEADER_H, W, NAV_Y - STATUS_H - HEADER_H)
        {"wifi": self._draw_wifi, "bt": self._draw_bt, "system": self._draw_system}[self.tab](s, body)

    def set_tab(self, key: str) -> None:
        self.tab = key
        self.refresh(force=True)

    def _toggle(self, s, rect: pygame.Rect, on: bool, cb) -> None:
        track = pygame.Rect(0, 0, 52, 30)
        track.center = rect.center
        pygame.draw.rect(s, ACCENT if on else LINE, track, border_radius=15)
        pygame.draw.circle(s, TEXT, (track.right - 15 if on else track.left + 15, track.centery), 12)
        self.app.hit(rect, on_tap=cb)

    def _status_line(self, s, body, title: str, sub: str, on: bool, cb) -> None:
        f = self.app.fonts
        s.blit(f.render(f.fit(title, 16, W - 110, True), 16, TEXT, True), (14, body.top + 8))
        s.blit(f.render(f.fit(sub, 13, W - 110), 13, TEXT2), (14, body.top + 30))
        self._toggle(s, pygame.Rect(W - 76, body.top + 2, 68, 48), on, cb)

    def _draw_wifi(self, s, body):
        st = self.wifi_status
        if st is None:
            self._status_line(s, body, "Wi-Fi", "Checking…", False, lambda: None)
        elif not st.available:
            self._status_line(s, body, "Wi-Fi unavailable", st.extra.get("error", ""), False, lambda: None)
        elif not st.radio_on:
            self._status_line(s, body, "Wi-Fi is off", "Music keeps playing offline", False, self._wifi_toggle)
        elif st.state == "connected":
            self._status_line(s, body, f"Connected to {st.ssid or 'network'}",
                              f"Signal {st.signal or 0}% · IP {st.ip or '-'}", True, self._wifi_toggle)
        else:
            self._status_line(s, body, "Not connected", st.state.capitalize(), True, self._wifi_toggle)
        radio_on = bool(st and st.radio_on)
        _button(self.app, s, pygame.Rect(10, body.top + 54, W - 20, 44),
                "Scanning…" if self.wifi_scanning else "Scan networks", self.wifi_scan, "secondary", 15,
                enabled=radio_on and not self.wifi_scanning)
        self.wifi_list.draw(s, pygame.Rect(0, body.top + 102, W, body.bottom - body.top - 102))

    def _draw_bt(self, s, body):
        st = self.bt_state
        if st is None:
            self._status_line(s, body, "Bluetooth", "Checking…", False, lambda: None)
        elif not st.available:
            self._status_line(s, body, "Bluetooth unavailable", st.error or "", False, lambda: None)
        else:
            on = st.enabled and st.powered
            dev = st.connected
            if dev:
                title = f"Connected: {dev.name}"
                sub = f"Battery {dev.battery}%" if dev.battery is not None else "Battery level not reported"
            else:
                title = "No device connected" if on else "Bluetooth is off"
                sub = "Tap a device below to connect" if on else "Turn on to use headphones/speakers"
            self._status_line(s, body, title, sub, on, self._bt_toggle)
        scanning = time.monotonic() < self.bt_scan_until
        left = int(self.bt_scan_until - time.monotonic())
        on = bool(st and st.enabled and st.powered)
        _button(self.app, s, pygame.Rect(10, body.top + 54, W - 20, 44),
                f"Scanning… {left}s" if scanning else "Scan for devices", self.bt_scan, "secondary", 15,
                enabled=on and not scanning)
        self.bt_list.draw(s, pygame.Rect(0, body.top + 102, W, body.bottom - body.top - 102))

    def _draw_system(self, s, body):
        app, f = self.app, self.app.fonts
        st = app.status or {}
        dev = st.get("device") or {}
        sysm = st.get("system") or {}
        storage = st.get("storage") or {}
        temp = sysm.get("cpu_temp_c")
        free = storage.get("free_bytes")
        version = dev.get("version")
        rows = [
            ("Device", (dev.get("name") or "LYRA") + (f"  ·  v{version}" if version else "")),
            ("LYRA ID", dev.get("short_id") or dev.get("id") or "-"),
            ("IP address", (self.wifi_status.ip if self.wifi_status else None) or app.ip_address() or "offline"),
            ("Temperature", f"{temp:.0f} °C" if isinstance(temp, (int, float)) else "not available"),
            ("Free storage", f"{free / 1e9:.1f} GB" if isinstance(free, (int, float)) else "-"),
        ]
        y = body.top + 6
        for k, v in rows:
            s.blit(f.render(k, 13, TEXT3), (14, y + 2))
            s.blit(f.render(f.fit(str(v), 14, W - 160), 14, TEXT), (150, y + 1))
            y += 21
        bw = (W - 30) // 2
        top = body.bottom - 96
        _button(app, s, pygame.Rect(10, top, bw, 44), "Restart LYRA",
                lambda: app.confirm("Restart LYRA services?", "Playback stops for a few seconds.",
                                    "Restart", app.restart_services), "secondary", 14)
        _button(app, s, pygame.Rect(20 + bw, top, bw, 44), "Calibrate touch", app.start_calibration,
                "secondary", 14)
        _button(app, s, pygame.Rect(10, top + 50, bw, 44), "Reboot",
                lambda: app.confirm("Reboot LYRA?", "Music resumes after the restart.", "Reboot",
                                    lambda: app.system_power("reboot")), "secondary", 14)
        _button(app, s, pygame.Rect(20 + bw, top + 50, bw, 44), "Shut down",
                lambda: app.confirm("Shut down LYRA?", "Wait for the green LED to stop before "
                                    "unplugging the battery.", "Shut down",
                                    lambda: app.system_power("poweroff"), danger=True), "danger", 14)


# ---- application -----------------------------------------------------------------------------
class App:
    def __init__(self, api: LocalApi, writer, *, wifi: WifiManager | None = None,
                 bt: BluetoothControl | None = None, calibration: Calibration | None = None,
                 calibration_path=None, idle_timeout_s: float = 0.0,
                 systemctl: Callable[[list[str]], None] | None = None):
        self.api = api
        self.writer = writer
        self.wifi = wifi or WifiManager()
        self.bt = bt or BluetoothControl(api)
        self.calibration = calibration
        self.calibration_path = calibration_path
        self.idle_timeout_s = idle_timeout_s
        self._systemctl = systemctl or self._run_systemctl
        depth, masks = (16, (0xF800, 0x07E0, 0x001F, 0)) if writer.info.bpp == 16 else \
            (32, (0x00FF0000, 0x0000FF00, 0x000000FF, 0))
        self.canvas = pygame.Surface((W, H))
        self.fb_surface = pygame.Surface((writer.info.width, writer.info.height), 0, depth, masks)
        self.fonts = Fonts()
        self.hits: list[Hit] = []
        self.overlays: list[Overlay] = []
        self.results: "queue.Queue[tuple]" = queue.Queue()
        self.samples: "queue.Queue[tuple[str, int, int]]" = queue.Queue()
        self._lock = threading.Lock()
        self.player: dict | None = None
        self.audio: dict | None = None
        self.status: dict | None = None
        self.connected = False
        self.ever_connected = False
        self._fetched_at = 0.0
        self._poke = threading.Event()
        self._stop = threading.Event()
        self._dirty = True
        self._volume_pending: int | None = None
        self._art_cache: OrderedDict[str, pygame.Surface | None] = OrderedDict()
        self._art_loading: set[str] = set()
        self._toast: tuple[str, float] | None = None
        self._pressed: Hit | None = None
        self._last_input = time.monotonic()
        self.asleep = False
        self.wifi_bars = 0
        self.screens = {"now": NowPlaying(self), "library": Library(self), "settings": Settings(self)}
        self.screen = self.screens["now"]
        from .touch import GestureRecognizer
        self.gestures = GestureRecognizer()

    # ---- threads ------------------------------------------------------------------------
    def start_poller(self) -> None:
        threading.Thread(target=self._poll_loop, name="lyra-screen-poll", daemon=True).start()

    def poke(self) -> None:
        self._poke.set()

    def _poll_loop(self) -> None:
        last_audio = last_status = -1e9
        while not self._stop.is_set():
            interval = POLL_S if not self.asleep else 5.0
            try:
                player = self.api.player()
                now = time.monotonic()
                audio = self.api.audio() if now - last_audio >= 5 else None
                status = self.api.status() if (now - last_status >= 30 or self.status is None) else None
                with self._lock:
                    self.player, self._fetched_at = player, time.monotonic()
                    if audio is not None:
                        self.audio, last_audio = audio, now
                    if status is not None:
                        self.status, last_status = status, now
                    if not self.connected:
                        last_audio = last_status = -1e9      # refresh everything after a reconnect
                    self.connected = self.ever_connected = True
                self._dirty = True
            except Unreachable:
                if self.connected:
                    log.warning("lyra-core unreachable; retrying every %.0f s", RETRY_S)
                self.connected = False
                self._dirty = True
                interval = RETRY_S
            except ApiError as e:
                log.warning("lyra-core API error: %s", e)
                interval = 2.0
            self._poke.wait(interval)
            self._poke.clear()

    def task(self, fn: Callable[[], Any], done: Callable[[Any], Any] | None = None,
             fail: Callable[[Exception], Any] | None = None) -> None:
        def run():
            try:
                self.results.put((done, fn(), None, fail))
            except Exception as e:  # noqa: BLE001 - surfaced on screen
                self.results.put((done, None, e, fail))
        threading.Thread(target=run, daemon=True).start()

    # ---- state helpers ------------------------------------------------------------------
    def position_ms(self) -> float:
        p = self.player or {}
        pos = float(p.get("position_ms") or 0)
        if p.get("state") == "playing":
            pos += (time.monotonic() - self._fetched_at) * 1000.0
        dur = p.get("duration_ms") or (p.get("track") or {}).get("duration_ms")
        return min(pos, float(dur)) if dur else pos

    def volume_display(self) -> int:
        if self._volume_pending is not None:
            return self._volume_pending
        return int((self.player or {}).get("volume") or 0)

    def ip_address(self) -> str | None:
        return local_ip()

    def set_wifi_status(self, st: WifiStatus | None) -> None:
        connected = bool(st and st.state == "connected")
        self.wifi_bars = max(1, signal_bars(st.signal)) if connected else 0
        self.screens["settings"].wifi_status = st
        self._dirty = True

    def artwork_for(self, track_id: str | None) -> pygame.Surface | None:
        if not track_id:
            return None
        if track_id in self._art_cache:
            return self._art_cache[track_id]
        if track_id not in self._art_loading:
            self._art_loading.add(track_id)

            def load():
                data = self.api.artwork(track_id)
                if not data:
                    return None
                img = pygame.image.load(io.BytesIO(data))
                return pygame.transform.smoothscale(img, (120, 120))

            def done(img):
                self._art_loading.discard(track_id)
                self._art_cache[track_id] = img
                while len(self._art_cache) > 3:
                    self._art_cache.popitem(last=False)

            def fail(e):
                self._art_loading.discard(track_id)
                self._art_cache[track_id] = None
            self.task(load, done, fail)
        return None

    # ---- actions ------------------------------------------------------------------------
    def _api_call(self, fn: Callable[[], Any], update_player: bool = True) -> None:
        def done(res):
            if update_player and isinstance(res, dict) and "state" in res:
                with self._lock:
                    self.player, self._fetched_at = res, time.monotonic()
            self.poke()
        self.task(fn, done, lambda e: self.toast(self._err(e)))

    @staticmethod
    def _err(e: Exception) -> str:
        if isinstance(e, Unreachable):
            return "LYRA core is not responding"
        return str(e)

    def player_action(self, action: str) -> None:
        if action == "toggle" and self.player:
            self.player["state"] = "paused" if self.player.get("state") == "playing" else "playing"
            self._fetched_at = time.monotonic()
        self._api_call({"toggle": self.api.toggle, "next": self.api.next,
                        "previous": self.api.previous}[action])

    def play(self, **kw: Any) -> None:
        self._api_call(lambda: self.api.play(**kw))
        self.goto("now")

    def seek(self, ms: int) -> None:
        if self.player:
            self.player["position_ms"], self._fetched_at = ms, time.monotonic()
        self._api_call(lambda: self.api.seek(ms))

    def step_volume(self, delta: int) -> None:
        v = max(0, min(100, self.volume_display() + delta))
        self._volume_pending = v

        def done(res):
            if self._volume_pending == v:
                self._volume_pending = None
            if isinstance(res, dict) and "volume" in res:
                with self._lock:
                    self.player, self._fetched_at = res, time.monotonic()

        def fail(e):
            self._volume_pending = None
            self.toast(self._err(e))
        self.task(lambda: self.api.set_volume(v), done, fail)

    def toggle_shuffle(self) -> None:
        on = not bool((self.player or {}).get("shuffle"))
        if self.player:
            self.player["shuffle"] = on
        self._api_call(lambda: self.api.set_shuffle(on))

    def cycle_repeat(self) -> None:
        cur = (self.player or {}).get("repeat") or "off"
        nxt = {"off": "all", "all": "one", "one": "off"}[cur]
        if self.player:
            self.player["repeat"] = nxt
        self._api_call(lambda: self.api.set_repeat(nxt))

    def toggle_output(self) -> None:
        out = (self.audio or {}).get("output") or "analog"
        target = "analog" if out == "bluetooth" else "bluetooth"

        def done(res):
            if isinstance(res, dict):
                self.audio = res
            self.poke()

        def fail(e):
            if isinstance(e, ApiError) and e.status == 409:
                self.push_overlay(Dialog("No Bluetooth device", "Pair or connect headphones or a speaker first.",
                                         [("Cancel", None, "ghost"),
                                          ("Bluetooth settings", self.open_bt_settings, "primary")]))
            else:
                self.toast(self._err(e))
        self.task(lambda: self.api.set_output(target), done, fail)

    def open_bt_settings(self) -> None:
        self.screens["settings"].tab = "bt"
        self.goto("settings")

    def confirm(self, title: str, message: str, ok_label: str, cb: Callable[[], None], danger: bool = False) -> None:
        self.push_overlay(Dialog(title, message, [("Cancel", None, "ghost"),
                                                  (ok_label, cb, "danger" if danger else "primary")]))

    def _run_systemctl(self, args: list[str]) -> None:
        res = subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=30)
        if res.returncode != 0:
            raise RuntimeError((res.stderr or res.stdout).strip() or "systemctl failed")

    def restart_services(self) -> None:
        def work():
            self._systemctl(["--no-block", "restart", "lyra-core.service", "lyra-sync.service"])
            time.sleep(1.0)
            self._systemctl(["--no-block", "restart", "lyra-screen.service"])
        self.push_overlay(Progress("Restarting LYRA…"))
        self.task(work, None, lambda e: self._replace_progress(False, f"Restart failed: {e}"))

    def system_power(self, action: str) -> None:
        label = "Rebooting…" if action == "reboot" else "Shutting down…"
        self.push_overlay(Progress(label, "Safe to unplug once the screen stops updating" if action == "poweroff" else ""))
        self.task(lambda: self._systemctl([action]), None,
                  lambda e: self._replace_progress(False, f"{label[:-1]} failed: {e}"))

    def _replace_progress(self, ok: bool, msg: str) -> None:
        for o in reversed(self.overlays):
            if isinstance(o, Progress):
                o.finish(ok, msg)
                return
        self.toast(msg)

    def start_calibration(self) -> None:
        def done(cal: Calibration):
            self.calibration = cal
            if self.calibration_path:
                try:
                    cal.save(self.calibration_path)
                except OSError as e:
                    log.warning("could not save touch calibration: %s", e)
            self.overlays = [o for o in self.overlays if not isinstance(o, CalibrationOverlay)]
            self.toast("Touch calibrated")
        self.push_overlay(CalibrationOverlay(done))

    # ---- navigation & overlays ----------------------------------------------------------
    def goto(self, name: str) -> None:
        if self.screen.name != name:
            self.screen = self.screens[name]
            self.screen.on_show()
        self._dirty = True

    def push_overlay(self, o: Overlay) -> None:
        self.overlays.append(o)
        self._dirty = True

    def close_overlay(self, o: Overlay, then: Callable[[], None] | None = None) -> None:
        if o in self.overlays:
            self.overlays.remove(o)
        self._dirty = True
        if then:
            then()

    def toast(self, msg: str) -> None:
        self._toast = (msg, time.monotonic() + 3.5)
        self._dirty = True

    def hit(self, rect, on_tap=None, on_long=None, on_drag=None, feedback: bool = True) -> None:
        self.hits.append(Hit(pygame.Rect(rect), on_tap, on_long, on_drag, feedback))

    # ---- input ----------------------------------------------------------------------------
    def feed_raw(self, kind: str, rx: int, ry: int) -> None:
        """Called from the touch thread."""
        self.samples.put((kind, rx, ry))

    def _handle_sample(self, kind: str, rx: int, ry: int) -> None:
        self._last_input = time.monotonic()
        cal = next((o for o in self.overlays if isinstance(o, CalibrationOverlay)), None)
        if cal is not None:
            cal.raw_sample(kind, rx, ry)
            self._dirty = True
            return
        if self.asleep:
            if kind == "up":
                self.asleep = False
                self._dirty = True
                self.poke()
            return
        if self.calibration is None:
            return
        x, y = self.calibration.map(rx, ry)
        if kind == "down":
            gs = self.gestures.down(x, y)
        elif kind == "move":
            gs = self.gestures.move(x, y)
        else:
            gs = self.gestures.up()
        for g in gs:
            self.dispatch(g)

    def dispatch(self, g: Gesture) -> None:
        """Route a gesture to the hit regions of the last rendered frame."""
        self._dirty = True
        if g.kind == "down":
            self._pressed = next((h for h in reversed(self.hits) if h.rect.collidepoint(g.x, g.y)), None)
            return
        h = self._pressed
        if g.kind == "tap":
            self._pressed = None
            if h and h.rect.collidepoint(g.start_x, g.start_y):
                if h.on_tap:
                    h.on_tap()
                elif h.on_drag:          # position-aware controls (seek bar) get the tap itself
                    h.on_drag(g)
        elif g.kind == "long_press":
            if h and h.on_long:
                self._pressed = None
                h.on_long()
        elif g.kind in ("drag", "drag_end"):
            if h and h.on_drag:
                h.on_drag(g)
            if g.kind == "drag_end":
                self._pressed = None
        elif g.kind in ("swipe_left", "swipe_right"):
            self._pressed = None
            if h and h.on_drag:
                h.on_drag(Gesture("drag_end", g.x, g.y, g.dx, g.dy, g.start_x, g.start_y))
            if not self.overlays and self.connected:
                order = ["settings", "now", "library"]
                i = order.index(self.screen.name)
                i = i + 1 if g.kind == "swipe_left" else i - 1
                if 0 <= i < len(order):
                    self.goto(order[i])
        elif g.kind == "up":
            pass

    def back(self) -> None:
        if self.overlays:
            if not self.overlays[-1].modal_busy:
                self.overlays.pop()
        elif self.screen.name == "library" and self.screens["library"].back():
            pass
        else:
            self.goto("now")
        self._dirty = True

    # ---- rendering ----------------------------------------------------------------------
    def _draw_status_bar(self, s) -> None:
        f = self.fonts
        pygame.draw.rect(s, BG, (0, 0, W, STATUS_H))
        s.blit(f.render(time.strftime("%H:%M"), 13, TEXT2, True), (10, 3))
        x = W - 10
        icon_wifi(s, TEXT if self.wifi_bars else TEXT3, (x - 18, 17), self.wifi_bars)
        x -= 30
        audio = self.audio or {}
        bt = audio.get("bluetooth") or {}
        if bt.get("connected"):
            icon_bt(s, ACCENT, (x, 11), 7)
            x -= 16
        label = "Bluetooth" if audio.get("output") == "bluetooth" else "Jack"
        t = f.render(label, 12, TEXT2)
        s.blit(t, (x - t.get_width(), 4))
        p = self.player or {}
        if p.get("sleep_timer_ends_at"):
            t2 = f.render("sleep", 12, WARN)
            s.blit(t2, (x - t.get_width() - t2.get_width() - 10, 4))

    def _draw_nav(self, s) -> None:
        f = self.fonts
        pygame.draw.rect(s, (0x12, 0x12, 0x12), (0, NAV_Y, W, NAV_H))
        pygame.draw.line(s, LINE, (0, NAV_Y), (W, NAV_Y))
        items = [("settings", "Settings", icon_gear), ("now", "Playing", icon_note), ("library", "Library", icon_list)]
        tw = W // 3
        for i, (name, label, icon) in enumerate(items):
            r = pygame.Rect(i * tw, NAV_Y, tw, NAV_H)
            active = self.screen.name == name
            col = ACCENT if active else TEXT2
            icon(s, col, (r.centerx - 30, r.centery), 11)
            t = f.render(label, 14, col, active)
            s.blit(t, t.get_rect(midleft=(r.centerx - 14, r.centery)))

            def go(n=name):
                if n == "library" and self.screen.name == "library":
                    lib = self.screens["library"]
                    while lib.back():
                        pass
                self.goto(n)
            self.hit(r, on_tap=go)

    def _draw_splash(self, s) -> None:
        f = self.fonts
        s.fill(BG)
        t = f.render("LYRA", 44, TEXT, True)
        s.blit(t, t.get_rect(center=(W // 2, H // 2 - 40)))
        spinner(s, ACCENT, (W // 2 - 70, H // 2 + 22), 10, time.monotonic())
        t2 = f.render("Connecting…", 18, TEXT2)
        s.blit(t2, t2.get_rect(midleft=(W // 2 - 50, H // 2 + 22)))
        msg = "Starting music services" if not self.ever_connected else "LYRA core restarting - retrying every 5 s"
        t3 = f.render(msg, 13, TEXT3)
        s.blit(t3, t3.get_rect(center=(W // 2, H // 2 + 60)))

    def render(self) -> pygame.Surface:
        s = self.canvas
        self.hits = []
        if not self.connected:
            self._draw_splash(s)
            cal = [o for o in self.overlays if isinstance(o, CalibrationOverlay)]
            if cal:
                cal[-1].draw(self, s)
            return s
        s.fill(BG)
        self.screen.draw(s)
        self._draw_status_bar(s)
        self._draw_nav(s)
        if self._pressed and self._pressed.feedback and self.gestures._down and not self.overlays:
            hl = pygame.Surface(self._pressed.rect.size, pygame.SRCALPHA)
            hl.fill((255, 255, 255, 28))
            s.blit(hl, self._pressed.rect)
        if self.overlays:
            self.hits = []
            top = self.overlays[-1]
            if not isinstance(top, (Keyboard, LetterPicker, CalibrationOverlay)):
                shade = pygame.Surface((W, H), pygame.SRCALPHA)
                shade.fill(SHADE)
                s.blit(shade, (0, 0))
            top.draw(self, s)
        if self._toast:
            msg, until = self._toast
            if time.monotonic() > until:
                self._toast = None
            else:
                t = self.fonts.render(self.fonts.fit(msg, 14, W - 60), 14, TEXT)
                r = t.get_rect(center=(W // 2, NAV_Y - 22)).inflate(24, 14)
                pygame.draw.rect(s, SURFACE2, r, border_radius=14)
                s.blit(t, t.get_rect(center=r.center))
        return s

    def present(self, force: bool = False) -> None:
        if self.asleep:
            self.canvas.fill((0, 0, 0))
            self.hits = []
        else:
            self.render()
        self.fb_surface.blit(self.canvas, (0, 0))
        self.writer.push(self.fb_surface, force=force)

    def _animating(self) -> bool:
        if not self.connected or (self.overlays and self.overlays[-1].animating()):
            return True
        return False

    # ---- main loop ----------------------------------------------------------------------
    def run(self) -> None:
        self.start_poller()
        if self.calibration is None and not any(isinstance(o, CalibrationOverlay) for o in self.overlays):
            self.start_calibration()
        last_frame = 0.0
        last_tick = 0.0
        last_wifi = -1e9
        last_full = time.monotonic()
        self.present(force=True)
        while not self._stop.is_set():
            try:
                kind, rx, ry = self.samples.get(timeout=0.03)
                self._handle_sample(kind, rx, ry)
                while True:                               # drain quickly while the finger moves
                    try:
                        kind, rx, ry = self.samples.get_nowait()
                    except queue.Empty:
                        break
                    self._handle_sample(kind, rx, ry)
            except queue.Empty:
                pass
            self.process_results()
            for g in self.gestures.poll():
                self.dispatch(g)
            now = time.monotonic()
            if now - last_wifi >= 30 and not self.asleep:      # status-bar Wi-Fi icon
                last_wifi = now
                self.task(self.wifi.status, self.set_wifi_status, lambda e: None)
            if (self.idle_timeout_s and not self.asleep and not self.overlays
                    and now - self._last_input > self.idle_timeout_s):
                self.asleep, self._dirty = True, True
            if now - last_tick >= INTERP_S:
                last_tick = now
                if not self.asleep and ((self.player or {}).get("state") == "playing" or self._toast
                                        or self._animating() or self.screen.name == "settings"):
                    self._dirty = True
            force = now - last_full >= FULL_REPAINT_S and not self.asleep
            if (self._dirty or force) and now - last_frame >= 0.05:
                self._dirty = False
                last_frame = now
                if force:
                    last_full = now
                try:
                    self.present(force=force)
                except Exception:  # noqa: BLE001 - one bad frame must not kill the UI
                    log.exception("render failed")

    def process_results(self) -> None:
        while True:
            try:
                done, res, err, fail = self.results.get_nowait()
            except queue.Empty:
                return
            self._dirty = True
            try:
                if err is not None:
                    if fail:
                        fail(err)
                    else:
                        log.warning("background task failed: %s", err)
                        self.toast(self._err(err))
                elif done:
                    done(res)
            except Exception:  # noqa: BLE001
                log.exception("task callback failed")

    def stop(self) -> None:
        self._stop.set()
        self._poke.set()
