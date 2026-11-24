# LYRA OS local API (lyra-core) — normative contract

Served by `lyra-core` on `http://lyra.local/` (port from `/etc/lyra/lyra.conf`, default 80).
Works with **no internet**. Serves the local web UI at `/` (static files from `pi/lyra/api/static/`).

* JSON in/out. Errors: `{"error":{"code","message"}}` like the cloud.
* **CSRF / drive-by protection**: every non-GET request must carry header `X-Lyra-Local: 1`
  (a custom header forces a CORS preflight, which the server never approves). No CORS headers are ever sent.
* LAN-only by design (no auth by default, like Sonos/AirPlay devices). Optional `local_api_pin`
  (`[lyra] local_api_pin` in lyra.conf or env `LYRA_LOCAL_API_PIN`, loaded into
  `Config.local_api_pin`): when set, requests need `X-Lyra-Pin: <pin>` except `GET /api/status`,
  static files and loopback clients; otherwise `401 unauthorized`. `/api/status` reports
  `local_api:{pin_required}`. The local UI asks for the PIN on the first 401 and keeps it in
  `localStorage` (`lyra.pin`); a rejected stored PIN is forgotten and asked for again.
  After 5 wrong PINs a LAN client (IP) gets `429 rate_limited` (with `Retry-After`) for 60 s;
  loopback is never asked for the PIN. Use 6+ digits (see SECURITY.md).
* `/api/internal/*` only accepted from `127.0.0.1`/`::1`.

## Status & device
| Method | Path | Response |
|---|---|---|
| GET | `/api/status` | `{device:{id,short_id,name,version,claimed:bool,claim_code,claim_url,cloud_online:bool,last_sync_at},player:PlayerState,audio:AudioState,storage:{total_bytes,free_bytes,music_bytes},system:{cpu_temp_c,mem_used_bytes,mem_total_bytes,uptime_s,load_1m,throttled}}` — `throttled`: bool, or null when the platform does not expose it (Pi firmware bits 0–3: under-voltage, frequency capped, throttled, soft temperature limit *right now*; read from sysfs, `vcgencmd get_throttled` fallback at most once a minute). UIs warn when `cpu_temp_c ≥ 75`. |
| GET | `/api/device/qr.svg` | SVG QR code of `claim_url` (pure-python QR encoder) |
| GET | `/api/diagnostics` | `{checks:[{name,ok,detail}]}` — mpd reachable, bluetooth adapter, bluealsa, disk, db integrity, network, cloud reachability (cached state from lyra-sync) |

`PlayerState = {state:"playing|paused|stopped",track:Track|null,position_ms,duration_ms,volume,shuffle,repeat:"off|all|one",context:string|null,queue_length,queue_index,crossfade_s,sleep_timer_ends_at:string|null}`
`AudioState = {output:"analog|bluetooth",bluetooth:{address,name,connected}|null,available_outputs:["analog","bluetooth"]}`
Track (local) = cloud Track fields + `{source,available,missing,corrupt,cloud_deleted,favorite}` (no URLs; artwork via `/api/artwork/<track_id>`).

## Library
| Method | Path | Notes |
|---|---|---|
| GET | `/api/tracks?q=&artist=&album=&sort=&order=&limit=&offset=` | `{items,total}` only `available=1` unless `include_unavailable=1` |
| GET | `/api/artists?limit=&offset=&prefix=` | `{items:[{artist,track_count}],total}`. Without `limit` the full list (backward compatible); `limit` 1–500 pages it (touchscreen). `prefix`: case-insensitive start (`A`, `Da`…) or `#` = not starting with A–Z. |
| GET | `/api/albums?artist=&limit=&offset=&prefix=` | `{items:[{album,artist,track_count,artwork_track_id}],total}`; paging/prefix as for artists |
| GET | `/api/artwork/<track_id>` / `/api/playlist-artwork/<playlist_id>` | image or 404 |
| GET | `/api/playlists` | `{items:[{id,name,description,source,track_count,available_count,updated_at}]}` |
| GET | `/api/playlists/<id>` | playlist + `tracks` (ordered, unavailable entries included with `available:false`) |
| POST | `/api/playlists` | `{name,track_ids}` → local playlist (`source=local`, never synced up in v1) |
| DELETE | `/api/playlists/<id>` | local playlists only |
| GET | `/api/history?limit=` | `{items:[{track,played_at,duration_played_ms}]}` |
| POST/DELETE | `/api/favorites/<track_id>` | toggle favorite |
| GET | `/api/favorites` | `{items:Track[]}` |
| POST | `/api/library/rescan` | rescan `music/local/` → `{added,removed}`. Embedded cover art (ID3v2 APIC/PIC, FLAC PICTURE; MP4 `covr` and Ogg pictures when mutagen is installed) is extracted to content-addressed `artwork/<sha256>.<ext>` (JPEG/PNG/WebP ≤ 5 MiB) and served by `/api/artwork/<track_id>`. |

