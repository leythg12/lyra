# LYRA Player (lyra-core)

Code: `pi/lyra/player/` (MPD client, fake MPD, library, engine), `pi/lyra/api/` (local API +
local UI), `pi/lyra/core.py` (daemon), `pi/lyra/qr.py`, `pi/lyra/cli.py`.
Tests: `python -m unittest discover -s pi/tests -t pi` (from the repo root). The player, API, QR
and offline tests (`test_player_*`, `test_api_*`, `test_qr.py`) run on any OS with FakeMPD and
the fake Bluetooth backend.

> Hardware playback (ALSA, bluez-alsa, real MPD decoding, gapless/crossfade audibility, the
> sleep fade) has **not** been tested on a Pi yet. The protocol client has only been tested
> against our fake MPD TCP server, which follows the documented protocol; it has not yet been
> run against a real `mpd`.

## 1. Engine choice: MPD vs GStreamer

| Criterion | MPD (chosen) | GStreamer (in-process, `playbin3`) |
|---|---|---|
| RAM on Pi 4 | ~10–20 MB RSS, separate process | `gst` + Python bindings (PyGObject) ~30–50 MB inside lyra-core |
| Gapless | Native (decoder pre-roll of the next song) | `about-to-finish` signal; easy to get wrong |
| Crossfade | `crossfade N` (+ MixRamp) | Needs two pipelines + volume automation |
| Formats | mp3/flac/wav/aac/ogg/opus via ffmpeg/libmad/flac | Same, through plugins |
| Outputs | Several ALSA outputs, switched at runtime (`enableoutput`) | Re-link the sink element |
| Resume | `state_file`, `restore_paused` | Ours to build |
| Fault isolation | A decoder crash does not take down the API/UI | Same process |
| Dependencies for us | None (text protocol over a socket, stdlib) | PyGObject (not stdlib) |

**Decision: MPD.** It is smaller, has gapless playback and crossfade built in, and keeps
lyra-core stdlib-only. The cost is the logical queue we keep in sync with MPD's queue (§2).

## 2. Queue model
* The **logical queue** is a list of track ids plus a context (`playlist:<id>`, `album:<name>`,
  `artist:<name>`, `library`, `favorites`). It is mirrored **1:1** into MPD's queue
  (URI = `tracks.rel_path`, relative to MPD's `music_directory` = `/var/lib/lyra/music`), so MPD
  position *i* is logical entry *i*. Duplicates are allowed; playlist order is exactly
  `playlist_tracks.position`.
* Unavailable entries are skipped when a context is resolved. If MPD rejects an `add`, the entry
  is dropped and then (a) marked `missing` when the file is gone, or (b) treated as "MPD's database
  is behind": an `update` is triggered and the track is not marked.
* Shuffle = MPD `random` (MPD picks the order and plays each track once per round). Repeat: `off` =
  `repeat 0 single 0`, `all` = `repeat 1 single 0`, `one` = `repeat 1 single 1`. `consume` is
  always 0.
* `previous` restarts the current track if more than 3 s have played; otherwise it goes to the
  previous track.
* MPD decoder errors (`status.error`) mark the track `corrupt`, remove it from both queues and
  playback continues. This is detected in the monitor's next `tick`.
* `POST /api/internal/library-changed` (after a sync) runs MPD `update`, re-exports the m3u8 files
  and deletes queue entries that became unavailable using `delete POS`, so playback is not
  interrupted and the position is kept.
* History: a play is recorded after **≥ 30 s or ≥ 50 %** of the track has been listened to,
  measured as real time spent playing (pause and seek do not count). The row is inserted when the
  threshold is crossed and its `duration_played_ms` is updated when the play ends. Each
  repeat-one loop counts as a new play.

## 3. Resume semantics
* Settings `player.state` (small) is written every 10 s while playing and on every change.
  `player.queue` is written only when the queue changes.
* At start, the queue is restored after dropping tracks that are no longer available, and the
  saved index is mapped onto the saved track. If the current track was dropped, the next track is
  used, at 0 s.
* Default: **restored paused**. MPD is left *stopped* (nothing reaches the speaker); the UI shows
  "paused at mm:ss". The first `play` uses `seek POS TIME` to start at the saved spot without a
  blip from 0:00. If MPD's own `state_file` already restored the same queue, MPD's position is
  used, and MPD is paused if it auto-resumed.
* Setting `player.resume_autoplay=true`: if the device was playing when it went down, playback
  continues automatically.
* MPD restart while lyra-core keeps running: an empty MPD queue is detected, the queue is
  re-pushed and left paused at the last known position. While MPD is unreachable the API keeps
  working (`mpd_connected:false`; player actions return `503 mpd_unavailable`). The monitor
  retries with backoff from 1 s to 30 s. After a failed connect the client fails fast for 1 s, so
  UI polling does not stack up connect timeouts.
* Output loss (Bluetooth drops): `OutputManager` calls `PlayerEngine.pause_for_output_loss()`.
  Nothing auto-plays afterwards.

## 4. Sleep timer, volume, crossfade, gapless
* Sleep timer: over the last 10 s the volume fades linearly (MPD `setvol`, about once per second
  from the monitor tick). Then playback pauses and the volume is restored. Cancelling during the
  fade restores the volume at once.
* Volume is stored in `player.volume` and applied with `setvol`. If the output has no mixer, the
  value is still stored and a warning is logged.
* **Gapless** is MPD's default for formats with accurate length (FLAC, WAV, Ogg, MP3 with
  LAME/Xing headers). Crossfade turns gapless off for those transitions, which is how MPD works.
  Crossfade 0–12 s (`player.crossfade_s`). MPD only crossfades when sample formats match.
