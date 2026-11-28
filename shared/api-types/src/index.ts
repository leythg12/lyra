// LYRA Cloud API v1 contract. Must stay in sync with docs/API.md.

export type ISODate = string;
export type AudioFormat = "mp3" | "flac" | "wav" | "aac" | "ogg";
export type RepeatMode = "off" | "all" | "one";
export type AudioOutput = "analog" | "bluetooth";
export type DeletionPolicy = "keep" | "mirror";

export interface ApiError { error: { code: ErrorCode; message: string } }
export type ErrorCode =
  | "bad_request" | "validation_failed" | "unauthorized" | "forbidden" | "not_found"
  | "conflict" | "duplicate" | "payload_too_large" | "unsupported_media_type"
  | "rate_limited" | "device_offline" | "signup_disabled" | "internal";

export interface User { id: string; email: string; name: string; created_at: ISODate; is_owner: boolean }

export interface TrackMetadata {
  title: string;
  artist: string;
  album: string;
  album_artist: string | null;
  track_number: number | null;
  disc_number: number | null;
  year: number | null;
  genre: string | null;
  duration_ms: number | null;
}

export interface Track extends TrackMetadata {
  id: string;
  format: AudioFormat;
  mime: string;
  size_bytes: number;
  sha256: string;
  has_artwork: boolean;
  artwork_url: string | null;
  status: "ready" | "corrupt";
  created_at: ISODate;
  updated_at: ISODate;
}

export interface SmartRule {
  field: "artist" | "album" | "genre" | "year" | "title" | "format";
  op: "eq" | "contains" | "gte" | "lte";
  value: string | number;
}
export interface SmartRules {
  match: "all" | "any";
  rules: SmartRule[];
  sort: "title" | "artist" | "album" | "created_at" | "random";
  limit: number | null;
}

export interface PlaylistSummary {
  id: string;
  name: string;
  description: string;
  artwork_url: string | null;
  track_count: number;
  duration_ms: number;
  smart_rules: SmartRules | null;
  created_at: ISODate;
  updated_at: ISODate;
}
export interface Playlist extends PlaylistSummary { track_ids: string[]; tracks: Track[] }

export interface DeviceState {
  playback: {
    state: "playing" | "paused" | "stopped";
    track_id: string | null;
    position_ms: number;
    duration_ms: number | null;
    volume: number;
    shuffle: boolean;
    repeat: RepeatMode;
    context: string | null;
  };
  audio: { output: AudioOutput; bluetooth: { address: string; name: string; connected: boolean } | null };
  storage: { total_bytes: number; free_bytes: number; music_bytes: number };
  system: {
    cpu_temp_c: number | null; mem_used_bytes: number; mem_total_bytes: number; uptime_s: number; load_1m: number;
    /** Pi firmware reports active under-voltage / frequency cap / throttling right now; null if unknown (additive, optional). */
    throttled?: boolean | null;
  };
  sync: {
    last_sync_at: ISODate | null;
    last_result: "ok" | "partial" | "failed" | "never";
    pending_downloads: number;
    cursor: number;
    errors: string[];
  };
  errors: string[];
  /** OTA status reported by lyra-update (v0.4, additive, optional). */
  update?: {
    current: string;
    available?: string | null;
    phase?: string;
    channel?: "stable" | "beta";
  } | null;
}

export interface Device {
  id: string;
  short_id: string;
  name: string;
  status: "online" | "offline";
  last_seen_at: ISODate | null;
  claimed_at: ISODate | null;
  deletion_policy: DeletionPolicy;
  version: string | null;
  state: DeviceState | null;
}

export type CommandPayloads = {
  play: Record<string, never>;
  pause: Record<string, never>;
  toggle: Record<string, never>;
  stop: Record<string, never>;
  next: Record<string, never>;
  previous: Record<string, never>;
  set_volume: { volume: number };
  seek: { position_ms: number };
  play_playlist: { playlist_id: string; shuffle?: boolean; start_index?: number };
  set_shuffle: { shuffle: boolean };
  set_repeat: { repeat: RepeatMode };
  set_output: { output: AudioOutput; address?: string };
  sync_now: Record<string, never>;
};
export type CommandType = keyof CommandPayloads;
export const COMMAND_TYPES: CommandType[] = [
  "play", "pause", "toggle", "stop", "next", "previous", "set_volume", "seek",
  "play_playlist", "set_shuffle", "set_repeat", "set_output", "sync_now",
];

