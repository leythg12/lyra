# LYRA Roadmap

## v1.0 (this release)
Phases 1–7 from the project brief: architecture, LYRA OS + Player + Audio/Bluetooth, LYRA Cloud
(Worker + D1 + R2), LYRA Web, LYRA Sync, integration and release tooling. See `docs/TASKS.md`.

## v1.1 — after first hardware validation
* Apply measured RAM/CPU numbers; tune MPD buffers for the specific Bluetooth headphones used.
* Physical-button / rotary-encoder support via GPIO (`gpiozero`-free sysfs/libgpiod).
* Optional small SPI/I²C display (now playing, LYRA ID, claim QR).
* Local playlist edits synced back to the cloud (v1: local playlists stay on the device).

## v1.2
* Durable-Object WebSocket channel for instant remote control (replaces 15 s polling) — only if
  more devices/users justify the extra infrastructure.
* Signed OTA update bundles (minisign) downloaded through LYRA Sync.
* Multi-user households: per-user libraries on one device.

## Deliberately not planned
* Streaming playback from the cloud (contradicts offline-first).
* Desktop environment on the Pi.
* Simultaneous Bluetooth + analogue output.
