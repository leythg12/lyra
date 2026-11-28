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

## Network: Wi-Fi + hotspot (proxied to lyra-net, docs/NETWORK.md)
`503 unavailable` when lyra-net is not running. All changes are POSTs (`X-Lyra-Local` + optional PIN).
| Method | Path | Body / Response |
|---|---|---|
| GET | `/api/network` | `{available,mode:"auto|client|hotspot",state:"client|hotspot|connecting|disconnected|off|unavailable",radio_on,device,ssid,signal,ip,hotspot:{active,ssid,ip:"10.42.0.1",clients,manual},hotspot_fallback_in_s,joining:{ssid,seconds}|null,last_join:{ssid,ok,error,at,fell_back_to_hotspot}|null,last_scan_at,saved:[{ssid,uuid}],error}` — never contains the hotspot password. Also embedded as `network` in `GET /api/status`. |
| POST | `/api/network/scan` | `{}` → `{at,networks:[{ssid,signal,bars,secured,security,in_use,saved,uuid}],cached,reason?}`. While the hotspot is on, the last scan is returned (`cached:true`). |
| POST | `/api/network/connect` | `{ssid,password?}` or `{uuid}` → `202 {status:"connecting",ssid,drops_connection,fallback}`. From hotspot mode this drops hotspot clients; on failure the hotspot is restored. Poll `GET /api/network` (`joining`, `last_join`). |
| POST | `/api/network/forget` | `{uuid}` |
| POST | `/api/network/mode` | `{mode:"auto"|"client"|"hotspot"}` → status |
| POST | `/api/network/radio` | `{on:bool}` → status |
| POST | `/api/network/hotspot/start` · `/stop` | `{}` → status. Stop in hotspot-only mode → `409 conflict`. |
| POST | `/api/network/hotspot/config` | `{ssid?,password?}` (SSID 1–32 bytes, password 8–63 printable ASCII) → status |
| POST | `/api/network/hotspot/reveal` | `{}` → `{ssid,password,qr_payload,urls,ip,qr_wifi_svg,qr_url_svg}` |

Captive portal: on connections to **10.42.0.1** while the hotspot is active, OS connectivity
checks (`/hotspot-detect.html`, `/generate_204`, `/connecttest.txt`, …) and requests with a foreign
Host header get `302 Location: http://10.42.0.1/`. Elsewhere behaviour is unchanged.

Bluetooth errors: `409 device_busy` = "Speaker is busy — disconnect it from your phone and retry"
(BlueZ `br-connection-canceled`: the speaker still holds a link to another host).

## Settings
| GET | `/api/settings` | all settings (keys of `lyra.config.DEFAULT_SETTINGS`) |
| PATCH | `/api/settings` | partial map; validated per key |

## Internal (127.0.0.1 only) — used by lyra-sync
| Method | Path | Body |
|---|---|---|
| POST | `/api/internal/library-changed` | `{}` → core triggers MPD `update`, refreshes queue (drops deleted, keeps position) |
| POST | `/api/internal/command` | cloud `Command` object `{id,type,payload}` → `{status:"done"|"failed",error?}` (maps CommandType → player/audio actions; `sync_now` is handled by lyra-sync itself) |
| GET | `/api/internal/report` | `{playback:…,audio:…}` in cloud `DeviceState` shape (lyra-sync merges storage/system/sync) |

## v0.4 additions (lead)

| Method & path | Body | Result |
|---|---|---|
| `POST /api/network/country` | `{country:"FR"}` (2 letters) | network status; lyra-net persists it and starts `lyra-apply@wifi-country` (regdomain + rfkill unblock) |
| `GET /api/system` | – | `{timezone, ntp_synced, verbose_boot, ssh:{active, enabled, password_auth, keys, ip}, version, image_version}` |
| `POST /api/system/timezone` | `{timezone:"Asia/Riyadh"}` (must exist in /usr/share/zoneinfo) | system state |
| `POST /api/system/verbose-boot` | `{enabled:bool}` | system state (applies on next boot) |
| `POST /api/system/ssh` | `{enabled:bool, password_auth?:bool, add_key?:"ssh-ed25519 AAAA…", clear_keys?:true}` | system state |
| `GET /api/display` | – | `{idle_timeout_s, clock_24h, night_enabled, night_start, night_end, night_off_delay_s, night_now_until, brightness, backlight_control}` |
| `PATCH /api/display` | any subset of the keys above (validated) | display settings |

System changes are written as request files to `/var/lib/lyra/system-requests/<what>.json`
and applied by the root oneshot `lyra-apply@<what>.service` (`python3 -m lyra.sys.apply`), which
polkit lets user `lyra` start (and `lyra-net` only `@wifi-country`). A failed apply returns
`502 apply_failed` with the reason. SSH is off by default; enabling it never enables password
login unless `password_auth:true` is sent explicitly. Update endpoints: docs/UPDATES.md; video
endpoints: docs/VIDEO.md.
