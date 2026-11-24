# LYRA feature evaluation

Owner: Agent 9 (Product). Each wishlist item is marked **implemented** (files checked by reading the
code), **partial**, **deferred** (with the reason, the RAM/CPU cost and an alternative) or
**rejected**. Rules applied: no new resident process on the Pi, nothing on the playback path that
needs the network, stdlib-only Python on the Pi, and the 250 MB idle budget (ARCHITECTURE §9).

> As in the rest of the docs, nothing on the Pi has been measured on real hardware yet. CPU/RAM
> figures are estimates.

## 1. Status of the wishlist

| Feature | Status | Where / why |
|---|---|---|
| Equalizer | **deferred** | See §3. Needs OS audio config and MPD restarts, and must be checked by ear on hardware. |
| Crossfade | implemented | MPD `crossfade` 0–12 s: `PlayerEngine.set_crossfade` (`pi/lyra/player/engine.py`), `POST /api/player/crossfade`, local UI selector `np-xfade`. Setting `player.crossfade_s`. |
| Gapless | implemented | MPD default plus `gapless_mp3_playback "yes"` (`pi/os/mpd/mpd.conf`); bluealsa `--keep-alive=5` bridges track changes over BT (`docs/AUDIO.md` §5). Crossfade > 0 replaces gapless on those transitions. |
| Sleep timer | implemented | `PlayerEngine.set_sleep_timer`: 10 s linear fade, then pause and restore the volume. `POST /api/player/sleep`, `sleep_timer_ends_at` in PlayerState, local UI `np-sleep`. |
| Favorites | partial | On the device: `favorites` table, `POST/DELETE/GET /api/favorites`, play context `favorites`, ♡ in the local UI (`pi/lyra/player/library.py`). **Not synced** to the cloud (the cloud API has no favorites). Deferred: a `favorites` change entity in the sync protocol (cloud + Pi + web, a contract change). |
| Recently played | implemented | Pi: `play_history` (≥ 30 s or ≥ 50 % played), `GET /api/history`; reported in the heartbeat `recent_plays`. Cloud: `GET /library/recent` → web Dashboard "Recently played". The local UI has no history screen yet (small, see §4). |
| Playback resume | implemented | `player.state` / `player.queue` settings (CR-PL-1), restore paused by default, `player.resume_autoplay` (`engine.py` restore, `docs/PLAYER.md` §3); MPD `state_file` + `restore_paused yes`. |
| Local web interface | implemented | `pi/lyra/api/static/` (vanilla JS, ~32 KB, strict CSP) served by lyra-core; works with no internet. |
| lyra.local | implemented | Image hostname `lyra` + Avahi `_http._tcp` on port 80 (`pi/os/avahi/lyra-http.service`); `Host` allow-list includes `*.local` (`server.py host_allowed`). |
| Temperature monitoring | implemented (extended here) | `cpu_temp_c` from sysfs (`pi/lyra/device/system.py`), in `/api/status` and every heartbeat. **New:** `throttled` flag (sysfs `get_throttled`, `vcgencmd` fallback cached 60 s), "Running hot" badge at ≥ 75 °C and "Throttled" badge in the local UI (`app.js renderDevice`) and the web (`DevicesPage.tsx`, `DeviceDetailPage.tsx`, `web/src/lib/misc.ts systemWarnings`). Diagnostics: `check_temperature` / `check_throttling` (`pi/lyra/tools/diagnostics.py`). |
| Storage monitoring | implemented (extended here) | Pi: `storage_metrics` (disk total/free, music bytes; walk cached 60 s) in status and heartbeat; web System card with a progress bar that turns red below 10 % free. Cloud: `/library/stats`. **New:** `format_bytes` (CR-WEB-1), so Settings → Storage shows real bytes per format. |
| Automatic recovery | implemented | `Restart=always` on both services, `WatchdogSec=30` on lyra-core (`pi/os/systemd/lyra-core.service`), DB integrity check with automatic restore from the newest backup (`pi/lyra/db.py`), MPD reconnect with backoff and queue re-push (`docs/PLAYER.md` §3), BT reconnect 5/15/60 s then every 5 min (`docs/AUDIO.md` §7), downloads resume with `Range` and backoff (`pi/lyra/sync/downloader.py`), auto re-registration after the cloud deletes the device. |
| Software updates | partial | `sudo lyra update <dir|tarball|https-url> [--sha256]`: backup first, keeps `/opt/lyra.prev`, rolls back automatically if lyra-core is not up within 60 s (`deployment/installation/update.sh`). **Deferred:** automatic/OTA updates (needs a signed release channel and a cloud "update available" flag. Unattended code changes on an appliance with no screen need signing first). Debian packages update through `apt` as usual. |
| Backup / restore | implemented (device) | `lyra-backup.timer` daily at 04:20, `VACUUM INTO` → `backups/lyra-YYYYmmdd.db`, 7 kept, plus an identity copy; `lyra restore` keeps a `pre-restore` copy (`pi/lyra/tools/backup.py`). Cloud data: D1 Time Travel + R2 (Cloudflare side, see `docs/CLOUD.md`). **Deferred:** a user-facing "export my library" archive (the music files are already in R2, and playlists export as m3u8/json). |
| Smart playlists | implemented | Cloud-materialized rules (`cloud/worker/src/routes/playlists.ts`, CL-4), web `SmartRuleEditor.tsx`. Devices see plain ordered `track_ids`, so the Pi pays no CPU for rules. |
| Global search | implemented | Web: command palette (`web/src/components/layout/SearchPalette.tsx`) over tracks (`GET /tracks?q=`), artists, albums and playlists. Local UI: library search (`GET /api/tracks?q=`). Not full-text (LIKE). That is enough for one-user libraries of up to ~50 k tracks. |
| Multi-device support | implemented | One account, many devices: `GET /devices`, per-device name, deletion policy, state, commands and sync reports (`cloud/worker/src/routes/devices.ts`). Every device mirrors the whole library. **Deferred:** per-device library subsets (selective sync). It would need a per-device filter in `/device/sync/changes` and a UI, and is only useful once libraries exceed the SD card. |
| Playlist import / export | implemented | Cloud `POST /playlists/import` (m3u8/json, match by `#EXTINF` / filename) and `GET /playlists/:id/export`; web Import dialog and the "Export .m3u8/.json" menu entries (`PlaylistsPage.tsx`, `PlaylistDetailPage.tsx`). Pi: every playlist is exported as m3u8 under `playlists/` (`Library.export_playlists`). |
| Storage management | implemented | Download free-space guard: keep ≥ 500 MB or 5 % free, otherwise "storage full" and retry later (`downloader.py`). Deletion policy keep/mirror per device. Web duplicates finder (`DuplicatesPage.tsx`, `GET /library/duplicates`), track delete, content-addressed dedupe on the Pi. |
| Artwork management | implemented (extended here) | Cloud: `PUT/DELETE /tracks/:id/artwork` and `/playlists/:id/artwork` (both return the entity, CR-WEB-2), web Track and Playlist dialogs. Pi: content-addressed artwork sync and GC (`pi/lyra/sync/engine.py _gc_artwork`). **New:** embedded cover art of `music/local/` files (§2). |
| QR registration | implemented | Pure-Python QR encoder (`pi/lyra/qr.py`), `GET /api/device/qr.svg` → `https://music.leyth.dev/devices/claim?code=…`, web deep link pre-fills the code (`ClaimDevicePage.tsx`). Not yet scanned with a phone camera (`docs/PLAYER.md` §7). |
| First-boot setup | implemented | `lyra-firstboot.service` → `pi/lyra/device/firstboot.py` (dirs, identity, secret, DB). `lyra-wifi-import` turns `/boot/firmware/lyra-wifi.txt` into a NetworkManager connection and shreds the file (`docs/FIRST_BOOT.md`). |
| Diagnostics | implemented | `GET /api/diagnostics` (local UI "Run"), `lyra diag [--offline]` (`pi/lyra/tools/diagnostics.py`: MPD, BT adapter, bluealsa, disk, DB integrity, route, DNS, cloud, temperature, throttling, memory). Web shows the reported device errors and sync reports. |
| Automatic Wi-Fi reconnection | implemented | NetworkManager `autoconnect-retries-default=0` (retry forever) and `wifi.powersave=2` (`pi/os/network/NetworkManager-lyra.conf`). lyra-sync backs off and recovers by itself. Playback never depends on it. |

