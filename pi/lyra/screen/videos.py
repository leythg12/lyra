"""Touchscreen: hidden Videos page (5 taps on the Settings tab within 3 s; wired in ui.py).

* ``open_videos(app)`` pushes the Videos page (thumbnail list: title, duration, processing state).
  With a video PIN set, the on-screen keyboard asks for it first; the token lives in memory only.
* Tapping a ready video calls ``POST /api/videos/<id>/play`` and sets ``app.video_active = True``:
  lyra-screen stops presenting, lyra-video owns the panel, and ui.py forwards taps through
  :func:`forward_tap` (``POST /api/videos/player/tap``).
* :func:`poll` (called by ui.py once per second) watches ``GET /api/videos/player``; when the
  video ends or is stopped (state idle/ended/error) the UI comes back with a full repaint and, if
  music was playing before, asks "Resume music?". It also notices a video started from the web
  UI if ui.py calls it while ``video_active`` is false (it then checks every 3 s).
* Leaving the page returns to the previous screen; nothing is recorded anywhere (no history, no
  recently-used). Memory: thumbnails are scaled to 80x54 and at most 24 are cached.
"""
from __future__ import annotations

import io
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from typing import Any, Callable, Optional

import pygame

from .api_client import ApiError, Unreachable
from .ui import (ACCENT, BG, DANGER, HEADER_H, LINE, SURFACE2, TEXT, TEXT2, TEXT3, W, Dialog, Keyboard,
                 ListView, Page, Row, fmt_time, icon, spinner)

log = logging.getLogger("lyra.screen.videos")

TOKEN_HEADER = "X-Lyra-Videos-Token"
ROW_H = 64
THUMB_W, THUMB_H = 80, 54
THUMB_CACHE = 24
POLL_ACTIVE_S = 1.0
POLL_IDLE_S = 3.0
END_STATES = ("idle", "ended", "error")


class _State:
    """Per-App video state (attribute ``app._video_ui_state``)."""

    def __init__(self) -> None:
        self.token: Optional[str] = None
        self.thumbs: OrderedDict[str, Optional[pygame.Surface]] = OrderedDict()
        self.loading: set[str] = set()
        self.last_poll = 0.0
        self.polling = False
        self.page: Optional["VideosPage"] = None
        self.started_here = False


def state(app: Any) -> _State:
    st = getattr(app, "_video_ui_state", None)
    if st is None:
        st = _State()
        app._video_ui_state = st
    return st


# ---- HTTP (lyra-core local API, loopback; LocalApi has no custom-header support) ---------------
def request(app: Any, method: str, path: str, body: Optional[dict] = None, raw: bool = False,
            timeout: float = 5.0) -> Any:
    api = app.api
    headers = {"Accept": "application/json", "User-Agent": "lyra-screen"}
    tok = state(app).token
    if tok:
        headers[TOKEN_HEADER] = tok
        if method == "GET":
            path += ("&" if "?" in path else "?") + "t=" + urllib.parse.quote(tok, safe="")
    data = None
    if method != "GET":
        headers["X-Lyra-Local"] = "1"
        headers["Content-Type"] = "application/json"
        data = json.dumps(body or {}).encode("utf-8")
    req = urllib.request.Request(api.base + path, data=data, method=method, headers=headers)
    opener = getattr(api, "_opener", None) or urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            payload = r.read()
            return payload if raw else (json.loads(payload) if payload else {})
    except urllib.error.HTTPError as e:
        code, msg = "http_error", f"HTTP {e.code}"
        try:
            err = json.loads(e.read() or b"{}").get("error") or {}
            code, msg = err.get("code", code), err.get("message", msg)
        except (ValueError, AttributeError, OSError):
            pass
        raise ApiError(e.code, code, msg) from None
    except (urllib.error.URLError, OSError) as e:
        raise Unreachable(str(e)) from None


def _err_text(e: Exception) -> str:
    return "LYRA core is not responding" if isinstance(e, Unreachable) else str(e)


# ---- page ------------------------------------------------------------------------------------
def _subtitle(v: dict) -> tuple[str, str]:
    st = v.get("state")
    if st == "ready":
        return fmt_time(v.get("duration_ms")), ""
    if st == "processing":
        p = v.get("progress")
        return "Preparing for this screen" + (f" · {p}%" if isinstance(p, int) and p > 0 else ""), ""
    if st == "downloading":
        return "Waiting for download", ""
    return "Cannot be played", (v.get("error") or "")[:80]


