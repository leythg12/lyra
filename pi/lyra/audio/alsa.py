"""ALSA helpers for the Pi's 3.5 mm jack (``snd_bcm2835`` card ``Headphones``).

LYRA uses MPD's *software* mixer on both outputs (see docs/AUDIO.md §Volume), so the hardware
mixer of the analog card only needs to be put at a sane fixed level once at boot:
``amixer -c Headphones sset PCM 0dB unmute``. 0 dB is unity gain on the bcm2835 control (range
roughly -102 dB…+4 dB); positive gain can clip the PWM output on loud masters.

Everything here tolerates a missing card / missing ``amixer`` (returns False, logs) so it can
run on a PC or on a board where audio is disabled.
"""
from __future__ import annotations

import logging
import re
import shutil
import subprocess
from pathlib import Path
from typing import Callable, Sequence

log = logging.getLogger("lyra.audio.alsa")

ANALOG_CARD = "Headphones"
ANALOG_CONTROLS = ("PCM", "Headphone")
DEFAULT_LEVEL = "0dB"
_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_ -]{0,31}$")
_LEVEL_RE = re.compile(r"^(-?\d{1,3}(\.\d{1,2})?dB|\d{1,3}%)$")

Runner = Callable[[Sequence[str], float], int]


def _default_runner(argv: Sequence[str], timeout: float) -> int:
    try:
        return subprocess.run(list(argv), stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=timeout, shell=False, check=False).returncode
    except (OSError, subprocess.TimeoutExpired) as e:
        log.debug("%s failed: %s", argv[0], e)
        return 1


def analog_card_present(cards_file: str | Path = "/proc/asound/cards") -> bool:
    try:
        text = Path(cards_file).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return re.search(rf"\[{re.escape(ANALOG_CARD)}\s*\]", text) is not None


def init_analog_mixer(card: str = ANALOG_CARD, level: str = DEFAULT_LEVEL, *,
                      controls: Sequence[str] = ANALOG_CONTROLS, runner: Runner | None = None,
                      amixer: str | None = None) -> bool:
    """Set the analog hardware mixer to ``level`` and unmute. Returns True on success."""
    if not _NAME_RE.match(card) or not _LEVEL_RE.match(level) or not all(
            _NAME_RE.match(c) for c in controls):
        raise ValueError("invalid ALSA card/control/level")
    amixer = amixer or shutil.which("amixer") or shutil.which("amixer", path="/usr/bin:/bin")
    if not amixer:
        log.info("amixer not available; skipping analog mixer init")
        return False
    run = runner or _default_runner
    for control in controls:
        if run([amixer, "-q", "-c", card, "sset", control, level], 5) == 0:
            run([amixer, "-q", "-c", card, "sset", control, "unmute"], 5)  # may have no switch
            log.info("analog mixer %s/%s set to %s", card, control, level)
            return True
    log.warning("could not set analog mixer on card %s (card missing or audio disabled?)", card)
    return False
