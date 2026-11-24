"""Touch input for the XPT2046/ADS7846 resistive controller.

* :func:`find_touch_device` locates ``/dev/input/eventN`` by device name ("ADS7846 Touchscreen")
  via sysfs, so the event number may change between boots.
* :class:`TouchReader` reads raw events in a thread, using python3-evdev when installed and a
  plain ``struct`` decoder of ``struct input_event`` otherwise.
* :class:`Calibration` maps raw ADC values to screen pixels. It is an affine fit per axis that
  also detects swapped/inverted axes, computed from 4 taps (:func:`Calibration.from_points`),
  so any panel orientation (``rotate=`` overlay parameter) works after one calibration.
* :class:`GestureRecognizer` turns down/move/up samples into tap, long-press, swipe and drag.

Everything except :class:`TouchReader` is pure Python and unit-tested on any OS.
"""
from __future__ import annotations

import glob
import json
import logging
import os
import struct
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

log = logging.getLogger("lyra.screen.touch")

TOUCH_NAME_HINTS = ("ads7846", "xpt2046", "touchscreen")

# linux/input-event-codes.h
EV_SYN, EV_KEY, EV_ABS = 0x00, 0x01, 0x03
SYN_REPORT = 0
BTN_TOUCH = 0x14A
ABS_X, ABS_Y, ABS_PRESSURE = 0x00, 0x01, 0x18

TAP_SLOP_PX = 14            # movement still counted as a tap
LONG_PRESS_S = 0.65
SWIPE_MIN_PX = 70
SWIPE_MAX_S = 0.8


def find_touch_device(sysfs_root: str = "/sys/class/input", dev_root: str = "/dev/input") -> str | None:
    """Return ``/dev/input/eventN`` of the first device whose name matches the touch controller."""
    override = os.environ.get("LYRA_TOUCH_DEVICE")
    if override:
        return override
    candidates = []
    for name_file in sorted(glob.glob(os.path.join(sysfs_root, "event*", "device", "name"))):
        try:
            name = Path(name_file).read_text(encoding="utf-8", errors="replace").strip().lower()
        except OSError:
            continue
        event = Path(name_file).parent.parent.name          # eventN
        for rank, hint in enumerate(TOUCH_NAME_HINTS):
            if hint in name:
                candidates.append((rank, event))
                break
    if not candidates:
        return None
    candidates.sort()
    return os.path.join(dev_root, candidates[0][1])


# ---- calibration ----------------------------------------------------------------------------
@dataclass
class AxisMap:
    source: str     # "x" or "y": which raw axis drives this screen axis
    scale: float
    offset: float

    def apply(self, rx: float, ry: float) -> float:
        return (rx if self.source == "x" else ry) * self.scale + self.offset


@dataclass
class Calibration:
    x: AxisMap
    y: AxisMap
    width: int = 480
    height: int = 320

    def map(self, rx: float, ry: float) -> tuple[int, int]:
        sx = int(round(self.x.apply(rx, ry)))
        sy = int(round(self.y.apply(rx, ry)))
        return max(0, min(self.width - 1, sx)), max(0, min(self.height - 1, sy))

    @classmethod
    def default(cls, width: int = 480, height: int = 320, raw_min: int = 200, raw_max: int = 3900,
                swap_xy: bool = False, invert_x: bool = False, invert_y: bool = False) -> "Calibration":
        span = float(raw_max - raw_min)

        def axis(src: str, size: int, invert: bool) -> AxisMap:
            scale = size / span
            if invert:
                return AxisMap(src, -scale, size + raw_min * scale)
            return AxisMap(src, scale, -raw_min * scale)

        return cls(axis("y" if swap_xy else "x", width, invert_x),
                   axis("x" if swap_xy else "y", height, invert_y), width, height)

    @classmethod
    def from_points(cls, raw: list[tuple[float, float]], screen: list[tuple[float, float]],
                    width: int = 480, height: int = 320) -> "Calibration":
        """Least-squares fit from >=3 (raw, screen) pairs; picks the raw axis that explains
        each screen axis best, so swapped and inverted axes are handled automatically."""
        if len(raw) != len(screen) or len(raw) < 3:
            raise ValueError("need at least 3 calibration points")

        def fit(src_vals: list[float], dst_vals: list[float]) -> tuple[float, float, float]:
            n = len(src_vals)
            mx, my = sum(src_vals) / n, sum(dst_vals) / n
            var = sum((v - mx) ** 2 for v in src_vals)
            if var < 1e-9:
                return 0.0, my, float("inf")
            scale = sum((a - mx) * (b - my) for a, b in zip(src_vals, dst_vals)) / var
            offset = my - scale * mx
            err = sum((a * scale + offset - b) ** 2 for a, b in zip(src_vals, dst_vals))
            return scale, offset, err

        rxs, rys = [p[0] for p in raw], [p[1] for p in raw]
        axes = []
        for dst in ([p[0] for p in screen], [p[1] for p in screen]):
            fx, fy = fit(rxs, dst), fit(rys, dst)
            src, (scale, offset, _err) = ("x", fx) if fx[2] <= fy[2] else ("y", fy)
            axes.append(AxisMap(src, scale, offset))
        if axes[0].source == axes[1].source:
            raise ValueError("calibration taps were inconsistent - try again")
        return cls(axes[0], axes[1], width, height)

    def to_json(self) -> dict:
        return {"x": vars(self.x), "y": vars(self.y), "width": self.width, "height": self.height}

    @classmethod
    def from_json(cls, data: dict) -> "Calibration":
        return cls(AxisMap(**data["x"]), AxisMap(**data["y"]), int(data.get("width", 480)),
                   int(data.get("height", 320)))

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.to_json(), indent=2), encoding="utf-8")
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: Path) -> "Calibration | None":
        try:
            return cls.from_json(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError, TypeError):
            return None


