# Contract requests

Append-only. Each entry: who, what, why, and what the requester does until it is decided.

## CR-SYNC-1 (Agent 7 Sync): `artwork_sha256` on Track in `GET /device/sync/changes`
`SyncChangesResponse.tracks` uses the user-facing `Track`, which has only `has_artwork` and
`artwork_url` (`?v=<sha prefix>`). Playlists already carry `artwork_sha256`.
**Request:** add `artwork_sha256: string|null` to each track in the device change feed. This
lets the Pi dedupe artwork by content address before downloading.
**Until then:** lyra-sync downloads `/device/tracks/:id/artwork` once per track, uses the
`X-Artwork-Sha256` header or the hash of the bytes, and re-fetches only when the `?v=` prefix changes.

## CR-SYNC-2 (Agent 7 Sync): pagination of the full snapshot
API.md says "`since=0` ⇒ full snapshot … paginated … `cursor` only final when `has_more=false`".
It does not say how the device asks for page 2 of a snapshot. `since=<intermediate cursor>`
cannot express "the rest of the snapshot".
**Request:** each changes response includes `next_cursor: string|null` (opaque). The device sends
it back as `&cursor=<next_cursor>` with the same `since`. For incremental pages the server may
leave `next_cursor` null; the device then uses `since=<cursor>` of the previous page.
**Device behaviour (implemented):** use `next_cursor` when present, else `since=cursor`. If a
snapshot's later page comes back `full:false`, the snapshot is treated as incomplete. The device
then does NOT reconcile (deletes nothing) and does not advance the cursor.

## CR-SYNC-3 (Agent 7 Sync): plays of local-only tracks
`recent_plays` only contains plays of cloud tracks (`source=cloud` / `trk_` ids). Plays of
`loc_…` tracks are marked `reported=1` locally without being sent, since the cloud cannot
resolve them. The cloud should tolerate (ignore) unknown track ids in `recent_plays` anyway.

## CR-SYNC-4 (Agent 7 Sync → Agent 3 core): m3u8 of cloud-deleted playlists
ARCHITECTURE §6: "exported m3u8 copy is moved to `playlists/deleted/` under `keep`". lyra-sync
deletes the playlist rows. The m3u8 file names are owned by lyra-core's exporter, so lyra-core
should move the stale export on `POST /api/internal/library-changed`. lyra-sync does not touch
`playlists/`.

## Cloud (Agent 5) responses and deviations

Implemented in `cloud/worker` (tests in `cloud/worker/test`). Please fold into `docs/API.md` /
`shared/api-types` (Chief Architect); the Worker already behaves as described.

### CR-SYNC-1: accepted
Device-API tracks (`GET /device/sync/changes`) carry `artwork_sha256: string|null`. The user API
does not. Suggested type: `SyncTrack = Track & { artwork_sha256: string | null }`.
On the device API, `artwork_url` points to `/api/v1/device/tracks/<id>/artwork?v=…`, not to
the cookie route.

