# LYRA Security

This document covers the LYRA threat model, the controls that are in place (with file
references), the findings of the v1 security audit, where secrets live, the risks that remain,
and how to report a vulnerability.

Components: **LYRA OS** on a Raspberry Pi 4B (`pi/lyra`, `pi/os`, `deployment/installation`),
**LYRA Cloud**, a Cloudflare Worker with D1 and R2 (`cloud/worker`, `cloud/migrations`), and
**LYRA Web**, the React SPA at `https://music.leyth.dev` (`web`).

---

## 1. Threat model

### Assets
| Asset | Where | Impact if compromised |
|---|---|---|
| User password hashes, session tokens | D1 `users`, `sessions` (hashes only) | account takeover |
| Music files, artwork, metadata, playlists | R2 `u/<user_id>/…`, D1 | privacy loss; tampering |
| Device credentials (`device_id` + `device_secret`) | Pi `/var/lib/lyra/device/` (0600), D1 `devices.secret_hash` | impersonating the device, reading the owner's library |
| Claim codes | D1 `devices.claim_code` (30 min), Pi local UI / QR | attaching someone else's device to your account |
| R2 S3 keys, upload HMAC key | Wrangler secrets / D1 `server_keys` | arbitrary bucket access / forged part uploads |
| Wi-Fi PSK | `lyra-wifi.txt` on the boot partition (shredded after import), NM keyfile 0600 | network access |
| Playback control | Pi local API (LAN) | annoyance, privacy (history) |

### Actors
* **Anonymous Internet attacker**: can reach the Worker only.
* **Other LYRA user** on the same cloud instance (when `ALLOW_SIGNUP=true`): authenticated, and
  may try IDOR against another user's data or devices.
* **LAN attacker**: on the same Wi-Fi as the Pi. Can reach the local API on port 80.
* **Malicious web page** in the owner's browser: CSRF, DNS rebinding against `lyra.local`,
  clickjacking.
* **Compromised or buggy cloud data**: the Pi treats every server-supplied string as untrusted
  (paths, ids, hashes).

### Trust boundaries
1. **Browser and Worker** (`/api/v1/*` except `/device/*`). The browser authenticates with an
   HttpOnly session cookie. Every non-GET request needs the `X-Lyra-Client: web` CSRF header.
2. **Pi and Worker** (`/api/v1/device/*`). The Pi authenticates with
   `Authorization: Bearer <device_id>.<device_secret>`. It uses HTTPS with certificate
   verification, and the device can only reach its owner's data.
3. **LAN and Pi local API** (`:80`). The API is unauthenticated by default, which is an
   appliance-style design choice. Defences are a Host allowlist (DNS rebinding), the
   `X-Lyra-Local: 1` header (CSRF), an optional PIN with lockout, and `/api/internal/*`
   restricted to loopback.
4. **Browser and R2 via presigned URLs**. These are short-lived (15 min), per-part S3 SigV4 URLs
   for a key in the user's own namespace. In binding mode, uploads instead go to Worker URLs
   signed with HMAC tokens.
5. **lyra-sync and lyra-core** on the Pi. They talk over loopback HTTP (`/api/internal/*`), and
   commands are validated again locally.

---

## 2. Controls implemented

### Cloud Worker (`cloud/worker/src`)
* **Authentication policy per route family**: `src/index.ts`. Cookie auth with `requireUser`,
  the CSRF header on every non-GET, device bearer auth inside `routes/device.ts`. Binding-mode
  part PUTs are authenticated by an HMAC token.
* **Sessions** (`src/lib/auth.ts`):
  * A 256-bit random token. Only its SHA-256 is stored.
  * The cookie is `HttpOnly; Secure; SameSite=Lax; Path=/`, with a 30-day sliding expiry.
  * Logout deletes the row.
  * A password change deletes every other session (`routes/auth.ts`).
* **Passwords** (`src/lib/crypto.ts`):
  * PBKDF2-SHA256 with 100 000 iterations (the WebCrypto maximum on Workers) and a 16-byte salt.
  * Comparison is constant-time.
  * Unknown emails go through a dummy hash, so their timing matches.
  * Passwords must be at least 10 characters.
* **Signup policy** (`routes/auth.ts`): the first user becomes owner. Later users are accepted
  only when `ALLOW_SIGNUP=true`. This is enforced inside one conditional `INSERT`, so it is
  race-safe. When signup is closed, the API does not reveal whether an email is registered.
