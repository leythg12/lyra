# LYRA Cloud: design notes

Owner: Agent 5 (Cloud). Code: `cloud/worker`. Schema: `cloud/migrations`. Deploy:
`deployment/cloudflare/README.md`. Contract: `docs/API.md` + `shared/api-types`. Deviations and
extensions: `docs/CONTRACT_REQUESTS.md` ("Cloud (Agent 5) responses").

## 1. Shape
```
src/
  index.ts        Hono app, auth policy per route family, security headers, error model, scheduled()
  env.ts          Env bindings/vars/secrets, mode helpers
  cron.ts         15-min cleanup
  lib/            auth (sessions, CSRF, device bearer) · crypto (ids, PBKDF2, HMAC, sha256)
                  ratelimit (D1 fixed windows) · library (change log, playlists, smart rules, artwork)
                  objects (Range/ETag streaming from R2, artwork body) · sniff (magic bytes)
                  uploads (part sizes, HMAC part tokens, presigned URLs) · serialize · validate · rows
  routes/         auth · library · tracks · uploads · playlists · devices (user side) · device (Pi API)
test/             vitest + @cloudflare/vitest-plugin (workerd, real local D1 with migrations, R2)
```
- A single Worker serves both `/api/*` and the SPA from `web/dist` (Workers Static Assets,
  `not_found_handling = "single-page-application"`, `run_worker_first = ["/api/*"]`). Non-API
  requests never execute Worker code, so they are free and do not count against Worker requests.
- Shared types come from `@lyra/api-types`, which tsconfig `paths` maps to
  `shared/api-types/src`. Wrangler's esbuild resolves the alias, as the dry-run confirms. Vitest
  resolves it through `resolve.alias`.
- Runtime dependencies: `hono` and `aws4fetch` only. No `nodejs_compat`.

## 2. Request pipeline and security
1. `/api/*`: after the handler, security headers are added: `X-Content-Type-Options: nosniff`,
   `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`,
   `Cross-Origin-Resource-Policy: same-origin`, HSTS, and `Cache-Control: no-store` unless the
   route set its own (artwork: `private, max-age=86400`).
2. Auth policy per path:
   - `/api/v1/device/*` uses the bearer device token. `register` is public and rate-limited.
   - `PUT /api/v1/uploads/:id/parts/:n/data` uses the HMAC token in the URL.
   - Every other route requires `X-Lyra-Client: web` on non-GET/HEAD requests, otherwise
     `403 forbidden` (CSRF). `/auth/*` handles sessions per route; everything else requires a
     valid session cookie.
3. Errors are thrown as `ApiError(code, message)` and rendered as
   `{"error":{"code","message"}}` with the status from the code. Unknown exceptions become a
   logged `500 internal` with no details leaked.
4. Ownership: every user query is scoped by `user_id = session user`, and every device query by
   `devices.user_id`. Resources owned by someone else answer `404`, never `403`, so their
   existence is not leaked. Tests cover cross-user access for tracks, uploads, playlists, devices,
   commands and device file downloads.

**Passwords.** PBKDF2-SHA256 with 100 000 iterations (the WebCrypto maximum on Workers) and a
16-byte salt. Stored as `pbkdf2-sha256$100000$salt$hash`. Comparison is constant-time. Unknown
emails still run PBKDF2 against a dummy hash, so the response timing matches a wrong password.

**Sessions.** A 32-byte random token in `lyra_session`
(`HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age=30d`). Only its SHA-256 is stored. The 30-day
sliding expiry is extended at most once per hour per session, which limits D1 writes, and the
cookie is re-issued when extended. A password change revokes all other sessions.

**Signup policy.** A single conditional `INSERT … WHERE ALLOW_SIGNUP OR NOT EXISTS(users)` makes
the first user race-safe; that user becomes owner.

**Device tokens.** `Bearer <id>.<secret>`. D1 stores `sha256(secret)`, compared in constant time.
Deleting a device row revokes it immediately. The Pi gets `401` on its next call, re-registers
automatically, and shows a new claim code.

**Rate limits.** One atomic `INSERT … ON CONFLICT DO UPDATE … RETURNING count` per request into
`rate_limits(key, minute)`. Limits:
- auth: 10/min per IP (IP = `CF-Connecting-IP` only; client-set forwarding headers are ignored);
- login: 10/min per account (hashed email key), so many-IP guessing is capped too;
- claim: 10/min per user (`POST /devices/claim`);
- register: 5/min per IP;
- device API: 240/min per device;
- user API: 600/min per user.

