# LYRA Sync (lyra-sync) — design and protocol walkthrough

`lyra-sync` (`python3 -m lyra.sync`, package `pi/lyra/sync/`) is the only process on the Pi that
talks to the cloud. Playback never depends on it. It can be stopped, crash, or stay offline for
weeks, and lyra-core keeps playing whatever is on disk.

| Module | Role |
|---|---|
| `client.py` | `CloudClient`: stdlib `http.client`, bearer token, `User-Agent: LYRA-OS/<ver>`, connect 10 s / read 30 s, TLS verification always on, typed errors, streaming `Range` download (256 KiB chunks) |
| `engine.py` | `SyncEngine.run_once()`: change feed → SQLite (source=cloud only), deletion policy, reconcile, report |
| `downloader.py` | `download_queue` processor: dedupe, free-space guard, resume, SHA-256 verify, atomic placement, backoff |
| `agent.py` | `SyncAgent`: registration, heartbeat, claim codes, commands, sync scheduling, SIGTERM |
| `local.py` | lyra-core internal API client (`/api/internal/*`, header `X-Lyra-Local: 1`) |
| `common.py` | validation of server data, safe path builders, `sync_state` keys |

Threads: **heartbeat** (register/heartbeat/commands) and **sync** (changes + downloads), sharing one
`Database` (WAL, serialized by its lock). Logs go to stderr (journald). Each sync run writes
`logs/sync-report.json` (the latest run) and appends to `logs/sync-history.jsonl` (rotated at 256 KiB).

## 1. Sequences

### 1.1 First boot → claim
```
Pi (lyra-sync)                       Cloud                         Owner (web)
     |-- POST /device/register ------->|  201 {status:unclaimed,
     |   {device_id,secret,info}       |       claim_code,claim_url,expires}
     |   sync_state: claim_code/url  ---> lyra-core shows code + QR on lyra.local
     |-- POST /device/heartbeat ------>|  {claimed:false, claim_code, ...}
     |        (every 15 s ±10 %)       |<------ POST /devices/claim {code} ---|
     |-- POST /device/heartbeat ------>|  {claimed:true, owner_name, settings,
     |   sync_state.claimed=1          |   library_revision:N, commands:[]}
     |   settings.device.name / sync.deletion_policy adopted
     |== sync thread triggered ========>  GET /device/sync/changes?since=0 ...
```
If the claim code expires while unclaimed (`claim_expires_at <= now` or no code), the agent calls
`POST /device/claim-code` and stores the new code and URL.

### 1.2 Sync run
```
Pi                                         Cloud
 |-- GET /device/sync/changes?since=C&limit=500 -->|
 |<-- {cursor:C1, has_more:true, full:false, tracks, deleted_*, playlists} --|
 |   BEGIN; apply page; sync_state.cursor=C1; COMMIT      <- durable before advancing
 |-- GET ...?since=C1 ----------------------------->|   (or &cursor=<next_cursor>, CR-SYNC-2)
 |<-- {cursor:C2, has_more:false} ------------------|
 |   BEGIN; apply; [full ⇒ reconcile]; cursor=C2; COMMIT
 |-- GET /device/tracks/:id/file  (Range: bytes=N-) ->|   one file at a time
 |<-- 206 Content-Range / 200 -----------------------|
 |   verify sha256 → fsync → os.replace → available=1
 |-- POST /device/sync/report {..., corrupt_track_ids?} ->| 204   (only if something happened)
 |-- POST 127.0.0.1/api/internal/library-changed  (lyra-core: MPD update, m3u8 export)
```

### 1.3 Remote command
```
Web --POST /devices/:id/commands--> Cloud
Pi  --heartbeat--> Cloud  <- {commands:[{id,type,payload}]}     (≤ 15 s later)
Pi: fast mode: heartbeat every 3 s for 120 s
Pi --POST 127.0.0.1/api/internal/command {id,type,payload}--> lyra-core -> {status,error?}
     (sync_now is handled by lyra-sync itself: triggers the sync thread)
Pi --POST /device/commands/:id/ack {status,error?}--> Cloud
```
Commands run in the order received. Unknown types are acked `failed` ("unsupported command type").
If lyra-core is unreachable, the command is acked `failed` ("lyra-core unreachable: …"). A failed
ack (network) is retried on the next heartbeat. The ids of the last 100 executed commands are
remembered, so a re-delivered command is re-acked but not executed twice.