### CR-SYNC-2: accepted as proposed
Every changes response has `next_cursor: string|null`. A full snapshot is pinned to the revision
at its first page: every page reports `cursor = <that revision>`, `full: true`. While
`has_more`, `next_cursor` is an opaque token. Send it back as `&cursor=<token>`, keeping
`since=0`, or any `since`, because a token always means "continue the snapshot". On the last page
`next_cursor` is null, and the server records that the device completed a snapshot. Snapshot
pages are keyset-paginated by id, tracks first, then playlists. A page can contain both.
**Update (lead's contract revision, now in API.md):** incremental pages carry a `next_cursor`
token too, which encodes the last change seq of the page. While `has_more`, the device repeats
the same `since` with `&cursor=<next_cursor>`. The older style `since=<cursor>` also keeps
working. A malformed token returns `400`. `shared/api-types` now has
`SyncChangesResponse.next_cursor?: string|null` and `SyncTrack extends Track { artwork_sha256?: string|null }`.
Both changes are additive.

### CR-SYNC-3: accepted
Unknown, foreign or malformed entries in `recent_plays` are silently ignored. Plays are stored
only for tracks owned by the device's user. Each play is deduplicated by
`(device_id, track_id, played_at)`.

### CL-1: full-snapshot triggers (clarification)
`full: true` is returned when any of these holds:
- `since=0` or a `cursor` token is present;
- `since` is above the user's library revision (cursor from another DB or owner);
- `since` is below the retention watermark;
- the device has been (re)claimed but has not completed a snapshot since. On claim, the server
  sets `devices.sync_cursor = -1`.

### CL-2: claim code format
`claim_code` in responses is the display form `XXXX-XXXX` (Crockford base32). It also appears in
`claim_url`. `POST /devices/claim` accepts any case, with or without the dash, and maps
`I`/`L`→`1` and `O`→`0`. D1 stores it normalized without the dash. Heartbeat renews an
expired claim code automatically while the device is unclaimed, so `claim_code` is null only when
claimed.

### CL-3: binding-mode part PUT
`PUT /api/v1/uploads/:id/parts/:n/data?token=…` requires `Content-Length`, which browsers always
send for Blob bodies. Its value must equal the exact part size: `part_size` for every part
except the last, which takes the remainder. A wrong size returns `422`, or `413` if too large.
The Worker also records the part (etag + size) itself, so `POST /uploads/:id/parts/:n` is
optional in binding mode. Calling it is harmless and idempotent. The route is authenticated only
by the HMAC token, which covers upload id, part number and expiry. It needs no cookie and no
`X-Lyra-Client` header.

### CL-4: smart playlists are read-only for track edits
`PUT` and `POST /playlists/:id/tracks` on a playlist with `smart_rules` return `409 conflict`.
To edit manually, `PATCH` with `smart_rules: null` first; that keeps the current materialized
tracks. `POST /playlists/:id/refresh` on a non-smart playlist returns `409`. With
`sort: "random"`, library changes only remove non-matching tracks and append new matches. Only
create, `PATCH` and refresh reshuffle.

### CL-5: commands
- Heartbeat expires `pending` commands older than 60 s. Commands that are `delivered` but never
  acked become `expired` after 1 h (cron).
- A late ack of an `expired` command is accepted.
- Re-acking with the same status returns `204`. Acking with a different final status returns
  `409`.
- `play_playlist.playlist_id` must belong to the user (`422` otherwise).
- `set_output.address` must be a MAC and is upper-cased.
- Payload fields not listed for a command type are rejected with `422`.

### CL-6: miscellaneous
- `POST /auth/signup` with an already registered email returns `403 signup_disabled` while
  signup is closed. This avoids revealing which emails exist. When signup is open, it returns
  `409 conflict`.
- `POST /uploads` when a track with the same sha256 exists but is `corrupt` starts a normal
  upload (`201`). Completing it repairs the existing track in place: same id, status `ready`,
  change logged.
- `GET /tracks`: the default sort is `title asc`. With `sort=created_at`, the default order is
  `desc`.
- `POST /device/sync/report` requires a claimed device (`403` otherwise). `corrupt_track_ids`
  is limited to the device owner's tracks.
- `GET /device/tracks/:id/file` also sends `X-Content-Sha256`.
- Migration `0002_worker_support.sql` adds two tables and some indexes; 0001 is unchanged:
  - `server_keys`: HMAC key, used when `UPLOAD_TOKEN_SECRET` is unset.
  - `change_retention`: per-user prune watermark.
- `library_revision` is `max(max change seq, prune watermark)`, so it never goes backwards.

## Agent 3 (Player / lyra-core) — additive notes and requests

### CR-PL-1: internal settings keys `player.state` and `player.queue`
lyra-core persists resume state in the `settings` table under two keys that are *not* part of
`DEFAULT_SETTINGS` (and are filtered out of `GET/PATCH /api/settings`):
`player.state` = `{version,context,index,track_id,position_ms,state,queue_length,saved_at}` (small,
written every 10 s while playing and on every change) and `player.queue` = `string[]` of track ids
(written only when the queue changes, to spare the SD card). No schema change.

### CR-PL-2: `local_api_pin` config key
`lyra.config.load_config()` does not read `local_api_pin`. lyra-core reads it itself from
`config.extra["local_api_pin"]`, env `LYRA_LOCAL_API_PIN`, or `[lyra] local_api_pin` in lyra.conf.
Request (Chief Architect): optionally add a `local_api_pin: str | None` field to `Config`.
Behaviour: PIN required for LAN requests except `GET /api/status` and static files; loopback
(lyra-sync, CLI) is exempt.

### CR-PL-3: additive response fields (local API)
* `/api/status`: `device` also carries `claim_expires_at`, `owner_name`, `last_sync_result`,
  `registered`, `registration_error` (from `sync_state`); top-level `local_api:{pin_required}`.
  `device.name` = `sync_state.device_name` (cloud) else setting `device.name`.
* `PlayerState` also carries `mpd_connected: bool`.
* `GET /api/albums` items carry `artwork_track_id`; playlists carry `has_artwork`.
* New `GET /api/player/queue` → `{context,index,items:Track[]}`.
* Error codes beyond the cloud list: `mpd_unavailable` (503) and the Bluetooth codes
  (`invalid_address` 422, `device_not_found` 404, `adapter_unavailable` 503, `pairing_failed` /
  `connection_failed` 409). Rejected `Host` header → 421 `forbidden` (DNS-rebinding defence).

### CR-PL-4: `start_index` semantics
`start_index` (local `POST /api/player/play`, cloud `play_playlist`) is the position in the
playlist's **full** stored order (unavailable entries included). If that entry is unavailable,
playback starts at the next available one.

### CR-SYNC-4: done
On every m3u8 export (incl. `POST /api/internal/library-changed`), exports of playlists that no
longer exist are moved to `playlists/deleted/` under `sync.deletion_policy=keep` and deleted under
`mirror` (applies to local and cloud playlists alike).

## Web (Agent 6) requests and notes

### CR-WEB-1: storage usage by format
`GET /library/stats` reports `formats` as **track counts** per format, but Settings has a
"storage usage by format" view.
**Request:** add `format_bytes: Partial<Record<AudioFormat, number>>` (additive).
**Until then:** Settings shows the total storage (`total_bytes`) and each format's share of the
**track count**.

### CR-WEB-2: playlist artwork response shape
API.md defines `PUT/DELETE /playlists/:id/artwork` only as "like track artwork". The web
ignores the response body and refetches `GET /playlists/:id`. Suggest `{playlist: Playlist}` to
match the track endpoints.

### CR-WEB-3: claim code / ETag normalization (informational, compatible with CL-2 and the uploads route)
- The web sends `claim_code` **without the dash**, uppercase, with Crockford look-alikes
  mapped (O→0, I/L→1). The input auto-formats as `XXXX-XXXX`.
- The web strips quotes and `W/` from part ETags before `POST /uploads/:id/parts/:n`.
- In binding mode the web still calls `POST /uploads/:id/parts/:n` after each part PUT. CL-3 says
  this is harmless. It also adds `X-Lyra-Client: web` to **same-origin** part URLs only, never to
  presigned R2 URLs.

### CR-WEB-4: smart playlists (follows CL-4)
The web hides drag-reorder, add tracks and remove track for playlists with `smart_rules`, and
the add-to-playlist picker leaves smart playlists out. To convert a smart playlist to a regular
one, the user switches its type to "Regular" in the edit dialog, which sends `PATCH smart_rules: null`.

## Product (Agent 9) resolutions

### CR-WEB-1: done
`GET /library/stats` also returns `format_bytes: Partial<Record<AudioFormat, number>>` (sum of
`size_bytes` per format, same keys as `formats`). `LibraryStats.format_bytes` added to
`shared/api-types`. Settings → Storage shows bytes per format and each format's share of
`total_bytes`; it falls back to track-count shares when the field is missing (older Worker).
Tests: `cloud/worker/test/tracks.test.ts`, `web/src/pages/pages.test.tsx` ("Settings storage").

### CR-WEB-2: done (documentation only)
The Worker already answered `PUT/DELETE /playlists/:id/artwork` with `{playlist: Playlist}`
(covered by `cloud/worker/test/playlists.test.ts`). API.md now says so.

### CR-PL-2: done
`Config.local_api_pin: str | None` (`[lyra] local_api_pin` or env `LYRA_LOCAL_API_PIN`; empty =
None). `lyra.api.server.load_pin()` uses it first and keeps the old fallbacks
(`config.extra["local_api_pin"]`, env, re-reading lyra.conf) for configs built without the field.
The local UI prompts for the PIN on 401 (one prompt at a time, at most 3 retries per request),
stores it in `localStorage`, and forgets a stored PIN that the server rejects.

### PR-1: `DeviceState.system.throttled` (additive, optional)
`throttled: bool | null` = Pi firmware reports under-voltage, frequency capping, throttling or
the soft temperature limit *right now* (mask bits 0–3). Source: sysfs `get_throttled` (no
subprocess), else `vcgencmd get_throttled` cached for 60 s, else null. Sent by lyra-sync in every
heartbeat and by lyra-core in `/api/status`. The Worker stores `state_json` as-is (test
`devices.test.ts` "heartbeat keeps additive system fields"). Web device pages and the local UI
show "Running hot" at `cpu_temp_c ≥ 75` and "Throttled" when `throttled === true`.
