# LYRA — Project status

_Last updated: 2026-11-25. Branch `feature/hotspot-icons` (image v0.3.0)._

## Team (Claude Code subagents) — all phases delivered
| # | Role | Delivered |
|---|---|---|
| 1 | Chief Architect (lead) | ARCHITECTURE.md, docs/API.md, docs/LOCAL_API.md, D1 + SQLite schemas, shared types, `pi/lyra/{config,db}.py`, identity, coordination, reviews, commits |
| 2 | LYRA OS | systemd units + hardening, first boot, Wi-Fi import, RAM tuning (gpu_mem 16, zram, journald, masked services), install/update/uninstall, pi-gen `stage-lyra`, diagnostics, backups |
| 3 | LYRA Player | MPD protocol client + fakes, library, player engine (queue, shuffle, repeat, history, resume, sleep timer, crossfade, favorites), local API + local UI, QR encoder, core daemon, CLI |
| 4 | Audio & Bluetooth | bluetoothctl backend + fake, BluetoothManager (scan/pair/connect/forget, auto-reconnect), OutputManager (analog ⇄ BT, fallback), mpd.conf, bluez-alsa, asound, BlueZ config |
| 5 | LYRA Cloud | Hono Worker: auth, rate limits, library, tracks, uploads (presigned + binding multipart), playlists (smart, import/export), devices, device API, sync feed, cron |
| 6 | LYRA Web | design system + full SPA (dashboard, library, upload w/ resume, playlists dnd, devices + remote control, settings) |
| 7 | LYRA Sync | cloud client, registration/heartbeat/commands, incremental sync engine, resumable verified downloader |
| 8 | Security & QA | audit, 10 findings fixed (4 Medium), SECURITY.md |
| 9 | Product | FEATURES.md evaluation, format_bytes, local PIN config, local-file artwork, throttling/temperature warnings |
| 10 | Integration | 18-step e2e simulation, 1 integration bug fixed, TEST_REPORT/ENVIRONMENT/TROUBLESHOOTING/README |

## Completed features
Everything in docs/TASKS.md phases 1–6. Highlights: offline-first Pi (core never touches network —
enforced by test), unique persistent device identity (no MAC), claim via code/QR, content-addressed
SHA-256-verified sync with Range resume, exact playlist ordering, keep/mirror deletion policy,
remote control, Bluetooth + 3.5 mm output switching with safe fallback, playback resume after reboot.

**v1.1 — touchscreen (branch `feature/touchscreen`):** `lyra-screen` UI for the GeeekPi 3.5" SPI display
(Now Playing / Library / Settings with Wi-Fi, Bluetooth and System management, on-screen keyboard,
touch calibration), lyra-core paging + Bluetooth power/battery endpoints, systemd unit, polkit/D-Bus
policies, installer + image integration. See docs/SCREEN.md.

**Image v0.3.0 (branch `feature/hotspot-icons`):**
* **Built-in hotspot** - new `lyra-net` service, the single owner of Wi-Fi state: modes Auto /
  Wi-Fi only / Hotspot only, `LYRA-XXXX` WPA2 hotspot (password generated on first boot), joins
  with automatic fallback to the hotspot (wrong password / not found), captive portal limited to
  the hotspot address, QR codes, scan cache in AP mode. `/api/network/*` in lyra-core; touchscreen
  and lyra.local UIs. docs/NETWORK.md.
* **Lucide icons everywhere** (touchscreen icon font, lyra.local inline SVG, LYRA Web) from one
  generator (`tools/icons/build_icons.py`, lucide-static 1.67.0, ISC); emoji lint in the test suite.
* **Fixes from image v0.2:** `/etc/asound.conf` broke ALSA entirely on trixie
  (`defaults.pcm.card Headphones` -> "card is not a string", every open -22) - rewritten, and
  `deployment/image-builder/check-os-config.sh` now validates asound.conf, mpd.conf and the captive
  dnsmasq file with the real Debian packages before every image build (verified to fail on the old
  file). Bluetooth "speaker busy" (`br-connection-canceled`) shown as an actionable message.
  `wrangler.toml` / `r2-cors.json` / `r2-creds.png` git-ignored (template: `wrangler.example.toml`).
