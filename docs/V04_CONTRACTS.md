# LYRA v0.4.0 — contracts shared by the parallel work streams

Branch `feature/v0.4-ota`. Read `ARCHITECTURE.md`, `docs/LOCAL_API.md`, `docs/NETWORK.md`,
`docs/SCREEN.md`, `SECURITY.md` first. This file is the source of truth for interfaces between
streams; if you need to change it, write the change here and say so in your report.

## Ownership (do not edit files owned by another stream)
| Stream | Owns |
|---|---|
| Lead | `pi/lyra/net/**`, `pi/lyra/screen/**` (except `videos.py`), `pi/lyra/api/server.py`, `pi/lyra/api/static/{index.html,app.js,app.css}`, `pi/lyra/api/routes_system.py`, `pi/lyra/sys/**`, `pi/os/**` (except the files listed for other streams), `deployment/installation/**`, `deployment/image-builder/**`, `pi/lyra/config.py`, `pi/lyra/db.py`, package lists, docs other than those below |
| A — Cloud | `cloud/**`, `web/**`, `shared/api-types/**`, `docs/API.md` (additions), `docs/CLOUD.md` |
| B — Updater | `pi/lyra/update/**`, `pi/lyra/api/routes_update.py`, `pi/os/update/**`, `pi/os/systemd/lyra-update*.{service,timer}`, `deployment/release.sh`, `deployment/keygen.sh`, `deployment/release/**`, `docs/UPDATES.md`, `pi/tests/test_update*.py` |
| C — Video | `pi/lyra/video/**`, `pi/lyra/api/routes_video.py`, `pi/lyra/api/static/videos.js`, `pi/lyra/screen/videos.py`, `pi/lyra/sync/**` (video additions only, keep music sync behaviour identical), `pi/os/systemd/lyra-video.service`, `docs/VIDEO.md`, `pi/tests/test_video*.py` |

Needs outside your area (packages, install.sh lines, polkit rules, units to enable, groups) go in
your final report as an explicit list; the lead wires them.

## Versions and layout (all streams)
* App version: `lyra.config.VERSION = "0.4.0"`. Release versions are SemVer `MAJOR.MINOR.PATCH`.
* Image version: `deployment/image-builder/VERSION` = `0.4.0`.
* Code layout on the device (new in v0.4):
  ```
  /opt/lyra/releases/<version>/            one tree per release (read-only, root:root)
      lyra/            python package (pi/lyra)
      os/              pi/os (units, configs, polkit, ...)
      scripts/         pi/scripts
      installation/    deployment/installation (install.sh --activate uses it)
      MANIFEST.json    the signed manifest this release was installed from (or "source" for the image)
  /opt/lyra/current  -> releases/<version>     (atomic symlink switch)
  /opt/lyra/previous -> releases/<old version> (rollback target, kept: last 2 releases)
  ```
  Every LYRA unit uses `Environment=PYTHONPATH=/opt/lyra/current`. Installing from a source tree
  (install.sh / image build) creates `releases/<VERSION>` the same way (B provides
  `python3 -m lyra.update.layout install-source --src <repo> --root /opt/lyra`, lead calls it).
* `install.sh --activate --src <release dir>`: (lead) installs units/configs/polkit/dbus/udev from a
  release dir without apt, without touching `/var/lib/**`, then `systemctl daemon-reload`.
  lyra-update calls it as root for the new release, and for the previous one on rollback.

## lyra-update (B)
* Root service `lyra-update.service`, socket `/run/lyra-update/control.sock` (mode 0660, group
  `lyra`), JSON line protocol like lyra-net (`{"op","args"}` -> `{"ok","result"|"error"}`).
* Ops: `status`, `check` (online), `install` `{source:"online"|"file", path?}`, `rollback`,
  `set_config` `{channel:"stable"|"beta", auto:bool}`, `uploaded` `{path}` (offline bundle).
* Public progress file `/run/lyra-update/status.json` (0644): `{phase:"idle|checking|downloading|
  verifying|installing|restarting|health_check|rolling_back|done|failed", progress:0-100,
  current, target, message, requires_reboot, updated_at}`. lyra-screen shows the "Updating…"
  splash while phase is not idle/done/failed.
