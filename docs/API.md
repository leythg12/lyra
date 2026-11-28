# LYRA Cloud API v1 — normative contract

Base URL: `https://music.leyth.dev/api/v1` (local dev: `http://127.0.0.1:8787/api/v1`).
TypeScript types: `shared/api-types/src/index.ts` (must match this file).
All bodies are JSON (`Content-Type: application/json`) unless stated. Timestamps are ISO-8601 UTC
strings (`2026-11-24T10:00:00.000Z`). Durations in milliseconds. Sizes in bytes.

## Conventions
* **Errors**: HTTP status + `{"error": {"code": "snake_case_code", "message": "human text"}}`.
  Codes used: `bad_request`, `validation_failed`, `unauthorized`, `forbidden`, `not_found`,
  `conflict`, `duplicate`, `payload_too_large`, `unsupported_media_type`, `rate_limited`,
  `device_offline`, `signup_disabled`, `internal`.
* **User auth**: cookie `lyra_session`. Every non-GET/HEAD user request must include header
  `X-Lyra-Client: web`, else `403 forbidden` (CSRF defence).
* **Device auth**: `Authorization: Bearer <device_id>.<device_secret>`.
* **IDs**: prefix + 20 chars of lowercase base32 random: `usr_`, `trk_`, `pl_`, `upl_`, `cmd_`, `ses_`.
  Device IDs are `LYRA-<UUID upper>`.
* **Pagination**: `?limit=` (default 100, max 500) and opaque `?cursor=`; response has `next_cursor` (string|null).
* **Rate limits** (per IP unless noted, fixed 1-minute windows stored in D1):
  login/signup 10/min, login 10/min per account (email, across IPs), device claim 10/min per user,
  device register 5/min, device API 240/min per device, user API 600/min per user.
  The client IP is taken from `CF-Connecting-IP` only.
  Exceeded ⇒ `429 rate_limited` with `Retry-After`.

## Objects
```jsonc
User     { "id","email","name","created_at","is_owner": bool }
Track    { "id","title","artist","album","album_artist","track_number":int|null,"disc_number":int|null,
           "year":int|null,"genre":string|null,"duration_ms":int|null,"format":"mp3|flac|wav|aac|ogg",
           "mime","size_bytes","sha256","has_artwork":bool,"artwork_url":string|null,
           "status":"ready|corrupt","created_at","updated_at" }
           // artwork_url (user API) = "/api/v1/tracks/<id>/artwork?v=<artwork_sha256 prefix>" or null
PlaylistSummary { "id","name","description","artwork_url":string|null,"track_count","duration_ms",
                  "smart_rules": SmartRules|null, "created_at","updated_at" }
Playlist  = PlaylistSummary + { "track_ids": string[] /* ordered, may repeat */, "tracks": Track[] /* same order */ }
SmartRules { "match":"all|any", "rules":[{"field":"artist|album|genre|year|title|format","op":"eq|contains|gte|lte","value":string|number}],
             "sort":"title|artist|album|created_at|random", "limit": int|null }
Device   { "id","short_id","name","status":"online|offline","last_seen_at":string|null,"claimed_at",
           "deletion_policy":"keep|mirror","version":string|null,"state": DeviceState|null }
DeviceState {
  "playback": { "state":"playing|paused|stopped","track_id":string|null,"position_ms":int,"duration_ms":int|null,
                "volume":0-100,"shuffle":bool,"repeat":"off|all|one","context":string|null /* "playlist:<id>"|"album:<name>"|"artist:<name>"|"library" */ },
  "audio":    { "output":"analog|bluetooth","bluetooth": {"address","name","connected":bool}|null },
  "storage":  { "total_bytes","free_bytes","music_bytes" },
  "system":   { "cpu_temp_c":number|null,"mem_used_bytes","mem_total_bytes","uptime_s","load_1m":number,
                "throttled"?:bool|null /* optional, additive: Pi firmware reports under-voltage/freq cap/throttling right now */ },
  "sync":     { "last_sync_at":string|null,"last_result":"ok|partial|failed|never","pending_downloads":int,
                "cursor":int,"errors":string[] },
  "errors":   string[]                     // recent device-level errors (max 10, each ≤ 300 chars)
}
Command  { "id","type","payload":object,"status":"pending|delivered|done|failed|expired",
           "error":string|null,"created_at","updated_at" }
CommandType: "play" {} | "pause" {} | "toggle" {} | "stop" {} | "next" {} | "previous" {}
           | "set_volume" {"volume":0-100} | "seek" {"position_ms"}
           | "play_playlist" {"playlist_id","shuffle"?:bool,"start_index"?:int}
           | "set_shuffle" {"shuffle":bool} | "set_repeat" {"repeat":"off|all|one"}
           | "set_output" {"output":"analog|bluetooth","address"?:string}
           | "sync_now" {}
```