## 2. Implemented in this pass

| Item | Files | Tests |
|---|---|---|
| CR-WEB-1 `format_bytes` | `cloud/worker/src/routes/library.ts`, `shared/api-types/src/index.ts`, `web/src/pages/SettingsPage.tsx` | `cloud/worker/test/tracks.test.ts`; `web/src/pages/pages.test.tsx` "Settings storage" (bytes, and the fallback to track counts) |
| CR-WEB-2 playlist artwork `{playlist}` | docs only (`docs/API.md`). The Worker already did it. | existing `playlists.test.ts` |
| CR-PL-2 `Config.local_api_pin` | `pi/lyra/config.py`, `pi/lyra/api/server.py load_pin`, `pi/os/lyra/lyra.conf` (commented key), `pi/lyra/api/static/app.js` (PIN prompt: one at a time, stale PIN forgotten, ≤ 3 retries) | `pi/tests/test_api_server.py PinConfigTests` |
| Local-file artwork | `pi/lyra/player/artwork.py` (new), `pi/lyra/player/library.py scan_local` | `pi/tests/test_artwork.py` (synthetic ID3v2.2/2.3/2.4, unsync, FLAC PICTURE, front-cover choice, malformed files, scan integration and backfill) |
| Temperature / throttling | `pi/lyra/device/system.py throttled_now`, `pi/lyra/sync/agent.py`, `app.js`/`app.css`, web `lib/misc.ts`, `DevicesPage.tsx`, `DeviceDetailPage.tsx` | `pi/tests/test_system.py`, `test_sync_agent.py`, `cloud/worker/test/devices.test.ts`, web "Device health warnings" |