* Local API (B, `routes_update.py`, registered via `register(api, route, route_raw)`):
  `GET /api/update` (status + config + current/previous version + last result),
  `POST /api/update/check`, `POST /api/update/install` `{}` (online, waits for idle playback
  unless `{now:true}`), `POST /api/update/rollback`, `POST /api/update/config`
  `{channel?,auto?}`, `POST /api/update/upload` (raw stream, ≤ 200 MB, saved to
  `/var/lib/lyra/updates-incoming/`, then `uploaded` op → `{verified, version, changelog}`; the
  UI then calls install `{source:"file"}`).
* Bundle `lyra-<version>.tar.gz`: `manifest.json`, `manifest.sig` (raw Ed25519 signature of the
  exact manifest.json bytes, base64), `payload/` (lyra/, os/, scripts/, installation/).
  Manifest: `{format:1, version, min_compatible_version, created_at, git_commit, channel,
  requires_reboot, required_packages:[...], migrations:[...], changelog, files:{"payload/...":
  sha256}, key_rotation?:{new_public_key, signature_by_old}}`.
* Keys: Ed25519. Public key(s) on the device: `/etc/lyra/update-keys/*.pub` (PEM,
  SubjectPublicKeyInfo), installed from `pi/os/update/keys/`. Private key only at
  `$LYRA_SIGNING_KEY` (default `~/.lyra/keys/lyra-release.key`, outside the repo). Device verifies
  with `python3-cryptography`. `.gitignore` gets `*.key`, `*.pem.private`, `lyra-release*.key`.

## Cloud update endpoints (A implements, B consumes)
* `GET /api/v1/device/updates/latest?channel=stable|beta&current=<ver>` (device auth, claimed) →
  `{available:bool, release:{version, channel, min_compatible_version, requires_reboot,
  changelog, size_bytes, sha256, published_at, url:"/api/v1/device/updates/<ver>/bundle"}|null}`.
  `available` = a published release on that channel with version > current and
  min_compatible_version <= current.
* `GET /api/v1/device/updates/<version>/bundle` (device auth) → bytes, Range/206, `ETag:"<sha256>"`.
* Admin (release.sh), `Authorization: Bearer $LYRA_RELEASE_TOKEN` (Worker secret
  `RELEASE_ADMIN_TOKEN`, compared in constant time; endpoints 404 when the secret is unset):
  `PUT /api/v1/admin/releases/<version>/bundle` (body = bundle, ≤ 90 MB, sha256 computed by the
  Worker while streaming to R2) → `201 {sha256,size_bytes}`;
  `POST /api/v1/admin/releases/<version>` `{channel, min_compatible_version, requires_reboot,
  changelog, sha256}` → `201` publishes; `DELETE /api/v1/admin/releases/<version>` unpublishes.

## Videos (A cloud, C device)
* Formats in: mp4, mov, mkv, webm. Cloud max per video `VIDEO_MAX_BYTES` (default 4 GiB); local
  max `video.max_upload_bytes` setting (default 2 GiB); both also refuse when the upload would
  leave less than the storage-full reserve (5 % / 500 MB) free.
* Cloud (A): user API under `/api/v1/videos` — list, multipart upload (same part protocol as
  music uploads; presigned R2 when configured, else binding mode; never one big Worker body),
  rename (PATCH title), delete. Change log entity `video`. Device sync feed
  (`GET /api/v1/device/sync/changes`) additionally returns `videos:[{id,title,filename,format,
  size_bytes,sha256,created_at,updated_at}]` and `deleted_video_ids:[]` (old devices ignore
  unknown keys). `GET /api/v1/device/videos/<id>/file` (Range). Optional section PIN per user:
  `GET /api/v1/videos/lock` → `{pin_enabled}`, `POST /api/v1/videos/pin` `{pin:"1234"|null,
  current_pin?}`, video endpoints require header `X-Lyra-Videos-Pin` when enabled (PBKDF2-hashed,
  rate limited like login).
* Device (C): `/var/lib/lyra/videos/{originals,ready,thumbs}`; transcode once with ffmpeg
  (nice/ionice, fit 480×320 letterboxed, fps capped to the panel profile, AAC stereo, thumbnail);
  cloud videos arrive through lyra-sync (deletes follow the cloud). Local API (`routes_video.py`):
  `GET /api/videos`, `POST /api/videos/upload?filename=` (raw stream), `PATCH|DELETE
  /api/videos/<id>`, `GET /api/videos/<id>/thumb`, `GET /api/videos/player`,
  `POST /api/videos/<id>/play`, `POST /api/videos/player/(pause|resume|stop|seek|volume|tap)`,
  `POST /api/videos/pin`, `POST /api/videos/unlock`. No route or page text advertises the section.