## Auth
| Method | Path | Body | Response |
|---|---|---|---|
| POST | `/auth/signup` | `{email,password(≥10 chars),name}` | `201 {user}` + cookie. `403 signup_disabled` if users exist and `ALLOW_SIGNUP!="true"`. First user gets `is_owner=true`. |
| POST | `/auth/login` | `{email,password}` | `200 {user}` + cookie. Wrong creds ⇒ `401 unauthorized` (same message for unknown email). |
| POST | `/auth/logout` | – | `204`, clears cookie, deletes session. |
| GET | `/auth/me` | – | `200 {user}` or `401`. |
| PATCH | `/auth/me` | `{name?}` | `200 {user}` |
| POST | `/auth/password` | `{current_password,new_password}` | `204`; all other sessions revoked. |

## Library
| Method | Path | Notes |
|---|---|---|
| GET | `/library/stats` | `{track_count,total_bytes,playlist_count,device_count,online_device_count,formats:{mp3:n,...},format_bytes:{mp3:bytes,...}}`. `formats` = track count per format, `format_bytes` = sum of `size_bytes` per format (CR-WEB-1). |
| GET | `/library/artists` | `{items:[{artist,track_count,album_count}]}` (uses `album_artist` fallback `artist`) |
| GET | `/library/albums` | `?artist=` → `{items:[{album,artist,track_count,duration_ms,artwork_url,year}]}` |
| GET | `/library/duplicates` | `{groups:[{reason:"same_hash"|"same_metadata",tracks:Track[]}]}` same_metadata = same lower(title)+lower(artist) and |Δduration| ≤ 2000 ms |
| GET | `/library/recent` | `{uploaded: Track[≤10], played:[{track:Track,played_at,device_id}] (≤10)}` |
| GET | `/tracks` | `?q=&artist=&album=&format=&sort=title|artist|album|created_at|duration|size&order=asc|desc&limit=&cursor=` → `{items:Track[],next_cursor,total}`. `q` matches title/artist/album (case-insensitive LIKE). |
| GET | `/tracks/:id` | `{track}` |
| PATCH | `/tracks/:id` | any of `title,artist,album,album_artist,track_number,disc_number,year,genre` → `{track}`; logs change |
| DELETE | `/tracks/:id` | `204`; deletes R2 objects, removes from all playlists (each playlist change logged), logs track delete |
| GET | `/tracks/:id/stream` | audio bytes with `Range` support (for in-browser preview) |
| GET | `/tracks/:id/artwork` | image bytes, `Cache-Control: private, max-age=86400` |
| PUT | `/tracks/:id/artwork` | raw body, `Content-Type: image/jpeg|png|webp`, ≤ 5 MiB, magic-byte checked → `{track}` |
| DELETE | `/tracks/:id/artwork` | `{track}` |

## Uploads
Allowed: `.mp3 .flac .wav .m4a .aac .ogg .oga .opus`; formats map to `mp3|flac|wav|aac|ogg`.
Max size `MAX_UPLOAD_BYTES` (default 1 GiB). Part size 8 MiB (last part may be smaller).
| Method | Path | Body / Response |
|---|---|---|
| POST | `/uploads` | `{filename,size_bytes,mime,sha256 (64 hex),metadata:{title,artist,album,album_artist,track_number,disc_number,year,genre,duration_ms}}` → if a ready track with that sha256 exists for user: `200 {duplicate:true,track}`. If a pending upload with same sha256 exists: `200 {duplicate:false,upload}` (resume). Else `201 {duplicate:false,upload}`. |
| GET | `/uploads/:id` | `{upload}` |
| POST | `/uploads/:id/parts` | `{part_numbers:int[] (≤ 100)}` → `{parts:[{part_number,url,method:"PUT",headers:{},expires_at}]}` |
| PUT | *part url* | raw bytes. Presigned mode: R2 returns `ETag` header (bucket CORS must expose `ETag`). Binding mode (`/api/v1/uploads/:id/parts/:n/data?token=…`): `200 {etag}`. |
| POST | `/uploads/:id/parts/:n` | `{etag,size_bytes}` → `204` records completed part |
| POST | `/uploads/:id/complete` | → `{track}`; validates all parts present, completes R2 multipart, sniffs format from first bytes (`ID3`/MPEG sync, `fLaC`, `RIFF…WAVE`, `ftyp` (M4A), ADTS sync, `OggS`); mismatch ⇒ object deleted, `415`. |
| DELETE | `/uploads/:id` | abort → `204` |
`Upload = {id,filename,size_bytes,sha256,status:"pending|completed|aborted",part_size,part_count,uploaded_parts:[{part_number,etag,size_bytes}],mode:"presigned|binding",expires_at,created_at}`
Pending uploads expire after 7 days (cleanup on cron trigger).

