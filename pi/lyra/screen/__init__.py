"""LYRA touchscreen UI (lyra-screen) for 480x320 SPI displays (GeeekPi / "piscreen" class).

Runs as its own service, talks to lyra-core only through the local HTTP API on loopback, and
renders with pygame into an off-screen surface that is copied to the SPI framebuffer
(``/dev/fbN``). No X11/Wayland/display server.

Importing this package does not import pygame or evdev (both are optional at import time), so
``python3 -c "import lyra.screen"`` works on any machine.
"""

__all__ = ["api_client", "wifi", "bluetooth", "touch"]
