"""Touchscreen icons: the Lucide icon font (ISC, assets/LICENSE.lucide.txt) rendered with
pygame.font, so every icon can be tinted to the theme colour and scaled without image files.

The font is loaded once per size; rendered glyph surfaces are cached by (name, size, colour) in a
small LRU, so icons cost a few KB of RAM each. No emoji font is involved anywhere (emoji render as
tofu/blank with SDL on the Pi).

The name -> codepoint table is generated from the pinned lucide-static release by
tools/icons/build_icons.py (which also subsets assets/lucide.ttf to exactly these glyphs).
"""
from __future__ import annotations

from collections import OrderedDict
from pathlib import Path
from typing import Any

FONT_PATH = Path(__file__).with_name("assets") / "lucide.ttf"

# BEGIN GENERATED (tools/icons/build_icons.py)
LUCIDE_VERSION = "1.67.0"
CODEPOINTS: dict[str, int] = {
    "alert-triangle": 0xE193,  # triangle-alert
    "arrow-big-up": 0xE1E4,  # arrow-big-up
    "arrow-up": 0xE04A,  # arrow-up
    "backspace": 0xE0AE,  # delete
    "bluetooth": 0xE05C,  # bluetooth
    "bluetooth-connected": 0xE1B8,  # bluetooth-connected
    "bluetooth-off": 0xE1B9,  # bluetooth-off
    "bluetooth-searching": 0xE1BA,  # bluetooth-searching
    "check": 0xE06C,  # check
    "chevron-left": 0xE06E,  # chevron-left
    "chevron-right": 0xE06F,  # chevron-right
    "circle-check": 0xE226,  # circle-check
    "circle-x": 0xE084,  # circle-x
    "cloud": 0xE088,  # cloud
    "cloud-off": 0xE08D,  # cloud-off
    "crosshair": 0xE0AC,  # crosshair
    "disc": 0xE494,  # disc-3
    "eye": 0xE0BA,  # eye
    "eye-off": 0xE0BB,  # eye-off
    "film": 0xE0D0,  # film
    "hard-drive": 0xE0ED,  # hard-drive
    "headphones": 0xE0F1,  # headphones
    "info": 0xE0F9,  # info
    "keyboard": 0xE284,  # keyboard
    "library": 0xE100,  # library
    "link": 0xE102,  # link
    "list-music": 0xE2E0,  # list-music
    "loader": 0xE10A,  # loader-circle
    "lock": 0xE10B,  # lock
    "mic-vocal": 0xE349,  # mic-vocal
    "minus": 0xE11C,  # minus
    "moon": 0xE11E,  # moon
    "music": 0xE122,  # music
    "pause": 0xE12E,  # pause
    "pencil": 0xE1F9,  # pencil
    "play": 0xE13C,  # play
    "plus": 0xE13D,  # plus
    "power": 0xE140,  # power
    "qr-code": 0xE1DF,  # qr-code
    "radio-tower": 0xE404,  # radio-tower
    "refresh-cw": 0xE145,  # refresh-cw
    "repeat": 0xE146,  # repeat
    "repeat-1": 0xE1FD,  # repeat-1
    "rotate-ccw": 0xE148,  # rotate-ccw
    "rotate-cw": 0xE149,  # rotate-cw
    "search": 0xE151,  # search
    "settings": 0xE154,  # settings
    "shuffle": 0xE15E,  # shuffle
    "skip-back": 0xE15F,  # skip-back
    "skip-forward": 0xE160,  # skip-forward
    "smartphone": 0xE163,  # smartphone
    "speaker": 0xE166,  # speaker
    "thermometer": 0xE186,  # thermometer
    "trash": 0xE18E,  # trash-2
    "volume-1": 0xE1AA,  # volume-1
    "volume-2": 0xE1AB,  # volume-2
    "volume-x": 0xE1AC,  # volume-x
    "wifi": 0xE1AE,  # wifi
    "wifi-high": 0xE5F7,  # wifi-high
    "wifi-low": 0xE5F8,  # wifi-low
    "wifi-off": 0xE1AF,  # wifi-off
    "wifi-zero": 0xE5F9,  # wifi-zero
    "x": 0xE1B2,  # x
}
# END GENERATED


class IconFont:
    """``render(name, size, color)`` -> pygame Surface (cached). Unknown names raise KeyError so a
    typo fails loudly in tests instead of drawing nothing on the device."""

    def __init__(self, path: Path = FONT_PATH, cache_size: int = 256):
        import pygame
        if not pygame.font.get_init():
            pygame.font.init()
        self._pygame = pygame
        self._path = str(path)
        self._fonts: dict[int, Any] = {}
        self._cache: OrderedDict[tuple, Any] = OrderedDict()
        self._cache_size = cache_size

    def font(self, size: int) -> Any:
        f = self._fonts.get(size)
        if f is None:
            f = self._fonts[size] = self._pygame.font.Font(self._path, size)
        return f

    def render(self, name: str, size: int, color: tuple[int, int, int]) -> Any:
        key = (name, size, color)
        s = self._cache.get(key)
        if s is not None:
            self._cache.move_to_end(key)
            return s
        s = self.font(size).render(chr(CODEPOINTS[name]), True, color)
        self._cache[key] = s
        if len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)
        return s

    def draw(self, surface: Any, name: str, center: tuple[float, float], size: int,
             color: tuple[int, int, int]) -> Any:
        """Blit the icon centred on ``center``; returns its rect."""
        s = self.render(name, size, color)
        r = s.get_rect(center=(int(center[0]), int(center[1])))
        surface.blit(s, r)
        return r


def wifi_icon_name(bars: int) -> str:
    """Signal bars 0-4 -> Lucide wifi strength icon."""
    return {0: "wifi-zero", 1: "wifi-low", 2: "wifi-low", 3: "wifi-high"}.get(bars, "wifi")
