# LYRA Architecture

> Owner: Chief Architect (lead session). Changes to contracts in this file, `docs/API.md`,
> `shared/api-types`, `cloud/migrations` or `pi/lyra/schema.sql` must be reflected in all of them.

## 1. Guiding principle: offline-first

The Raspberry Pi **owns playback**. The cloud **manages and synchronizes**. Nothing in the
playback path (`lyra-core`, MPD, BlueZ, bluez-alsa, ALSA) opens a network connection to the cloud.
The only process that talks to the cloud is `lyra-sync`, and it can be stopped, crash, or be
offline for weeks without affecting browsing or playback.

```
                         ┌──────────────────────── Cloudflare ────────────────────────┐
  Browser ── HTTPS ──►   │  Worker "lyra" (music.leyth.dev)                           │
  (LYRA Web, React)      │   ├─ static assets: LYRA Web SPA (Workers Static Assets)   │
        │                │   ├─ /api/v1/*  user API  (cookie session)                 │
        │ part PUTs      │   ├─ /api/v1/device/* device API (bearer device token)     │
        └──────────────► │   ├─ D1  "lyra-db"   relational data + change log          │
          (presigned R2  │   └─ R2  "lyra-music" audio + artwork objects               │
           or Worker     └──────────────────────────────▲─────────────────────────────┘
           part proxy)                                  │ HTTPS, polling only (Pi → cloud)
                                                        │
  ┌────────────────────────── Raspberry Pi 4B (LYRA OS) ┼─────────────────────────────┐
  │  lyra-sync.service (Python)  ── heartbeat 15s, changes poll, downloads, commands   │
  │        │  writes tracks/playlists ▼            │ forwards remote commands          │
  │  SQLite /var/lib/lyra/database/lyra.db (WAL)   ▼  (HTTP on 127.0.0.1)              │
  │        ▲ reads/writes                lyra-core.service (Python)                    │
  │        └──────────────────────────── ├─ local API + local web UI  :80 (lyra.local) │
  │                                      ├─ player engine (queue, shuffle, history)    │
  │                                      ├─ audio output manager (analog / bluetooth)  │
  │                                      └─ bluetooth manager (BlueZ via bluetoothctl) │
  │  mpd.service ── ALSA ──► hw:Headphones (3.5 mm)                                    │
  │                     └──► bluealsa PCM ──► bluealsa.service ──► BlueZ ──► A2DP sink  │
  └────────────────────────────────────────────────────────────────────────────────────┘
```

## 2. Technology decisions

| Area | Decision | Why / alternatives rejected |
|---|---|---|
| OS base | Raspberry Pi OS Lite 64-bit (Debian 13 "trixie"; bookworm also supported) | Official kernel/firmware, Pi 4 audio + BT drivers maintained. No desktop. |
| Image build | `pi-gen` with a custom `stage-lyra` (stages 0–2 + LYRA) | Official reproducible builder. Alternative path: `install.sh` on a stock Lite image. |
| Playback engine | **MPD** (Music Player Daemon) | Evaluated vs GStreamer. MPD: ~10–20 MB RSS, native gapless, crossfade, replay-gain, mp3/flac/wav/aac/ogg/opus decoders, state file for resume, multiple ALSA outputs switchable at runtime, rock-solid for 20 years. GStreamer would require writing our own player loop in-process (more RAM, more bugs, gapless needs care). |
| Bluetooth audio | **BlueZ + bluez-alsa** (`bluez-alsa-utils`) | ~5 MB vs PipeWire+WirePlumber ~40–60 MB. Exposes a plain ALSA PCM MPD can write to. Supports SBC always, AAC/aptX when built with them; codec negotiated per device. |
| Pi services | Python 3 (≥3.11), **stdlib only** for the core (`sqlite3`, `http.server`, `urllib`, `hashlib`, `threading`). Optional `python3-mutagen` (apt) for tag reading of locally-added files. | Python is preinstalled on Pi OS — zero extra RAM for runtimes, no pip at runtime, easy to audit. Two processes ≈ 2×18–25 MB RSS. |
| Local DB | SQLite (WAL, `busy_timeout=5000`) | Crash-safe, single file, backups via `VACUUM INTO`. |
| Cloud API | Cloudflare **Worker** (TypeScript, Hono router) | Small, fast, native D1/R2 bindings. |
| Relational | Cloudflare **D1** | Users, devices, tracks, playlists, change log. |
| Object storage | Cloudflare **R2** | Audio + artwork. Multipart uploads. Zero egress fees for Pi downloads. |
| Frontend hosting | **Workers Static Assets** in the same Worker | Same origin as API ⇒ first-party cookies, no CORS, one deployment. Pages not needed. |
| Queues / Durable Objects | **Not used** | Polling heartbeat (15 s) is enough for one-to-few devices; avoids extra infra. Revisit if >100 devices. |
| Frontend | React 18 + Vite + TypeScript, React Router, `@dnd-kit` for reordering, `music-metadata` for in-browser tag extraction, `hash-wasm` for streaming SHA-256 | No UI framework: custom LYRA design system (CSS variables). |
| Monorepo | Independent npm packages `cloud/worker` and `web` (each with its own `node_modules`); both import `shared/api-types/src` through a TS path alias `@lyra/api-types`. Python under `pi/`. | npm workspaces rejected: the dev drive is exFAT (no symlinks), and independent packages also keep the Worker bundle free of web deps. |

