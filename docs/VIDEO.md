# LYRA videos (device side, stream C)

A hidden video section: short personal videos played **on the 3.5" panel** (or HDMI), with sound
on the current LYRA output. It is not advertised anywhere. To open it:

* **Touchscreen:** tap the Settings tab 5 times within 3 s.
* **Local web UI / LYRA Web:** press Backspace 5 times within 3 s with no text field focused.

Nothing has been run on a Raspberry Pi or a physical panel yet. Every fps figure below is either
arithmetic or a measurement on a PC (labelled), never a hardware result.

## 1. Components

| Piece | Where | Role |
|---|---|---|
| `lyra.video.store` | lyra-core, lyra-sync, lyra-video | files under `/var/lib/lyra/videos/{originals,ready,thumbs,tmp}`, table `videos` (created with `CREATE TABLE IF NOT EXISTS`, `schema.sql` unchanged), storage guard, settings |
| `lyra.video.transcode` | lyra-video | single queue worker: ffprobe + ffmpeg panel profile + thumbnail |
| `lyra.video.player` | lyra-video | decoder → frame pacer → framebuffer; audio ffmpeg → ALSA; overlay |
| `lyra.video.control` | lyra-video ⇄ lyra-core | JSON-line socket `/run/lyra-video/control.sock` (0660, group lyra) |
| `lyra.api.routes_video` | lyra-core | `/api/videos/*` (§5) |
| `lyra.sync.videos` | lyra-sync | cloud feed `videos` / `deleted_video_ids`, downloads (§6) |
| `lyra.screen.videos` | lyra-screen | Videos page, tap forwarding, end detection, "Resume music?" |
| `static/videos.js` + `videos.css` | browser | `window.lyraVideos.open()`: full-screen panel |
| `lyra-video.service` | systemd | `python3 -m lyra.video`, user `lyra`, groups `video audio bluetooth` |

```
 upload (web) ──► lyra-core ──► originals/<id>.<ext> ──kick──► lyra-video transcoder ──► ready/<id>.mp4 + thumbs/<id>.jpg
 LYRA Web ──► cloud ──► lyra-sync ──► originals/ ──kick──┘
 play (screen/web) ──► lyra-core ──socket──► lyra-video player ──► /dev/fbN (panel)   + ffmpeg ──► ALSA (jack | bluez-alsa)
                                                      ▲ taps: lyra-screen ──► POST /api/videos/player/tap
```

States: `downloading` (cloud copy not here yet) → `processing` (waiting for / in the transcoder,
`progress` 0–100) → `ready` | `failed` (`error` says why).

## 2. Storage

* Ids: `vid_<20 base32>` for local uploads, the cloud's ids for synced videos.
* The original is kept (HDMI playback, future re-transcodes); the panel copy is small
  (480×320 H.264 CRF 26 at ≤ 15 fps — typically a few MB per minute, depending on content).
* **Storage-full rule** = the music downloader's: after writing, at least max(500 MB, 5 % of the
  filesystem) must stay free. Uploads also obey `video.max_upload_bytes` (default 2 GiB). Both are
  checked **before a single byte of the body is read**, using the declared `Content-Length` plus
  headroom for the panel copy (¼ of the size, 16 MB–512 MB). The list reports `free_bytes`,
  `max_upload_bytes` and the effective `upload_limit_bytes`.
* Uploads stream to `tmp/<id>.part` (fsync, atomic rename). A client abort, a disk error or
  content that is not mp4/mov/m4v/mkv/webm (magic bytes) deletes the partial file.
* Deleting a local video removes its row and all its files. Cloud videos are renamed/deleted in
  LYRA Web (the device follows on the next sync; local `PATCH`/`DELETE` answer `409`).
* Settings (rows in the `settings` table, *not* keys of `DEFAULT_SETTINGS`, so `GET /api/settings`
  never shows them): `video.max_upload_bytes`, `video.panel_fps` (15), `video.av_offset_ms`
  (`{"analog":0,"bluetooth":200}`), `video.output` (`panel|hdmi`), `video.volume` (80),
  `video.pin_hash`.