* Player: separate service `lyra-video.service` (user lyra, groups video audio bluetooth) writes
  frames to the panel framebuffer and draws its own control overlay; lyra-screen stops presenting
  while a video is active and forwards taps (`POST /api/videos/player/tap {x,y}`). Audio to the
  current LYRA output (analog `plughw:CARD=Headphones` / bluez-alsa), A/V offset setting.
  Pauses music on start (remembers), `GET /api/videos/player` → `{state, video_id, position_ms,
  duration_ms, music_was_playing}`.
* Hidden entry: touchscreen = 5 taps on the Settings tab within 3 s (lead wires the gesture and
  calls `lyra.screen.videos.open_videos(app)`); local web + LYRA Web = 5× Backspace within 3 s
  with no text field focused (lead wires local, A wires LYRA Web; `videos.js` exports
  `window.lyraVideos.open()`).

## Privileged helper (lead)
`lyra-apply@<what>.service` (root oneshot, `python3 -m lyra.sys.apply <what>`): applies requests
written by unprivileged services to `/var/lib/lyra/system-requests/<what>.json`:
`wifi-country`, `boot-verbose`, `ssh`, `timezone`. polkit lets users `lyra` and `lyra-net` start
`lyra-apply@*.service` only.

## Test & quality bar (all streams)
Python 3.11+ stdlib-first (apt packages allowed: list them). Every feature has unit tests that run
on Windows (`python -m unittest discover -s pi/tests -t pi`) and Linux; skip only with a clear
reason. No emoji in UI files (`tools/lint_no_emoji.py`); icons = Lucide (`tools/icons/build_icons.py`,
add names there and re-run with the lucide-static 1.67.0 package). Never claim hardware results.

## Changes by A (cloud, LYRA Web) — clarifications and additive extensions
* `GET /api/v1/device/updates/latest`: `current` is required (`400` if missing/not SemVer; a
  pre-release/build suffix is accepted). Among the candidates the contract defines, the highest
  version is returned (a device too old for the newest release gets the newest one it may install).
  `channel` defaults to `stable`.
* Admin: `PUT .../bundle` requires `Content-Length` (`413` above 90 MiB before reading) and answers
  `409` for a version that is currently published (unpublish first). `POST` returns
  `201 {release}`; no bundle `404`, sha256 mismatch `409`, `min_compatible_version` > version `422`.
  `DELETE` returns `200 {release, purged:false}`; `?purge=1` also deletes row + bundle. Added
  `GET /api/v1/admin/releases` (list). Admin rate limit: 30 req/min per IP.
* Videos: extensions `.mp4 .m4v .mov .mkv .webm` (`.m4v` has `format:"mp4"`). Upload sub-routes are
  `/api/v1/videos/uploads[/:id[/parts[/:n]]|/complete]` (same bodies as music uploads); binding-mode
  part data uses the shared `/api/v1/uploads/:id/parts/:n/data?token=`. Also `GET /api/v1/videos/:id`.
  `GET /api/v1/videos` → `{items, count, total_bytes, max_bytes}`, each item adds
  `sync:{devices, synced}`. Rename body `{title}` (1–300 chars).
* PIN: 4–8 digits. Missing/wrong `X-Lyra-Videos-Pin` ⇒ `403 forbidden`; 5 wrong PINs per user per
  minute, then `429`. `POST /videos/pin` requires `current_pin` while a PIN is set. Device endpoints
  are not PIN-gated.
* Sync feed: `videos` and `deleted_video_ids` are always present (possibly empty); full snapshots
  page tracks → playlists → videos.
* Additive: `LibraryStats.storage_bytes`; `DeviceState.update?: {current, available?, phase?, channel?}`
  (B: please report it in the heartbeat state; LYRA Web shows "Update x.y.z" on the Devices page).

## Changes by C (videos), wired by the lead
* Extra local routes: `POST /api/videos/player/music {resume:bool}` (resume or leave the music
  paused after a video), `GET|PATCH /api/videos/settings` (A/V offset, max upload size).
* PIN token: header `X-Lyra-Videos-Token` (JSON GET handlers also accept `?t=`); 15 min sliding.
* server.py (lead): JSON handlers declaring `**kw` receive `client_ip` and `headers`; raw routes
  without a Content-Length get an empty body (so `DELETE /api/videos/<id>` needs no `{}`).
* lyra-screen calls `lyra.screen.videos.poll(app)` every second while lyra-core answers (the
  module throttles itself), so a video started from the web UI takes over the panel.
* Docs: docs/VIDEO.md.
