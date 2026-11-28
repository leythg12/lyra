// Raw D1 row shapes (see cloud/migrations/0001_init.sql).

export interface UserRow {
  id: string;
  email: string;
  name: string;
  password_hash: string;
  is_owner: number;
  created_at: string;
  updated_at: string;
}

export interface SessionRow {
  id: string;
  user_id: string;
  token_hash: string;
  created_at: string;
  expires_at: string;
  last_used_at: string;
  user_agent: string | null;
}

export interface DeviceRow {
  id: string;
  user_id: string | null;
  name: string;
  secret_hash: string;
  claim_code: string | null;
  claim_expires_at: string | null;
  claimed_at: string | null;
  deletion_policy: "keep" | "mirror";
  hostname: string | null;
  model: string | null;
  version: string | null;
  state_json: string | null;
  sync_cursor: number;
  last_seen_at: string | null;
  last_ip: string | null;
  created_at: string;
  updated_at: string;
}

export interface TrackRow {
  id: string;
  user_id: string;
  title: string;
  artist: string;
  album: string;
  album_artist: string | null;
  track_number: number | null;
  disc_number: number | null;
  year: number | null;
  genre: string | null;
  duration_ms: number | null;
  format: "mp3" | "flac" | "wav" | "aac" | "ogg";
  mime: string;
  size_bytes: number;
  sha256: string;
  r2_key: string;
  artwork_r2_key: string | null;
  artwork_sha256: string | null;
  artwork_mime: string | null;
  original_filename: string | null;
  status: "ready" | "corrupt";
  created_at: string;
  updated_at: string;
}

export interface PlaylistRow {
  id: string;
  user_id: string;
  name: string;
  description: string;
  artwork_r2_key: string | null;
  artwork_sha256: string | null;
  artwork_mime: string | null;
  smart_rules: string | null;
  created_at: string;
  updated_at: string;
}

export interface UploadRow {
  id: string;
  user_id: string;
  filename: string;
  size_bytes: number;
  mime: string;
  sha256: string;
  format: string;
  metadata: string;
  r2_key: string;
  r2_upload_id: string;
  part_size: number;
  part_count: number;
  status: "pending" | "completed" | "aborted";
  mode: "presigned" | "binding";
  track_id: string | null;
  created_at: string;
  expires_at: string;
  /** v0.4 (migration 0003). */
  kind: "track" | "video";
  video_id: string | null;
}

export interface VideoRow {
  id: string;
  user_id: string;
  title: string;
  filename: string;
  format: "mp4" | "mov" | "mkv" | "webm";
  mime: string;
  size_bytes: number;
  sha256: string;
  r2_key: string;
  created_at: string;
  updated_at: string;
}

export interface ReleaseRow {
  version: string;
  channel: "stable" | "beta";
  sha256: string;
  size_bytes: number;
  r2_key: string;
  min_compatible_version: string;
  requires_reboot: number;
  changelog: string;
  published: number;
  created_at: string;
  updated_at: string;
  published_at: string | null;
}

export interface CommandRow {
  id: string;
  device_id: string;
  user_id: string;
  type: string;
  payload: string;
  status: "pending" | "delivered" | "done" | "failed" | "expired";
  error: string | null;
  created_at: string;
  updated_at: string;
}

export interface SyncReportRow {
  id: string;
  device_id: string;
  started_at: string;
  finished_at: string;
  result: "ok" | "partial" | "failed";
  downloaded: number;
  deleted: number;
  bytes: number;
  errors: string;
  cursor: number;
}