## 3. Repository layout (justified deviations from the suggested structure)

```
lyra/
├── README.md  ARCHITECTURE.md  ROADMAP.md  PROJECT_STATUS.md  SECURITY.md
├── docs/            API.md, TASKS.md (tracker), DESIGN_SYSTEM.md, TROUBLESHOOTING.md, TEST_REPORT.md, ...
├── shared/api-types/   TypeScript API contract shared by cloud + web
├── cloud/
│   ├── migrations/     D1 SQL migrations (source of truth for the cloud schema)
│   └── worker/         Worker source, wrangler.toml, tests (vitest + workers pool)
├── web/                LYRA Web SPA (src/components, src/pages, src/styles, ...)
├── pi/
│   ├── lyra/           ONE Python package (needed so modules can import each other):
│   │   ├── config.py db.py schema.sql
│   │   ├── device/     identity + first boot (LYRA Connect, device side)
│   │   ├── player/     MPD client, library, engine (LYRA Player)
│   │   ├── audio/      output manager (analog / bluetooth via MPD outputs)
│   │   ├── bluetooth/  BlueZ manager
│   │   ├── sync/       cloud client, sync engine, downloader, heartbeat agent (LYRA Sync)
│   │   └── api/        local HTTP API + static local UI (lyra.local)
│   ├── os/             config files installed onto the image (systemd, mpd.conf, asound, avahi, sysctl…)
│   ├── scripts/        on-device helper scripts (lyra CLI wrapper, backup, diagnostics)
│   └── tests/          unittest suite (runs on any OS with fakes for MPD/BlueZ)
├── tests/e2e/          cross-component simulation (local Worker + simulated Pi)
└── deployment/
    ├── cloudflare/     setup + deploy docs/scripts
    ├── image-builder/  pi-gen config + stage-lyra
    └── installation/   install.sh for an existing Pi OS Lite
```
The suggested `pi/player`, `pi/audio` … directories became sub-packages of `pi/lyra/` because the
two daemons share `config`, `db` and models; separate top-level folders would need path hacks.

## 4. Pi runtime

### 4.1 Filesystem (`/var/lib/lyra`, override with env `LYRA_ROOT` for tests)
```
/var/lib/lyra/
  device/        identity.json (0600, owner lyra)      – device_id, created_at
                 credentials.json (0600, owner lyra)   – device_secret
  music/
    cloud/<sha[0:2]>/<sha256>.<ext>    content-addressed synced files (no dupes, no path traversal)
    local/                              user-dropped files (USB import / scp), scanned into library
  artwork/<sha256>.<jpg|png|webp>       content-addressed artwork
  playlists/     exported .m3u8 copies of every playlist (human-readable, regenerated on change)
  database/lyra.db
  cache/         partial downloads: <track_id>.part
  logs/          (journald is primary; this holds sync reports)
  backups/       lyra-YYYYmmdd.db (daily, keep 7) + identity backup
```
`/etc/lyra/lyra.conf` (INI) holds non-secret config: `cloud_url`, intervals, local API port.
MPD `music_directory` = `/var/lib/lyra/music`. MPD URIs are relative paths like `cloud/ab/ab12….flac`.