## 3. Transcoding

One worker thread inside lyra-video polls `processing` rows (every 30 s, or immediately on `kick`
from lyra-core / lyra-sync). Exact command lines (verified with ffmpeg 7.1.5 from Debian trixie,
`pi/tests/test_video_ffmpeg.py`):

```
ffprobe -v error -print_format json -show_format -show_streams IN
nice -n 19 ionice -c3 ffmpeg -nostdin -hide_banner -loglevel error -nostats -y -threads T -i IN \
  -map 0:v:0 -map 0:a:0? -sn -dn \
  -vf scale=480:320:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=bilinear,pad=480:320:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,fps=15 \
  -c:v libx264 -preset veryfast -crf 26 -profile:v main -pix_fmt yuv420p -g 30 -threads T \
  -c:a aac -b:a 128k -ac 2 -ar 48000 -movflags +faststart -progress pipe:1 -f mp4 tmp/<id>.ready.mp4
nice -n 19 ionice -c3 ffmpeg -nostdin -hide_banner -loglevel error -y -ss <10 % of duration> -i IN \
  -frames:v 1 -vf scale=160:-2 -q:v 4 -f image2 tmp/<id>.jpg
```

* `T` = 1 while music plays (`GET /api/player` on lyra-core), else 2. While a video **plays**, the
  running ffmpeg is SIGSTOPped and continued afterwards.
* `fps=CAP` is only added when the source is faster than `video.panel_fps` (never raised).
  Without an audio stream: `-an`. Rotated phone videos are auto-rotated by ffmpeg.
* Resumable: a row stays `processing` until the result is renamed into `ready/`, so a restart
  re-runs it. After 3 interrupted attempts the row becomes `failed` ("interrupted repeatedly").
  Failures carry the reason (`not a playable video: …`, `ffmpeg failed: …`, `ffmpeg is not
  installed …`). A video deleted or replaced during its transcode is discarded.

Measured **on this development PC in Docker debian:trixie (x86-64, 16 threads), not on a Pi**:
a 4 s 640×360 30 fps clip took 0.5 s; a 20 s 1080p30 `testsrc2` clip took 3.5 s with
`-threads 1` (5.7× realtime) and 2.1 s with `-threads 2` (9.4×). A Pi 4 is several times slower
and real camera footage is harder to encode than test patterns: expect transcodes on the Pi to be
**slower than real time** for 1080p sources. Measure there (§8).

## 4. Playback and the SPI bandwidth

The panel (ILI9486 via fbtft, `dtoverlay=piscreen,speed=16000000`) receives every pixel over SPI:

```
one frame = 480 × 320 px × 16 bit = 2 457 600 bit = 307 200 bytes
16 MHz SPI ≈ 2.0 MB/s  →  16 000 000 / 2 457 600 ≈ 6.5 full frames/s   (theoretical upper bound)
```

The real ceiling is lower: the SPI clock is derived from the core clock with an even divider (a
request of 16 MHz can end up slightly below), fbtft adds command bytes and its deferred-I/O delay,
and the CPU must decode in parallel. Higher clocks would give, *if the panel accepts them* (many
of these boards are unreliable above ~24–32 MHz; untested): 24 MHz ≈ 9.8 fps, 32 MHz ≈ 13.0 fps,
40 MHz ≈ 16.3 fps, 48 MHz ≈ 19.5 fps. Raising `speed=` is the lead's/owner's decision (config.txt);
measure with `--bench` first.

That is why the panel profile caps at 15 fps (enough headroom for a faster clock) and why the
player is built to **drop frames instead of drifting**:

* `ffmpeg -ss POS -i ready.mp4 -map 0:v:0 -an -vf scale…,pad…,fps=F -pix_fmt rgb565le -f rawvideo pipe:1`
  produces exact 307 200-byte RGB565 frames (`bgr0` for a 32 bpp HDMI framebuffer).