* **Rate limits** (`src/lib/ratelimit.ts`): fixed one-minute windows in D1, updated with one
  atomic upsert.

  | Scope | Limit |
  |---|---|
  | Login and signup, per IP | 10/min |
  | Login, per account (hashed email key, across all IPs) | 10/min |
  | Device claim, per user | 10/min |
  | Device register, per IP | 5/min |
  | Device API, per device | 240/min |
  | User API, per user | 600/min |

  The IP comes from `CF-Connecting-IP` only (`lib/http.ts` `clientIp`).
* **IDOR**: every user query is scoped by `user_id`, using `getTrack`, `getPlaylistRow`,
  `getUpload` and `getOwnedDevice`. Track ID lists are checked with `assertOwnedTracks`.
  `play_playlist` commands must reference the caller's own playlist. Device endpoints derive
  `uid` from the authenticated device row (`requireClaimed`). Heartbeat play history is joined
  against `tracks.user_id`.
* **Devices** (`routes/device.ts`, `routes/devices.ts`):
  * Re-registering an existing ID with a different secret is rejected with `409`, so a device
    cannot be hijacked.
  * Claim codes are 8 characters of Crockford base32 (40 bits) from a CSPRNG, expire after
    30 minutes, and are rate limited.
  * A claim is a conditional update, so two users racing for the same code cannot both win.
  * Deleting a device revokes its secret.
  * Command payloads are validated per type against an allowlist of fields with bounds. A
    command is only created for a device the user owns.
* **Uploads** (`routes/uploads.ts`, `lib/uploads.ts`):
  * Extensions are allowlisted and the size is capped by `MAX_UPLOAD_BYTES` (1 GiB).
  * Part numbers are bounded `1..part_count`.
  * Binding-mode part sizes are exact, checked through `Content-Length`.
  * HMAC-SHA256 part tokens are bound to `upload_id`, the part number and the expiry. They last
    15 minutes and are compared in constant time.
  * Presigned URLs also last 15 minutes and cover a single part.
  * At completion, the total size is checked and the magic bytes are sniffed (the first 64 KiB
    must match the declared format). On failure, the object is deleted.
  * R2 keys are built only from server values: `u/<user_id>/t/<sha256 hex>.<allowlisted ext>`
    and `u/<user_id>/art/<sha256>.<ext>`.
* **Artwork** (`lib/objects.ts`, `lib/sniff.ts`): limited to 5 MiB, read with a hard cap. The
  declared type must be JPEG, PNG or WebP and match the magic bytes, so SVG and HTML are
  impossible. It is served with the sniffed `Content-Type` and `nosniff`.
* **Response headers** (`lib/http.ts` `SECURITY_HEADERS`): `nosniff`, `X-Frame-Options: DENY`,
  `Referrer-Policy: no-referrer`, CORP same-origin, HSTS, and
  `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'; sandbox` on every API
  response. JSON responses are `Cache-Control: no-store`. Playlist exports are
  `Content-Disposition: attachment` with a sanitized filename.
* **SPA static assets** (`web/public/_headers`, applied by Workers Static Assets): CSP with
  `script-src 'self' 'wasm-unsafe-eval'`, no inline script, `frame-ancestors 'none'`,
  `object-src 'none'`, `base-uri 'none'`, and `connect-src` limited to self and R2. Also HSTS,
  nosniff, `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy` and COOP.
* **SQL**: every value is a bound parameter. Dynamic `ORDER BY` comes from the `SORTS`
  whitelist, and `LIMIT`/`OFFSET` are validated integers (`routes/tracks.ts`). Dynamic `SET`
  column names are code constants.
* **Input limits**:
  * JSON bodies are capped at 1 MiB by default (`readJson`).
  * Heartbeat state is limited to 32 KiB, and the errors lists are clipped.
  * Playlist imports accept up to 3 MiB of content and at most 10 000 entries. Echoed labels are
    clipped to 300 characters.
* **Errors and secrets**: errors return a code and a message, never a stack trace. Device
  secrets, password hashes and session tokens are never serialized (`lib/serialize.ts`).
* **Cron** (`src/cron.ts`): runs a bounded number of statements per run and only touches
  expired or stale rows.

### Web (`web/src`)
* There is no `dangerouslySetInnerHTML` and no `href` built from data. React escapes all
  rendered text, including device state and track tags.