export interface Command {
  id: string;
  type: CommandType;
  payload: Record<string, unknown>;
  status: "pending" | "delivered" | "done" | "failed" | "expired";
  error: string | null;
  created_at: ISODate;
  updated_at: ISODate;
}

export interface SyncReport {
  id: string;
  started_at: ISODate;
  finished_at: ISODate;
  result: "ok" | "partial" | "failed";
  downloaded: number;
  deleted: number;
  bytes: number;
  errors: string[];
  cursor: number;
}

export interface UploadPartRecord { part_number: number; etag: string; size_bytes: number }
export interface Upload {
  id: string;
  filename: string;
  size_bytes: number;
  sha256: string;
  status: "pending" | "completed" | "aborted";
  part_size: number;
  part_count: number;
  uploaded_parts: UploadPartRecord[];
  mode: "presigned" | "binding";
  expires_at: ISODate;
  created_at: ISODate;
}
export interface PartUrl { part_number: number; url: string; method: "PUT"; headers: Record<string, string>; expires_at: ISODate }

// ---- request / response shapes -----------------------------------------------------------
export interface SignupRequest { email: string; password: string; name: string }
export interface LoginRequest { email: string; password: string }
export interface UserResponse { user: User }

export interface LibraryStats {
  track_count: number; total_bytes: number; playlist_count: number;
  device_count: number; online_device_count: number; formats: Partial<Record<AudioFormat, number>>;
  /** Total size_bytes per format (CR-WEB-1, additive). */
  format_bytes: Partial<Record<AudioFormat, number>>;
  /** All stored bytes of the account (tracks + other media), v0.4 additive. */
  storage_bytes?: number;
}
export interface ArtistSummary { artist: string; track_count: number; album_count: number }
export interface AlbumSummary { album: string; artist: string; track_count: number; duration_ms: number; artwork_url: string | null; year: number | null }
export interface DuplicateGroup { reason: "same_hash" | "same_metadata"; tracks: Track[] }
export interface RecentActivity { uploaded: Track[]; played: { track: Track; played_at: ISODate; device_id: string | null }[] }

export interface TrackListQuery {
  q?: string; artist?: string; album?: string; format?: AudioFormat;
  sort?: "title" | "artist" | "album" | "created_at" | "duration" | "size";
  order?: "asc" | "desc"; limit?: number; cursor?: string;
}
export interface Paginated<T> { items: T[]; next_cursor: string | null; total?: number }
export type TrackUpdate = Partial<Pick<TrackMetadata, "title" | "artist" | "album" | "album_artist" | "track_number" | "disc_number" | "year" | "genre">>;

export interface CreateUploadRequest {
  filename: string; size_bytes: number; mime: string; sha256: string; metadata: TrackMetadata;
}
export type CreateUploadResponse = { duplicate: true; track: Track } | { duplicate: false; upload: Upload };

export interface CreatePlaylistRequest { name: string; description?: string; track_ids?: string[]; smart_rules?: SmartRules | null }
export interface PlaylistFromRequest { source: "album" | "artist"; album?: string; artist?: string; name?: string }
export interface ImportPlaylistRequest { format: "m3u8" | "json"; content: string; name?: string }

export interface ClaimDeviceRequest { claim_code: string; name?: string }
export interface DeviceDetailResponse { device: Device; recent_syncs: SyncReport[] }
export interface CreateCommandRequest<T extends CommandType = CommandType> { type: T; payload: CommandPayloads[T] }