* Frame *i* is due at `t0 + offset + i/F` on the monotonic clock. Early → sleep; more than one
  frame interval late → dropped (counted). Frames are written whole (`pwrite` at offset 0, no
  dirty bands: video changes everywhere) and, on fbtft panels, followed by `fsync`, which flushes
  fbdev deferred I/O, so "frames written" means "frames handed to SPI". If the driver does not
  support fsync, plain writes are used.
* `GET /api/videos/player` reports `fps_target`, `fps_actual` (frames written per second over the
  last 2 s), `frames_written`, `frames_dropped`; the journal gets a line every 10 s:
  `video fps: 6.1 written/s (target 15.0), … dropped`.

**Audio** — `ffmpeg -ss POS -i ready.mp4 -map 0:a:0 -vn -af [adelay=…,]volume=V -ac 2 -f alsa DEV`
to the output lyra-core is using (`GET /api/audio`): analog → `plughw:CARD=Headphones,DEV=0`,
Bluetooth → `bluealsa:DEV=<address>,PROFILE=a2dp`. The sound card paces the audio. **A/V offset**
`video.av_offset_ms` per output (default 0 jack / 200 ms Bluetooth): > 0 delays the picture,
< 0 delays the sound (`adelay`). Adjust with `PATCH /api/videos/settings {"av_offset_ms":
{"bluetooth":250}}`. Volume (0–100, linear `volume` filter) restarts only the audio process at
the current position.

**Pause / resume / seek** stop both processes and restart them at the position (ffmpeg input
seeking is frame accurate when decoding). SIGSTOP was not used: it would leave ALSA/bluez-alsa in
an underrun state and the two streams would drift. Paused seeks show the new frame.

**Music:** before the first frame the player asks lyra-core whether music plays, pauses it
(`POST /api/player/pause`, loopback, `X-Lyra-Local: 1`) and remembers `music_was_playing`. The flag
stays set across several videos until a UI answers "Resume music?" (`POST
/api/videos/player/music {resume}`; `true` resumes MPD).

**Overlay** (pygame off-screen + Lucide icon font, drawn into a 44-px top band and a 96-px bottom
band that replace those rows of each frame): tap shows the controls, a tap outside the controls
hides them, they hide by themselves after 4 s while playing. Controls: back (stops), −10 s,
play/pause, +10 s, seek bar (tap position), volume −/+. Targets ≥ 44 px. Without pygame the video
still plays (no overlay).

**HDMI** (`video.output = hdmi`, best effort): if a non-fbtft framebuffer exists (e.g.
`vc4drmfb`), the *original* is decoded at that framebuffer's size (≤ 30 fps) and written there;
the panel shows the controls permanently ("Playing on HDMI"). With the KMS driver the fbdev
emulation only shows something when no other client (console, X) owns the display; untested.

**lyra-screen** stops presenting while `app.video_active` is true and forwards taps
(`lyra.screen.videos.forward_tap`). `lyra.screen.videos.poll` (once a second) sees
`idle|ended|error`, repaints the whole UI and offers "Resume music?" if needed.

## 5. Local API (lyra-core, `routes_video.py`)

All non-GET requests need `X-Lyra-Local: 1` (and `X-Lyra-Pin` when the local API PIN is set, as
everywhere). Every non-GET endpoint is a raw route (`route_raw`), the only kind of handler that
gets the request headers, so `DELETE` must carry a body (e.g. `{}`) for its Content-Length.