class VideoList(ListView):
    def __init__(self, page: "VideosPage"):
        self.page = page
        super().__init__(page.app, None, row_h=ROW_H, empty="No videos yet")

    def _draw_row(self, s, rr: pygame.Rect, r: Row) -> None:
        app, f, v = self.app, self.app.fonts, r.data
        pygame.draw.line(s, LINE, (rr.left + 12, rr.bottom - 1), (rr.right - 12, rr.bottom - 1))
        th = pygame.Rect(rr.left + 10, rr.top + (ROW_H - THUMB_H) // 2, THUMB_W, THUMB_H)
        img = thumb_for(app, v) if v.get("has_thumb") else None
        if img is not None:
            s.blit(img, img.get_rect(center=th.center))
        else:
            pygame.draw.rect(s, SURFACE2, th, border_radius=6)
            icon(s, "film", TEXT3, th.center, 22)
        x = th.right + 12
        if v.get("state") == "processing":
            spinner(s, ACCENT, (rr.right - 26, rr.centery), 9, time.monotonic())
        elif v.get("state") == "ready":
            pygame.draw.circle(s, ACCENT, (rr.right - 28, rr.centery), 16)
            icon(s, "play", BG, (rr.right - 26, rr.centery), 18)
        elif v.get("state") == "failed":
            icon(s, "alert-triangle", DANGER, (rr.right - 26, rr.centery), 20)
        max_w = rr.right - 56 - x
        sub, err = _subtitle(v)
        t1 = f.render(f.fit(v.get("title") or "Video", 16, max_w, True), 16, TEXT, True)
        s.blit(t1, (x, rr.top + 10))
        s.blit(f.render(f.fit(err or sub, 13, max_w), 13, DANGER if err else TEXT2), (x, rr.top + 34))


class VideosPage(Page):
    title = "Videos"

    def __init__(self, app: Any):
        self.app = app
        self.list = VideoList(self)
        self.list.on_tap = self.tap
        self.info = ""
        self.locked = False
        self.loading = False
        self.last_load = 0.0
        self.reload()

    def animating(self) -> bool:
        return self.loading or any((r.data or {}).get("state") == "processing" for r in self.list.rows)

    def reload(self) -> None:
        self.loading = True
        self.last_load = time.monotonic()

        def done(d: dict) -> None:
            self.loading = False
            self.locked = False
            items = d.get("items") or []
            self.list.set_rows([Row(v.get("title") or "Video", data=v) for v in items])
            free = d.get("free_bytes")
            self.info = f"{len(items)} video{'s' if len(items) != 1 else ''}" + (
                f" · {free / 1e9:.1f} GB free" if isinstance(free, int) else "")

        def fail(e: Exception) -> None:
            self.loading = False
            if isinstance(e, ApiError) and e.code == "videos_locked":
                state(self.app).token = None
                self.locked = True
                ask_pin(self.app, self.reload, lambda: self.app.close_overlay(self))
                return
            self.list.set_rows([])
            self.list.error = _err_text(e)
        self.app.task(lambda: request(self.app, "GET", "/api/videos"), done, fail)

    def body(self, app, s, rect: pygame.Rect) -> None:
        f = app.fonts
        self.header_button(app, s, 0, "refresh-cw", self.reload)
        if self.info:
            t = f.render(self.info, 12, TEXT3)
            s.blit(t, t.get_rect(midright=(W - 60, HEADER_H // 2)))
        if self.locked:
            icon(s, "lock", TEXT3, (rect.centerx, rect.centery - 14), 34)
            t = f.render("Locked", 15, TEXT2)
            s.blit(t, t.get_rect(center=(rect.centerx, rect.centery + 22)))
            app.hit(rect, on_tap=lambda: ask_pin(app, self.reload, lambda: app.close_overlay(self)))
            return
        self.list.draw(s, rect)
        if self.animating() and not self.loading and time.monotonic() - self.last_load > 5:
            self.reload()                       # processing progress

    def tap(self, row: Row) -> None:
        v = row.data or {}
        if v.get("state") == "ready":
            play(self.app, v["id"])
        elif v.get("state") == "failed":
            self.app.push_overlay(Dialog("Cannot play this video", v.get("error") or "Processing failed."))
        else:
            self.app.toast("This video is still being prepared")


def thumb_for(app: Any, v: dict) -> Optional[pygame.Surface]:
    st = state(app)
    key = f"{v['id']}:{v.get('updated_at')}"
    if key in st.thumbs:
        st.thumbs.move_to_end(key)
        return st.thumbs[key]
    if key in st.loading:
        return None
    st.loading.add(key)

    def load() -> Optional[pygame.Surface]:
        data = request(app, "GET", f"/api/videos/{urllib.parse.quote(v['id'], safe='')}/thumb", raw=True)
        img = pygame.image.load(io.BytesIO(data))
        w, h = img.get_size()
        k = min(THUMB_W / max(1, w), THUMB_H / max(1, h))
        return pygame.transform.smoothscale(img, (max(1, int(w * k)), max(1, int(h * k))))

    def done(img: Optional[pygame.Surface]) -> None:
        st.loading.discard(key)
        st.thumbs[key] = img
        while len(st.thumbs) > THUMB_CACHE:
            st.thumbs.popitem(last=False)

    def fail(_e: Exception) -> None:
        st.loading.discard(key)
        st.thumbs[key] = None
    app.task(load, done, fail)
    return None


def ask_pin(app: Any, then: Callable[[], None], cancel: Optional[Callable[[], None]] = None) -> None:
    if any(isinstance(o, Keyboard) for o in app.overlays):
        return

    def done(pin: str) -> None:
        def ok(r: dict) -> None:
            state(app).token = r.get("token")
            then()

        def bad(e: Exception) -> None:
            if isinstance(e, ApiError) and e.code == "wrong_pin":
                app.toast("Wrong PIN")
                ask_pin(app, then, cancel)
            else:
                app.toast(_err_text(e))
                if cancel:
                    cancel()
        app.task(lambda: request(app, "POST", "/api/videos/unlock", {"pin": pin.strip()}), ok, bad)

    kb = Keyboard("Enter the PIN", done, masked=True, max_len=8, ok_label="Unlock")
    app.push_overlay(kb)


# ---- public hooks used by ui.py -----------------------------------------------------------------
def open_videos(app: Any) -> None:
    """Push the Videos page (hidden entry: 5 taps on the Settings tab)."""
    st = state(app)
    if st.page is not None and st.page in app.overlays:
        return
    page = VideosPage(app)
    st.page = page
    app.push_overlay(page)


def play(app: Any, video_id: str) -> None:
    st = state(app)
    app.video_active = True          # stop presenting before lyra-video writes its first frame
    st.started_here = True

    def fail(e: Exception) -> None:
        _back_to_ui(app)
        if isinstance(e, ApiError) and e.code == "videos_locked":
            st.token = None
            ask_pin(app, lambda: play(app, video_id))
            return
        app.toast(_err_text(e))
    app.task(lambda: request(app, "POST", f"/api/videos/{urllib.parse.quote(video_id, safe='')}/play", {},
                             timeout=12), lambda _r: None, fail)


def forward_tap(app: Any, x: float, y: float) -> None:
    """A tap while a video plays: lyra-video's overlay handles it."""
    body = {"x": max(0, min(4096, int(x))), "y": max(0, min(4096, int(y)))}

    def done(r: dict) -> None:
        if (r or {}).get("state") in END_STATES:
            _finished(app, r)
    app.task(lambda: request(app, "POST", "/api/videos/player/tap", body), done, lambda e: None)


def poll(app: Any, now: Optional[float] = None) -> None:
    """Called periodically by ui.py. Detects the end of playback (and an externally started one)."""
    st = state(app)
    now = time.monotonic() if now is None else now
    interval = POLL_ACTIVE_S if getattr(app, "video_active", False) else POLL_IDLE_S
    if st.polling or now - st.last_poll < interval * 0.9:
        return
    st.last_poll, st.polling = now, True

    def done(r: dict) -> None:
        st.polling = False
        s = (r or {}).get("state")
        if getattr(app, "video_active", False):
            if s in END_STATES:
                _finished(app, r)
        elif s in ("playing", "paused") and (r or {}).get("available", True):
            app.video_active = True          # started from the web UI: hand the panel over

    def fail(_e: Exception) -> None:
        st.polling = False
    app.task(lambda: request(app, "GET", "/api/videos/player", timeout=3), done, fail)


def _back_to_ui(app: Any) -> None:
    app.video_active = False
    app._dirty = True
    try:
        app.present(force=True)          # lyra-video drew over every pixel: rewrite all of them
    except Exception:  # noqa: BLE001
        log.exception("repaint after video failed")


def _finished(app: Any, status: dict) -> None:
    if not getattr(app, "video_active", False):
        return
    st = state(app)
    st.started_here = False
    if status.get("error"):
        app.toast(f"Video stopped: {status['error']}")
    if status.get("music_was_playing"):
        def answer(resume: bool) -> Callable[[], None]:
            return lambda: app.task(lambda: request(app, "POST", "/api/videos/player/music", {"resume": resume}),
                                    lambda _r: app.poke(), lambda e: app.toast(_err_text(e)))
        app.push_overlay(Dialog("Resume music?", "Music was playing before the video.",
                                [("Not now", answer(False), "secondary"), ("Resume", answer(True), "primary")]))
    page = st.page
    if page is not None and page in app.overlays:
        page.reload()
    _back_to_ui(app)


__all__ = ["open_videos", "forward_tap", "poll", "play", "VideosPage"]
