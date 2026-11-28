"""Transcoder: one queue worker that turns originals into the panel profile with ffmpeg.

Panel profile (verified with ffmpeg 7.1 from Debian trixie, see tests/test_video_ffmpeg.py)::

    nice -n 19 ionice -c3 ffmpeg -nostdin -hide_banner -loglevel error -nostats -y -threads T -i IN
      -map 0:v:0 -map 0:a:0? -sn -dn
      -vf scale=480:320:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=bilinear,
          pad=480:320:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1[,fps=CAP]
      -c:v libx264 -preset veryfast -crf 26 -profile:v main -pix_fmt yuv420p -g 2*fps -threads T
      -c:a aac -b:a 128k -ac 2 -ar 48000 -movflags +faststart -progress pipe:1 -f mp4 OUT

* ``T`` = 1 while music is playing (lyra-core ``GET /api/player``), else 2 - the Pi 4 has 4 cores
  and MPD/bluez-alsa must never starve. ``nice``/``ionice`` are skipped where they do not exist.
* The fps filter is only added when the source is faster than the cap (``video.panel_fps``,
  default 15): the SPI panel cannot show more (docs/VIDEO.md, bandwidth math).
* Duration/size/fps/audio presence come from ``ffprobe -print_format json``.
* Thumbnail: ``ffmpeg -ss <10 % of duration> -i IN -frames:v 1 -vf scale=160:-2 -q:v 4 thumb.jpg``.
* Resumable: rows stay ``processing`` until done, so a restart (power loss) simply re-runs them;
  after ``MAX_ATTEMPTS`` interrupted runs the video is marked failed.
* :meth:`Transcoder.pause` / :meth:`resume` SIGSTOP/SIGCONT the running ffmpeg while a video
  plays, so playback gets the CPU.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from .store import VideoStore

log = logging.getLogger("lyra.video.transcode")

PANEL_W, PANEL_H = 480, 320
THUMB_W = 160
MAX_ATTEMPTS = 3
POLL_S = 30.0


# ---- process runner (injectable for tests) -----------------------------------------------------
@dataclass
class RunResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


Runner = Callable[..., RunResult]


def run_process(cmd: list[str], *, on_line: Optional[Callable[[str], None]] = None,
                on_start: Optional[Callable[[subprocess.Popen], None]] = None,
                timeout: Optional[float] = None) -> RunResult:
    """Run ``cmd``; stdout is streamed line by line to ``on_line`` (or collected), stderr keeps
    the last 4 KiB. Raises FileNotFoundError if the program does not exist."""
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if on_start:
        on_start(p)
    err_tail: list[bytes] = []

    def drain_err() -> None:
        assert p.stderr is not None
        for chunk in iter(lambda: p.stderr.read(4096), b""):
            err_tail.append(chunk)
            while sum(len(c) for c in err_tail) > 4096 and len(err_tail) > 1:
                err_tail.pop(0)

    t = threading.Thread(target=drain_err, daemon=True)
    t.start()
    out: list[str] = []
    assert p.stdout is not None
    deadline = time.monotonic() + timeout if timeout else None
    for raw in p.stdout:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if on_line is not None:
            on_line(line)
        else:
            out.append(line)
        if deadline and time.monotonic() > deadline:
            p.kill()
            break
    try:
        rc = p.wait(timeout=max(1.0, deadline - time.monotonic()) if deadline else None)
    except subprocess.TimeoutExpired:
        p.kill()
        rc = p.wait()
    t.join(timeout=2)
    for s in (p.stdout, p.stderr):
        try:
            s.close()
        except (OSError, AttributeError):
            pass
    return RunResult(rc, "\n".join(out), b"".join(err_tail).decode("utf-8", "replace")[-4096:])


def low_priority_prefix() -> list[str]:
    """``nice -n 19 ionice -c3`` where available (Linux); nothing elsewhere."""
    if os.name != "posix":
        return []
    out: list[str] = []
    if shutil.which("nice"):
        out += ["nice", "-n", "19"]
    if shutil.which("ionice"):
        out += ["ionice", "-c3"]
    return out


# ---- probing ------------------------------------------------------------------------------------
@dataclass
class ProbeInfo:
    duration_ms: Optional[int]
    width: Optional[int]
    height: Optional[int]
    fps: Optional[float]
    has_video: bool
    has_audio: bool


def _rate(v: Any) -> Optional[float]:
    if not isinstance(v, str) or "/" not in v:
        return None
    try:
        n, d = v.split("/", 1)
        n_f, d_f = float(n), float(d)
    except ValueError:
        return None
    if d_f <= 0 or n_f <= 0:
        return None
    r = n_f / d_f
    return r if 0.5 <= r <= 1000 else None


def probe_cmd(path: str, ffprobe: str = "ffprobe") -> list[str]:
    return [ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path]


def parse_probe(text: str) -> ProbeInfo:
    try:
        data = json.loads(text or "{}")
    except ValueError:
        data = {}
    streams = data.get("streams") if isinstance(data.get("streams"), list) else []
    video = next((s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    audio = next((s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"), None)
    dur = None
    for src in ((data.get("format") or {}).get("duration"), (video or {}).get("duration")):
        try:
            if src is not None and float(src) > 0:
                dur = int(float(src) * 1000)
                break
        except (TypeError, ValueError):
            continue
    w = h = None
    fps = None
    if video:
        w, h = video.get("width"), video.get("height")
        w = w if isinstance(w, int) and w > 0 else None
        h = h if isinstance(h, int) and h > 0 else None
        rot = 0
        for sd in video.get("side_data_list") or []:
            if isinstance(sd, dict) and isinstance(sd.get("rotation"), (int, float)):
                rot = int(sd["rotation"])
        tags = video.get("tags") or {}
        if isinstance(tags, dict) and str(tags.get("rotate", "")).lstrip("-").isdigit():
            rot = int(tags["rotate"])
        if abs(rot) % 180 == 90 and w and h:
            w, h = h, w
        fps = _rate(video.get("avg_frame_rate")) or _rate(video.get("r_frame_rate"))
    return ProbeInfo(dur, w, h, fps, video is not None, audio is not None)


# ---- command lines ------------------------------------------------------------------------------
def output_fps(src_fps: Optional[float], cap: int) -> float:
    if src_fps is None or src_fps > cap + 0.01:
        return float(cap)
    return float(src_fps)


def panel_filter(width: int, height: int, src_fps: Optional[float], cap: int) -> str:
    vf = (f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=bilinear,"
          f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1")
    if src_fps is None or src_fps > cap + 0.01:
        vf += f",fps={cap}"
    return vf


def transcode_cmd(src: str, dst: str, *, src_fps: Optional[float], fps_cap: int, threads: int,
                  has_audio: bool, ffmpeg: str = "ffmpeg", prefix: Optional[list[str]] = None,
                  width: int = PANEL_W, height: int = PANEL_H) -> list[str]:
    fps = output_fps(src_fps, fps_cap)
    gop = max(2, int(round(fps * 2)))
    cmd = list(low_priority_prefix() if prefix is None else prefix)
    cmd += [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-nostats", "-y",
            "-threads", str(threads), "-i", src,
            "-map", "0:v:0"]
    if has_audio:
        cmd += ["-map", "0:a:0?"]
    cmd += ["-sn", "-dn",
            "-vf", panel_filter(width, height, src_fps, fps_cap),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-profile:v", "main",
            "-pix_fmt", "yuv420p", "-g", str(gop), "-threads", str(threads)]
    if has_audio:
        cmd += ["-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "48000"]
    else:
        cmd += ["-an"]
    cmd += ["-movflags", "+faststart", "-progress", "pipe:1", "-f", "mp4", dst]
    return cmd


def thumb_cmd(src: str, dst: str, at_s: float, ffmpeg: str = "ffmpeg",
              prefix: Optional[list[str]] = None) -> list[str]:
    cmd = list(low_priority_prefix() if prefix is None else prefix)
    return cmd + [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                  "-ss", f"{max(0.0, at_s):.3f}", "-i", src, "-frames:v", "1",
                  "-vf", f"scale={THUMB_W}:-2", "-q:v", "4", "-f", "image2", dst]


def parse_progress_us(line: str) -> Optional[int]:
    """``-progress`` key=value lines: ``out_time_us`` (µs; ``out_time_ms`` is µs too in ffmpeg)."""
    k, _, v = line.partition("=")
    if k in ("out_time_us", "out_time_ms") and v.strip().lstrip("-").isdigit():
        n = int(v.strip())
        return n if n >= 0 else None
    return None


def _tail(text: str, n: int = 200) -> str:
    lines = [ln for ln in (text or "").strip().splitlines() if ln.strip()]
    s = lines[-1] if lines else ""
    return s[-n:]


# ---- worker -------------------------------------------------------------------------------------
class Transcoder:
    def __init__(self, store: VideoStore, *, runner: Runner = run_process,
                 music_playing: Callable[[], bool] = lambda: False,
                 ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe",
                 prefix: Optional[list[str]] = None, clock: Callable[[], float] = time.monotonic):
        self.store = store
        self.runner = runner
        self.music_playing = music_playing
        self.ffmpeg, self.ffprobe = ffmpeg, ffprobe
        self.prefix = prefix
        self.clock = clock
        self.current: Optional[str] = None
        self._proc: Optional[subprocess.Popen] = None
        self._paused = False
        self._lock = threading.Lock()
        self.wake = threading.Event()

    # ---- pause while a video plays --------------------------------------------------------------
    def pause(self) -> None:
        with self._lock:
            self._paused = True
            self._signal(getattr(signal, "SIGSTOP", None))

    def resume(self) -> None:
        with self._lock:
            self._paused = False
            self._signal(getattr(signal, "SIGCONT", None))
        self.wake.set()

    def _signal(self, sig: Any) -> None:
        p = self._proc
        if sig is None or p is None or p.poll() is not None:
            return
        try:
            os.kill(p.pid, sig)
        except OSError:
            pass

    def _on_start(self, p: subprocess.Popen) -> None:
        with self._lock:
            self._proc = p
            if self._paused:
                self._signal(getattr(signal, "SIGSTOP", None))

    def status(self) -> dict:
        return {"current": self.current, "paused": self._paused}

    # ---- queue ----------------------------------------------------------------------------------
    def next_job(self) -> Any:
        rows = self.store.pending_transcodes()
        return rows[0] if rows else None

    def run_forever(self, stop: threading.Event, poll_s: float = POLL_S) -> None:
        removed = self.store.cleanup_tmp(keep=lambda n: not (n.endswith(".ready.mp4") or n.endswith(".jpg")))
        if removed:
            log.info("removed %d leftover transcoder files", removed)
        while not stop.is_set():
            did = False
            if not self._paused:
                try:
                    did = self.process_next()
                except Exception:  # noqa: BLE001 - never kill the daemon
                    log.exception("transcoder error")
                    stop.wait(10)
            if not did:
                self.wake.wait(poll_s)
                self.wake.clear()

    def process_next(self) -> bool:
        row = self.next_job()
        if row is None:
            return False
        self.process(row)
        return True

    def process(self, row: Any) -> str:
        """Transcode one row. Returns 'ready', 'failed' or 'discarded'."""
        vid = row["id"]
        store = self.store
        attempts = int(row["attempts"] or 0) + 1
        if attempts > MAX_ATTEMPTS:
            store.mark_failed(vid, "transcoding was interrupted repeatedly")
            return "failed"
        store.update(vid, attempts=attempts, progress=0)
        snapshot = (row["original_path"], row["size_bytes"], row["sha256"])
        src = store.abs(row["original_path"])
        if src is None or not src.is_file():
            store.mark_failed(vid, "original file is missing")
            return "failed"
        self.current = vid
        tmp_out = store.tmp / f"{vid}.ready.mp4"
        tmp_thumb = store.tmp / f"{vid}.jpg"
        try:
            try:
                pr = self.runner(probe_cmd(str(src), self.ffprobe), timeout=120)
            except FileNotFoundError:
                store.mark_failed(vid, "ffprobe is not installed (apt install ffmpeg)")
                return "failed"
            info = parse_probe(pr.stdout)
            if pr.returncode != 0 or not info.has_video:
                why = _tail(pr.stderr) or "no video stream"
                store.mark_failed(vid, f"not a playable video: {why}")
                return "failed"
            threads = 1 if self._music_playing() else 2
            cap = store.panel_fps()
            cmd = transcode_cmd(str(src), str(tmp_out), src_fps=info.fps, fps_cap=cap, threads=threads,
                                has_audio=info.has_audio, ffmpeg=self.ffmpeg, prefix=self.prefix)
            log.info("transcoding %s (%sx%s %.2f fps, %s ms) with %d thread(s)", vid, info.width,
                     info.height, info.fps or 0.0, info.duration_ms, threads)
            started = self.clock()
            last = {"t": 0.0, "pct": -1}

            def on_line(line: str) -> None:
                us = parse_progress_us(line)
                if us is None or not info.duration_ms:
                    return
                pct = max(0, min(99, int(us / 1000 * 100 / info.duration_ms)))
                now = self.clock()
                if pct != last["pct"] and now - last["t"] >= 2.0:
                    last.update(t=now, pct=pct)
                    store.update(vid, progress=pct)

            try:
                res = self.runner(cmd, on_line=on_line, on_start=self._on_start)
            except FileNotFoundError:
                store.mark_failed(vid, "ffmpeg is not installed (apt install ffmpeg)")
                return "failed"
            finally:
                with self._lock:
                    self._proc = None
            if store.get(vid) is None:            # deleted meanwhile (its files went with it)
                tmp_out.unlink(missing_ok=True)
                return "discarded"
            if res.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
                tmp_out.unlink(missing_ok=True)
                store.mark_failed(vid, f"ffmpeg failed: {_tail(res.stderr) or 'exit code %d' % res.returncode}")
                return "failed"
            elapsed = self.clock() - started
            at = (info.duration_ms or 10_000) / 1000.0 * 0.10
            thumb_ok = False
            try:
                tr = self.runner(thumb_cmd(str(src), str(tmp_thumb), at, self.ffmpeg, self.prefix), timeout=120)
                thumb_ok = tr.returncode == 0 and tmp_thumb.is_file() and tmp_thumb.stat().st_size > 0
                if not thumb_ok:          # e.g. seek beyond a broken index: grab from the panel copy
                    tr = self.runner(thumb_cmd(str(tmp_out), str(tmp_thumb), at, self.ffmpeg, self.prefix),
                                     timeout=120)
                    thumb_ok = tr.returncode == 0 and tmp_thumb.is_file() and tmp_thumb.stat().st_size > 0
            except FileNotFoundError:
                thumb_ok = False
            # the row may have been deleted or replaced (cloud re-upload) meanwhile
            cur = store.get(vid)
            if cur is None or (cur["original_path"], cur["size_bytes"], cur["sha256"]) != snapshot \
                    or cur["state"] != "processing":
                tmp_out.unlink(missing_ok=True)
                tmp_thumb.unlink(missing_ok=True)
                return "discarded"
            ready_rel, thumb_rel = f"ready/{vid}.mp4", f"thumbs/{vid}.jpg"
            os.replace(tmp_out, store.dir / ready_rel)
            if thumb_ok:
                os.replace(tmp_thumb, store.dir / thumb_rel)
            else:
                tmp_thumb.unlink(missing_ok=True)
            size = (store.dir / ready_rel).stat().st_size
            store.mark_ready(vid, ready_rel=ready_rel, thumb_rel=thumb_rel if thumb_ok else None,
                             duration_ms=info.duration_ms, width=info.width, height=info.height,
                             fps=output_fps(info.fps, cap), has_audio=info.has_audio, ready_bytes=size)
            speed = (info.duration_ms or 0) / 1000.0 / elapsed if elapsed > 0 else 0.0
            log.info("transcoded %s in %.1f s (%.1fx realtime, %d bytes)", vid, elapsed, speed, size)
            return "ready"
        finally:
            self.current = None

    def _music_playing(self) -> bool:
        try:
            return bool(self.music_playing())
        except Exception:  # noqa: BLE001 - lyra-core down: be conservative
            return True


def transcode_file(src: Path, dst: Path, fps_cap: int = 15, threads: int = 2,
                   runner: Runner = run_process) -> ProbeInfo:
    """Convenience for tools/tests: probe + transcode one file (no database)."""
    pr = runner(probe_cmd(str(src)), timeout=120)
    info = parse_probe(pr.stdout)
    if pr.returncode != 0 or not info.has_video:
        raise RuntimeError(f"probe failed: {_tail(pr.stderr)}")
    res = runner(transcode_cmd(str(src), str(dst), src_fps=info.fps, fps_cap=fps_cap, threads=threads,
                               has_audio=info.has_audio))
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {_tail(res.stderr)}")
    return info