| Method | Path | Body / response |
|---|---|---|
| GET | `/api/videos` | `{items:[{id,title,source,format,state,error,progress,duration_ms,size_bytes,width,height,has_thumb,created_at,updated_at}], pin_enabled, total_bytes, free_bytes, reserve_bytes, video_bytes, max_upload_bytes, upload_limit_bytes}` |
| POST | `/api/videos/upload?filename=<name>[&title=]` | raw body, `Content-Length` required → `201` video. `413 payload_too_large`, `507 storage_full`, `415 unsupported_media_type` (extension or content), `400` incomplete body — all before/while streaming, partial file removed |
| PATCH | `/api/videos/<id>` | `{title}` (1–200 printable) → video; cloud videos `409` |
| DELETE | `/api/videos/<id>` | `{}` → `{id,deleted:true}`; stops it first if it is playing; cloud videos `409` |
| GET | `/api/videos/<id>/thumb` | `image/jpeg` or `404` |
| POST | `/api/videos/<id>/play` | `{position_ms?}` → player status; `409` not ready/failed, `503` lyra-video down |
| GET | `/api/videos/player` | `{state:"idle|playing|paused|ended|error", video_id, title, position_ms, duration_ms, music_was_playing, volume, output, audio_output, av_offset_ms, controls_visible, fps_target, fps_actual, frames_written, frames_dropped, audio_error, error, available}` (`available:false` when lyra-video is down; `title` omitted while locked) |
| POST | `/api/videos/player/pause` · `resume` · `stop` | `{}` |
| POST | `/api/videos/player/seek` | `{position_ms}` or `{delta_ms}` |
| POST | `/api/videos/player/volume` | `{volume:0-100}` or `{delta}` |
| POST | `/api/videos/player/tap` | `{x,y}` (panel pixels) → status + `action` (`show|hide|back|toggle|rewind|forward|seek|vol_down|vol_up`) |
| POST | `/api/videos/player/music` | `{resume:bool}` — answer to "Resume music?" (addition to the contract) |
| POST | `/api/videos/pin` | `{pin:"4-8 digits"|null, current_pin?}` → `{pin_enabled, token?}`; changing/removing needs `current_pin` |
| POST | `/api/videos/unlock` | `{pin}` → `{pin_enabled, token, expires_in}`; `401 wrong_pin`, `429 rate_limited` + `Retry-After` |
| GET / PATCH | `/api/videos/settings` | `{panel_fps 1-30, output, av_offset_ms:{analog,bluetooth} ±2000, max_upload_bytes, volume}` (addition) |

**PIN** (optional): stored as `pbkdf2_sha256$120000$<salt>$<hash>`; `unlock` returns a random token
valid 15 min after its last use, kept in lyra-core's memory only. Send it as header
`X-Lyra-Videos-Token` (POST/PATCH/DELETE) or `?t=<token>` (GET; JSON GET handlers receive no
headers). Missing/expired → `401 videos_locked`. Player status/controls stay open (whoever stands
at the panel controls the running video). Throttle: 5 wrong PINs → 60 s lock, doubling per
further lockout up to 1 h; 30 failures in 10 min from anywhere → everyone locked 5 min. Raw
handlers do not get the client address from the server yet, so all clients currently share one
bucket (stricter; see the integration note). Forgotten PIN: `sudo -u lyra python3 -m lyra.video
--reset-pin` (with `PYTHONPATH=/opt/lyra/current`, `LYRA_CONFIG=/etc/lyra/lyra.conf`).

## 6. Sync (cloud videos)

* Change feed pages may carry `videos` and `deleted_video_ids` (contract). Old clouds omit them;
  then nothing happens, and a full snapshot never deletes videos.
* **Mirror, unlike music:** a video deleted in the cloud is deleted on the device (row + original
  + panel copy + thumbnail), whatever `sync.deletion_policy` says. A full snapshot removes cloud
  videos missing from it. Exception (as for playlists): the first full snapshot after the device
  was removed/re-claimed (safe mode) deletes nothing; downloaded videos become local ones.
* New or changed (`sha256`) videos are queued (`state=downloading`); title changes are applied
  without a download.
