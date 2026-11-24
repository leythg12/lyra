# LYRA task tracker

Status: `todo` Â· `doing` Â· `review` Â· `done` Â· `blocked`. Owners are agent roles (see PROJECT_STATUS.md).
Rule: a task is `done` only when its tests pass and another agent has reviewed it.

## Phase 1 â€” Architecture (Agent 1, Chief Architect â€” lead session)
| ID | Task | Status |
|---|---|---|
| A-1 | Inspect environment, create monorepo, git | done |
| A-2 | ARCHITECTURE.md (tech decisions, MPD vs GStreamer, bluez-alsa vs PipeWire) | done |
| A-3 | Cloud API contract `docs/API.md` + `shared/api-types` | done |
| A-4 | Local API contract `docs/LOCAL_API.md` | done |
| A-5 | D1 schema `cloud/migrations/0001_init.sql`, Pi schema `pi/lyra/schema.sql` | done |
| A-6 | Shared Pi core `pi/lyra/config.py`, `pi/lyra/db.py` | done |

## Phase 2 â€” LYRA OS & Player
| ID | Task | Owner | Status |
|---|---|---|---|
| OS-1 | systemd units (firstboot, core, sync, backup timer), hardening | Agent 2 OS | done |
| OS-2 | mpd.conf (2 outputs), asound.conf, bluealsa config, avahi `lyra.local` | Agent 2 + Agent 4 | done |
| OS-3 | Device identity + first boot (`lyra.device`) | Agent 2 | done |
| OS-4 | `install.sh` for stock Pi OS Lite | Agent 2 | done |
| OS-5 | pi-gen `stage-lyra` image builder + RAM tuning (gpu_mem, zram, disabled services) | Agent 2 | done |
| PL-1 | MPD protocol client + fake MPD server for tests | Agent 3 Player | done |
| PL-2 | Library (queries, local folder scan, missing-file detection, m3u8 export) | Agent 3 | done |
| PL-3 | Player engine: queue/context, shuffle, repeat, history, resume, sleep timer, crossfade, favorites | Agent 3 | done |
| PL-4 | Local HTTP API + local web UI + QR | Agent 3 | done |
| AU-1 | Bluetooth manager (bluetoothctl backend + fake), scan/pair/connect/forget, auto-reconnect | Agent 4 Audio/BT | done |
| AU-2 | Output manager (analog/bluetooth switch, fallback, preference persistence) | Agent 4 | done |

## Phase 3 â€” LYRA Cloud
| ID | Task | Owner | Status |
|---|---|---|---|
| CL-1 | Worker skeleton (Hono), wrangler.toml, error model, rate limiting | Agent 5 Cloud | done |
| CL-2 | Auth (signup/login/sessions/PBKDF2/CSRF) | Agent 5 | done |
| CL-3 | Tracks/library/artwork/stream endpoints | Agent 5 | done |
| CL-4 | Uploads (multipart, presigned + binding mode, magic-byte validation) | Agent 5 | done |
| CL-5 | Playlists (CRUD, order, duplicate, from album/artist, smart, import/export) | Agent 5 | done |
| CL-6 | Devices: register/claim/heartbeat/commands/sync changes/files/report, cron | Agent 5 | done |

## Phase 4 â€” LYRA Web
| ID | Task | Owner | Status |
|---|---|---|---|
| WEB-1 | Design system (tokens, components, icons), app shell, responsive nav | Agent 6 Web | done |
| WEB-2 | Auth pages, API client | Agent 6 | done |
| WEB-3 | Dashboard | Agent 6 | done |
| WEB-4 | Library (search, filters, sort, edit metadata, artwork, delete, duplicates) | Agent 6 | done |
| WEB-5 | Upload (drag-drop, hashing, metadata, parallel parts, resume, progress) | Agent 6 | done |
| WEB-6 | Playlists (CRUD, dnd reorder, artwork, duplicate, from album/artist, smart, import/export) | Agent 6 | done |
| WEB-7 | Devices (claim + QR deep link, status, remote control, settings), Settings page | Agent 6 | done |

## Phase 5 â€” LYRA Sync
| ID | Task | Owner | Status |
|---|---|---|---|
| SY-1 | Cloud HTTP client (stdlib urllib, retries, timeouts) | Agent 7 Sync | done |
| SY-2 | Registration/claim flow, heartbeat, device reporting | Agent 7 | done |
| SY-3 | Incremental sync engine (changes, tombstones, full snapshot reconcile, deletion policy) | Agent 7 | done |
| SY-4 | Downloader (Range resume, sha256 verify, dedupe, backoff queue, artwork) | Agent 7 | done |
| SY-5 | Remote command execution via local API + ack | Agent 7 | done |

## Phase 6/7 â€” QA, Integration, Release
| ID | Task | Owner | Status |
|---|---|---|---|
| QA-1 | Security audit of all components â†’ SECURITY.md | Agent 8 QA | done |
| QA-2 | Cross-component review, missing tests | Agent 8 | done |
| PR-1 | Feature evaluation (EQ, crossfade, smart playlists, backups, diagnostics) â†’ docs/FEATURES.md | Agent 9 Product | done |
| IN-1 | E2E simulation: local Worker + simulated Pi (steps 4â€“9, 17â€“18 of mandatory test) | Agent 10 Integration | done |
| IN-2 | Release docs: install, Cloudflare deploy, first boot, troubleshooting, env/secrets | Agent 10 | done |
| IN-3 | Build LYRA OS image (needs Docker/WSL + ~1 h) | Agent 10 | todo (needs Docker/WSL build host, ~1 h) |
