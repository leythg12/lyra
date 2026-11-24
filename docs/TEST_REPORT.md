# LYRA v1 — Test report

Owner: Agent 10 (Integration & Release). Date: **2026-11-24**. Host: Windows 11 Pro, Python 3.14,
Node 24, wrangler 4.167.0 (local workerd, local D1 + R2). Everything below was actually run;
nothing here was performed on a Raspberry Pi.

## 1. Unit / component suites

| Component | Command (from repo root unless noted) | Result |
|---|---|---|
| Cloud Worker | `cd cloud/worker && npx vitest run` | **53 passed** (7 files), 0 failed |
| Cloud Worker types | `cd cloud/worker && npx tsc --noEmit` | 0 errors |
| Pi (core, player, audio, BT, sync, OS tools) | `python -m unittest discover -s pi/tests -t pi` | **305 tests OK** (1 skipped) |
| Web | `npm --prefix web test` | not run by Agent 10 (the Web agent was still working in `web/`) |

The Worker count includes the new `test/entry.test.ts` (fix F-1 below).

## 2. End-to-end simulation

Command: `python tests/e2e/run_e2e.py` (add `--keep` to keep logs, the Pi root and the wrangler
state). Runtime ≈ 2 min 10 s. Final run: **18/18 PASS**.

What runs: real `wrangler dev` (fresh `--persist-to` temp dir, migrations applied with
`wrangler d1 migrations apply --local`, placeholder `--assets` dir, `ALLOW_SIGNUP=true`), real
`python -m lyra.device.firstboot`, real `python -m lyra.core` (`mpd_backend=fake`,
`bluetooth_backend=fake`, local API on a free port) and real `python -m lyra.sync` pointing at
`http://127.0.0.1:<port>` (plain HTTP is accepted only for loopback hosts). All interaction goes
through the public cloud API, the local API and a read-only view of the Pi's SQLite DB.
"Disconnect internet" = kill wrangler; "reboot" = hard kill (`taskkill /T /F`) of lyra-core and
lyra-sync, then start both again.

| # | Step | Observed |
|---|---|---|
| 1 | wrangler dev + D1 migrations (fresh state) | PASS — 0001 + 0002 applied, `/api/v1/auth/me` → 401 |
| 2 | firstboot generates a unique LYRA ID | PASS — `LYRA-<UUIDv4 upper>` format; second run idempotent, same ID |
| 3 | core + sync start, device registers, claim code in `GET /api/status` | PASS — `claimed:false`, `XXXX-XXXX` code, `claim_url` on the cloud URL, QR SVG served |
| 4 | user signup (X-Lyra-Client, cookie jar) | PASS — 403 without header; 201 with it; owner; `/auth/me` via cookie |
| 5 | claim device with the code | PASS — Pi sees the claim on the next heartbeat (≈14 s), owner name + device name adopted; code reuse rejected |
| 6 | upload 4 MP3 (ID3v2.4 + MPEG-1 Layer III frames) + 1 FLAC, binding mode: create → part URLs → PUT → record → complete | PASS — formats sniffed mp3×4/flac; identical re-upload ⇒ `duplicate:true`; non-audio `.mp3` ⇒ 415 |
| 7 | two playlists, specific order with duplicate entries | PASS — cloud returns the exact order |
| 8 | sync: `sync_now` via `POST /devices/:id/commands` (+ heartbeat revision) | PASS — command `done`, 5 files downloaded |
| 9 | files content-addressed with correct sha256; playlist order on Pi | PASS — `music/cloud/<sha[0:2]>/<sha>.<ext>`, sha256 re-hashed; `playlist_tracks` == cloud order incl. duplicates; local API same; m3u8 exported |
| 10 | disconnect internet (stop wrangler) | PASS — Pi `cloud_online:false`, lyra-sync still running |
| 11 | offline: pair fake BT headphones, output bluetooth, play playlist 1 | PASS — paired+connected, output bluetooth, `playing`, queue == playlist order, position advances |
| 12 | offline: output analog, play playlist 2 | PASS — output analog, start_index 1, volume 42, next → duplicate entry, paused at ≈1.5 s |
| 13 | reboot without internet (hard kill + restart core/sync) | PASS — same device ID, still claimed, library (5) + playlists intact, resume `paused` at idx 2 / same position (±1 s) / vol 42 / analog, playback works offline |
| 14 | lyra-sync survives the outage with backoff | PASS — process alive throughout, "cloud unreachable … will keep retrying with backoff" logged, no traceback |
| 15 | wrangler restarted on the same state: heartbeat resumes | PASS — session cookie still valid; a heartbeat newer than the restart arrived after ≈25 s (backoff); `GET /devices` online with current playback state |
| 16 | incremental sync: reorder playlist 1 + delete a track (policy `keep`) | PASS — both playlists match the cloud (deleted track removed from cloud playlists), track `cloud_deleted=1`, file kept and still available; cursor advanced incrementally (7 → 11) |
| 17 | remote control via cloud: `pause`, `set_volume`, `play_playlist` | PASS — local player paused / volume 17 / playing playlist 2; commands `done`; cloud state shows volume 17; invalid volume ⇒ 422 |
| 18 | authorization | PASS — user 2 sees no devices/tracks/playlists and gets 404 on user 1's device, commands, track, stream, playlist, delete; anonymous 401; device B (claimed by user 2) gets 404 on user 1's file and an empty change feed; device A id with a wrong secret ⇒ 401; re-register with another secret ⇒ 409; local POST without `X-Lyra-Local` ⇒ 403 |