# ---- gestures -------------------------------------------------------------------------------
@dataclass
class Gesture:
    kind: str           # down | tap | long_press | drag | drag_end | swipe_left | swipe_right | up
    x: int
    y: int
    dx: int = 0         # incremental movement for drag; total for swipe / drag_end
    dy: int = 0
    start_x: int = 0
    start_y: int = 0


class GestureRecognizer:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self._down = False
        self._sx = self._sy = self._lx = self._ly = 0
        self._t0 = 0.0
        self._dragging = False
        self._long_fired = False

    def down(self, x: int, y: int) -> list[Gesture]:
        self._down, self._dragging, self._long_fired = True, False, False
        self._sx, self._sy, self._lx, self._ly = x, y, x, y
        self._t0 = self.clock()
        return [Gesture("down", x, y, start_x=x, start_y=y)]

    def move(self, x: int, y: int) -> list[Gesture]:
        if not self._down:
            return self.down(x, y)
        out: list[Gesture] = []
        if not self._dragging and (abs(x - self._sx) > TAP_SLOP_PX or abs(y - self._sy) > TAP_SLOP_PX):
            self._dragging = True
        if self._dragging and not self._long_fired:
            out.append(Gesture("drag", x, y, x - self._lx, y - self._ly, self._sx, self._sy))
        self._lx, self._ly = x, y
        return out

    def poll(self) -> list[Gesture]:
        """Call regularly: emits ``long_press`` while the finger rests in place."""
        if (self._down and not self._dragging and not self._long_fired
                and self.clock() - self._t0 >= LONG_PRESS_S):
            self._long_fired = True
            return [Gesture("long_press", self._lx, self._ly, start_x=self._sx, start_y=self._sy)]
        return []

    def up(self) -> list[Gesture]:
        if not self._down:
            return []
        self._down = False
        x, y = self._lx, self._ly
        tdx, tdy = x - self._sx, y - self._sy
        dur = self.clock() - self._t0
        out = [Gesture("up", x, y, tdx, tdy, self._sx, self._sy)]
        if self._long_fired:
            return out
        if self._dragging:
            if abs(tdx) >= SWIPE_MIN_PX and abs(tdx) > 2 * abs(tdy) and dur <= SWIPE_MAX_S:
                out.append(Gesture("swipe_left" if tdx < 0 else "swipe_right", x, y, tdx, tdy,
                                   self._sx, self._sy))
            else:
                out.append(Gesture("drag_end", x, y, tdx, tdy, self._sx, self._sy))
        else:
            out.append(Gesture("tap", self._sx, self._sy, start_x=self._sx, start_y=self._sy))
        return out


# ---- reader ---------------------------------------------------------------------------------
_EVENT = struct.Struct("llHHi")        # struct input_event on 64-bit Linux (24 bytes)


class TouchReader:
    """Reads raw samples in a daemon thread and calls ``on_sample(kind, raw_x, raw_y)`` with
    kind ``down``/``move``/``up``."""

    def __init__(self, path: str, on_sample: Callable[[str, int, int], None]):
        self.path = path
        self.on_sample = on_sample
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.raw_range: tuple[int, int, int, int] | None = None   # xmin, xmax, ymin, ymax

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="lyra-touch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _events(self):
        try:
            import evdev  # type: ignore[import-not-found]
        except ImportError:
            evdev = None
        if evdev is not None:
            dev = evdev.InputDevice(self.path)
            try:
                ax, ay = dev.absinfo(ABS_X), dev.absinfo(ABS_Y)
                self.raw_range = (ax.min, ax.max, ay.min, ay.max)
            except (OSError, AttributeError):
                pass
            for ev in dev.read_loop():
                if self._stop.is_set():
                    return
                yield ev.type, ev.code, ev.value
        else:
            with open(self.path, "rb", buffering=0) as f:
                while not self._stop.is_set():
                    data = f.read(_EVENT.size)
                    if len(data) < _EVENT.size:
                        return
                    _sec, _usec, etype, code, value = _EVENT.unpack(data)
                    yield etype, code, value

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._loop()
            except OSError as e:
                log.warning("touch device %s: %s (retrying in 5 s)", self.path, e)
            if not self._stop.wait(5):
                continue

    def _loop(self) -> None:
        x = y = None
        touching = was_touching = False
        for etype, code, value in self._events():
            if etype == EV_ABS:
                if code == ABS_X:
                    x = value
                elif code == ABS_Y:
                    y = value
                elif code == ABS_PRESSURE and value == 0:
                    touching = False
            elif etype == EV_KEY and code == BTN_TOUCH:
                touching = bool(value)
            elif etype == EV_SYN and code == SYN_REPORT:
                if touching and x is not None and y is not None:
                    self.on_sample("move" if was_touching else "down", x, y)
                elif was_touching and not touching:
                    self.on_sample("up", x or 0, y or 0)
                was_touching = touching