Exceeding a limit returns `429` with `Retry-After`. Cron removes old windows.

## 3. Data model notes
- All multi-statement writes go through `db.batch()`, which is atomic in D1. There are no
  interactive transactions. Bulk rewrites use **`json_each`** so that the statement count stays
  constant: replacing a 5 000-entry playlist is 2 statements, not 5 000. D1 counts every
  statement against the per-invocation query limit (50 on the free plan, 1 000 on paid). The
  single-statement bulk writes are:
  - playlist content replace and insert;
  - removing a deleted track from every playlist;
  - smart playlist re-materialization;
  - `recent_plays` ingestion;
  - corrupt-track marking.
- `playlist_tracks(position)` is always contiguous from 0 and is rewritten as a whole. Order and
  duplicates are preserved exactly.
- **Change log.** Every track and playlist mutation appends to `changes` in the same batch as the
  mutation. This covers create, patch, delete, artwork, removal from playlists on track delete,
  smart re-materialization and corrupt marking.
- **Smart playlists** are materialized server-side on create, PATCH, refresh, and after any
  track upload, edit, delete or corrupt report. A change is logged only when the content actually
  changed. With `random` sort, the existing shuffle is kept across library changes, so devices
  are not re-synced for nothing.
- Artwork objects are content-addressed per user: `u/<uid>/art/<sha256>.<ext>`. They are shared
  by duplicated playlists and identical album art, and deleted only when no track or playlist
  references them. Audio lives at `u/<uid>/t/<sha256>.<ext>`.

### Schema additions (`0002_worker_support.sql`, additive)
| Table | Purpose |
|---|---|
| `server_keys` | HMAC key for binding-mode part tokens. Generated on first use, unless the `UPLOAD_TOKEN_SECRET` secret is set. |
| `change_retention(user_id, pruned_through)` | Watermark of pruned changes. `since < pruned_through` returns a full snapshot, and the library revision never decreases. |
| indexes | `changes(created_at)`, `uploads(status, expires_at)`, `sessions(expires_at)`, `device_commands(status, created_at)` for cron. |

`devices.sync_cursor` is the last `since` the device confirmed:
- An incremental call sets it to `since`.
- Completing a full snapshot sets it to the snapshot revision.
- Register and claim set it to `-1`, which forces a full snapshot even if the device sends a
  stale non-zero cursor, for example after changing owner.

## 4. Uploads
1. `POST /uploads` validates the extension, size (≤ `MAX_UPLOAD_BYTES`), sha256 and metadata.
   - A ready track with the same sha256 returns `{duplicate:true}`.
   - A pending upload with the same sha256 returns that upload, with `uploaded_parts`, so the
     client can resume.
   - Otherwise the Worker runs `createMultipartUpload` with 8 MiB parts.
2. **Presigned mode** applies when `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY`
   are all set. Part URLs are SigV4 query-signed with `aws4fetch` against
   `https://<account>.r2.cloudflarestorage.com/<bucket>/<key>?partNumber=&uploadId=`, with
   `X-Amz-Expires=900` and `UNSIGNED-PAYLOAD`. Audio never touches the Worker. The bucket CORS
   rules must expose `ETag`. The multipart upload is created through the binding, and its
   `uploadId` is shared with the S3 API.
3. **Binding mode** is the default. URLs point to
   `/api/v1/uploads/:id/parts/:n/data?token=<exp>.<HMAC(upload,part,exp)>`, valid for 15 min.
   The Worker checks the token and that `Content-Length` equals the exact expected part size.
   It then passes `request.body` (a stream) to `uploadPart` without buffering, and records the
   part itself.
4. `POST /uploads/:id/complete`:
   - checks that all parts are present, then completes the multipart upload;
   - reads only the **first 64 KiB** with a ranged `get`;
   - checks the object size;
   - sniffs magic bytes: `ID3` and MPEG frame sync → mp3, `fLaC`, `RIFF/RF64…WAVE`,
     `….ftyp` → aac (m4a), ADTS sync → aac, `OggS` → ogg. ID3 is skipped before testing for
     flac or ADTS.
   On a mismatch the Worker deletes the object, marks the upload aborted and answers `415`. On
   success it creates the track (or repairs a `corrupt` one), logs the change, and re-materializes
   smart playlists. Completing again is idempotent.
