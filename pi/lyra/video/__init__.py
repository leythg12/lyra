"""LYRA videos (stream C): local video library, transcoder and the panel video player.

* :mod:`lyra.video.store` - files under ``<root>/videos`` + the ``videos`` SQLite table.
* :mod:`lyra.video.transcode` - ffmpeg/ffprobe command lines and the single queue worker.
* :mod:`lyra.video.player` - frame pacing to the SPI framebuffer, audio via ffmpeg, overlay.
* :mod:`lyra.video.control` - JSON-line control socket (``/run/lyra-video/control.sock``).
* ``python3 -m lyra.video`` - the ``lyra-video.service`` daemon (transcoder + player).

Importing this package is light (no pygame, no subprocesses); see docs/VIDEO.md.
"""