// ---- device API ---------------------------------------------------------------------------
export interface DeviceRegisterRequest { device_id: string; device_secret: string; info: { hostname: string; version: string; model: string } }
export interface DeviceRegisterResponse { status: "unclaimed" | "claimed"; claim_code?: string; claim_expires_at?: ISODate; claim_url?: string }
export interface HeartbeatRequest { state: DeviceState; recent_plays: { track_id: string; played_at: ISODate; duration_played_ms: number }[] }
export interface HeartbeatResponse {
  claimed: boolean;
  owner_name: string | null;
  claim_code: string | null;
  claim_expires_at: ISODate | null;
  library_revision: number;
  commands: Command[];
  settings: { deletion_policy: DeletionPolicy; device_name: string };
  heartbeat_interval_s: number;
  sync_interval_s: number;
}
export interface SyncPlaylist {
  id: string; name: string; description: string; artwork_sha256: string | null;
  created_at: ISODate; updated_at: ISODate; track_ids: string[];
}
/** Track as delivered in the device change feed (adds the artwork content address). */
export interface SyncTrack extends Track { artwork_sha256?: string | null }
export interface SyncChangesResponse {
  cursor: number; has_more: boolean; full: boolean;
  /** Opaque; while has_more, request the next page with the same `since` plus `&cursor=<next_cursor>`. */
  next_cursor?: string | null;
  tracks: SyncTrack[]; deleted_track_ids: string[];
  playlists: SyncPlaylist[]; deleted_playlist_ids: string[];
  /** v0.4 (additive; older devices ignore them). */
  videos?: SyncVideo[]; deleted_video_ids?: string[];
}

// ---- v0.4: videos (hidden section, see docs/API.md) ---------------------------------------
export type VideoFormat = "mp4" | "mov" | "mkv" | "webm";
export interface Video {
  id: string; title: string; filename: string; format: VideoFormat; mime: string;
  size_bytes: number; sha256: string; created_at: ISODate; updated_at: ISODate;
}
export type SyncVideo = Pick<Video, "id" | "title" | "filename" | "format" | "size_bytes" | "sha256" | "created_at" | "updated_at">;
/** List items also say how many of the user's devices have synced past the video's last change. */
export interface VideoListItem extends Video { sync: { devices: number; synced: number } }
export interface VideoListResponse { items: VideoListItem[]; count: number; total_bytes: number; max_bytes: number }
export interface CreateVideoUploadRequest { filename: string; size_bytes: number; sha256: string; mime?: string; title?: string }
export type CreateVideoUploadResponse = { duplicate: true; video: Video } | { duplicate: false; upload: Upload };
export interface VideoLockResponse { pin_enabled: boolean }
export interface SetVideoPinRequest { pin: string | null; current_pin?: string }
export const VIDEO_PIN_HEADER = "X-Lyra-Videos-Pin";
export const VIDEO_EXTENSIONS: Record<string, VideoFormat> = { mp4: "mp4", m4v: "mp4", mov: "mov", mkv: "mkv", webm: "webm" };

// ---- v0.4: OTA releases ----------------------------------------------------------------------
export type ReleaseChannel = "stable" | "beta";
export interface Release {
  version: string; channel: ReleaseChannel; min_compatible_version: string; requires_reboot: boolean;
  changelog: string; size_bytes: number; sha256: string; published_at: ISODate | null;
  /** Device download path. */
  url: string;
}
export interface LatestReleaseResponse { available: boolean; release: Release | null }
export interface AdminRelease extends Omit<Release, "url"> { published: boolean; created_at: ISODate; updated_at: ISODate }
export interface PublishReleaseRequest {
  channel: ReleaseChannel; min_compatible_version: string; requires_reboot: boolean; changelog: string; sha256: string;
}

export const ID_PATTERN = {
  device: /^LYRA-[0-9A-F]{8}-[0-9A-F]{4}-4[0-9A-F]{3}-[89AB][0-9A-F]{3}-[0-9A-F]{12}$/,
};
export const UPLOAD_PART_SIZE = 8 * 1024 * 1024;
export const ALLOWED_EXTENSIONS: Record<string, AudioFormat> = {
  mp3: "mp3", flac: "flac", wav: "wav", m4a: "aac", aac: "aac", ogg: "ogg", oga: "ogg", opus: "ogg",
};