5. Abandoned uploads expire after 7 days, and cron aborts them in R2.

## 5. Device sync
- **Heartbeat.** One batch does all of the following:
  - stores `state_json` (≤ 32 KiB; error lists clipped to 10 × 300 chars), `last_seen_at` and
    `last_ip`;
  - inserts recent plays, owner's tracks only, with `INSERT OR IGNORE` dedupe;
  - expires pending commands older than 60 s;
  - flips the remaining pending commands to `delivered` with `RETURNING`;
  - reads the library revision and the owner name.

  While unclaimed, the heartbeat returns a valid claim code and renews it if it expired. A device
  is online when its last heartbeat is less than 45 s old.
- **Changes.** In incremental mode, the server reads raw change rows after `since`
  (`LIMIT limit+1`), dedupes them, and answers with the **current** state: live rows go into
  `tracks`/`playlists`, missing ones into `deleted_*_ids`. `cursor` is the last seq of the page.
  Full mode is keyset-paginated by id, tracks first, then playlists, and pinned to the revision at
  page 1. In both modes, while `has_more`, the device repeats the same `since` with
  `&cursor=<next_cursor>`. The token is opaque: it encodes a snapshot position or the last seq of
  an incremental page.
  Changes made during a snapshot are replayed incrementally afterwards, which is idempotent.
- **Downloads.** `GET /device/tracks/:id/file` streams the R2 object body directly. It supports
  `Range` (`bytes=N-`, `N-M`, `-S`), `206` + `Content-Range`, `416`, `ETag: "<sha256>"`,
  `If-None-Match` → 304, and `If-Range`. Size comes from D1, so the request needs only one R2
  `get`.
- **Sync report.** Stored, and cron keeps the last 50 per device. `corrupt_track_ids` flags only
  the owner's tracks as `corrupt` and logs changes. A re-upload of the same file repairs the track.

## 6. Cron (`*/15 * * * *`)
Each run does the following, and stays bounded (≤ ~35 D1 statements per run):
- expires claim codes;
- expires pending commands older than 60 s, and delivered-but-unacked ones older than 1 h;
- deletes expired sessions;
- prunes rate-limit windows older than 5 min;
- deletes finished upload rows older than 30 d;
- keeps the last 50 sync reports per device;
- aborts up to 10 expired pending uploads;
- prunes `changes` older than 90 d for up to 10 users per run. Pruning only goes up to the lowest
  `sync_cursor` among that user's incrementally-syncing devices, so a device that is behind keeps
  its history. Devices at `-1` take a full snapshot anyway. The watermark goes into
  `change_retention`.

## 7. Environment
| Name | Kind | Required | Default | Meaning |
|---|---|---|---|---|
| `DB` | D1 binding | yes | – | `lyra-db` |
| `MUSIC` | R2 binding | yes | – | `lyra-music` |
| `ASSETS` | assets binding | yes | – | `web/dist` |
| `ALLOW_SIGNUP` | var | no | `"false"` | `"true"` lets anyone sign up. The first user can always sign up. |
| `MAX_UPLOAD_BYTES` | var | no | `1073741824` | Max audio file size. |
| `PUBLIC_URL` | var | no | `https://music.leyth.dev` | Base for `claim_url`. |
| `R2_BUCKET_NAME` | var | presigned | `lyra-music` | Bucket name in presigned URLs. |
| `R2_ACCOUNT_ID` | secret | presigned | – | Cloudflare account id. |
| `R2_ACCESS_KEY_ID` | secret | presigned | – | R2 API token key id (Object R/W, bucket-scoped). |
| `R2_SECRET_ACCESS_KEY` | secret | presigned | – | R2 API token secret. |
| `UPLOAD_TOKEN_SECRET` | secret | no | generated, stored in D1 | HMAC key for binding-mode part URLs. |

## 8. Platform limits and why they are fine
- **Request body size.** Workers cap it at 100 MB on Free/Pro. Upload parts are 8 MiB, so even
  binding mode stays far below the cap. A 1 GiB file is 128 parts, against R2's 10 000-part
  maximum. R2 requires equal-sized non-final parts of ≥ 5 MiB, which the size check enforces.
