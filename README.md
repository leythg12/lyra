# LYRA

LYRA is an offline-first music system for a **Raspberry Pi 4B** with a cloud companion at
**music.leyth.dev**.

* **LYRA OS** (on the Pi) plays music from the SD card through the 3.5 mm jack or Bluetooth
  headphones/speakers, with no internet required. It has a local web UI and API at
  `http://lyra.local`.
* **LYRA Cloud** (one Cloudflare Worker with D1 and R2) stores your library and playlists. You
  upload files in the browser.
* **LYRA Sync** downloads the cloud library to the Pi in the background. Files are
  content-addressed and checked with SHA-256, playlist order is kept exactly, and the Pi can be
  controlled remotely from the web. If the internet goes down, playback continues.

```
 Browser ──HTTPS──> Cloudflare Worker (/api/v1 + SPA) ── D1 (metadata) / R2 (audio)
                              ^
                              | heartbeat · change feed · file download (device token)
 Raspberry Pi: lyra-sync ─────┘      lyra-core (player, local API :80) ── MPD ── jack / bluez-alsa
```

## Repository
| Path | What it is |
|---|---|
| `pi/lyra/` | LYRA OS Python package: `core` (player, local API), `sync`, `device`, `bluetooth`, `audio`, `tools` |
| `pi/os/` | systemd units, MPD/ALSA/BlueZ/avahi config, `lyra.conf` |
| `cloud/worker/` | Hono Worker (API + static SPA); `cloud/migrations/` D1 schema |
| `web/` | LYRA Web (React SPA) |
| `shared/api-types/` | TypeScript types for the cloud API |
| `deployment/` | Pi installer, image builder, Cloudflare deployment |
| `tests/e2e/` | End-to-end simulation (real Worker + simulated Pi) |

## Quickstart

**On a Raspberry Pi.** Flash the LYRA image or install on Raspberry Pi OS Lite 64-bit
(`deployment/installation/README.md`). Then open `http://lyra.local` and claim the device with the
code shown there (`docs/FIRST_BOOT.md`).

**Deploy the cloud.** See `deployment/cloudflare/README.md`: `wrangler login`, D1, R2,
migrations, secrets, build `web/dist`, then `wrangler deploy`.

**Develop locally** (Node ≥ 20, Python ≥ 3.11):
```sh
cd cloud/worker && npm ci
npx wrangler d1 migrations apply lyra-db --local
npx wrangler dev                       # API on http://127.0.0.1:8787 (needs web/dist or --assets <dir>)
npm --prefix web ci && npm --prefix web run dev      # SPA on :5173, proxies /api
# a simulated Pi (fake MPD + fake Bluetooth) against the local Worker:
export LYRA_ROOT=/tmp/lyra LYRA_CONFIG=/dev/null LYRA_CLOUD_URL=http://127.0.0.1:8787 \
       LYRA_LOCAL_API_PORT=8080 LYRA_MPD_BACKEND=fake LYRA_BLUETOOTH_BACKEND=fake PYTHONPATH=pi
python -m lyra.device.firstboot && python -m lyra.core &  python -m lyra.sync
```

## Tests
```sh
cd cloud/worker && npx vitest run                    # Worker (workerd, local D1/R2)
python -m unittest discover -s pi/tests -t pi        # Pi
npm --prefix web test                                # Web
python tests/e2e/run_e2e.py                          # full end-to-end scenario (~2 min)
```
The latest results, including the hardware tests that have **not** been performed yet, are in
`docs/TEST_REPORT.md`.

## Documentation
* Architecture: `ARCHITECTURE.md`. Status: `PROJECT_STATUS.md`. Roadmap: `ROADMAP.md`.
* Contracts: `docs/API.md` (cloud) and `docs/LOCAL_API.md` (Pi). Change requests:
  `docs/CONTRACT_REQUESTS.md`.
* Components:
  * `docs/CLOUD.md`
  * `docs/SYNC.md`
  * `docs/PLAYER.md`
  * `docs/AUDIO.md`
  * `docs/OS.md`
  * `docs/WEB.md`
  * `docs/DESIGN_SYSTEM.md`
  * `docs/FEATURES.md`
* Operations:
  * `docs/FIRST_BOOT.md`
  * `docs/ENVIRONMENT.md` (all variables and secrets)
  * `docs/TROUBLESHOOTING.md`
  * `docs/TEST_REPORT.md`