### 4.2 Processes (systemd)
| Unit | Type | Notes |
|---|---|---|
| `lyra-firstboot.service` | oneshot, `ConditionPathExists=!/var/lib/lyra/device/identity.json` | creates user dirs, identity, credentials, DB; sets hostname `lyra`. |
| `mpd.service` | distro | config from `pi/os/mpd/mpd.conf`; `state_file`, `restore_paused yes`. |
| `bluealsa.service` | distro | `-p a2dp-source` profile. |
| `lyra-core.service` | simple, `Restart=always`, `After=mpd.service bluetooth.service`, `MemoryMax=96M` | `python3 -m lyra.core` |
| `lyra-sync.service` | simple, `Restart=always`, `After=network-online.target lyra-core.service`, `MemoryMax=96M`, `Nice=10` | `python3 -m lyra.sync` |
| `lyra-backup.timer` | daily | `python3 -m lyra.tools.backup` |

Both Python services run as system user `lyra` (groups `audio`, `bluetooth`). `lyra-core` binds
port 80 via `AmbientCapabilities=CAP_NET_BIND_SERVICE`. Hardening: `ProtectSystem=strict`,
`ReadWritePaths=/var/lib/lyra`, `NoNewPrivileges=yes`, `PrivateTmp=yes`.

### 4.3 Boot sequence
1. Linux boots → 2. `lyra-firstboot` (first boot only) → 3. `mpd`, `bluetooth`, `bluealsa` →
4. `lyra-core`: opens/migrates DB (integrity check, restore from backup if corrupt), verifies
library files exist (marks `missing`), restores audio output preference, reconnects last BT
device (background, non-blocking), restores player state → **ready for playback** →
5. `lyra-sync`: waits for network without blocking anything else; registers/heartbeats/syncs.

### 4.4 Ownership of the local DB
* `lyra-sync` writes: `tracks` (source=cloud), `playlists`/`playlist_tracks` (source=cloud), `download_queue`, `sync_state`, `artwork`.
* `lyra-core` writes: `play_history`, `favorites`, `settings`, `bt_devices`, `tracks`/`playlists` with source=local, `player_state`.
* `lyra-sync` → `lyra-core` communication: HTTP `POST http://127.0.0.1:<port>/api/...` (same local API the UI uses, header `X-Lyra-Local: 1`), plus `POST /api/internal/library-changed` after a sync so the core refreshes MPD's DB (`update`).

### 4.5 Player model
* `lyra-core` keeps a **logical queue** (list of track ids + context such as `playlist:<id>`), mirrors it into the MPD queue, and uses MPD's `random`, `repeat`, `single`, `consume=0`, `crossfade`.
* Missing/corrupt files are skipped (marked in DB) — MPD errors on a song trigger `next`.
* Player state (context, queue, index, elapsed, shuffle, repeat, volume, output) persisted every 10 s and on change → resume after unexpected reboot (paused by default; setting `resume_autoplay`).
* History: a play is recorded when ≥30 s or ≥50 % of a track was played.

### 4.6 Audio outputs
MPD config declares two outputs: `"analog"` (ALSA `hw:CARD=Headphones`) and `"bluetooth"`
(ALSA `bluealsa`, most recently connected device). Both use MPD's **software mixer** (one volume
scale across outputs; AVRCP hardware volume behaves inconsistently across headphones); the analog
hardware mixer is pinned at 0 dB at boot. Exactly one output is enabled at a time
(`enableoutput`/`disableoutput`). Preference stored in `settings.audio.output`. When BT
disconnects during playback: pause **first**, then (if `settings.audio.fallback_to_analog`, default
true) switch to analog still paused, while reconnecting in the background (5 s, 15 s, 60 s, then
every 5 min while the preference is bluetooth); when the preferred device returns, switch back,
paused. Never auto-play out of a different speaker. One Bluetooth sink at a time.

## 5. LYRA Connect (identity and auth)

* **Device ID**: `LYRA-` + uppercase UUIDv4 from `secrets`/`uuid.uuid4()` (CSPRNG), e.g.
  `LYRA-7F29A8D4-9C21-4B61-8E3A-1C2D3E4F5A6B`. Short display form: first 3 groups
  (`LYRA-7F29A8D4-9C21-4B61`). Never derived from MAC. Persisted in `identity.json`, backed up
  into `/var/lib/lyra/backups/identity.json` and the boot partition is **not** used (not secret-safe).