## Features being developed
None in v1. Deferred items with reasons: docs/FEATURES.md (equalizer, favorites sync, OTA updates…).

## v0.3.0 — icons + hotspot + fixes (branch `feature/hotspot-icons`, 2026-11-25)

**Built:** Lucide icons everywhere (touchscreen icon font, local SPA inline SVG, LYRA Web) +
emoji lint; `lyra-net` (single owner of Wi-Fi: Auto / Wi-Fi only / Hotspot modes, WPA2 hotspot
`LYRA-XXXX` with first-boot password, join fallback, captive portal on the hotspot only);
touchscreen + lyra.local Wi-Fi/hotspot UIs with join QR codes; fixed `/etc/asound.conf` (was
rejected by alsa-lib 1.2.14 → no jack audio) with a build-time check against Debian's real
alsa-lib/mpd/dnsmasq; Bluetooth "speaker busy" message; `wrangler.toml` git-ignored
(template `wrangler.example.toml`); image version 0.3.0.

| Suite | Result (2026-11-25) |
|---|---|
| Pi unittest | 374 OK on Windows (py3.14: 12 skipped = pygame UI + Linux-only; py3.11+pygame: 2 skipped) and on Linux/WSL (10 skipped = pygame) |
| Cloud Worker | 53/53, `tsc` clean |
| LYRA Web | 60/60, build OK (77.5 KB gz) |
| End-to-end simulation | 18/18 (needs ≥ 5 % free disk where %TEMP% lives: the sync storage guard correctly refused downloads when C: had 4.5 % free) |
| `check-os-config.sh` (Docker, debian:trixie) | asound.conf / mpd.conf / dnsmasq captive conf OK; fails (exit 1) on the v0.2 asound.conf |
| Local SPA smoke test (jsdom) | icons, hotspot status, QR reveal, no emoji |

**Hardware tests pending (not performed):** hotspot on brcmfmac (AP up, phones join, captive
sheet on iOS/Android/Windows), join from hotspot + wrong-password fallback, jack audio with the
fixed asound.conf, BT → jack → BT switching, touchscreen icon font legibility, lyra-net RAM.
Checklist: docs/NETWORK.md "Test on the device".

## v0.4.0 — OTA, field fixes, boot splash, night clock, SSH, hidden videos (branch `feature/v0.4-ota`, 2026-11-29)
Built by the lead + 3 subagents (A cloud/web, B updater, C videos); contracts in docs/V04_CONTRACTS.md.
* Wi-Fi field bugs 1-8 fixed with tests (docs/NETWORK.md "v0.4 field fixes"): root country/rfkill
  helper that fails loudly (default SA), explicit NM profiles with key-mgmt from the scan, Imager/netplan
  adoption, attempt-scoped errors, external-activation grace, `lyra-wifi` console tool + HDMI login
  info, lyra-screen only with a panel, scan list with security/band.
* Signed OTA (Ed25519): lyra-update, release layout /opt/lyra/releases + current/previous, health check
  + automatic rollback, power-loss + self-update safe, online/web upload/USB, `release.sh`/`keygen.sh`,
  Debian security updates via unattended-upgrades (no automatic reboot). docs/UPDATES.md.
* Boot: early panel logo, splash with status, 2-minute error screen, shutdown/update splash, quiet
  boot, Plymouth on HDMI, console off the panel, Verbose boot toggle. Idle clock, night mode,
  Display + System settings (touch + web), SSH toggle (off by default).
* Hidden video section (easter egg, NOT access control): 5 taps on Settings / 5x Backspace; ffmpeg
  transcode, SPI player, cloud upload + sync. docs/VIDEO.md.
* Test release v0.4.1 built and signed locally (`release/v0.4.1-test`, tag v0.4.1, not uploaded).
* Tests (2026-11-29): Pi 540 OK (Windows 3.11 venv, 7 skipped), 530 OK on WSL (26 skipped) and in the
  release run; worker 69/69; web 67/67; emoji lint clean. NOT tested on hardware: boot timings, panel
  fps, SPI clock, backlight, audio/Bluetooth with video, OTA on a real device.