## Playlists
| Method | Path | Body / Response |
|---|---|---|
| GET | `/playlists` | `{items: PlaylistSummary[]}` ordered by `updated_at desc` |
| POST | `/playlists` | `{name (1–120),description?(≤1000),track_ids?:string[],smart_rules?}` → `201 {playlist}` |
| GET | `/playlists/:id` | `{playlist}` |
| PATCH | `/playlists/:id` | `{name?,description?,smart_rules?}` → `{playlist}` |
| PUT | `/playlists/:id/tracks` | `{track_ids:string[] (≤ 5000)}` replaces entire order → `{playlist}`. All ids must belong to user (`422 validation_failed` otherwise). |
| POST | `/playlists/:id/tracks` | `{track_ids:string[],position?:int}` insert (default append) → `{playlist}` |
| DELETE | `/playlists/:id` | `204` |
| POST | `/playlists/:id/duplicate` | `{name?}` → `201 {playlist}` ("<name> (copy)") |
| PUT/DELETE | `/playlists/:id/artwork` | like track artwork (raw body, `image/jpeg|png|webp`, ≤ 5 MiB, magic-byte checked) → `{playlist}` (CR-WEB-2) |
| GET | `/playlists/:id/artwork` | image |
| POST | `/playlists/from` | `{source:"album"|"artist",album?,artist?,name?}` → `201 {playlist}` ordered by disc, track number, title |
| POST | `/playlists/:id/refresh` | smart playlists: re-materialize `track_ids` from rules → `{playlist}` |
| GET | `/playlists/:id/export?format=m3u8|json` | file download |
| POST | `/playlists/import` | `{format:"m3u8"|"json",content:string,name?}` → `201 {playlist,unmatched:string[]}` matching by `#EXTINF` artist - title or filename |
Smart playlists are materialized server-side (on create/patch/refresh and whenever tracks are uploaded/edited/deleted) so devices only ever see plain ordered `track_ids`.

## Devices (user side)
| Method | Path | Body / Response |
|---|---|---|
| GET | `/devices` | `{items: Device[]}` (online = last_seen_at within 45 s) |
| POST | `/devices/claim` | `{claim_code,name?}` → `200 {device}`; invalid/expired ⇒ `404 not_found`; already claimed ⇒ `409 conflict` |
| GET | `/devices/:id` | `{device, recent_syncs: SyncReport[≤10]}` |
| PATCH | `/devices/:id` | `{name?,deletion_policy?}` → `{device}` |
| DELETE | `/devices/:id` | unclaim + revoke: device row deleted → device must re-register (it will, automatically) → `204` |
| POST | `/devices/:id/commands` | `{type,payload}` → `201 {command}`; offline ⇒ `409 device_offline` |
| GET | `/devices/:id/commands` | `{items: Command[≤50]}` |
`SyncReport = {id,started_at,finished_at,result:"ok|partial|failed",downloaded,deleted,bytes,errors:string[],cursor}`