## Player
| Method | Path | Body |
|---|---|---|
| GET | `/api/player` | PlayerState |
| POST | `/api/player/play` | `{}` resume, or `{context:"playlist:<id>"|"album:<name>"|"artist:<name>"|"library"|"favorites", start_index?:int, track_id?:string, shuffle?:bool}` |
| POST | `/api/player/pause` · `/toggle` · `/stop` · `/next` · `/previous` | `{}` |
| POST | `/api/player/seek` | `{position_ms}` |
| POST | `/api/player/volume` | `{volume:0-100}` |
| POST | `/api/player/shuffle` | `{shuffle:bool}` |
| POST | `/api/player/repeat` | `{repeat:"off|all|one"}` |
| POST | `/api/player/crossfade` | `{seconds:0-12}` |
| POST | `/api/player/sleep` | `{minutes:int}` (0 cancels) — fades out then pauses |
All return the new PlayerState.

## Audio & Bluetooth
| Method | Path | Body / Response |
|---|---|---|
| GET | `/api/audio` | AudioState |
| POST | `/api/audio/output` | `{output:"analog"|"bluetooth",address?}` → AudioState (bluetooth requires a connected or connectable device; otherwise `409 conflict`) |
| GET | `/api/bluetooth/devices` | `{adapter:{powered,discovering,address,enabled},items:[{address,name,paired,trusted,connected,rssi:int|null,icon:string|null,battery:int|null,preferred}]}`. `battery` = 0–100 when the headset reports it (BlueZ Battery1), else null. `enabled` = user switch (`POST /api/bluetooth/power`). |
| POST | `/api/bluetooth/scan` | `{seconds:5-30}` → starts discovery (non-blocking) `202` |
| POST | `/api/bluetooth/pair` | `{address}` → pairs + trusts + connects → device |
| POST | `/api/bluetooth/connect` | `{address}` → device; on success becomes preferred and output switches to bluetooth |
| POST | `/api/bluetooth/disconnect` | `{address}` |
| POST | `/api/bluetooth/forget` | `{address}` → removes pairing |
| POST | `/api/bluetooth/power` | `{on:bool}` → `{adapter}`. Off: disconnects, powers the adapter down, disables auto-reconnect; persisted (setting `bluetooth.enabled`) across reboots. On: powers up and reconnects the preferred device. Used by the touchscreen; works from lyra.local too. |

## Settings
| GET | `/api/settings` | all settings (keys of `lyra.config.DEFAULT_SETTINGS`) |
| PATCH | `/api/settings` | partial map; validated per key |

## Internal (127.0.0.1 only) — used by lyra-sync
| Method | Path | Body |
|---|---|---|
| POST | `/api/internal/library-changed` | `{}` → core triggers MPD `update`, refreshes queue (drops deleted, keeps position) |
| POST | `/api/internal/command` | cloud `Command` object `{id,type,payload}` → `{status:"done"|"failed",error?}` (maps CommandType → player/audio actions; `sync_now` is handled by lyra-sync itself) |
| GET | `/api/internal/report` | `{playback:…,audio:…}` in cloud `DeviceState` shape (lyra-sync merges storage/system/sync) |
