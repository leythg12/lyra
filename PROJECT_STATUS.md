# LYRA — Project status

_Last updated: 2026-11-24 (lead architect). Branch `worktree-lyra-v1`._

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

## Features being developed
None in v1. Deferred items with reasons: docs/FEATURES.md (equalizer, favorites sync, OTA updates…).

## Outstanding bugs
None known in software. Simulation-only caveats (fake MPD gives every file 180 s duration;
fake BT adapter forgets pairings across restart) — see docs/TEST_REPORT.md.

## Tests passed (run 2026-11-24 on Windows 11 dev machine)
| Suite | Command | Result |
|---|---|---|
| Cloud Worker (workerd + local D1/R2) | `cd cloud/worker && npx vitest run` | **53/53 passed**; `tsc --noEmit` clean |
| Web | `cd web && npm test` / `npm run build` | **60/60 passed**; build OK (initial JS 76 KB gz) |
| Pi (unittest) | `python -m unittest discover -s pi/tests -t pi` | **305 OK, 1 skipped** (0600-mode test, Windows only; passes on WSL Linux) |
| End-to-end simulation | `python tests/e2e/run_e2e.py` | **18/18 steps passed** (real wrangler dev + real Pi daemons with fake MPD/BT) |

## Tests failed
None.

## Hardware tests pending — NOT performed (no Raspberry Pi available here)
Image build & flash, boot, first-boot on device, Wi-Fi + reconnection, lyra.local mDNS, Bluetooth
scan/pair/A2DP audio/reconnect, analogue jack audio, real MPD decoding of MP3/FLAC/WAV/AAC/OGG,
gapless/crossfade audibility, power-cut reboot persistence, RAM/CPU/thermal measurement
(all RAM figures in docs are **estimates**). Checklists: docs/AUDIO.md §10, docs/TEST_REPORT.md.

## Deployment requirements (owner action — no credentials available here)
1. Cloudflare account with Workers, D1, R2; zone `leyth.dev` on Cloudflare.
2. `wrangler login`; create D1 `lyra-db` (put id in `cloud/worker/wrangler.toml`) + R2 `lyra-music`.
3. `npm --prefix cloud/worker run migrate:remote`; `npm run deploy`; attach custom domain music.leyth.dev.
4. Optional presigned (direct-to-R2) uploads: R2 API token + `wrangler secret put R2_ACCOUNT_ID / R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY` + bucket CORS (deployment/cloudflare/README.md).
5. Paid Workers plan recommended (PBKDF2 CPU time on login).
6. LYRA OS image: `deployment/image-builder/build.sh` on Linux/WSL2 with Docker (~1 h), or `install.sh` on stock Raspberry Pi OS Lite 64-bit.
