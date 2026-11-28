import type { AdminRelease, Command, Device, DeviceState, Release, SyncReport, SyncTrack, SyncVideo, Upload, UploadPartRecord, User, Video } from "@lyra/api-types";
import type { CommandRow, DeviceRow, ReleaseRow, SyncReportRow, TrackRow, UploadRow, UserRow, VideoRow } from "./rows";

export const ONLINE_WINDOW_MS = 45_000;

export function userOut(u: UserRow): User {
  return { id: u.id, email: u.email, name: u.name, created_at: u.created_at, is_owner: u.is_owner === 1 };
}

/** `ctx` selects which artwork URL is advertised: user API (cookie) or device API (bearer). */
export function trackOut(t: TrackRow, ctx: "user" | "device" = "user"): SyncTrack {
  const hasArt = Boolean(t.artwork_r2_key && t.artwork_sha256);
  const base = ctx === "user" ? "/api/v1/tracks" : "/api/v1/device/tracks";
  const out: SyncTrack = {
    id: t.id,
    title: t.title,
    artist: t.artist,
    album: t.album,
    album_artist: t.album_artist,
    track_number: t.track_number,
    disc_number: t.disc_number,
    year: t.year,
    genre: t.genre,
    duration_ms: t.duration_ms,
    format: t.format,
    mime: t.mime,
    size_bytes: t.size_bytes,
    sha256: t.sha256,
    has_artwork: hasArt,
    artwork_url: hasArt ? `${base}/${t.id}/artwork?v=${t.artwork_sha256!.slice(0, 12)}` : null,
    status: t.status,
    created_at: t.created_at,
    updated_at: t.updated_at,
  };
  // CR-SYNC-1: the device feed carries the artwork content address for dedupe.
  if (ctx === "device") out.artwork_sha256 = hasArt ? t.artwork_sha256 : null;
  return out;
}

export function shortDeviceId(id: string): string {
  return id.split("-").slice(0, 4).join("-");
}

export function isOnline(d: Pick<DeviceRow, "last_seen_at">, now = Date.now()): boolean {
  return d.last_seen_at !== null && now - Date.parse(d.last_seen_at) < ONLINE_WINDOW_MS;
}

export function deviceOut(d: DeviceRow, now = Date.now()): Device {
  let state: DeviceState | null = null;
  if (d.state_json) {
    try {
      state = JSON.parse(d.state_json) as DeviceState;
    } catch {
      state = null;
    }
  }
  return {
    id: d.id,
    short_id: shortDeviceId(d.id),
    name: d.name,
    status: isOnline(d, now) ? "online" : "offline",
    last_seen_at: d.last_seen_at,
    claimed_at: d.claimed_at,
    deletion_policy: d.deletion_policy,
    version: d.version,
    state,
  };
}

export function commandOut(c: CommandRow): Command {
  let payload: Record<string, unknown> = {};
  try {
    payload = JSON.parse(c.payload) as Record<string, unknown>;
  } catch {
    payload = {};
  }
  return {
    id: c.id,
    type: c.type as Command["type"],
    payload,
    status: c.status,
    error: c.error,
    created_at: c.created_at,
    updated_at: c.updated_at,
  };
}

export function syncReportOut(r: SyncReportRow): SyncReport {
  let errors: string[] = [];
  try {
    errors = JSON.parse(r.errors) as string[];
  } catch {
    errors = [];
  }
  return {
    id: r.id,
    started_at: r.started_at,
    finished_at: r.finished_at,
    result: r.result,
    downloaded: r.downloaded,
    deleted: r.deleted,
    bytes: r.bytes,
    errors,
    cursor: r.cursor,
  };
}

export function uploadOut(u: UploadRow, parts: UploadPartRecord[]): Upload {
  return {
    id: u.id,
    filename: u.filename,
    size_bytes: u.size_bytes,
    sha256: u.sha256,
    status: u.status,
    part_size: u.part_size,
    part_count: u.part_count,
    uploaded_parts: parts,
    mode: u.mode,
    expires_at: u.expires_at,
    created_at: u.created_at,
  };
}

export function videoOut(v: VideoRow): Video {
  return {
    id: v.id, title: v.title, filename: v.filename, format: v.format, mime: v.mime, size_bytes: v.size_bytes,
    sha256: v.sha256, created_at: v.created_at, updated_at: v.updated_at,
  };
}

/** Video as delivered in the device change feed (docs/V04_CONTRACTS.md "Videos"). */
export function syncVideoOut(v: VideoRow): SyncVideo {
  return {
    id: v.id, title: v.title, filename: v.filename, format: v.format, size_bytes: v.size_bytes, sha256: v.sha256,
    created_at: v.created_at, updated_at: v.updated_at,
  };
}

export function releaseOut(r: ReleaseRow): Release {
  return {
    version: r.version, channel: r.channel, min_compatible_version: r.min_compatible_version, requires_reboot: r.requires_reboot === 1,
    changelog: r.changelog, size_bytes: r.size_bytes, sha256: r.sha256, published_at: r.published_at,
    url: `/api/v1/device/updates/${r.version}/bundle`,
  };
}

export function adminReleaseOut(r: ReleaseRow): AdminRelease {
  const { url: _url, ...rest } = releaseOut(r);
  return { ...rest, published: r.published === 1, created_at: r.created_at, updated_at: r.updated_at };
}