### Bugs found by the e2e and fixed

| ID | Component | Problem | Fix |
|---|---|---|---|
| F-1 | Cloud Worker | `wrangler dev` (and therefore any real workerd run) refused to start: `Uncaught TypeError: Incorrect type for map entry 'API_PREFIX'`. The entry module exported a string constant and the Hono `app`; workerd treats every named export as an entrypoint. The vitest suite imports `default` only, so it never noticed. | `cloud/worker/src/index.ts:14-16` — `API_PREFIX` no longer exported, `export { app }` removed (no importer). Regression test `cloud/worker/test/entry.test.ts` asserts the module exports only `default`. |

Test-harness issue found while iterating (not a product bug): "device online" right after the cloud
restart can still be the last pre-outage heartbeat (45 s online window), so step 15 requires a
`last_seen_at` newer than the restart.

### Observations (not fixed, simulation-only or minor)
* The fake MPD uses a default 180 s duration for every file, so `position_ms` can exceed the
  track's real `duration_ms` (2.6 s test files). Real MPD reads the duration from the file.
* After the reboot the Bluetooth manager retries the preferred headphones (boot reconnect) even
  though the output is analog; the fake adapter forgets pairings on restart, so attempts fail
  (expected in simulation; on BlueZ the pairing persists).
* The cloud has no cron in `wrangler dev` (trigger manually via `/cdn-cgi/local/scheduled`); the
  e2e does not exercise cron (covered by the vitest `cron` suite).

## 3. Hardware tests — NOT performed

None of the following was done; no Raspberry Pi, SD card, speaker or Bluetooth device was
available. They must be performed before calling v1 released.

| Area | Test | Status |
|---|---|---|
| Image | Build the image with `deployment/image-builder` (Docker/WSL), flash with Raspberry Pi Imager | NOT performed |
| Boot | First boot on a Pi 4B: card expansion, `lyra-firstboot` creates the identity, boot time < 1 min afterwards | NOT performed |
| Network | Wi-Fi via `lyra-wifi.txt` and via Imager settings; Ethernet; Wi-Fi recovery when the router comes back | NOT performed |
| mDNS | `http://lyra.local` resolves from macOS/iOS/Windows/Android; `lyra-2.local` with two devices | NOT performed |
| E2E step 1 (hardware part) | Generating the LYRA ID on real hardware at first boot; ID unchanged across SD re-insertion | NOT performed (simulated: steps 2/13) |
| E2E step 3 (hardware part) | Claim code + QR on the Pi's local page opened from a phone; scanning the QR | NOT performed (simulated: step 3) |
| Analogue audio | Sound on the 3.5 mm jack, volume range, no clicks/pops at start/stop/track change | NOT performed |
| Bluetooth | Scan, pair, trust, connect real headphones/speaker; audio over bluez-alsa (A2DP); output switching analog ↔ BT during playback; auto-reconnect after headphones power-cycle and after reboot; fallback to analog when the BT link drops | NOT performed |
| E2E step 11 (hardware part) | Pair real BT headphones offline and play playlist 1 audibly | NOT performed (simulated with the fake BT backend + fake MPD) |
| E2E step 13 (hardware part) | Power-cut / `sudo reboot` without internet; playback state resumes; music and playlists still on the SD card | NOT performed (simulated by killing the processes) |
| E2E step 15 (on real hardware) | Internet back on the real network; heartbeat to music.leyth.dev resumes; device online in LYRA Web | NOT performed (simulated with local wrangler) |
| Cloud (production) | Deploy to Cloudflare, custom domain music.leyth.dev, presigned R2 upload mode with bucket CORS | NOT performed (no Cloudflare login) |
| Resources | RAM/CPU usage of lyra-core, lyra-sync, MPD, bluealsa on the Pi; zram; temperature/throttling under playback + sync | NOT performed |
| Storage | SD card full behaviour, large library (thousands of tracks) sync time, SD wear | NOT performed |
| Real audio files | Decoding real MP3/FLAC/AAC/OGG/WAV with MPD (the e2e files are silent synthetic frames) | NOT performed |