### 1.4 Device removed in the web
```
Pi --heartbeat--> Cloud  401 (device row deleted)
Pi: claimed=0, owner=NULL, cursor=0, safe_reconcile=1, registered=false   (no files, rows or playlists removed)
Pi --POST /device/register--> 201 {unclaimed, new claim code}             (shown on lyra.local)
... claimed again (possibly by another user) ...
Pi --changes?since=0--> full snapshot, reconciled in SAFE mode:
     absent cloud tracks -> cloud_deleted=1 (kept, playable), even under 'mirror'
     absent cloud playlists -> converted to source='local' (kept)
```

## 2. Agent state machine (`sync_state.agent_state`)
```
           start
             v
        [starting] --> [registering] --201/200 unclaimed--> [unclaimed] --heartbeat claimed--> [claimed]
                          |   ^   \--network/5xx: backoff---^            ^      |
                          |   |                                          |      | 401/403 on heartbeat
                        409   | hourly                     claim code expired:   v
                          v   |                            POST /device/claim-code   [unregistered] --> registering
                 [registration_error]                            (claimed ⇒ 401/403 also clears the claim, §1.4)
```
`cloud_online` is a separate flag: true after any answered request, false after a network failure.

### Heartbeat timing
| Situation | Next heartbeat |
|---|---|
| normal | `heartbeat_interval_s` from the server (default 15 s, clamped 5–300) |
| ≤ 120 s after a command arrived | 3 s |
| n consecutive network/5xx failures | `min(300, 15 · 2^n)` → 30, 60, 120, 240, 300 s |
| 429 | `Retry-After` |
| registration 409 | 3600 s |
All delays get ±10 % jitter (except `Retry-After` and the 409 wait).

### Sync timing
Triggers: heartbeat `library_revision != cursor`, `sync_now`, newly claimed, or every
`sync_interval_s` (300 s). The wait is shortened to the earliest `download_queue.next_attempt_at`
(minimum 5 s). While offline: `min(300, 30 · 2^(n-1))`. Downloads yield between files when a new
sync is requested. A SIGTERM interrupts a download mid-chunk and keeps the `.part` file.

## 3. Change application rules
* **Track upsert** (`source='cloud'`). These are rejected and reported in `errors`: an id outside
  `^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`, a `sha256` that is not 64 lowercase hex characters, and a
  `format` outside mp3|flac|wav|aac|ogg. The extension comes from a whitelist
  (mp3, flac, wav, m4a, aac, ogg, oga, opus).
  * Metadata-only change → row updated, no download.
  * `sha256` changed → row unavailable, old file deleted if no row references it, re-queued.
  * Present again after `cloud_deleted=1` → flag reset.
  * `status:"corrupt"` in the cloud → not downloaded.
  * File vanished from disk although `available=1` → re-queued.
* **Playlist upsert**: metadata plus `playlist_tracks` deleted and re-inserted with positions
  0..n-1 in the same transaction. Duplicates are kept, and so are ids of tracks that are not on
  the device yet.
* **Track tombstone**: see §5. **Playlist tombstone**: the cloud playlist is removed (always).
* **Full snapshot** (`full:true`, from `since=0` or pruned history): every cloud row missing from
  the complete snapshot is treated as deleted, following the policy (or safe mode, §1.4).
* **Artwork**: content-addressed `artwork/<sha256>.<jpg|png|webp>`, queued as `art:<sha256>`, so
  shared artwork is fetched once. Unreferenced artwork files are garbage-collected after deletions.
* Rows with `source='local'` are never modified. A cloud id that collides with a local row is ignored.
* The cursor is written in the same transaction as the page it belongs to. A failure while
  fetching or applying a page rolls that page back and leaves the cursor at the last durable page.

## 4. Downloader
`music/cloud/<sha[0:2]>/<sha256>.<ext>` is built only from validated values. `cache/<track_id>.part`
holds partial data across restarts. Orphan `.part` files are removed at startup.
1. **Dedupe**: any available row (cloud or local source) with the same sha256 whose file exists.
   A content-addressed file is reused directly. A local file is hard-linked (fallback: copied).
   All cloud rows with that sha are marked available in one go, so two tracks sharing a sha cause
   one download.