* `?next=` redirects allow same-origin relative paths only. Control characters and backslashes
  are rejected, and the resolved origin is checked (`auth/AuthContext.tsx` `safeNext`).
* No tokens or secrets live in JavaScript. The session cookie is HttpOnly. IndexedDB holds only
  upload resume state: sha256, upload ID, filename, sizes and part ETags
  (`upload/store.ts`, `upload/types.ts`).
* The CSRF header is sent only to same-origin URLs, never to presigned R2 URLs
  (`upload/transport.ts`).

### Pi (`pi/lyra`, `pi/os`, `deployment`)
* **Local API** (`pi/lyra/api/server.py`):
  * **Host allowlist** against DNS rebinding: IP literals, `localhost`, `lyra`, the hostname and
    `*.local`.
  * **CSRF header** `X-Lyra-Local: 1` on every non-GET. No CORS headers are sent, so preflights
    fail.
  * **Internal endpoints** (`/api/internal/*`) are loopback only.
  * **Optional PIN**: compared in constant time. After 5 wrong PINs, that IP is locked out for
    60 s.
  * **Request limits**: bodies up to 64 KiB, chunked bodies rejected, duplicate JSON keys and
    NaN rejected, URIs up to 4 KiB, 30 s socket timeout.
  * **Static files**: traversal-safe (segments are checked, the path is resolved and must stay
    inside the root) and served with a CSP.
  * **Artwork**: resolved only through `safe_root_path` inside `artwork/`.
* **Cloud data validation** (`pi/lyra/sync/common.py`, `engine.py`, `downloader.py`):
  * IDs must match `ENTITY_ID_RE`, hashes must be 64 lowercase hex characters, and extensions
    come from an allowlist.
  * Paths are content-addressed `music/cloud/<sha[0:2]>/<sha>.<ext>`, built only after
    validation.
  * Each download is verified by size and SHA-256 (artwork too), capped by `max_bytes`, and
    checked against free space (500 MB or 5 % kept free).
  * The m3u8 export strips line breaks and sanitizes filenames (`player/library.py`).
* **Sync client** (`pi/lyra/sync/client.py`):
  * TLS uses `ssl.create_default_context()` with `CERT_REQUIRED` and hostname checking. It
    cannot be disabled.
  * Plain `http://` is refused unless the host is loopback or `LYRA_ALLOW_INSECURE_HTTP=1` is set
    for a development cloud.
  * JSON responses are capped at 32 MiB, and the token is never logged.
* **Identity** (`pi/lyra/device/identity.py`):
  * The `device_id` is `LYRA-` plus a UUIDv4 from `secrets`. It is never derived from the MAC
    address and never regenerated; it is restored from backup if the file is damaged.
  * The secret is 32 random bytes, written atomically with mode 0600 into `device/` (0700).
* **Subprocesses** (`bluetooth/backend_bluetoothctl.py`, `audio/alsa.py`, `tools/diagnostics.py`):
  argument lists with `shell=False` and timeouts. MAC addresses, card names and levels are
  validated by regex before use.
* **systemd** (`pi/os/systemd/*.service`):
  * Services run as the unprivileged `lyra` user with `NoNewPrivileges`, `ProtectSystem=strict`,
    `ReadWritePaths=/var/lib/lyra`, `RestrictAddressFamilies`, `SystemCallFilter=@system-service`,
    `MemoryMax=96M` and `UMask=0027`.
  * The only capability is `CAP_NET_BIND_SERVICE`, for lyra-core.
  * Directory modes come from `pi/os/system/tmpfiles-lyra.conf` (`device/`, `database/` and
    `backups/` are 0700).
* **MPD** listens on `127.0.0.1:6600` only (`pi/os/mpd/mpd.conf`), and `mpd.socket` is masked
  (`deployment/installation/install.sh`, `pi/os/system/services.txt`).
* **polkit** (`pi/os/polkit/50-lyra.rules`): only the user `lyra` is covered, and only for
  start/stop/restart of five named units plus reboot and power-off.
* **Wi-Fi import** (`pi/scripts/lyra-wifi-import`):
  * Runs under `umask 077` with `set -euo pipefail`. The PSK is never printed.
  * The keyfile is 0600 and written atomically.
  * The source file is shredded afterwards.
* **Install and update** (`deployment/installation/*.sh`): `set -euo pipefail` throughout, and
  there is no `curl | bash`. Update downloads are HTTPS only, with an optional `--sha256` check.

