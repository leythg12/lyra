"""Touchscreen v0.4 additions: boot/update/shutdown splashes, idle clock, night mode, the hidden
section gesture, and the Display / System settings pages. Imported lazily by ``ui.py``.

* Boot (docs/SCREEN.md "Boot"): the early ``lyra-splash.service`` writes the pre-rendered logo to
  the panel; lyra-screen then shows the same logo plus a loading animation and a status line
  ("Starting…", "Connecting to Wi-Fi…", "Hotspot ready") until lyra-core answers, and cross-fades
  to Now Playing. If lyra-core is not healthy within 2 minutes the splash becomes an error screen
  with the reason and how to reach the device (IP / hotspot) - never a frozen logo.
* Idle clock after ``display.idle_timeout_s`` without touch; the first tap only wakes. Night mode
  (schedule or manual) dims everything with a warm low-contrast filter and turns the clock screen
  black after ``night_off_delay_s``. Never while a video plays, during an update, or while the
  hotspot QR code is shown.
"""
from __future__ import annotations

import json
import math
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import pygame

from . import ui
from .ui import (ACCENT, BG, DANGER, H, HEADER_H, LINE, NAV_Y, STATUS_H, SURFACE2, TEXT, TEXT2, TEXT3, W,
                 WARN, ActionSheet, Dialog, Keyboard, ListView, Overlay, Page, Progress, Row, _button, icon)

BOOT_FAIL_S = 120.0
NET_PUBLIC_STATUS = Path("/run/lyra-net/status.json")
UPDATE_STATUS = Path("/run/lyra-update/status.json")
UPDATE_ACTIVE = {"checking", "downloading", "verifying", "installing", "restarting", "health_check",
                 "rolling_back"}
UPDATE_BLOCKING = UPDATE_ACTIVE - {"checking", "downloading", "verifying"}
TIMEZONES = ["Asia/Riyadh", "Asia/Dubai", "Asia/Kuwait", "Asia/Qatar", "Africa/Cairo", "Europe/Istanbul",
             "Europe/London", "Europe/Paris", "Europe/Berlin", "America/New_York", "America/Los_Angeles",
             "Asia/Kolkata", "Asia/Singapore", "Asia/Tokyo", "Australia/Sydney", "UTC"]


def read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