## Outstanding bugs
None known in software. Simulation-only caveats (fake MPD gives every file 180 s duration;
fake BT adapter forgets pairings across restart) — see docs/TEST_REPORT.md.

## Tests passed (run 2026-11-24 on Windows 11 dev machine)
| Suite | Command | Result |
|---|---|---|
| Cloud Worker (workerd + local D1/R2) | `cd cloud/worker && npx vitest run` | **53/53 passed**; `tsc --noEmit` clean |
| Web | `cd web && npm test` / `npm run build` | **60/60 passed**; build OK (initial JS 76 KB gz) |
| Pi (unittest) | `python -m unittest discover -s pi/tests -t pi` | v0.3 (2026-11-25): **374 OK** on Python 3.11 + pygame (2 Linux-only skips on Windows), 374 OK on Python 3.14 (UI tests skipped without pygame), 374 OK on Linux/WSL. |
| Network / icons | `tests.test_net`, `test_no_emoji`, `test_os_network`, `tools/lint_no_emoji.py` | mode state machine, join fallback, password generation/validation, captive portal only on the hotspot address, polkit scope, no emoji in 77 UI files - all pass |
| OS config vs real Debian | `deployment/image-builder/check-os-config.sh` (Docker, debian:trixie) | asound.conf (alsa-lib 1.2.14), mpd.conf (MPD 0.24.4), captive dnsmasq (2.91): OK |
| Touchscreen checks | `systemd-analyze verify lyra-screen.service` (systemd 259, WSL) / `build.sh --prepare-only` | unit verifies clean (exposure 3.9 OK); pinned pi-gen checkout + staging include the screen module, unit, policies and packages |
| End-to-end simulation | `python tests/e2e/run_e2e.py` | **18/18 steps passed** (re-run 2026-11-25 on v0.3). Note: the simulated Pi lives in `%TEMP%`; the downloader's free-space guard (keep 5 %) stalls step 8 if that drive is >95 % full - set TEMP to a roomier drive. |

## Tests failed
None.

## Hardware tests pending — NOT performed (no Raspberry Pi available here)
Image build & flash, boot, first-boot on device, Wi-Fi + reconnection, lyra.local mDNS, Bluetooth
scan/pair/A2DP audio/reconnect, analogue jack audio, real MPD decoding of MP3/FLAC/WAV/AAC/OGG,
gapless/crossfade audibility, power-cut reboot persistence, RAM/CPU/thermal measurement
(all RAM figures in docs are **estimates**). Checklists: docs/AUDIO.md §10, docs/TEST_REPORT.md.
Touchscreen: piscreen overlay + touch detection on a real GeeekPi panel, calibration, orientation/colours,
SPI refresh rate, lyra-screen RSS (target < 80 MB), polkit grants against real NetworkManager/logind.
v0.3: hotspot on brcmfmac (AP up, phone joins, captive sheet opens on iOS/Android/Windows), join from hotspot incl. wrong-password fallback, scan refusal in AP mode, jack audio with the fixed asound.conf, analog <-> Bluetooth switching, busy-speaker message with a real phone-held speaker.

## Deployment requirements (owner action — no credentials available here)
1. Cloudflare account with Workers, D1, R2; zone `leyth.dev` on Cloudflare.
2. `wrangler login`; create D1 `lyra-db` (put id in `cloud/worker/wrangler.toml`) + R2 `lyra-music`.
3. `npm --prefix cloud/worker run migrate:remote`; `npm run deploy`; attach custom domain music.leyth.dev.
4. Optional presigned (direct-to-R2) uploads: R2 API token + `wrangler secret put R2_ACCOUNT_ID / R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY` + bucket CORS (deployment/cloudflare/README.md).
5. Paid Workers plan recommended (PBKDF2 CPU time on login).
6. LYRA OS image: `deployment/image-builder/build.sh` on Linux/WSL2 with Docker (~1 h), or `install.sh` on stock Raspberry Pi OS Lite 64-bit.