2. **Free space**: free − remaining bytes must stay ≥ max(500 MB, 5 % of total). Otherwise
   "storage full" is recorded (`sync_state.storage_full`, sync errors) and retried in 30 min
   without counting an attempt.
3. **Resume**: hash the existing prefix, then send `Range: bytes=N-`. A 206 response is appended.
   A 200 (Range ignored) truncates the part and restarts from 0. A 416 deletes the part.
4. **Verify**: size + SHA-256 → `fsync` → `os.replace` → directory fsync → `available=1`.
5. **Failure handling**:
   * Mismatch: the part is deleted and the attempt counted. Backoff is `30 s · 2^(n-1)`, capped at 6 h.
   * Third mismatch: `corrupt=1`, item dropped. The id goes into `pending_corrupt_track_ids` and is
     sent as `corrupt_track_ids` until a report is accepted.
   * HTTP errors: counted, with backoff.
   * Network errors: the part and the item are kept and the run stops; nothing is counted.
6. Strictly one transfer at a time. The process runs with `Nice=10`.

## 5. Deletion policy (`settings.sync.deletion_policy`, set from the cloud's device settings)
| Event | `keep` (default) | `mirror` |
|---|---|---|
| Track deleted in cloud, file on device | `cloud_deleted=1`, file + row kept, still playable | row deleted; file deleted if no other track row has that sha256; removed from **cloud** playlists |
| Track deleted, never downloaded | row + queue item removed | same |
| Local playlist referencing it | entry kept | entry kept (shows as unavailable) |
| Cloud playlist deleted | removed (m3u8 handling: CR-SYNC-4) | removed |
| Device removed / re-claimed | safe mode: like `keep`; old cloud playlists become local | same (policy ignored once) |
| `source='local'` tracks/playlists | never touched | never touched |

## 6. Failure matrix
| Failure | Behaviour | Recovery |
|---|---|---|
| No network / DNS / TLS / timeout | `cloud_online=false`, heartbeat backoff up to 5 min, sync backoff | automatic on the next successful request |
| 5xx | handled like offline for heartbeat; download item backoff | automatic |
| 429 | wait `Retry-After` | automatic |
| 401/403 on heartbeat | claim cleared, re-register (new claim code), music kept | owner claims again |
| 403 on changes (unclaimed) | sync skipped; the heartbeat corrects the claim state | — |
| 409 on register | `registration_error`, loud log, hourly retry | owner removes the device in web |
| Connection drop mid-file | `.part` kept | resumed with Range (also after a restart) |
| Server ignores Range | restart from byte 0 | — |
| Wrong bytes | retry with backoff, corrupt after 3 | reported to cloud |
| Disk nearly full | "storage full" error, no download | retried every 30 min |
| Malicious/invalid server data | entity rejected, error reported, no path built | — |
| DB error while applying a page | page rolled back, cursor unchanged | next run |
| lyra-core down | heartbeat reports `stopped` + "lyra-core unreachable"; commands acked failed | automatic |
| Unexpected exception in a loop | logged, loop continues after 30 s | — |

## 7. `sync_state` keys (read by lyra-core)
`cursor, last_sync_at, last_result, last_errors, claimed, claim_code, claim_expires_at, claim_url,
owner_name, cloud_online, last_heartbeat_at, deletion_policy, device_name, library_revision,
registered, registration_error, agent_state, pending_corrupt_track_ids, hash_mismatches,
safe_reconcile, storage_full`. Values are JSON.

## 8. Request budget per device per day (steady state)
| Request | Rate | Per day |
|---|---|---|
| heartbeat | 86400 / 15 s | 5 760 |
| changes (safety-net interval, no changes) | 86400 / 300 s | 288 |
| changes (triggered by revision) | per library edit | few |
| sync report | only when something changed/failed | ~0–20 |
| claim-code | unclaimed only, every 30 min | ≤ 48 |
| file + artwork | one per new track/artwork (+ resumes) | library-dependent |
| **Total idle** | | **≈ 6 050** |
A peak of 4 req/min (heartbeat) + 1 in fast mode (20/min) stays far below the 240/min device
limit. While offline, the backoff reduces this to ~290 attempts/day.

## 9. Tests
`python -m unittest discover -s pi/tests -t pi -p "test_sync_*.py"` uses `pi/tests/fake_cloud.py`
(`FakeCloud` device API with failure injection, `FakeCore`, `SyncHarness` with a manual clock).