* Downloads reuse the music machinery: `GET /api/v1/device/videos/<id>/file` with
  `Range: bytes=N-` resume from `videos/tmp/dl-<id>.part`, size + SHA-256 verification, fsync and
  atomic rename into `originals/`, the same storage-full reserve (retry after 30 min), backoff
  30 s·2ⁿ, 3 failed verifications → `failed`. **Music first:** videos download only when no music
  item is due, and a video download stops (keeping its partial file) as soon as a new sync is
  requested. A finished download becomes `processing` and lyra-video is kicked.
* The cloud sync report body is unchanged; `SyncResult` / `logs/sync-report.json` gain
  `videos_upserted`, `videos_deleted`, `videos_downloaded`, `videos_pending`.

## 7. Security and resources

* No route, page text or settings key outside the section mentions videos (tested for
  `/api/settings` and `/api/status`).
* lyra-video runs as `lyra` (groups video, audio, bluetooth), `NoNewPrivileges`, `ProtectSystem=strict`,
  `DeviceAllow=char-fb rw` + `char-alsa rw`, `MemoryMax=320M` (the daemon plus ffmpeg children;
  not measured on a Pi).
* Server data is validated before any path is built (ids, sha256, format whitelist, size); stored
  relative paths are resolved and refused outside `videos/`.

## 8. Measuring on the device (for the lead / owner)

1. Framebuffer throughput (stop the UI so nothing else writes; the panel flashes red/blue):
   ```
   sudo systemctl stop lyra-screen lyra-video
   sudo -u lyra env PYTHONPATH=/opt/lyra/current python3 -m lyra.video --bench 60
   sudo systemctl start lyra-video lyra-screen
   ```
   It prints two lines: *write only* (userspace copy; fbtft may coalesce several writes into one
   SPI transfer, so this can exceed what the panel shows) and *write + fsync* (each frame flushed
   to the panel — **this is the panel fps**). Expected from the arithmetic above: ≤ 6.5 at 16 MHz.
   `--fb /dev/fbN` selects another framebuffer (e.g. HDMI); `--sync` / `--no-sync` run one mode.
2. Real playback: play a video, then `curl -s http://127.0.0.1/api/videos/player` (look at
   `fps_actual`, `frames_dropped`) or `journalctl -u lyra-video | grep "video fps"`.
3. Transcode speed: upload a typical phone video and read `journalctl -u lyra-video | grep
   transcoded` (`… in N s (X.Xx realtime …)`).
4. A/V sync: play a clip with a visible clap/beep on jack and on Bluetooth and adjust
   `av_offset_ms` with `PATCH /api/videos/settings`.

## 9. Tests

```
python -m unittest discover -s pi/tests -t pi -p "test_video*.py"      # Windows/Linux; UI tests need pygame
docker run --rm -v "$PWD:/src" -w /src/pi debian:trixie bash -c \
  "apt-get update -qq && apt-get install -y -qq ffmpeg python3 >/dev/null && python3 -m unittest -v tests.test_video_ffmpeg"
```

`test_video_store` (storage, guard, PIN, transcoder with a fake runner), `test_video_player`
(fake framebuffer file, injected clock: pacing, frame dropping on a slow panel, A/V offset, music
pause, controls, socket), `test_video_api` (real local API server + control socket), `test_video_sync`
(FakeCloud: add, resume, verify, storage full, mirror delete, old cloud, safe mode),
`test_video_screen` (touchscreen page, play, tap forwarding, end → "Resume music?", PIN keyboard),
`test_video_ffmpeg` (real ffmpeg: transcode, letterbox, faststart, thumbnail, decode, real-time play).

## 10. Known gaps (hardware)

* Panel fps, SPI clock reality, fsync behaviour of fbtft, overlay colours: unmeasured.
* Whether MPD releases the ALSA device on pause: if `plughw:CARD=Headphones` stays busy, the video
  plays without sound and `audio_error` says "Device or resource busy". Then MPD needs to close its
  output on pause (or a dmix device for both). Bluetooth via bluez-alsa allows several clients.
* HDMI path with KMS fbdev emulation: untested.
* Transcoding speed on a Pi 4 and thermal behaviour during long transcodes: unmeasured.