## Device API (LYRA Connect / Sync)
| Method | Path | Auth | Body / Response |
|---|---|---|---|
| POST | `/device/register` | none | `{device_id,device_secret,info:{hostname,version,model}}` → `201` new / `200` existing with same secret: `{status:"unclaimed"|"claimed",claim_code?,claim_expires_at?,claim_url?}`. Existing id with different secret ⇒ `409 conflict`. Validates id format `^LYRA-[0-9A-F]{8}-[0-9A-F]{4}-4[0-9A-F]{3}-[89AB][0-9A-F]{3}-[0-9A-F]{12}$`, secret ≥ 32 chars. |
| POST | `/device/claim-code` | device | new claim code if unclaimed → `{claim_code,claim_expires_at,claim_url}`; claimed ⇒ `409` |
| POST | `/device/heartbeat` | device | body `{state: DeviceState, recent_plays:[{track_id,played_at,duration_played_ms}]}` → `{claimed:bool,owner_name:string|null,claim_code:string|null,claim_expires_at,library_revision:int,commands:Command[],settings:{deletion_policy,device_name},heartbeat_interval_s:15,sync_interval_s:300}`. Pending commands become `delivered`; commands older than 60 s become `expired`. |
| POST | `/device/commands/:id/ack` | device | `{status:"done"|"failed",error?}` → `204` |
| GET | `/device/sync/changes` | device (claimed) | `?since=<int>&limit=<≤500>` → `{cursor:int,has_more:bool,full:bool,tracks:Track[],deleted_track_ids:string[],playlists:[{id,name,description,artwork_sha256:string|null,created_at,updated_at,track_ids:string[]}],deleted_playlist_ids:string[]}`. `since=0` ⇒ `full:true`, snapshot of all live tracks and playlists (paginated: tracks first, then playlists; `cursor` only final when `has_more=false`). Every response also carries `next_cursor: string|null` (opaque); while `has_more=true` the device requests the next page with `&cursor=<next_cursor>` (same `since`). Tracks in this feed additionally carry `artwork_sha256: string|null`. Unclaimed ⇒ `403 forbidden`. If `since` is older than the oldest retained change, the server also answers with `full:true`. **On a full snapshot the device treats every cloud-sourced track/playlist absent from the snapshot as deleted** (subject to deletion policy). |
| GET | `/device/tracks/:id/file` | device (claimed, owner match) | audio bytes; supports `Range: bytes=N-` (`206`), `ETag: "<sha256>"`, `Content-Length` |
| GET | `/device/tracks/:id/artwork` | device | image; `X-Artwork-Sha256` header |
| GET | `/device/playlists/:id/artwork` | device | image |
| POST | `/device/sync/report` | device | `SyncReport` minus id + `{corrupt_track_ids?:string[]}` → `204` |

## v0.4 additions (additive; v0.3 clients are unaffected)

### Device API: OTA updates
| Method | Path | Auth | Body / Response |
|---|---|---|---|
| GET | `/device/updates/latest` | device (claimed) | `?channel=stable|beta` (default `stable`) `&current=<semver>` (required; pre-release/build suffix allowed) → `{available:bool, release:{version,channel,min_compatible_version,requires_reboot,changelog,size_bytes,sha256,published_at,url:"/api/v1/device/updates/<ver>/bundle"}|null}`. Candidates: published releases on `stable` (and also `beta` when `channel=beta`) with `version > current` and `min_compatible_version <= current` (SemVer 2.0 precedence, numeric). The highest candidate is returned, so a device too old for the newest release is offered the newest release it can install. Bad `current` ⇒ `400`, bad channel ⇒ `422`, unclaimed ⇒ `403`. |
| GET | `/device/updates/:version/bundle` | device (claimed) | bundle bytes (`application/gzip`), streamed from R2; `Range` (`206`/`416`), `If-Range`, `If-None-Match` (`304`), `ETag: "<sha256>"`, `X-Content-Sha256`. Unpublished/unknown ⇒ `404`. |

### Release admin API (deployment/release.sh)
`Authorization: Bearer <token>` where token = Worker secret `RELEASE_ADMIN_TOKEN` (client side:
`$LYRA_RELEASE_TOKEN`), compared in constant time (SHA-256 digests). **When the secret is unset every
`/admin/*` path answers `404 not_found` exactly like an unknown endpoint.** Wrong/missing token ⇒
`401`. Rate limit 30 requests/min per IP (`429` + `Retry-After`). No cookie/CSRF involved.

| Method | Path | Body / Response |
|---|---|---|
| PUT | `/admin/releases/:version/bundle` | raw bundle body, `Content-Length` required, ≤ 90 MiB (`413` otherwise, checked before reading). Streamed to R2 (`releases/<v>/lyra-<v>.tar.gz`) while the Worker computes SHA-256 (`crypto.DigestStream`) → `201 {sha256,size_bytes}`. Replacing the bundle of a published version ⇒ `409` (unpublish first). `version` must be strict `MAJOR.MINOR.PATCH` (`400`). |
| POST | `/admin/releases/:version` | `{channel:"stable"|"beta", min_compatible_version:"X.Y.Z" (≤ version), requires_reboot:bool, changelog:string(≤20000), sha256}` → `201 {release: AdminRelease}` (publishes; re-POST updates the metadata, keeps the first `published_at`). No bundle ⇒ `404`; `sha256` ≠ the hash computed at upload ⇒ `409`. |
| DELETE | `/admin/releases/:version` | unpublish → `200 {release, purged:false}`; `?purge=1` also deletes the row and the R2 bundle → `{purged:true}` |
| GET | `/admin/releases` | `{items: AdminRelease[]}` newest first. `AdminRelease = Release − url + {published, created_at, updated_at}` |