---

## 3. Audit findings (v1)

| ID | Sev. | Component | Finding | Status | Test |
|---|---|---|---|---|---|
| SEC-01 | Low | Cloud | `clientIp` fell back to client-controlled `X-Real-IP` when `CF-Connecting-IP` was absent, enabling rate-limit evasion and spoofing of `last_ip`. | **Fixed**: `CF-Connecting-IP` only (`lib/http.ts`). | `cloud/worker/test/security.test.ts` SEC-01 |
| SEC-02 | Medium | Cloud | Login was limited per IP only, so a many-IP (botnet) guessing attack against one account was unlimited. | **Fixed**: an additional limit of 10/min per account, keyed by a hashed email (`routes/auth.ts`). | security.test.ts SEC-02 |
| SEC-03 | Low | Cloud | `POST /devices/claim` had no dedicated limit (only 600/min per user). | **Fixed**: 10/min per user (`routes/devices.ts`). | security.test.ts SEC-03 |
| SEC-04 | Low | Cloud | API responses had no CSP. User-influenced bodies opened directly as documents were not sandboxed. | **Fixed**: `default-src 'none'; frame-ancestors 'none'; sandbox` (`lib/http.ts`). | security.test.ts SEC-04 |
| SEC-05 | Low | Cloud | Playlist import had no bound on entry count, and the `unmatched` list echoed labels without limit (CPU and response size on the free plan). | **Fixed**: at most 10 000 entries, labels clipped to 300 characters (`routes/playlists.ts`). | security.test.ts SEC-05 |
| SEC-06 | Medium | Web | The SPA's static assets were served with no CSP, HSTS, nosniff or frame protection, leaving it open to clickjacking and with no XSS defence in depth. | **Fixed**: `web/public/_headers`. | `web/src/lib/headers.test.ts` |
| SEC-07 | Medium | Pi | The local API PIN had no attempt limit, so a 4-digit PIN could be brute-forced over the LAN in seconds. | **Fixed**: 5 failures, then a 60 s lockout per IP, with `429` and `Retry-After` (`api/server.py`). | `pi/tests/test_security.py` PinThrottleTests |
| SEC-08 | Medium | Pi | `CloudClient` accepted `http://` for any host. A misconfigured `cloud_url` would have sent the bearer device token in clear text. | **Fixed**: plain HTTP only for loopback, or with `LYRA_ALLOW_INSECURE_HTTP=1` (`sync/client.py`). | test_security.py InsecureHttpTests |
| SEC-09 | Low | Pi | The m3u8 export removed only `\n` from names. A cloud playlist or track name containing `\r` (or U+2028) could inject an extra path line. | **Fixed**: all line breaks collapsed (`player/library.py` `_one_line`). | test_security.py M3uExportTests |
| SEC-10 | Low | Web | `safeNext` accepted `/\t/evil.com`-style values (browsers strip tabs and newlines). React Router navigation kept it in-app, so this was defence in depth. | **Fixed**: control characters and backslashes rejected, origin verified. | `web/src/lib/lib.test.ts` SEC-10 |
| SEC-11 | Low | Cloud | Presigned R2 part URLs do not bind `Content-Length`, so a user can PUT oversized parts. | **Accepted**: the key is in the user's own namespace and the URL lasts 15 minutes. The total size is checked at completion and a mismatched object is deleted, and cron aborts stale uploads after 7 days. Signing `content-length` (aws4fetch `allHeaders`) is not verified against R2 and could break uploads. | (size check covered in `tracks.test.ts`) |
| SEC-12 | Info | Cloud | The upload `sha256` is declared by the client and is not re-hashed by the Worker; 1 GiB will not fit the Workers CPU budget. | **Accepted**: only affects the uploader's own library. The Pi verifies SHA-256 on download and reports corrupt tracks, which are flagged. | `pi/tests/test_sync_downloader.py` |
| SEC-13 | Info | Pi | The local API is unauthenticated on the LAN by default. `GET /api/status` shows the claim code of an *unclaimed* device, so a LAN attacker could claim it first. | **Accepted (design)**: appliance UX, as with Sonos or AirPlay. The owner sees "already claimed" and recovers by having that account remove the device, or by a factory reset. Set `local_api_pin` on untrusted networks. | `test_api_server.py` PinTests |
| SEC-14 | Info | Cloud | PBKDF2 uses 100 000 iterations, below the current OWASP guidance (600 000). | **Accepted (platform)**: this is the Workers WebCrypto maximum. Mitigated by the 10-character minimum and the per-IP and per-account limits. | `auth.test.ts` |
| SEC-15 | Info | Cloud | The per-account login limit lets an attacker lock the owner out of *logging in* for the current minute. Existing sessions are unaffected. | **Accepted**: the trade-off favours brute-force resistance, and the window is one minute. | security.test.ts SEC-02 |
| SEC-16 | Info | Cloud | Unclaimed device rows are never garbage-collected. Registration is rate limited to 5/min per IP. | **Accepted**: low growth. Recommend a cron job to delete unclaimed devices that have not been seen for 30+ days. | — |
| SEC-17 | Info | Pi | `ThreadingHTTPServer` creates one thread per connection with no cap, so a LAN slowloris is possible. | **Accepted**: LAN only, 30 s socket timeout, `MemoryMax=96M`, and systemd restarts lyra-core. Playback (MPD) is a separate process. | — |
| SEC-18 | Info | Pi | When `nmcli --offline` is available, the Wi-Fi PSK is passed in nmcli's argv during first boot. | **Accepted**: it runs before NetworkManager and before any user session, on a single-user appliance. The fallback keyfile writer never puts it in argv. | `test_os_files.py` |
| SEC-19 | Info | Cloud | After the owner deletes a device, anyone who knows its ID could pre-register it with their own secret, so the real device gets `409`. | **Accepted**: denial of service only, and the ID is a random 122-bit UUID. No data access is possible. | `devices.test.ts`, security.test.ts |
| SEC-20 | Info | Deploy | `lyra update <https url>` without `--sha256` only warns. | **Accepted**: HTTPS only (`--proto '=https'`). Recommend always publishing and passing the SHA-256. | — |
| SEC-21 | Info | Pi | The local UI keeps the PIN in `localStorage` on the Pi origin. | **Accepted**: the PIN is a LAN convenience barrier, not an account credential. The origin is CSP-protected and renders with `textContent` only. | — |