Local artwork details: the stdlib parser reads only the ID3 tag (capped at 8 MiB) or walks FLAC
metadata block headers with seeks, so memory is bounded by one picture (≤ 5 MiB). The image type
comes from the magic bytes (JPEG/PNG/WebP), never from the file's MIME string. A changed file
re-extracts its artwork. Tracks scanned before this feature are backfilled once per lyra-core run.
Files without artwork are not parsed again until the next restart. Orphaned artwork files are
removed by lyra-sync's artwork GC.

## 3. Equalizer: evaluation and decision (deferred to v1.x)

| Option | Availability (Debian 12/13, arm64) | CPU on Pi 4 (estimate) | Applies to | Changing the curve | Problems |
|---|---|---|---|---|---|
| A. ALSA `alsaequal` (`type equal`) with LADSPA `caps` Eq10 (10-band, IIR) | `libasound2-plugin-equal` + `caps` in Debian main | 10 biquads × 2 ch × 44.1 kHz ≈ 1 M biquad/s, plus S16↔float conversion: **~1–3 % of one A72 core**. RSS +1–2 MB inside MPD | One PCM only. Analog would need `pcm.lyra_eq_analog`. Bluetooth would need a second wrapped bluealsa PCM (`slave.pcm "bluealsa:…"`), which adds a `plug` conversion on the BT path | `amixer -D equal cset` on the plugin's ctl, stored in a `controls` file. Must be `/var/lib/lyra/alsaequal.bin` because of `ProtectSystem=strict`. Applied live, no MPD restart | It is always in the path once `mpd.conf` points at it (not zero cost unless the output device is switched back, which needs an MPD restart). Known to fail with some sample formats unless wrapped in `plug`. Extra moving part on the BT path, which is already the fragile one |
| B. MPD `filter { plugin "ffmpeg" graph "equalizer=…" }` (MPD ≥ 0.22) attached to an output with `filters "eq"` | Only if Debian's `mpd` was built with libavfilter (`mpd --version` → "Filters: ffmpeg"). To be verified on the image | Similar to A for a few `equalizer` biquads; libavfilter adds ~3–6 MB RSS when loaded | Both outputs (filters are per output) | Config only: every preset change needs an **MPD restart** (audible gap, queue restored by lyra-core) | Restart per change is bad UX; dependency on the build options |
| C. Our own DSP in lyra-core | — | Python per-sample DSP is impossible at 44.1 kHz | — | — | Rejected |

**Decision: deferred.** Both A and B work by changing `pi/os/mpd/mpd.conf`, `asound.conf`,
`packages.txt` and the image (owned by Agents 2 and 4). Neither can be verified without the
hardware listening test (`docs/AUDIO.md` §10), and v1 deliberately ships a bit-transparent path
(software volume only). The cost when off is zero only if the EQ PCM is *not* in the output chain,
which means switching `device` in `mpd.conf` (an MPD restart) when the user turns it on or off.

**v1.x plan (option A, analog first):**
1. `packages.txt`: `libasound2-plugin-equal caps`.
2. `asound.conf`: `ctl.lyra_eq { type equal controls "/var/lib/lyra/alsaequal.bin" }` and
   `pcm.lyra_eq_analog { type plug slave.pcm { type equal controls "/var/lib/lyra/alsaequal.bin" slave.pcm "plughw:CARD=Headphones,DEV=0" } }`.
3. Setting `audio.eq_preset` (`off` default | `bass` | `vocal` | `treble` | `custom`). When it is
   not `off`, `lyra.audio.alsa` writes the 10 band values with `amixer -D lyra_eq cset` (live).
   Switching between `off` and on rewrites an `mpd.conf.d` include that selects the device, then
   restarts MPD. lyra-core already re-pushes the queue paused after an MPD restart.
4. Measure CPU with `pidstat -p $(pidof mpd) 5` with the EQ off and on (procedure step H10).
   Add Bluetooth only if analog is clean.

## 4. Future ideas (ranked by value / cost)

| # | Idea | Value | Cost | Notes |
|---|---|---|---|---|
| 1 | **Favorites sync** (cloud `favorites` entity in the change feed, ♡ in the web) | High: favorites made on the device are invisible in the web | Medium: one D1 table, one change entity, Pi upsert, web toggle | No Pi runtime cost. Needs a contract revision (API.md, api-types, schema). |
| 2 | **Local UI "Recently played" and "Storage" screens** (`/api/history` already exists; per-format bytes from `tracks` locally) | Medium | Low: vanilla JS only, no API change | Offline-first value: works with no cloud at all. |
| 3 | **ReplayGain** (MPD `replaygain "album"` + setting `player.replaygain`) | Medium-high for mixed libraries (loudness jumps) | Low: MPD built-in, one `replay_gain_mode` command | Near-zero CPU. Needs tags (the cloud already stores files byte-exact). |
| 4 | **Equalizer v1.x** (§3) | Medium | Medium: OS config + hardware test | Analog first. |
| 5 | **Signed OTA updates** (cloud "update available" flag in the heartbeat + `lyra update https://… --sha256` driven by lyra-sync, with user confirmation in the web) | Medium (fleet hygiene) | High: signing keys, release pipeline, rollback already exists | Never automatic without a signature check. |