### Device sync feed: videos
`GET /device/sync/changes` responses additionally carry `videos:[{id,title,filename,format,size_bytes,sha256,created_at,updated_at}]`
and `deleted_video_ids:string[]` (always present, possibly empty; older devices ignore them; all
existing keys and their paging are unchanged). Full snapshots page tracks, then playlists, then
videos. Change-log entity `video` (upload complete, rename = `upsert`; delete = `delete`).

| Method | Path | Auth | Body / Response |
|---|---|---|---|
| GET | `/device/videos/:id/file` | device (claimed, owner) | video bytes, same Range/ETag semantics as track files |

### Library stats
`GET /library/stats` gains `storage_bytes` (all stored media of the account). `total_bytes` stays music only.

### Device state
`DeviceState.update?: {current, available?: string|null, phase?, channel?}` (optional, reported by
lyra-update via the heartbeat; LYRA Web shows it on the Devices page).

### Videos (hidden section)
> Internal documentation. The videos section is deliberately **not advertised** anywhere users can
> see it: no navigation item, route, search entry or listing in LYRA Web. LYRA Web opens it only
> with 5x Backspace within 3 s while no text field is focused.

All under `/api/v1/videos`, cookie session + CSRF header like every user endpoint. Formats by
extension: `.mp4 .m4v` (`mp4`), `.mov`, `.mkv`, `.webm`; at completion the first 4 KiB must sniff as
ISO-BMFF/QuickTime (`ftyp`, or a QuickTime top-level atom) for mp4/mov or EBML (`1A45DFA3`) for
mkv/webm, else `415` and the object is deleted. Max `VIDEO_MAX_BYTES` (default 4 GiB) ⇒ `413`.
`Video = {id:"vid_…",title,filename,format,mime,size_bytes,sha256,created_at,updated_at}`.

| Method | Path | Body / Response |
|---|---|---|
| GET | `/videos/lock` | `{pin_enabled}` (never needs the PIN) |
| POST | `/videos/pin` | `{pin:"4-8 digits"|null, current_pin?}` → `{pin_enabled}`. When a PIN is set, `current_pin` is required and verified (wrong ⇒ `403`). |
| GET | `/videos` | `{items:(Video & {sync:{devices,synced}})[], count, total_bytes, max_bytes}`; `synced` = claimed devices whose acknowledged sync cursor is past the video's last change |
| GET | `/videos/:id` | `{video}` |
| PATCH | `/videos/:id` | `{title}` (1–300) → `{video}` |
| DELETE | `/videos/:id` | `204`; R2 object deleted; change `delete` |
| POST | `/videos/uploads` | `{filename,size_bytes,sha256,mime?,title?}` → `201 {duplicate:false,upload}` / `200` resume of a pending upload / `200 {duplicate:true,video}` |
| GET | `/videos/uploads/:id` | `{upload}` |
| POST | `/videos/uploads/:id/parts` | `{part_numbers}` → `{parts: PartUrl[]}` (presigned R2 or binding mode; binding-mode URLs are the shared `/uploads/:id/parts/:n/data?token=`) |
| POST | `/videos/uploads/:id/parts/:n` | `{etag,size_bytes}` → `204` |
| POST | `/videos/uploads/:id/complete` | `{video}` (idempotent) |
| DELETE | `/videos/uploads/:id` | abort → `204` |

PIN: when enabled every endpoint above except `/lock` and `/pin` requires header
`X-Lyra-Videos-Pin: <pin>`; missing or wrong ⇒ `403 forbidden`. The PIN is stored PBKDF2-SHA256
hashed (`video_settings.pin_hash`). Wrong PINs are limited to 5 per user per minute; after that
every PIN check answers `429` (with `Retry-After`) without evaluating the PIN. Music upload
endpoints (`/uploads/:id…`) never see video uploads (`404`). Device endpoints are not PIN-gated.

## Cron
Worker `scheduled` (every 15 min): expire claim codes, expire commands, abort uploads pending > 7 days,
delete expired sessions, prune rate-limit rows, prune `changes` older than 90 days only if all of the user's devices have a cursor beyond them (otherwise keep).