**Verified with no change needed**:
* IDOR scoping on every cloud route.
* SQL parameterization and `ORDER BY` whitelisting.
* Cookie flags, token hashing, logout, and revocation on password change.
* Constant-time comparisons.
* Coverage of the CSRF header.
* Rejection of device register hijack.
* Command payload validation.
* HMAC part tokens (bound to the upload, the part and the expiry).
* Artwork sniffing and the served types.
* The R2 key construction.
* Path traversal guards on the Pi (static files, artwork, music, m3u8 export names).
* Subprocess argument lists.
* Identity file modes, and that the ID is not derived from the MAC.
* TLS verification.
* SHA-256 and size checks on downloads.
* The free-space guard.
* Body limits.
* MPD bound to localhost, with the socket masked.
* polkit scope, and the safety of `install.sh` and `update.sh`.
* The offline-first split: lyra-core never needs the network.
* No Cloudflare API tokens in `web/` or `pi/`.

---

## 4. Secret management

| Secret | Lives in | Never in |
|---|---|---|
| `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` (bucket-scoped R2 token, Object R/W) | `wrangler secret put …` (Worker secrets); `cloud/worker/.dev.vars` for local dev (git-ignored, `.dev.vars.example` has placeholders) | `wrangler.toml`, the frontend bundle, Pi config |
| `UPLOAD_TOKEN_SECRET` (optional HMAC key) | Worker secret; otherwise auto-generated once into D1 `server_keys` | responses, logs |
| Cloudflare API token used to deploy | the operator's `wrangler login` / CI secret | the repo, the Worker, the Pi |
| User passwords | PBKDF2 hash in D1 only | logs, responses |
| Session tokens | the browser's HttpOnly cookie; SHA-256 in D1 | JavaScript, localStorage |
| Device secret | Pi `/var/lib/lyra/device/credentials.json` (0600, dir 0700, owner `lyra`); SHA-256 in D1 | logs, diagnostics, backups of the DB, the local API |
| Wi-Fi PSK | NM keyfile 0600; the boot file is shredded after import | logs |

The frontend contains no secrets. All of its authority comes from the session cookie.

---

## 5. Residual risks and recommendations

