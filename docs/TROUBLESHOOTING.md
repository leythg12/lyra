# LYRA troubleshooting

Start with the two quick views on the Pi (SSH): `lyra status` and `lyra diag`
(`lyra diag --offline` skips network checks). Both read only; neither changes anything.

## Reading logs (Pi)
| What | Command |
|---|---|
| Player / local API / Bluetooth / outputs | `journalctl -u lyra-core -b` (add `-f` to follow) |
| Cloud sync, heartbeat, downloads, commands | `journalctl -u lyra-sync -b` |
| First boot | `journalctl -u lyra-firstboot` |
| MPD | `journalctl -u mpd -b` |
| Bluetooth stack | `journalctl -u bluetooth -u bluealsa -b` |
| Everything LYRA, shortcut | `lyra logs [core|sync|mpd|bt|firstboot|backup|all] [-f]` |
| Last sync run (JSON) | `/var/lib/lyra/logs/sync-report.json`, history `sync-history.jsonl` |
| Service state | `systemctl status lyra-core lyra-sync mpd bluetooth` |

Logs are kept in RAM-friendly journald limits; use `-b -1` for the previous boot only if persistent
journald is enabled.

## Pi

### No sound on the 3.5 mm jack
1. In `http://lyra.local` (or `lyra status`) check the output is **Analog** and the volume > 0.
   `lyra output analog` forces it.
2. Is something playing? `lyra status` must show `playing` with a position that advances. If it
   stays at 0, check `journalctl -u mpd -b` for decoder errors (the track is then marked corrupt
   and skipped).
3. `lyra diag`: the `mpd` check must be ok. `systemctl restart mpd` if not.
4. ALSA: `aplay -l` must list the `bcm2835 Headphones` card; `amixer -c Headphones` volume not muted.
   `config.txt` must contain `dtparam=audio=on` (installed by `install.sh`, see `pi/os/audio/INSTALL.md`).
5. HDMI connected? Some firmware routes audio to HDMI. LYRA's MPD output pins the headphones card.

### Bluetooth will not pair or reconnect
1. `lyra diag`: `bluetooth_adapter` ok and not rfkill-blocked (`rfkill list`; `sudo rfkill unblock bluetooth`).
2. Put the headphones in **pairing mode** (usually a long press) and run a scan from the UI or
   `lyra bt scan`, then pair. Devices already paired with a phone often refuse until put in
   pairing mode again.
3. If pairing succeeded once but now fails: **Forget** it in the UI (`POST /api/bluetooth/forget`)
   and pair again; also remove the Pi on the headphones' side if they keep a pairing list.
4. Connected but silent: the output must be **Bluetooth** (`lyra output bluetooth <ADDR>`), and
   `bluealsa` must run (`systemctl status bluealsa`). `journalctl -u lyra-core | grep -i bluetooth`
   shows reconnect attempts and fallbacks to analog.
5. Auto-reconnect after boot retries the preferred device several times with backoff; if the
   headphones were off, switch them on and press **Connect** (or wait for the next attempt).
6. Wi-Fi and Bluetooth share the 2.4 GHz radio on the Pi 4: crackling under heavy Wi-Fi load is
   reduced by using 5 GHz Wi-Fi or Ethernet.

### `lyra.local` does not resolve
* Wait ~3 minutes after the first boot. The phone/computer must be on the same network (not a
  guest Wi-Fi with client isolation).
* Android and older Windows may not resolve `.local`: use the IP from your router (host `lyra`).
* Two LYRAs on one network: the second becomes `lyra-2.local`.
* On the Pi: `systemctl status avahi-daemon`; `hostname` should be `lyra` (or what you chose in
  Raspberry Pi Imager).

### Device stuck on "awaiting registration" / no claim code
The local page shows a claim code only after lyra-sync registered with the cloud.
1. `journalctl -u lyra-sync -b`: `cloud unreachable … will keep retrying with backoff` means no
   internet (DNS, router, captive portal). Retries back off up to 5 minutes; `sudo systemctl
   restart lyra-sync` retries immediately.
2. `REGISTRATION CONFLICT … (409)`: the cloud knows this LYRA ID with another secret (card reset,
   `credentials.json` lost). Remove the device in LYRA Web → Devices; it re-registers within an
   hour (or restart lyra-sync) under the **same** ID.
3. `registration rate limited`: more than 5 registrations/minute from your IP; it waits and retries.
4. Clock far off (no NTP) can break TLS: `timedatectl` must show `System clock synchronized: yes`.
5. `cloud_url` in `/etc/lyra/lyra.conf` must be `https://music.leyth.dev`.

### Claim code rejected in the web
Codes are valid 30 minutes and single-use; the Pi page refreshes the code automatically. Type
it with or without the dash. "Already claimed" (409): the device belongs to another account;
that account must remove it first.

### Sync errors
* `lyra status` / the local page show `last_sync_result` and errors; details in
  `/var/lib/lyra/logs/sync-report.json` and `journalctl -u lyra-sync`.
* `hash mismatch` (3×) ⇒ the track is marked corrupt on the Pi and reported; the cloud marks it
  `corrupt`. Re-upload the original file in LYRA Web to repair it.
* `403` on changes ⇒ device not claimed (claim it). `401` on heartbeat ⇒ the device was removed
  in the web: it re-registers and shows a new claim code; local music stays.
* Trigger a sync from LYRA Web (Devices → Sync now) or `sudo systemctl restart lyra-sync`.
* Interrupted downloads resume from `cache/<track_id>.part` with HTTP Range, also after reboot.