- **CPU.** Free plan: 10 ms per request. Paid: 30 s by default.
  - All file I/O is streamed, and the Worker never hashes audio. Hashing a 1 GiB file would mean
    reading all of it through the Worker, which costs seconds of CPU and runs into the 128 MB
    memory limit. Integrity is therefore end-to-end instead:
    - the browser computes SHA-256 before upload, which is also the dedupe key;
    - the Worker validates size and magic bytes from a 64 KiB ranged read;
    - the **Pi verifies SHA-256 of every download**, reports mismatches, and the cloud flags
      those tracks `corrupt`.
  - PBKDF2 with 100k iterations costs tens of ms of CPU on login and signup only. That can exceed
    the free plan's 10 ms burst. Workers Paid is recommended. All other endpoints use well under
    a few ms.
- **D1 queries per invocation.** 50 on Free, 1 000 on Paid. Bulk operations use constant
  statement counts (json_each). The per-request work that still grows is smart-playlist
  re-materialization, at one `SELECT` per smart playlist. Keep fewer than about 40 smart
  playlists on the free plan.
- **Memory.** 128 MB. The largest in-memory items are:
  - playlist import (≤ 3 MiB content plus the library's id, title and artist list);
  - artwork (≤ 5 MiB);
  - JSON responses (≤ 500 items).

## 9. Free-tier budget: heartbeat polling
Assumptions: one Pi heartbeating every 15 s, plus a changes poll every 300 s. Remote-control
bursts add 3 s heartbeats for 2 min after each command.

| Item | Per device per day |
|---|---|
| Heartbeats (86 400 / 15) | 5 760 requests |
| Changes polls (86 400 / 300) | 288 requests |
| 20 remote commands/day × 40 fast heartbeats | 800 requests |
| **Total Worker requests** | **≈ 6 850** |
| D1 rows written: rate-limit upsert + device update per heartbeat (≈ 2) | ≈ 13 000 |
| D1 rows read: auth, limit, commands, revision, owner (≈ 6–10 per heartbeat) | ≈ 50 000 |

Free-plan limits:
- Workers: 100 000 requests/day.
- D1: 5 M rows read/day, 100 k rows written/day, 5 GB.
- R2: 10 GB storage, 1 M Class A and 10 M Class B operations/month, no egress fees.

What fits:
- With one Pi plus normal web use (~1 000 requests/day), you use about **8 %** of the request
  quota and about **13 %** of D1 writes.
- **About 10 devices** fit comfortably. D1 writes are the first limit, at roughly 7 devices for
  100k writes. Beyond that, move to Workers Paid, which includes 10 M requests and 50 M D1
  writes, or raise `heartbeat_interval_s`.
- Static asset requests are free and not counted.
- Downloads: each file download is 1 R2 Class B op (1 `get`) plus 1 Worker request. Range
  resumes add one more each.
- In binding mode, uploads cost 1 Worker request and 1 Class A op per 8 MiB part. Presigned mode
  removes the Worker request.

## 10. Testing
```sh
cd cloud/worker
npm test          # vitest run — Workers runtime via @cloudflare/vitest-plugin (miniflare/workerd)
npm run typecheck # tsc --noEmit
npx wrangler deploy --dry-run --outdir dist   # bundle check (needs web/dist or --assets <dir>)
```
The tests call the real Worker against real local D1, with every migration applied, and local R2.
`beforeEach` wipes the tables. Suites:
- **auth**: policy, cookies, CSRF, sliding expiry, password change, rate limits;
- **tracks**: binding-mode multipart upload end to end, resume, wrong part size and token,
  magic-byte rejection, all formats, size/ext/sha validation, abort, presigned URL shape, list
  filters and pagination, patch, artwork, Range stream, library stats/artists/albums/duplicates,
  cross-user;
- **playlists**: exact order with duplicates, replace/insert, contiguous positions after track
  delete, from album/artist, duplicate with shared artwork, smart rules incl. random stability,
  import/export, change log, cross-user;
- **devices**: register/claim/normalization/expiry/renewal, secret conflict, register rate limit,
  online window, patch → heartbeat settings, delete → 401 → re-register, command validation,
  offline 409, delivery, ack, expiry, history, plays ingestion, cross-user;
- **sync**: paginated full snapshot, incremental dedupe/tombstones/pagination, snapshot
  fallbacks, Range/206/304/If-Range file download, ownership, artwork headers, corrupt report;
- **cron**: the real `scheduled()` handler;
- **releases** (v0.4): semver order, admin 404 without secret, 401/429, streamed bundle hashing,
  90 MB limit, sha-matched publish, immutability, unpublish/purge, channel semantics,
  min_compatible stepping, claimed-only device access, Range/ETag/304 download;
- **videos** (v0.4): sniffing, binding-mode multi-part upload, dedupe, storage accounting,
  rename/delete + change log, device feed (snapshot order, incremental, tombstones), Range file,
  per-video sync state, PIN set/require/change/remove, wrong-PIN rate limit, cross-user.

## 11. v0.4: OTA releases and videos

### Schema (`0003_v04_releases_videos.sql`)
- `releases` (version PK, channel, sha256, size_bytes, r2_key, min_compatible_version,
  requires_reboot, changelog, published, created_at, updated_at, published_at). A row appears when
  the bundle is uploaded and is visible to devices only while `published = 1`.
- `videos` (per user, `UNIQUE(user_id, sha256)`), `video_settings` (optional PIN hash).
- `uploads.kind` (`track` | `video`, default `track`) and `uploads.video_id`: one multipart
  machinery (`lib/uploads.ts`) for both; music routes filter `kind = 'track'`.
- `changes` is rebuilt to allow `entity = 'video'` (SQLite cannot alter a CHECK). The rebuild keeps
  every row and seq and re-seeds the AUTOINCREMENT high-water mark from
  `max(max(seq), max(change_retention.pruned_through))`, so change seqs (library revisions) never
  go backwards. No other table references `changes`.

### R2 key layout (bucket `lyra-music`)
| Key | Content |
|---|---|
| `u/<user_id>/t/<sha256>.<ext>` | audio |
| `u/<user_id>/art/<sha256>.<jpg|png|webp>` | artwork (unchanged) |
| `u/<user_id>/v/<sha256>.<mp4|mov|mkv|webm>` | videos (v0.4) |
| `releases/<version>/lyra-<version>.tar.gz` | OTA bundles (v0.4) |

### Releases
Bundle PUT: `Content-Length` must be ≤ 90 MiB (Workers request-body limit is 100 MB on Free/Pro).
The body is piped through a TransformStream that feeds `crypto.DigestStream("SHA-256")`, then a
`FixedLengthStream` (R2 needs a known length) into `MUSIC.put`; nothing is buffered. Publishing
requires the sha256 computed there (release.sh compares it with its local hash). Device downloads
use `streamObject` (Range/ETag, never buffered). SemVer comparison: `lib/semver.ts`.

### Videos
Same part protocol as music (8 MiB parts, ≤ 512 parts at 4 GiB; R2 allows 10 000). Completion
sniffs 4 KiB via a ranged read. A verified PIN is cached per isolate for 5 min (salted SHA-256 of
the PIN bound to the stored hash) so that every video request does not cost a 100k-iteration
PBKDF2; changing/removing the PIN invalidates it.

### Environment additions
| Name | Kind | Required | Default | Meaning |
|---|---|---|---|---|
| `VIDEO_MAX_BYTES` | var | no | `4294967296` | Max size per video. |
| `RELEASE_ADMIN_TOKEN` | secret | for releases | – | Bearer token of the release admin API. Unset ⇒ `/api/v1/admin/*` is `404`. Generate with e.g. `openssl rand -base64 32`; give the same value to release.sh as `LYRA_RELEASE_TOKEN`. |

### Deploy steps for v0.4 (owner, from `cloud/worker`, after `wrangler login`)
```sh
npm ci && npm --prefix ../../web ci
npm test && npm run typecheck                         # all green
npm --prefix ../../web run build                     # web/dist with the new chunk
npx wrangler d1 migrations apply lyra-db --remote    # applies 0003_v04_releases_videos.sql (BEFORE deploy)
npx wrangler secret put RELEASE_ADMIN_TOKEN          # paste a long random token; keep it for release.sh
# optional: add VIDEO_MAX_BYTES = "4294967296" under [vars] in your (git-ignored) wrangler.toml
npx wrangler deploy
```
Never commit `wrangler.toml` (account ids) or the token. Rollback: redeploy the previous Worker;
the 0003 schema is additive for v0.3 code (v0.3 inserts into `changes` still satisfy the new
CHECK; v0.3 ignores the new tables/columns).