1. **The LAN local API is unauthenticated by default** (SEC-13). On shared or untrusted networks,
   set `local_api_pin` (6+ digits) in `/etc/lyra/lyra.conf`. Claim the device soon after first
   boot.
2. **PBKDF2 is capped at 100k iterations on Workers** (SEC-14). If Workers ever offers a higher
   cap or native Argon2, raise `PBKDF2_ITERATIONS`. `verifyPassword` already reads the iteration
   count from each stored hash, so a rehash on login can be added without a migration.
3. **Free-plan CPU and D1 limits**: rate limiting costs one D1 write per request. Under a
   volumetric attack, add a Cloudflare WAF rate-limiting rule on `/api/v1/auth/*` and
   `/api/v1/device/register` in front of the Worker.
4. **Presigned part size** (SEC-11): if R2 is confirmed to enforce a signed `content-length`, sign
   it with aws4fetch `allHeaders: true`.
5. **D1 rate-limit windows are fixed**, so a burst of up to 2x the limit is possible around a
   minute boundary. This is acceptable for these limits.
6. **Optional hardening**: add a cron cleanup of stale unclaimed devices (SEC-16), cap the number
   of concurrent local API connections (SEC-17), and add a signed release manifest for
   `lyra update` (SEC-20).
7. **Physical access** to the Pi (the SD card) exposes the device secret and the library. This is
   out of scope. If you lose the device, remove it in LYRA Web; that revokes its secret.

---

## 6. Reporting a vulnerability

Please report security issues privately. Do not open a public issue. Email the maintainer of
`music.leyth.dev` (security contact: the repository owner) with:
* the affected component (Cloud, Web, Pi) and version (`lyra --version`, or the Worker deploy
  date);
* reproduction steps or a proof of concept;
* the impact as you understand it.

You will get an acknowledgement within 7 days. Fixes for confirmed High and Critical issues are
targeted within 30 days, and reporters are credited unless they prefer otherwise. Please do not
test against other users' data or run denial-of-service tests against the production instance.

## v0.3 additions: hotspot, network ownership, icons

| ID | Area | Control | Status |
|---|---|---|---|
| SEC-30 | Network ownership | Only `lyra-net` (own system user, no login) has NetworkManager rights; polkit grants exactly `network-control`, `settings.modify.system`, `enable-disable-wifi`, `wifi.scan`, `wifi.share.protected` (`pi/os/polkit/50-lyra-network.rules`). The touchscreen lost its NM rights; lyra-core reaches lyra-net through a 0660 Unix socket (group `lyra-net`). | implemented, `test_os_network.py` |
| SEC-31 | Network API | `/api/network/*` changes are POSTs → `X-Lyra-Local: 1` + optional PIN, like all settings. The hotspot password is never in a GET; only `POST /api/network/hotspot/reveal`. On the hotspot the network itself is WPA2-protected. | implemented, `test_net.py` |
| SEC-32 | Hotspot secret | 12 chars from a 31-symbol alphabet (`secrets`, ≈59 bits), generated on first boot, `/var/lib/lyra-net/hotspot.json` 0600 in a 0700 dir. `install.sh --image` and the pi-gen stage abort if hotspot credentials or the NM hotspot profile exist in the image. Password on nmcli's argv (accepted, same as SEC-18). | implemented |
| SEC-33 | Captive portal | DNS hijack (`address=/#/10.42.0.1`) only in NetworkManager's shared-mode dnsmasq (hotspot). lyra-core redirects foreign Host names only for connections to 10.42.0.1 while the hotspot is active; on home networks the 421 Host check (DNS-rebinding guard) is unchanged. Redirect target is a fixed URL (no open redirect). | implemented, `test_net.py` |
| SEC-34 | Join fallback | A failed join (wrong password / not found / timeout) deletes the half-created profile and restores the hotspot, so a mistyped password cannot lock the owner out. | implemented, `test_net.py` |
| SEC-35 | Owner secrets in git | `cloud/worker/wrangler.toml` (account values) is git-ignored; the committed template is `wrangler.example.toml`. `r2-cors.json`, `r2-creds.png` ignored. | implemented |
| SEC-36 | Offline UIs | Touchscreen and lyra.local load nothing from the internet (icons: local Lucide font / inline SVG, no CDN). | `test_no_emoji.py` |

Residual: anyone within Wi-Fi range who has the hotspot password (shown on the touchscreen) gets
the same access as a LAN client; set `local_api_pin` if the touchscreen can be seen by others.
