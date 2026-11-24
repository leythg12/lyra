# LYRA — environment variables, configuration and secrets

One place for every knob across the three components. Secrets are marked **secret**: never
commit them, never put them in `wrangler.toml` or `lyra.conf`.

## 1. Cloud Worker (`cloud/worker`)

Configured in `cloud/worker/wrangler.toml` (`[vars]`, bindings) and with
`npx wrangler secret put <NAME>` (secrets). For `wrangler dev`, vars can be overridden with
`--var NAME:value` and secrets put in `cloud/worker/.dev.vars` (git-ignored).

| Name | Kind | Required | Default | Meaning |
|---|---|---|---|---|
| `DB` | D1 binding | yes | – | Database `lyra-db`. Replace the placeholder `database_id` with the id from `wrangler d1 create lyra-db`. Migrations: `cloud/migrations` |
| `MUSIC` | R2 binding | yes | – | Bucket `lyra-music` (audio `u/<uid>/t/<sha>.<ext>`, artwork `u/<uid>/art/<sha>.<ext>`) |
| `ASSETS` | assets binding | yes | – | `web/dist` (build with `npm --prefix web run build`). For API-only dev: `wrangler dev --assets <any dir>` |
| `ALLOW_SIGNUP` | var | no | `"false"` | `"true"` lets anyone sign up. The first account can always sign up and becomes owner |
| `MAX_UPLOAD_BYTES` | var | no | `"1073741824"` | Max audio file size (1 GiB) |
| `PUBLIC_URL` | var | no | `"https://music.leyth.dev"` | Base of `claim_url` shown as QR on the Pi |
| `R2_BUCKET_NAME` | var | presigned mode | `"lyra-music"` | Must equal `bucket_name` |
| `R2_ACCOUNT_ID` | **secret** | presigned mode | – | Cloudflare account id |
| `R2_ACCESS_KEY_ID` | **secret** | presigned mode | – | R2 API token key id (Object Read & Write, bucket-scoped) |
| `R2_SECRET_ACCESS_KEY` | **secret** | presigned mode | – | R2 API token secret |
| `UPLOAD_TOKEN_SECRET` | **secret** | no | generated once, stored in D1 `server_keys` | HMAC key for binding-mode part URLs |

Presigned mode is active only when all three `R2_*` secrets are set; otherwise uploads run in
binding mode (parts streamed through the Worker). The bucket CORS must expose `ETag` for presigned
mode (`deployment/cloudflare/README.md` §5).

Tooling environment (not read by the Worker): `CLOUDFLARE_API_TOKEN` / `CLOUDFLARE_ACCOUNT_ID`
(**secret**, non-interactive `wrangler deploy` in CI instead of `wrangler login`),
`CI=1` (wrangler skips confirmation prompts, e.g. for `d1 migrations apply`),
`WRANGLER_SEND_METRICS=false`.

## 2. Web (`web/`)

The SPA reads **no** runtime environment variables: it always calls the same-origin `/api/v1`
(cookie session + `X-Lyra-Client: web`). Build-time only:

| Name | Where | Meaning |
|---|---|---|
| `__LYRA_VERSION__` | `vite.config.ts` `define` | from `web/package.json` `version` |
| dev proxy | `vite.config.ts` `server.proxy` | `/api` → `http://127.0.0.1:8787` (`wrangler dev` default port); `npm --prefix web run dev` serves on :5173 |

## 3. Pi (LYRA OS: `lyra-core`, `lyra-sync`, `lyra-firstboot`, CLI)

Static config: `/etc/lyra/lyra.conf`, section `[lyra]` (template `pi/os/lyra/lyra.conf`).
Every key can be overridden by an environment variable `LYRA_<KEY upper>` (env wins).
State lives under `LYRA_ROOT` (default `/var/lib/lyra`).

| Key (`lyra.conf`) | Env override | Default | Meaning |
|---|---|---|---|
| – | `LYRA_ROOT` | `/var/lib/lyra` | State root: `device/`, `music/`, `playlists/`, `artwork/`, `database/`, `cache/`, `logs/`, `backups/` |
| – | `LYRA_CONFIG` | `/etc/lyra/lyra.conf` | Path of the config file (systemd units set it explicitly) |
| `root` | (use `LYRA_ROOT`) | – | Alternative to `LYRA_ROOT`; ignored when `LYRA_ROOT` is set |
| `cloud_url` | `LYRA_CLOUD_URL` | `https://music.leyth.dev` | Cloud base URL (lyra-sync only). `http://` is refused except for loopback hosts |
| `local_api_host` | `LYRA_LOCAL_API_HOST` | `0.0.0.0` | Bind address of the local API / UI |
| `local_api_port` | `LYRA_LOCAL_API_PORT` | `80` | Port of the local API (`http://lyra.local`) |
| `local_api_pin` | `LYRA_LOCAL_API_PIN` | empty | Optional LAN PIN (`X-Lyra-Pin`); loopback and `GET /api/status` exempt |
| `mpd_host` / `mpd_port` | `LYRA_MPD_HOST` / `LYRA_MPD_PORT` | `127.0.0.1` / `6600` | MPD control socket |
| `heartbeat_interval_s` | `LYRA_HEARTBEAT_INTERVAL_S` | `15` | Initial heartbeat interval (the cloud's `heartbeat_interval_s` wins once connected) |
| `sync_interval_s` | `LYRA_SYNC_INTERVAL_S` | `300` | Initial safety-net sync interval (cloud value wins) |
| `bluetooth_backend` | `LYRA_BLUETOOTH_BACKEND` | `bluetoothctl` | `fake` = simulated adapter with demo devices (development/e2e only) |
| `mpd_backend` | `LYRA_MPD_BACKEND` | `mpd` | `fake` = in-process fake MPD, no audio (development/e2e only) |

Other environment variables:

| Name | Used by | Meaning |
|---|---|---|
| `LYRA_LOG_LEVEL` | core, sync | `DEBUG` / `INFO` (default) / `WARNING` … |
| `LYRA_ALLOW_INSECURE_HTTP=1` | sync | Allow `http://` to a **non-loopback** dev cloud. Never on a real device: the device token would travel in clear text |
| `LYRA_API_URL` | `lyra` CLI | Local API base URL (default from `lyra.conf`) |
| `PYTHONPATH` | units | `/opt/lyra` on the device; `pi` in a checkout |
| `JOURNAL_STREAM`, `NOTIFY_SOCKET`, `WATCHDOG_USEC` | core | Set by systemd (journald priority prefixes, `sd_notify` READY/WATCHDOG) |

### Device secrets (on the Pi)
| File | Mode | Content |
|---|---|---|
| `/var/lib/lyra/device/identity.json` | 0600 (dir 0700) | `device_id` (`LYRA-<UUID>`), `created_at` |
| `/var/lib/lyra/device/credentials.json` | 0600 | **secret** `device_secret` (32 random bytes, base64url). Bearer token = `<device_id>.<device_secret>`; the cloud stores only its SHA-256 |
| `/var/lib/lyra/backups/identity.json` | 0600 | device ID only (never the secret) |

Losing `credentials.json` while keeping the ID makes registration fail with 409 until the owner
removes the device in LYRA Web (see TROUBLESHOOTING.md).

## 4. Test harnesses
| Name | Meaning |
|---|---|
| `LYRA_E2E_LOG_LEVEL` | Log level for the Pi processes in `tests/e2e/run_e2e.py` (default `DEBUG`) |
| `TEST_MIGRATIONS` | Miniflare binding injected by `cloud/worker/vitest.config.ts` |