* **Equalizer: deferred** (full evaluation and the v1.x plan: `docs/FEATURES.md` §3). Options evaluated:
  1. ALSA `alsaequal` (LADSPA `caps` Eq10) as a PCM wrapped around the analog device. It costs
     ~2–5 % CPU on a Pi 4 at 44.1 kHz and needs `libasound2-plugin-equal` and an `asound.conf`
     change (Agents 2 and 4). It does not apply to the bluealsa output unless a second wrapped PCM
     is added, and changing the curve needs `amixer -D equal` or writing `.alsaequal.bin`.
  2. MPD has no built-in EQ filter. A `filter` block with `ffmpeg`/`lavfi` (e.g. `equalizer=`)
     needs MPD built with the ffmpeg filter plugin, and changes require an MPD restart.
  Either way, presets would need OS-config work from other agents and real-hardware listening
  tests. For v1 we prefer a correct, bit-transparent path. Proposed for v1.x: `alsaequal` on the
  analog output only, behind setting `audio.eq_preset`.

## 5. Local API usage
Contract: `docs/LOCAL_API.md` (additive notes: `docs/CONTRACT_REQUESTS.md` CR-PL-*).
```sh
curl http://lyra.local/api/status
curl -X POST -H 'X-Lyra-Local: 1' -H 'Content-Type: application/json' \
     -d '{"context":"playlist:pl_abc","shuffle":true}' http://lyra.local/api/player/play
python3 -m lyra.cli status | play album:"Kind of Blue" | next | volume 40 | sleep 30 | output bluetooth
```
Security: `X-Lyra-Local: 1` is required on every non-GET request. No CORS headers are ever
sent. `Host` must be an IP literal, `localhost`, `lyra` or `*.local` (DNS-rebinding defence).
Optional PIN (`local_api_pin` → header `X-Lyra-Pin`; loopback is exempt). `/api/internal/*`
answers only on loopback. Bodies are limited to 64 KiB and must be strict JSON objects with no
unknown fields. Static files and artwork are protected against path traversal.

Running locally without a Pi:
`LYRA_ROOT=/tmp/lyra LYRA_MPD_BACKEND=fake LYRA_BLUETOOTH_BACKEND=fake LYRA_LOCAL_API_PORT=8080 python -m lyra.core`
(from `pi/`), then open http://127.0.0.1:8080/.

## 6. Local web UI
`pi/lyra/api/static/` holds `index.html`, `app.js` and `app.css`: about 31 KB, vanilla JS, no
build step, with a strict CSP (`script-src 'self'`). Screens: Now Playing (artwork, transport,
seek, volume, shuffle/repeat, output, sleep, crossfade), Library (search, songs, artists, albums,
favorites), Playlists, Speakers (output selector and Bluetooth scan/pair/connect/forget), and
Device (ID, claim code + QR or "linked to <owner>", storage, temperature, memory, diagnostics,
rescan). It polls `/api/status` every 2 s and inserts all server data with `textContent`.
Artwork is fetched with headers so it also works when a PIN is set.

## 7. QR encoder (`lyra/qr.py`)
Byte mode, ECC M, versions 1–10 (≤ 213 bytes), automatic mask selection. Verification
(`tests/test_qr.py`):
* Reed–Solomon output matches the published worked example.
* Format and version strings match the ISO tables.
* Every symbol passes structural checks and is round-tripped through an independent decoder in
  the test (RS syndromes = 0, payload equal).

Not yet verified: scanning with a phone camera or a third-party decoder.
