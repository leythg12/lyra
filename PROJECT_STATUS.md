# LYRA — Project status

_Last updated: 2026-11-24 (lead architect)_

## Team (Claude Code subagents)
| # | Role | Implementation responsibility | State |
|---|---|---|---|
| 1 | Chief Architect (lead session) | architecture, contracts, schemas, shared Pi core, coordination, integration | active |
| 2 | LYRA OS Engineer | systemd, first boot, RAM tuning, install.sh, pi-gen image builder | developing |
| 3 | LYRA Player Engineer | MPD client, library, player engine, local API + local UI, core daemon | developing |
| 4 | Audio & Bluetooth Engineer | BlueZ manager, output switching, MPD/ALSA/bluez-alsa config | developing |
| 5 | LYRA Cloud Engineer | Worker API, D1, R2, auth, uploads, devices, sync endpoints | developing |
| 6 | LYRA Web Engineer | design system + full SPA | developing |
| 7 | LYRA Sync Engineer | cloud client, sync engine, downloader, heartbeat/commands | developing |
| 8 | Security & QA Engineer | audit + tests across components | after phase 5 |
| 9 | Product & Innovation Engineer | feature evaluation | after phase 5 |
| 10 | Integration & Release Engineer | e2e simulation, release docs, image build | after phase 5 |

## Completed features
* Architecture, technology decisions (MPD, bluez-alsa, Workers+D1+R2, Workers Static Assets).
* Cloud API contract, local API contract, D1 schema, Pi SQLite schema, shared TS types.
* Pi shared core: config, database (WAL, integrity check + automatic restore from backup), device identity.

## Features being developed
See `docs/TASKS.md` (phases 2–5 running in parallel).

## Outstanding bugs
None recorded yet.

## Tests passed / failed
Not run yet.

## Hardware tests pending (cannot be performed in this environment)
All physical tests: flashing, boot, Wi-Fi, Bluetooth scan/pair/audio, analogue output, reboot
persistence on device, memory measurement on device.

## Deployment requirements
* Cloudflare account with Workers, D1, R2 enabled; `music.leyth.dev` zone on Cloudflare.
* `wrangler login` performed by the owner (not done — no credentials available here).