# ---- logo & splashes -----------------------------------------------------------------------------
def draw_logo(s: pygame.Surface, fonts, center: tuple[int, int], size: int = 46, color=TEXT) -> None:
    """LYRA wordmark with a small Lucide disc mark (the same artwork the early splash shows)."""
    t = fonts.render("LYRA", size, color, True)
    total = t.get_width() + size + 10
    x0 = center[0] - total // 2
    icon(s, "disc", ACCENT, (x0 + size // 2, center[1]), size)
    s.blit(t, t.get_rect(midleft=(x0 + size + 10, center[1])))


def loader(s, center, t: float, color=ACCENT, r: int = 12) -> None:
    """Icon-based loading animation: three dots pulsing (no emoji, no text spinner glyphs)."""
    for i in range(3):
        phase = (t * 2.2 - i * 0.25) % 1.0
        k = 0.35 + 0.65 * (0.5 + 0.5 * math.sin(phase * 2 * math.pi))
        c = tuple(int(BG[j] + (color[j] - BG[j]) * k) for j in range(3))
        pygame.draw.circle(s, c, (center[0] + (i - 1) * (r * 2), center[1]), max(3, r // 2))


def boot_status_line(net: dict | None, elapsed: float) -> tuple[str, str | None]:
    """(status text, optional second line) from lyra-net's public status file."""
    if not net:
        return ("Starting…" if elapsed < 20 else "Starting music services…"), None
    hs = net.get("hotspot") or {}
    if net.get("radio_problem"):
        return "Starting…", net["radio_problem"]
    if hs.get("active"):
        return f"Hotspot ready  ·  {hs.get('ssid')}", f"Password {hs.get('password')}  ·  {hs.get('url')}"
    if net.get("state") == "client":
        return f"Connected to {net.get('ssid')}", None
    return "Connecting to Wi-Fi…", None


def draw_boot(app, s: pygame.Surface) -> None:
    f = app.fonts
    s.fill((0, 0, 0))
    elapsed = time.monotonic() - app.boot_started
    net = read_json(app.net_public_status)
    if not app.ever_connected and elapsed > BOOT_FAIL_S:
        draw_boot_error(app, s, net, elapsed)
        return
    draw_logo(s, f, (W // 2, H // 2 - 34))
    if app.ever_connected:
        line, sub = "LYRA core restarting…", None
    else:
        line, sub = boot_status_line(net, elapsed)
    loader(s, (W // 2, H // 2 + 22), time.monotonic())
    t = f.render(f.fit(line, 16, W - 40), 16, TEXT2)
    s.blit(t, t.get_rect(center=(W // 2, H // 2 + 56)))
    if sub:
        t2 = f.render(f.fit(sub, 13, W - 40), 13, TEXT3)
        s.blit(t2, t2.get_rect(center=(W // 2, H // 2 + 80)))


def draw_boot_error(app, s, net: dict | None, elapsed: float) -> None:
    f = app.fonts
    icon(s, "alert-triangle", WARN, (W // 2, 54), 40)
    t = f.render("LYRA did not start", 20, TEXT, True)
    s.blit(t, t.get_rect(center=(W // 2, 100)))
    reason = getattr(app, "last_core_error", None) or "The music service (lyra-core) is not answering."
    y = 128
    for line in f.wrap(reason, 14, W - 60, 2):
        s.blit(f.render(line, 14, TEXT2), f.render(line, 14, TEXT2).get_rect(center=(W // 2, y)))
        y += 20
    info = []
    if net:
        hs = net.get("hotspot") or {}
        if hs.get("active"):
            info += [f"Hotspot {hs.get('ssid')}  ·  password {hs.get('password')}", f"Then open {hs.get('url')}"]
        elif net.get("ip"):
            info.append(f"Device address: http://{net['ip']}/  (or http://lyra.local/)")
        if net.get("radio_problem"):
            info.append(net["radio_problem"])
    info += ["Console: log in on HDMI and run  lyra status  /  lyra logs core",
             "The screen keeps retrying - it switches to LYRA as soon as it starts."]
    y += 10
    for line in info:
        tt = f.render(f.fit(line, 13, W - 30), 13, TEXT3)
        s.blit(tt, tt.get_rect(center=(W // 2, y)))
        y += 20


def draw_update(app, s, st: dict) -> None:
    f = app.fonts
    s.fill((0, 0, 0))
    draw_logo(s, f, (W // 2, 70), 38)
    phase = st.get("phase", "installing")
    label = {"downloading": "Downloading update…", "verifying": "Checking the update…",
             "installing": "Updating…", "restarting": "Restarting LYRA…", "health_check": "Almost done…",
             "rolling_back": "Update failed - restoring the previous version…"}.get(phase, "Updating…")
    target = st.get("target")
    t = f.render(label + (f"  {target}" if target and phase != "rolling_back" else ""), 18, TEXT, True)
    s.blit(t, t.get_rect(center=(W // 2, 140)))
    pct = max(0, min(100, int(st.get("progress") or 0)))
    bar = pygame.Rect(60, 176, W - 120, 8)
    pygame.draw.rect(s, LINE, bar, border_radius=4)
    pygame.draw.rect(s, ACCENT, (bar.left, bar.top, bar.width * pct // 100, bar.height), border_radius=4)
    s.blit(f.render(f"{pct}%", 13, TEXT3), f.render(f"{pct}%", 13, TEXT3).get_rect(center=(W // 2, 200)))
    warn = f.render("Do not unplug LYRA", 15, WARN, True)
    s.blit(warn, warn.get_rect(center=(W // 2, 246)))
    if st.get("message"):
        m = f.render(f.fit(str(st["message"]), 12, W - 40), 12, TEXT3)
        s.blit(m, m.get_rect(center=(W // 2, 276)))


def draw_shutdown(app, s, reboot: bool) -> None:
    s.fill((0, 0, 0))
    draw_logo(s, app.fonts, (W // 2, H // 2 - 24))
    t = app.fonts.render("Restarting…" if reboot else "Shutting down…", 16, TEXT2)
    s.blit(t, t.get_rect(center=(W // 2, H // 2 + 30)))


def render_static_splash(fonts, size=(W, H)) -> pygame.Surface:
    """The image written by the early boot unit (lyra-splash.service), pre-rendered at install."""
    s = pygame.Surface(size)
    s.fill((0, 0, 0))
    draw_logo(s, fonts, (size[0] // 2, size[1] // 2 - 34))
    return s


# ---- night mode / idle clock -------------------------------------------------------------------
def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def night_active(cfg: dict, now: datetime | None = None) -> bool:
    now = now or datetime.now()
    until = cfg.get("night_now_until")
    if until:
        try:
            if now < datetime.fromisoformat(until):
                return True
        except ValueError:
            pass
    if not cfg.get("night_enabled"):
        return False
    try:
        start, end = _minutes(cfg.get("night_start", "22:00")), _minutes(cfg.get("night_end", "07:00"))
    except (ValueError, AttributeError):
        return False
    cur = now.hour * 60 + now.minute
    return (start <= cur < end) if start < end else (cur >= start or cur < end)


def night_now_until(cfg: dict, now: datetime | None = None) -> str:
    """Manual "Night mode now" lasts until the end of the night window (or 8 h)."""
    now = now or datetime.now()
    try:
        h, m = (int(x) for x in cfg.get("night_end", "07:00").split(":"))
        end = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if end <= now:
            end += timedelta(days=1)
    except ValueError:
        end = now + timedelta(hours=8)
    return end.isoformat(timespec="minutes")


def apply_night(surface: pygame.Surface) -> None:
    """Warm, dim, low-contrast look (white becomes a dim amber)."""
    tint = pygame.Surface(surface.get_size())
    tint.fill((150, 100, 62))
    surface.blit(tint, (0, 0), special_flags=pygame.BLEND_MULT)


class ClockOverlay(Overlay):
    """Idle clock. Taps anywhere except the play/pause button just close it (first tap only wakes)."""

    def __init__(self, app):
        self.app = app
        self.shown_at = time.monotonic()

    def animating(self) -> bool:
        return True

    def draw(self, app, s):
        f = app.fonts
        s.fill((0, 0, 0))
        ui_hits = app.hits
        ui_hits.insert(0, ui.Hit(pygame.Rect(0, 0, W, H), on_tap=lambda: app.close_overlay(self), feedback=False))
        synced = app.time_synced()
        now = datetime.now()
        fmt = "%H:%M" if app.display_cfg.get("clock_24h", True) else "%I:%M"
        tt = now.strftime(fmt).lstrip("0") if not app.display_cfg.get("clock_24h", True) else now.strftime(fmt)
        col = TEXT if synced else TEXT3
        big = pygame.font.Font(f._paths[True] or f._paths[False], 120) if (f._paths[True] or f._paths[False]) \
            else f.font(96, True)
        t = big.render(tt, True, col)
        s.blit(t, t.get_rect(center=(W // 2, 120)))
        date = now.strftime("%A %d %B") if synced else "Time not set - connect to the internet once"
        d = f.render(date, 18, TEXT2 if synced else TEXT3)
        s.blit(d, d.get_rect(center=(W // 2, 200)))
        p = app.player or {}
        track = p.get("track")
        if track and p.get("state") in ("playing", "paused"):
            line = f.fit(f"{track.get('title', '')}  ·  {track.get('artist', '')}", 15, W - 120)
            lt = f.render(line, 15, TEXT2)
            s.blit(lt, lt.get_rect(midleft=(70, 260)))
            r = pygame.Rect(14, 238, 44, 44)
            pygame.draw.circle(s, SURFACE2, r.center, 22)
            icon(s, "pause" if p.get("state") == "playing" else "play", TEXT, r.center, 20)
            app.hit(r, on_tap=lambda: app.player_action("toggle"))


class TapCounter:
    """Counts quick consecutive taps (hidden section: 5 taps on Settings within 3 s)."""

    def __init__(self, needed: int = 5, window_s: float = 3.0, clock: Callable[[], float] = time.monotonic):
        self.needed, self.window, self.clock = needed, window_s, clock
        self.taps: list[float] = []

    def tap(self) -> bool:
        now = self.clock()
        self.taps = [t for t in self.taps if now - t <= self.window] + [now]
        if len(self.taps) >= self.needed:
            self.taps = []
            return True
        return False


# ---- settings pages --------------------------------------------------------------------------------
def _fmt_timeout(s: int) -> str:
    return "Never" if not s else (f"{s // 60} min" if s % 60 == 0 else f"{s} s")


class DisplayTab:
    TIMEOUTS = [30, 60, 120, 300, 600, 1800, 0]

    def __init__(self, settings):
        self.st = settings
        self.app = settings.app
        self.list = ListView(self.app, None)
        self.list.on_tap = self.tap

    def rows(self) -> list[Row]:
        c = self.app.display_cfg
        night_now = night_active(c) and bool(c.get("night_now_until"))
        rows = [Row("Idle clock", "Clock screen when the screen is not touched", _fmt_timeout(c.get("idle_timeout_s", 120)),
                    data="idle"),
                Row("Clock style", "24-hour" if c.get("clock_24h", True) else "12-hour",
                    "24 h" if c.get("clock_24h", True) else "12 h", data="clock"),
                Row("Night mode schedule", f"{c.get('night_start')}-{c.get('night_end')}" if c.get("night_enabled")
                    else "Off", "On" if c.get("night_enabled") else "Off", data="night"),
                Row("Night starts", "Tap to change by 30 min", c.get("night_start", "22:00"), data="start"),
                Row("Night ends", "Tap to change by 30 min", c.get("night_end", "07:00"), data="end"),
                Row("Night mode now", "Until the end of the night window", "On" if night_now else "Off", data="now"),
                Row("Timezone", self.app.system_cfg.get("timezone", "…"), "", data="tz")]
        if c.get("backlight_control"):
            rows.insert(0, Row("Brightness", "Panel backlight", f"{c.get('brightness', 100)}%", data="brightness"))
        else:
            rows.append(Row("Brightness", "This panel's backlight is always on - LYRA dims with colours",
                            "fixed", data=None))
        return rows

    def patch(self, **kw) -> None:
        self.app.task(lambda: self.app.api.request("PATCH", "/api/display", body=kw), self.app.set_display,
                      lambda e: self.app.toast(str(e)))

    def tap(self, row: Row) -> None:
        c = self.app.display_cfg
        k = row.data
        if k == "idle":
            cur = c.get("idle_timeout_s", 120)
            i = self.TIMEOUTS.index(cur) if cur in self.TIMEOUTS else 2
            self.patch(idle_timeout_s=self.TIMEOUTS[(i + 1) % len(self.TIMEOUTS)])
        elif k == "clock":
            self.patch(clock_24h=not c.get("clock_24h", True))
        elif k == "night":
            self.patch(night_enabled=not c.get("night_enabled", True))
        elif k in ("start", "end"):
            key = f"night_{k}"
            m = (_minutes(c.get(key, "22:00" if k == "start" else "07:00")) + 30) % (24 * 60)
            self.patch(**{key: f"{m // 60:02d}:{m % 60:02d}"})
        elif k == "now":
            on = night_active(c) and bool(c.get("night_now_until"))
            self.patch(night_now_until=None if on else night_now_until(c))
        elif k == "brightness":
            b = c.get("brightness", 100)
            self.patch(brightness=100 if b <= 25 else b - 25)
        elif k == "tz":
            self.app.push_overlay(TimezonePage(self.app))

    def draw(self, s, body: pygame.Rect) -> None:
        self.list.set_rows(self.rows())
        self.list.draw(s, body)


class TimezonePage(Page):
    title = "Timezone"

    def __init__(self, app):
        self.app = app
        self.list = ListView(app, None)
        self.list.on_tap = self.pick
        cur = app.system_cfg.get("timezone")
        self.list.set_rows([Row(z, "", "current" if z == cur else "", data=z, accent=z == cur) for z in TIMEZONES]
                           + [Row("Other…", "Type a zone like Europe/Madrid", kind="action", icon="keyboard", data="")])

    def pick(self, row: Row) -> None:
        if not row.data:
            self.app.push_overlay(Keyboard("Timezone (Region/City)", self.set_tz, max_len=40, ok_label="Set"))
            return
        self.set_tz(row.data)

    def set_tz(self, tz: str) -> None:
        tz = tz.strip()
        prog = Progress(f"Setting timezone {tz}")
        self.app.push_overlay(prog)

        def done(st):
            self.app.system_cfg = st
            prog.finish(True, f"Timezone {st.get('timezone')}")
            self.app.close_overlay(self)
        self.app.task(lambda: self.app.api.post("/api/system/timezone", {"timezone": tz}), done,
                      lambda e: prog.finish(False, str(e)))

    def body(self, app, s, rect):
        self.list.draw(s, rect)


class UpdatePage(Page):
    title = "Software update"

    def __init__(self, app):
        self.app = app
        self.st: dict | None = None
        self.busy = False
        self.reload()

    def animating(self) -> bool:
        return True

    def reload(self) -> None:
        self.app.task(lambda: self.app.api.get("/api/update"), lambda r: setattr(self, "st", r),
                      lambda e: setattr(self, "st", {"error": str(e)}))

    def _call(self, path: str, body: dict, label: str) -> None:
        prog = Progress(label)
        self.app.push_overlay(prog)

        def done(r):
            prog.finish(True, (r or {}).get("message") or "Done")
            self.reload()
        self.app.task(lambda: self.app.api.post(path, body, timeout=120), done,
                      lambda e: prog.finish(False, str(e)))

    def body(self, app, s, rect):
        f = app.fonts
        st = self.st or {}
        if not self.st:
            ui.spinner(s, ACCENT, (W // 2, rect.top + 60), 12, time.monotonic())
            return
        if st.get("error"):
            for i, line in enumerate(f.wrap("Updates unavailable: " + st["error"], 14, W - 40, 3)):
                s.blit(f.render(line, 14, TEXT2), (20, rect.top + 20 + i * 20))
            return
        y = rect.top + 8
        cur = st.get("current") or st.get("current_version") or "?"
        s.blit(f.render(f"LYRA {cur}", 18, TEXT, True), (14, y))
        avail = (st.get("available") or {}) if isinstance(st.get("available"), dict) else {}
        sub = f"Update available: {avail.get('version')}" if avail.get("version") else "Up to date"
        if st.get("last_check_at"):
            sub += f"  ·  checked {str(st['last_check_at'])[11:16]}"
        s.blit(f.render(f.fit(sub, 13, W - 30), 13, ACCENT if avail.get("version") else TEXT2), (14, y + 26))
        cfg = st.get("config") or {}
        y += 54
        for i, ch in enumerate(("stable", "beta")):
            r = pygame.Rect(14 + i * 108, y, 104, 40)
            on = cfg.get("channel", "stable") == ch
            pygame.draw.rect(s, ACCENT if on else SURFACE2, r, border_radius=20)
            t = f.render(ch.capitalize(), 14, BG if on else TEXT, True)
            s.blit(t, t.get_rect(center=r.center))
            app.hit(r.inflate(0, 4), on_tap=lambda c=ch: self._call("/api/update/config", {"channel": c},
                                                                      f"Channel {c}"))
        auto = bool(cfg.get("auto"))
        ar = pygame.Rect(W - 190, y, 176, 40)
        pygame.draw.rect(s, ACCENT if auto else SURFACE2, ar, border_radius=20)
        t = f.render("Automatic: " + ("on" if auto else "off"), 14, BG if auto else TEXT, True)
        s.blit(t, t.get_rect(center=ar.center))
        app.hit(ar.inflate(0, 4), on_tap=lambda: self._call("/api/update/config", {"auto": not auto},
                                                            "Automatic updates"))
        y += 50
        lr = st.get("last_result")
        if lr:
            msg = (f"Last update {lr.get('version', '')}: " + ("installed" if lr.get("ok") else
                   f"rolled back - {lr.get('reason', 'failed')}"))
            s.blit(f.render(f.fit(msg, 13, W - 30), 13, TEXT2 if lr.get("ok") else WARN), (14, y))
        if avail.get("changelog"):
            s.blit(f.render(f.fit(str(avail["changelog"]).splitlines()[0], 13, W - 30), 13, TEXT3), (14, y + 18))
        bw = (W - 40) // 3
        by = rect.bottom - 54
        _button(app, s, pygame.Rect(10, by, bw, 44), "Check", lambda: self._call("/api/update/check", {}, "Checking"),
                "secondary", 14)
        _button(app, s, pygame.Rect(20 + bw, by, bw, 44), "Update now",
                lambda: app.confirm("Install the update now?", "Music stops for about a minute while LYRA restarts.",
                                    "Update", lambda: self._call("/api/update/install", {"now": True}, "Installing")),
                "primary", 14, enabled=bool(avail.get("version")))
        prev = st.get("previous") or st.get("previous_version")
        _button(app, s, pygame.Rect(30 + 2 * bw, by, bw, 44), f"Roll back{' ' + prev if prev else ''}",
                lambda: app.confirm(f"Roll back to {prev}?", "LYRA restarts with the previous version.", "Roll back",
                                    lambda: self._call("/api/update/rollback", {}, "Rolling back"), danger=True),
                "secondary", 13, enabled=bool(prev))


class SshPage(Page):
    title = "Remote access (SSH)"

    def __init__(self, app):
        self.app = app

    def _set(self, **kw) -> None:
        cur = (self.app.system_cfg.get("ssh") or {})
        body = {"enabled": kw.get("enabled", cur.get("enabled", False))}
        if "password_auth" in kw:
            body["password_auth"] = kw["password_auth"]
        prog = Progress("Updating remote access")
        self.app.push_overlay(prog)

        def done(st):
            self.app.system_cfg = st
            ssh = st.get("ssh") or {}
            prog.finish(True, f"SSH {'on' if ssh.get('active') else 'off'}" +
                        (f" - ssh <user>@{ssh.get('ip')}" if ssh.get("active") and ssh.get("ip") else ""))
        self.app.task(lambda: self.app.api.post("/api/system/ssh", body, timeout=60), done,
                      lambda e: prog.finish(False, str(e)))

    def body(self, app, s, rect):
        f = app.fonts
        ssh = app.system_cfg.get("ssh") or {}
        y = rect.top + 10
        rows = [("SSH", "on" if ssh.get("enabled") else "off", lambda: self._set(enabled=not ssh.get("enabled"))),
                ("Password login", "on" if ssh.get("password_auth") else "off (keys only)",
                 lambda: self._set(password_auth=not ssh.get("password_auth")))]
        for label, value, cb in rows:
            r = pygame.Rect(0, y, W, 48)
            s.blit(f.render(label, 16, TEXT, True), (14, y + 14))
            v = f.render(value, 14, ACCENT if value.startswith("on") else TEXT2)
            s.blit(v, v.get_rect(midright=(W - 16, r.centery)))
            pygame.draw.line(s, LINE, (12, r.bottom - 1), (W - 12, r.bottom - 1))
            app.hit(r, on_tap=cb)
            y += 48
        info = [f"Address: {ssh.get('ip') or '-'}   Keys: {ssh.get('keys', 0)}",
                "Add your public key at http://lyra.local (Device > Remote access).",
                "Password login also needs a password set for the admin user."]
        for i, line in enumerate(info):
            s.blit(f.render(f.fit(line, 13, W - 28), 13, TEXT3), (14, y + 12 + i * 20))


class SystemTab:
    def __init__(self, settings):
        self.st = settings
        self.app = settings.app
        self.list = ListView(self.app, None)
        self.list.on_tap = self.tap

    def rows(self) -> list[Row]:
        app = self.app
        st = app.status or {}
        dev = st.get("device") or {}
        sysc = app.system_cfg or {}
        upd = app.update_cfg or {}
        avail = (upd.get("available") or {}).get("version") if isinstance(upd.get("available"), dict) else None
        ssh = sysc.get("ssh") or {}
        temp = (st.get("system") or {}).get("cpu_temp_c")
        free = (st.get("storage") or {}).get("free_bytes")
        ip = (app.network or {}).get("ip") or app.ip_address() or "offline"
        return [
            Row(f"{dev.get('name') or 'LYRA'}  ·  {dev.get('short_id') or ''}",
                f"IP {ip}" + (f"  ·  {temp:.0f} °C" if isinstance(temp, (int, float)) else "") +
                (f"  ·  {free / 1e9:.1f} GB free" if isinstance(free, (int, float)) else ""), data=None),
            Row("Software update", f"Version {sysc.get('version') or dev.get('version') or '?'}"
                + (f"  ·  {avail} available" if avail else ""), "", data="update", icon="refresh-cw", accent=bool(avail)),
            Row("Remote access (SSH)", "On" if ssh.get("active") else "Off", "", data="ssh", icon="link"),
            Row("Verbose boot", "Show the full boot log on the next boot (for debugging)",
                "On" if sysc.get("verbose_boot") else "Off", data="verbose", icon="info"),
            Row("Restart LYRA", "Restart the music services", data="restart", icon="rotate-ccw"),
            Row("Calibrate touch", "Tap four crosses", data="calibrate", icon="crosshair"),
            Row("Reboot", "", data="reboot", icon="refresh-cw"),
            Row("Shut down", "Wait for the green LED to stop before unplugging", data="poweroff", icon="power"),
        ]

    def tap(self, row: Row) -> None:
        app = self.app
        k = row.data
        if k == "update":
            app.push_overlay(UpdatePage(app))
        elif k == "ssh":
            app.push_overlay(SshPage(app))
        elif k == "verbose":
            on = not (app.system_cfg or {}).get("verbose_boot")

            def go():
                app.task(lambda: app.api.post("/api/system/verbose-boot", {"enabled": on}, timeout=60),
                         lambda st: (setattr(app, "system_cfg", st), app.toast("Applies on the next boot")),
                         lambda e: app.toast(str(e)))
            go()
        elif k == "restart":
            app.confirm("Restart LYRA services?", "Playback stops for a few seconds.", "Restart", app.restart_services)
        elif k == "calibrate":
            app.start_calibration()
        elif k == "reboot":
            app.confirm("Reboot LYRA?", "Music resumes after the restart.", "Reboot", lambda: app.system_power("reboot"))
        elif k == "poweroff":
            app.confirm("Shut down LYRA?", "Wait for the green LED to stop before unplugging the battery.",
                        "Shut down", lambda: app.system_power("poweroff"), danger=True)

    def draw(self, s, body: pygame.Rect) -> None:
        self.list.set_rows(self.rows())
        self.list.draw(s, body)


def country_keyboard(app, on_done: Callable[[str], None]) -> Keyboard:
    return Keyboard("Wi-Fi country (2 letters, e.g. SA, FR, US)", lambda v: on_done(v.strip().upper()),
                    max_len=2, ok_label="Set")