### Storage full
Downloads stop when free space would drop below max(500 MB, 5 % of the card); the error
"storage full" appears and the queue retries every 30 minutes. Free space by deleting tracks in the
cloud with the device's deletion policy set to **mirror** (Devices → settings), or by deleting
files you added under `/var/lib/lyra/music/local/` and running `lyra rescan`. With policy `keep`
(default) cloud deletions keep the file on the device (`cloud_deleted`). `df -h /var/lib/lyra`
and `du -sh /var/lib/lyra/*` show where the space goes.

### Database corruption / recovery
* lyra-core runs an integrity check at start. A corrupt `database/lyra.db` is moved aside
  (`lyra.db.corrupt-<timestamp>`) and the newest good backup from `/var/lib/lyra/backups/` is
  restored automatically (or a fresh DB is created); playback starts anyway and a full sync
  rebuilds cloud data. Look for `database failed integrity check` in `journalctl -u lyra-core`.
* Manual: `lyra backups` lists backups, `sudo lyra backup` makes one now,
  `sudo lyra restore /var/lib/lyra/backups/<file>.db` stops core + sync, verifies and restores.
  The `lyra-backup.timer` takes daily backups.
* The identity is not in the database; it survives any DB restore.

### Player state not resumed after reboot
Resume restores the queue and position **paused** (by design). Set `player.resume_autoplay` to
`true` (`PATCH /api/settings`) to continue playing automatically.

## Cloud (music.leyth.dev)

### 401 / 403 / CSRF
* `401 unauthorized`: no or expired `lyra_session` cookie (30-day sliding expiry; a password change
  revokes other sessions). Log in again. The cookie is `Secure`: it is not sent over plain http
  except to `localhost` in browsers.
* `403 forbidden` on POST/PATCH/PUT/DELETE: header `X-Lyra-Client: web` missing (CSRF defence).
  The SPA sends it; scripts must too.
* `403 signup_disabled`: an account exists and `ALLOW_SIGNUP` is `"false"`.
* `404` for an object you think exists: resources of other accounts answer 404, never 403.
* `429 rate_limited`: honour `Retry-After` (login/signup 10/min/IP, user API 600/min).
* Device API: `401` = wrong/revoked token (device removed); `409` on register = secret mismatch.

### Upload failures
* `415 unsupported_media_type` on create: extension not allowed; on complete: the first bytes do
  not match an audio format (file renamed/corrupt); the object is deleted.
* `413 payload_too_large`: file > `MAX_UPLOAD_BYTES`.
* `400`/`422` on a part PUT (binding mode): `Content-Length` must equal the exact part size (8 MiB,
  last part smaller); the part token is valid 15 minutes — request new part URLs and resume
  (`POST /uploads` with the same sha256 returns the pending upload).
* **Presigned mode + CORS**: the browser console shows a CORS error on `PUT
  https://<account>.r2.cloudflarestorage.com/...`: set the bucket CORS for origin
  `https://music.leyth.dev`, methods PUT/GET/HEAD and **expose `ETag`**
  (`npx wrangler r2 bucket cors list lyra-music`). Missing ETag ⇒ the part cannot be recorded.
  `SignatureDoesNotMatch` / 403 from R2: wrong `R2_ACCESS_KEY_ID` / `R2_SECRET_ACCESS_KEY` /
  `R2_ACCOUNT_ID`, a token not scoped to `lyra-music`, or `R2_BUCKET_NAME` ≠ bucket name.
  Remove the three secrets to fall back to binding mode.

### D1 migration errors
* `Couldn't find a D1 DB with the name or binding 'lyra-db'`: run from `cloud/worker` and set the
  real `database_id` in `wrangler.toml` (remote) — the placeholder works only with `--local`.
* `table ... already exists`: the database was created by hand; migrations are tracked in
  `d1_migrations`. Never edit an applied migration; add a new numbered file.
* `wrangler d1 migrations apply` prompts for confirmation; in scripts set `CI=1`.
* Local state lives in `cloud/worker/.wrangler/state` (or `--persist-to <dir>`); delete it to start
  fresh locally.

### `wrangler dev` / deploy will not start
* `Incorrect type for map entry '<NAME>'`: the Worker entry module (`src/index.ts`) must export only
  the default handler (fixed in v1; guarded by `test/entry.test.ts`).
* `The directory specified by the "assets.directory" field ... does not exist`: build the SPA
  (`npm --prefix web run build`) or pass `--assets <dir>` for API-only dev.
* Cron does not run in `wrangler dev`; trigger with `curl http://127.0.0.1:8787/cdn-cgi/local/scheduled`.

## Web
* Blank page after deploy: `web/dist` was not built before `wrangler deploy`; rebuild and deploy.
  Deep links work because assets use `not_found_handling = "single-page-application"`.
* Local development: run `wrangler dev` (port 8787) in `cloud/worker` and `npm --prefix web run dev`
  (port 5173, proxies `/api`). Logging in on `http://127.0.0.1:5173` may lose the `Secure` cookie
  in some browsers; use `http://localhost:5173`.
* Device shows **offline**: no heartbeat for 45 s. Check the Pi's internet and `journalctl -u lyra-sync`.
  Remote commands to an offline device return `409 device_offline`; delivered commands expire
  after 60 s if the device never picks them up.
* Remote command stays `delivered` / ends `failed`: lyra-core is down or rejected it — the error
  text is shown in the command history (`GET /devices/:id/commands`).

## End-to-end simulation (developers)
`python tests/e2e/run_e2e.py --keep` keeps the logs (`wrangler.log`, `lyra-core.log`,
`lyra-sync.log`, `firstboot.log`, `migrations.log`, `results.json`), the simulated Pi root and the
wrangler state, and prints their path. Needs `npm ci` in `cloud/worker`.