* **Device secret**: 32 random bytes, base64url. Stored 0600. Cloud stores `SHA-256(secret)` only.
* **Device token** on the wire: `Authorization: Bearer <device_id>.<device_secret>`.
* **Registration**: `POST /api/v1/device/register` (unauthenticated, rate-limited) with id + secret.
  Cloud returns an 8-char claim code (Crockford base32, 30 min TTL) shown on the local UI
  (`http://lyra.local`) with a QR code to `https://music.leyth.dev/devices/claim?code=XXXX-XXXX`.
* **Claim**: logged-in user submits code → device bound to user. Device learns via heartbeat.
* **Users**: email + password. PBKDF2-SHA256, 100 000 iterations (Workers max), 16-byte salt,
  constant-time compare. Sessions: 32-byte random token in `lyra_session` cookie
  (`HttpOnly; Secure; SameSite=Lax; Path=/`), stored hashed (SHA-256) in D1, 30-day sliding expiry.
  CSRF: all non-GET cookie-authenticated requests must carry `X-Lyra-Client: web`.
* **Signup policy**: first user can always sign up; afterwards only if `ALLOW_SIGNUP=true`.

## 6. LYRA Sync protocol (summary — normative details in docs/API.md)

* Every user-visible mutation in the cloud appends a row to `changes(seq, user_id, entity, entity_id, op)`.
* Device keeps `cursor` (last seq). `GET /device/sync/changes?since=cursor` returns the **current
  state** of every entity changed after `cursor` (deduplicated), tombstones, and the new cursor.
  `since=0` ⇒ full snapshot. Paginated (`has_more`).
* Heartbeat response carries `library_revision` (= max seq for the user); device syncs when it
  differs from its cursor, plus every `sync_interval_s` (default 300) as a safety net.
* Downloads: queue in `download_queue`; files streamed to `cache/<id>.part` with HTTP `Range`
  resume; SHA-256 verified; atomically renamed to the content-addressed path. Exponential backoff
  (30 s → 6 h). If the sha256 already exists locally ⇒ no download (dedupe).
* Playlist order: `playlist_tracks(position)` is replaced atomically in one transaction with the
  exact cloud order. Entries referencing not-yet-downloaded tracks stay in order and are skipped at
  play time until available.
* Deletion policy (per device, set from web or locally): `keep` (default — cloud-deleted tracks
  are flagged `cloud_deleted=1`, file kept, still playable) or `mirror` (file deleted).
  Cloud-deleted playlists are always removed from the device's cloud playlists but exported
  m3u8 copy is moved to `playlists/deleted/` under `keep`.

## 7. Remote control
Web → `POST /devices/:id/commands` (owner only, device must be online: last heartbeat < 45 s).
Device picks up commands in the next heartbeat (≤15 s; `lyra-sync` shortens interval to 3 s for
2 minutes after a command was received to make remote control feel responsive), executes them
through the local API, then `POST /device/commands/:id/ack`. Commands expire after 60 s.

## 8. Uploads
1. Browser computes SHA-256 (streaming, `hash-wasm`) + tags (`music-metadata`).
2. `POST /uploads` → duplicate check by sha256 → creates R2 multipart upload (8 MiB parts).
3. `POST /uploads/:id/parts` → short-lived (15 min) part URLs. **Presigned mode** (R2 S3 API
   credentials configured): URLs go straight to R2 — audio never touches the Worker. **Binding
   mode** (no S3 credentials, e.g. local dev): URLs point to a Worker route that streams the part
   body into R2 (`uploadPart` with the request stream; no buffering).
4. Browser PUTs parts (3 concurrent), reports each etag (`POST /uploads/:id/parts/:n`), so an
   interrupted upload can resume from D1 state (resume key = sha256, persisted in IndexedDB too).
5. `POST /uploads/:id/complete` → R2 complete; Worker reads the first 64 KiB via range GET to
   validate magic bytes/format; track row created; change logged. Artwork uploaded separately.
6. Final integrity: the Pi verifies SHA-256 of every download; mismatch ⇒ reported in sync
   report, track flagged `corrupt` in cloud (`POST /device/sync/report`).

## 9. Memory budget (target, to be measured on hardware — see PROJECT_STATUS.md)
| Component | Target RSS |
|---|---|
| Kernel + systemd + journald + udev + dbus + avahi + wpa/NetworkManager | 80–110 MB |
| BlueZ + bluealsa | 8 MB |
| MPD | 15 MB |
| lyra-core / lyra-sync | 25 MB each |
| **Total idle** | **≈150–190 MB** (budget 250 MB) |
GPU memory set to 16 MB (`gpu_mem=16`), no desktop, swap via zram 256 MB.
