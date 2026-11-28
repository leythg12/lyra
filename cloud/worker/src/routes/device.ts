import { ID_PATTERN, type HeartbeatResponse, type LatestReleaseResponse, type SyncChangesResponse, type SyncPlaylist, type SyncVideo } from "@lyra/api-types";
import { Hono } from "hono";
import { publicUrl, type AppEnv, type Env } from "../env";
import { authRateLimit, requireDevice } from "../lib/auth";
import { b64urlDecodeString, b64urlEncodeString, formatClaimCode, newClaimCode, newId, sha256Hex, timingSafeEqual } from "../lib/crypto";
import { ApiError, clientIp, json, noContent, readJson } from "../lib/http";
import { libraryRevision, playlistContents, refreshSmartPlaylists, REVISION_SQL } from "../lib/library";
import { streamObject } from "../lib/objects";
import type { CommandRow, DeviceRow, PlaylistRow, ReleaseRow, TrackRow, VideoRow } from "../lib/rows";
import { compare, parseLoose, parseStrict } from "../lib/semver";
import { commandOut, releaseOut, syncVideoOut, trackOut } from "../lib/serialize";
import { isoAgo, isoIn, MINUTE, nowIso } from "../lib/time";
import { fail, isObject, queryInt, reqEnum, reqInt, reqString } from "../lib/validate";
import { COMMAND_TTL_MS } from "./devices";

export const device = new Hono<AppEnv>();

export const CLAIM_TTL_MS = 30 * MINUTE;
export const HEARTBEAT_INTERVAL_S = 15;
export const SYNC_INTERVAL_S = 300;
const MAX_STATE_BYTES = 32 * 1024;

/** next_cursor is always present (null on the last page) in Worker responses. */
export type SyncChangesPage = SyncChangesResponse & { next_cursor: string | null; videos: SyncVideo[]; deleted_video_ids: string[] };

function claimInfo(env: Env, code: string, expiresAt: string) {
  const display = formatClaimCode(code);
  return { claim_code: display, claim_expires_at: expiresAt, claim_url: `${publicUrl(env)}/devices/claim?code=${display}` };
}

/** Assign a fresh claim code to an unclaimed device (retries on the astronomically rare collision). */
async function assignClaimCode(db: D1Database, deviceId: string): Promise<{ code: string; expiresAt: string }> {
  for (let attempt = 0; attempt < 5; attempt++) {
    const code = newClaimCode();
    const expiresAt = isoIn(CLAIM_TTL_MS);
    try {
      await db
        .prepare("UPDATE devices SET claim_code = ?2, claim_expires_at = ?3, updated_at = ?4 WHERE id = ?1 AND user_id IS NULL")
        .bind(deviceId, code, expiresAt, nowIso())
        .run();
      return { code, expiresAt };
    } catch (e) {
      if (!String(e).includes("UNIQUE")) throw e;
    }
  }
  throw new ApiError("internal", "Could not allocate a claim code");
}

/** Current valid claim code, or a new one if missing/expired. */
async function ensureClaimCode(db: D1Database, d: DeviceRow): Promise<{ code: string; expiresAt: string }> {
  if (d.claim_code && d.claim_expires_at && Date.parse(d.claim_expires_at) > Date.now() + 60_000) {
    return { code: d.claim_code, expiresAt: d.claim_expires_at };
  }
  return assignClaimCode(db, d.id);
}

function optInfo(v: unknown, name: string, max: number): string | null {
  if (v === undefined || v === null) return null;
  return reqString(v, name, { max });
}

// ---- registration (unauthenticated) ----------------------------------------------------------

device.post("/register", async (c) => {
  await authRateLimit(c, "register");
  const body = await readJson(c, 16 * 1024);
  const id = reqString(body.device_id, "device_id", { max: 64 });
  if (!ID_PATTERN.device.test(id)) fail("device_id must match LYRA-<uppercase UUIDv4>");
  const secret = reqString(body.device_secret, "device_secret", { min: 32, max: 256, trim: false });
  const info = isObject(body.info) ? body.info : {};
  const hostname = optInfo(info.hostname, "info.hostname", 64);
  const version = optInfo(info.version, "info.version", 32);
  const model = optInfo(info.model, "info.model", 120);
  const secretHash = await sha256Hex(secret);
  const now = nowIso();
  const db = c.env.DB;

  const existing = await db.prepare("SELECT * FROM devices WHERE id = ?1").bind(id).first<DeviceRow>();
  if (existing) {
    if (!timingSafeEqual(secretHash, existing.secret_hash)) throw new ApiError("conflict", "Device id already registered with a different secret");
    await db
      .prepare("UPDATE devices SET hostname = COALESCE(?2, hostname), version = COALESCE(?3, version), model = COALESCE(?4, model), last_ip = ?5, updated_at = ?6 WHERE id = ?1")
      .bind(id, hostname, version, model, clientIp(c.req.raw), now)
      .run();
    if (existing.user_id) return json({ status: "claimed" }, 200);
    const cc = await ensureClaimCode(db, existing);
    return json({ status: "unclaimed", ...claimInfo(c.env, cc.code, cc.expiresAt) }, 200);
  }
  try {
    await db
      .prepare(
        `INSERT INTO devices (id, user_id, name, secret_hash, hostname, model, version, sync_cursor, last_ip, created_at, updated_at)
         VALUES (?1, NULL, 'LYRA', ?2, ?3, ?4, ?5, -1, ?6, ?7, ?7)`,
      )
      .bind(id, secretHash, hostname, model, version, clientIp(c.req.raw), now)
      .run();
  } catch (e) {
    if (String(e).includes("UNIQUE") || String(e).includes("PRIMARY")) throw new ApiError("conflict", "Device id already registered");
    throw e;
  }
  const cc = await assignClaimCode(db, id);
  return json({ status: "unclaimed", ...claimInfo(c.env, cc.code, cc.expiresAt) }, 201);
});

// ---- everything below requires the device bearer token ---------------------------------------

device.use("/*", async (c, next) => {
  if (c.req.path.endsWith("/device/register")) return next();
  return requireDevice(c, next);
});

function requireClaimed(d: DeviceRow): string {
  if (!d.user_id) throw new ApiError("forbidden", "Device is not claimed");
  return d.user_id;
}

device.post("/claim-code", async (c) => {
  const d = c.get("device");
  if (d.user_id) throw new ApiError("conflict", "Device is already claimed");
  const cc = await assignClaimCode(c.env.DB, d.id);
  return json(claimInfo(c.env, cc.code, cc.expiresAt));
});

function clipStrings(v: unknown, maxItems: number, maxLen: number): string[] {
  if (!Array.isArray(v)) return [];
  return v.filter((x): x is string => typeof x === "string").slice(-maxItems).map((s) => s.slice(0, maxLen));
}

device.post("/heartbeat", async (c) => {
  const d = c.get("device");
  const db = c.env.DB;
  const body = await readJson(c, 256 * 1024);
  if (!isObject(body.state)) fail("state must be an object");
  const state = { ...body.state };
  state.errors = clipStrings(state.errors, 10, 300);
  if (isObject(state.sync)) state.sync = { ...state.sync, errors: clipStrings(state.sync.errors, 10, 300) };
  const stateJson = JSON.stringify(state);
  if (stateJson.length > MAX_STATE_BYTES) throw new ApiError("payload_too_large", "state is too large");

  const plays: { track_id: string; played_at: string; duration_played_ms: number | null }[] = [];
  if (body.recent_plays !== undefined) {
    if (!Array.isArray(body.recent_plays)) fail("recent_plays must be an array");
    for (const p of body.recent_plays.slice(0, 200)) {
      if (!isObject(p) || typeof p.track_id !== "string" || p.track_id.length > 64 || typeof p.played_at !== "string") continue;
      const t = Date.parse(p.played_at);
      if (!Number.isFinite(t)) continue;
      const dur = typeof p.duration_played_ms === "number" && Number.isFinite(p.duration_played_ms) && p.duration_played_ms >= 0 ? Math.round(p.duration_played_ms) : null;
      plays.push({ track_id: p.track_id, played_at: new Date(t).toISOString(), duration_played_ms: dur });
    }
  }

  const now = nowIso();
  const stmts: D1PreparedStatement[] = [
    db.prepare("UPDATE devices SET state_json = ?2, last_seen_at = ?3, last_ip = ?4, updated_at = ?3 WHERE id = ?1").bind(d.id, stateJson, now, clientIp(c.req.raw)),
  ];
  let commands: CommandRow[] = [];
  let revision = 0;
  let ownerName: string | null = null;
  if (d.user_id) {
    if (plays.length) {
      stmts.push(
        db
          .prepare(
            `INSERT OR IGNORE INTO play_history (user_id, device_id, track_id, played_at, duration_played_ms)
             SELECT ?1, ?2, t.id, json_extract(j.value, '$.played_at'), json_extract(j.value, '$.duration_played_ms')
             FROM json_each(?3) j JOIN tracks t ON t.id = json_extract(j.value, '$.track_id') AND t.user_id = ?1`,
          )
          .bind(d.user_id, d.id, JSON.stringify(plays)),
      );
    }
    const base = stmts.length;
    stmts.push(
      db.prepare("UPDATE device_commands SET status = 'expired', updated_at = ?3 WHERE device_id = ?1 AND status = 'pending' AND created_at < ?2").bind(d.id, isoAgo(COMMAND_TTL_MS), now),
      db.prepare("UPDATE device_commands SET status = 'delivered', updated_at = ?2 WHERE device_id = ?1 AND status = 'pending' RETURNING *").bind(d.id, now),
      db.prepare(REVISION_SQL).bind(d.user_id),
      db.prepare("SELECT name FROM users WHERE id = ?1").bind(d.user_id),
    );
    const res = await db.batch<Record<string, unknown>>(stmts);
    commands = (res[base + 1].results as unknown as CommandRow[]).sort((a, b) => a.created_at.localeCompare(b.created_at) || a.id.localeCompare(b.id));
    revision = (res[base + 2].results[0]?.rev as number) ?? 0;
    ownerName = (res[base + 3].results[0]?.name as string | undefined) ?? null;
  } else {
    await db.batch(stmts);
  }

  let claim: { code: string; expiresAt: string } | null = null;
  if (!d.user_id) claim = await ensureClaimCode(db, d);
  const resp: HeartbeatResponse = {
    claimed: Boolean(d.user_id),
    owner_name: ownerName,
    claim_code: claim ? formatClaimCode(claim.code) : null,
    claim_expires_at: claim ? claim.expiresAt : null,
    library_revision: revision,
    commands: commands.map(commandOut),
    settings: { deletion_policy: d.deletion_policy, device_name: d.name },
    heartbeat_interval_s: HEARTBEAT_INTERVAL_S,
    sync_interval_s: SYNC_INTERVAL_S,
  };
  return json(resp);
});

device.post("/commands/:id/ack", async (c) => {
  const d = c.get("device");
  const body = await readJson(c);
  const status = reqEnum(body.status, "status", ["done", "failed"] as const);
  const error = body.error === undefined || body.error === null ? null : reqString(body.error, "error", { max: 2000 }).slice(0, 500);
  const cmd = await c.env.DB.prepare("SELECT * FROM device_commands WHERE id = ?1 AND device_id = ?2").bind(c.req.param("id"), d.id).first<CommandRow>();
  if (!cmd) throw new ApiError("not_found", "Command not found");
  if (cmd.status === "done" || cmd.status === "failed") {
    if (cmd.status === status) return noContent(); // idempotent retry
    throw new ApiError("conflict", `Command already ${cmd.status}`);
  }
  // Late acks of expired commands are accepted: the command did run on the device.
  await c.env.DB.prepare("UPDATE device_commands SET status = ?2, error = ?3, updated_at = ?4 WHERE id = ?1").bind(cmd.id, status, error, nowIso()).run();
  return noContent();
});

// ---- sync ---------------------------------------------------------------------------------------

/** Opaque `next_cursor` tokens: a full-snapshot position, or the last change seq of an incremental page. */
interface SnapshotPage { k?: "s"; r: number; ph: "t" | "p" | "v"; a: string }
interface IncrementalPage { k: "i"; s: number }

function decodePage(s: string): SnapshotPage | IncrementalPage {
  try {
    const v = JSON.parse(b64urlDecodeString(s)) as SnapshotPage | IncrementalPage;
    if (v.k === "i" && Number.isSafeInteger(v.s) && v.s >= 0) return v;
    if (v.k !== "i" && typeof v.r === "number" && (v.ph === "t" || v.ph === "p" || v.ph === "v") && typeof v.a === "string") return v;
  } catch {
    /* fallthrough */
  }
  throw new ApiError("bad_request", "Invalid cursor token");
}

function encodePage(p: SnapshotPage | IncrementalPage): string {
  return b64urlEncodeString(JSON.stringify(p));
}

function syncPlaylistOut(p: PlaylistRow, ids: string[]): SyncPlaylist {
  return {
    id: p.id, name: p.name, description: p.description, artwork_sha256: p.artwork_r2_key ? p.artwork_sha256 : null,
    created_at: p.created_at, updated_at: p.updated_at, track_ids: ids,
  };
}

async function playlistsWithTracks(db: D1Database, rows: PlaylistRow[]): Promise<SyncPlaylist[]> {
  if (rows.length === 0) return [];
  const contents = await playlistContents(
    db,
    "SELECT playlist_id, track_id FROM playlist_tracks WHERE playlist_id IN (SELECT value FROM json_each(?1)) ORDER BY playlist_id, position",
    JSON.stringify(rows.map((p) => p.id)),
  );
  return rows.map((p) => syncPlaylistOut(p, contents.get(p.id) ?? []));
}

device.get("/sync/changes", async (c) => {
  const d = c.get("device");
  const uid = requireClaimed(d);
  const db = c.env.DB;
  const since = queryInt(c.req.query("since"), "since", 0, 0, Number.MAX_SAFE_INTEGER);
  const limit = queryInt(c.req.query("limit"), "limit", 100, 1, 500);
  const rawToken = c.req.query("cursor") || undefined; // opaque next_cursor from the previous page (same `since`)
  const token = rawToken ? decodePage(rawToken) : null;
  const rev = await libraryRevision(db, uid);
  const retention = await db.prepare("SELECT pruned_through FROM change_retention WHERE user_id = ?1").bind(uid).first<{ pruned_through: number }>();
  const prunedThrough = retention?.pruned_through ?? 0;

  const full = token
    ? token.k !== "i"
    : since === 0 || d.sync_cursor < 0 || since > rev || since < prunedThrough;

  if (full) {
    const page: SnapshotPage = token && token.k !== "i" ? token : { r: rev, ph: "t", a: "" };
    let tracks: TrackRow[] = [];
    let pls: PlaylistRow[] = [];
    let vids: VideoRow[] = [];
    let next: SnapshotPage | null = null;
    if (page.ph === "t") {
      const r = await db.prepare("SELECT * FROM tracks WHERE user_id = ?1 AND id > ?2 ORDER BY id LIMIT ?3").bind(uid, page.a, limit + 1).all<TrackRow>();
      tracks = r.results.slice(0, limit);
      if (r.results.length > limit) next = { r: page.r, ph: "t", a: tracks[tracks.length - 1].id };
    }
    if (!next && page.ph !== "v") {
      const cap = limit - tracks.length;
      const after = page.ph === "p" ? page.a : "";
      if (cap === 0) {
        next = { r: page.r, ph: "p", a: "" };
      } else {
        const r = await db.prepare("SELECT * FROM playlists WHERE user_id = ?1 AND id > ?2 ORDER BY id LIMIT ?3").bind(uid, after, cap + 1).all<PlaylistRow>();
        pls = r.results.slice(0, cap);
        if (r.results.length > cap) next = { r: page.r, ph: "p", a: pls[pls.length - 1].id };
      }
    }
    if (!next) {
      // v0.4: videos come last, so the track/playlist paging of older devices is unchanged.
      const cap = limit - tracks.length - pls.length;
      const after = page.ph === "v" ? page.a : "";
      if (cap === 0) {
        const any = await db.prepare("SELECT 1 AS x FROM videos WHERE user_id = ?1 AND id > ?2 LIMIT 1").bind(uid, after).first();
        if (any) next = { r: page.r, ph: "v", a: after };
      } else {
        const r = await db.prepare("SELECT * FROM videos WHERE user_id = ?1 AND id > ?2 ORDER BY id LIMIT ?3").bind(uid, after, cap + 1).all<VideoRow>();
        vids = r.results.slice(0, cap);
        if (r.results.length > cap) next = { r: page.r, ph: "v", a: vids[vids.length - 1].id };
      }
    }
    if (!next) {
      // Snapshot complete: from now on this device may sync incrementally from the snapshot revision.
      await db.prepare("UPDATE devices SET sync_cursor = ?2 WHERE id = ?1").bind(d.id, page.r).run();
    }
    const resp: SyncChangesPage = {
      cursor: page.r,
      has_more: next !== null,
      full: true,
      tracks: tracks.map((t) => trackOut(t, "device")),
      deleted_track_ids: [],
      playlists: await playlistsWithTracks(db, pls),
      deleted_playlist_ids: [],
      next_cursor: next ? encodePage({ k: "s", ...next }) : null,
      videos: vids.map(syncVideoOut),
      deleted_video_ids: [],
    };
    return json(resp);
  }

  // Incremental: raw change rows after `since` (or after the token position), deduplicated,
  // answered with the current state.
  const after = token && token.k === "i" ? Math.max(token.s, since) : since;
  const rows = await db
    .prepare("SELECT seq, entity, entity_id FROM changes WHERE user_id = ?1 AND seq > ?2 ORDER BY seq LIMIT ?3")
    .bind(uid, after, limit + 1)
    .all<{ seq: number; entity: "track" | "playlist" | "video"; entity_id: string }>();
  const pageRows = rows.results.slice(0, limit);
  const hasMore = rows.results.length > limit;
  const cursor = pageRows.length ? pageRows[pageRows.length - 1].seq : after;
  const trackIds = [...new Set(pageRows.filter((r) => r.entity === "track").map((r) => r.entity_id))];
  const playlistIds = [...new Set(pageRows.filter((r) => r.entity === "playlist").map((r) => r.entity_id))];
  const videoIds = [...new Set(pageRows.filter((r) => r.entity === "video").map((r) => r.entity_id))];
  const [tr, pr, , vr] = await db.batch<Record<string, unknown>>([
    db.prepare("SELECT * FROM tracks WHERE user_id = ?1 AND id IN (SELECT value FROM json_each(?2)) ORDER BY id").bind(uid, JSON.stringify(trackIds)),
    db.prepare("SELECT * FROM playlists WHERE user_id = ?1 AND id IN (SELECT value FROM json_each(?2)) ORDER BY id").bind(uid, JSON.stringify(playlistIds)),
    db.prepare("UPDATE devices SET sync_cursor = ?2 WHERE id = ?1 AND sync_cursor >= 0").bind(d.id, since),
    db.prepare("SELECT * FROM videos WHERE user_id = ?1 AND id IN (SELECT value FROM json_each(?2)) ORDER BY id").bind(uid, JSON.stringify(videoIds)),
  ]);
  const liveVideos = vr.results as unknown as VideoRow[];
  const liveV = new Set(liveVideos.map((v) => v.id));
  const liveTracks = tr.results as unknown as TrackRow[];
  const livePls = pr.results as unknown as PlaylistRow[];
  const liveT = new Set(liveTracks.map((t) => t.id));
  const liveP = new Set(livePls.map((p) => p.id));
  const resp: SyncChangesPage = {
    cursor,
    has_more: hasMore,
    full: false,
    tracks: liveTracks.map((t) => trackOut(t, "device")),
    deleted_track_ids: trackIds.filter((id) => !liveT.has(id)),
    playlists: await playlistsWithTracks(db, livePls),
    deleted_playlist_ids: playlistIds.filter((id) => !liveP.has(id)),
    next_cursor: hasMore ? encodePage({ k: "i", s: cursor }) : null,
    videos: liveVideos.map(syncVideoOut),
    deleted_video_ids: videoIds.filter((id) => !liveV.has(id)),
  };
  return json(resp);
});

async function deviceTrack(c: { get(k: "device"): DeviceRow; env: Env }, id: string): Promise<TrackRow> {
  const uid = requireClaimed(c.get("device"));
  const t = await c.env.DB.prepare("SELECT * FROM tracks WHERE id = ?1 AND user_id = ?2").bind(id, uid).first<TrackRow>();
  if (!t) throw new ApiError("not_found", "Track not found");
  return t;
}

device.get("/tracks/:id/file", async (c) => {
  const t = await deviceTrack(c, c.req.param("id"));
  return streamObject(c.env.MUSIC, t.r2_key, c.req.raw, {
    etag: t.sha256,
    contentType: t.mime,
    cacheControl: "private, no-store",
    size: t.size_bytes,
    extraHeaders: { "X-Content-Sha256": t.sha256 },
  });
});

device.get("/tracks/:id/artwork", async (c) => {
  const t = await deviceTrack(c, c.req.param("id"));
  if (!t.artwork_r2_key || !t.artwork_sha256) throw new ApiError("not_found", "Track has no artwork");
  return streamObject(c.env.MUSIC, t.artwork_r2_key, c.req.raw, {
    etag: t.artwork_sha256,
    contentType: t.artwork_mime ?? "application/octet-stream",
    cacheControl: "private, no-store",
    extraHeaders: { "X-Artwork-Sha256": t.artwork_sha256 },
  });
});

device.get("/playlists/:id/artwork", async (c) => {
  const uid = requireClaimed(c.get("device"));
  const p = await c.env.DB.prepare("SELECT * FROM playlists WHERE id = ?1 AND user_id = ?2").bind(c.req.param("id"), uid).first<PlaylistRow>();
  if (!p || !p.artwork_r2_key || !p.artwork_sha256) throw new ApiError("not_found", "Playlist artwork not found");
  return streamObject(c.env.MUSIC, p.artwork_r2_key, c.req.raw, {
    etag: p.artwork_sha256,
    contentType: p.artwork_mime ?? "application/octet-stream",
    cacheControl: "private, no-store",
    extraHeaders: { "X-Artwork-Sha256": p.artwork_sha256 },
  });
});

// ---- videos (v0.4) -------------------------------------------------------------------------------

device.get("/videos/:id/file", async (c) => {
  const uid = requireClaimed(c.get("device"));
  const v = await c.env.DB.prepare("SELECT * FROM videos WHERE id = ?1 AND user_id = ?2").bind(c.req.param("id"), uid).first<VideoRow>();
  if (!v) throw new ApiError("not_found", "Video not found");
  return streamObject(c.env.MUSIC, v.r2_key, c.req.raw, {
    etag: v.sha256,
    contentType: v.mime,
    cacheControl: "private, no-store",
    size: v.size_bytes,
    extraHeaders: { "X-Content-Sha256": v.sha256 },
  });
});

// ---- OTA updates (v0.4) ---------------------------------------------------------------------------

device.get("/updates/latest", async (c) => {
  requireClaimed(c.get("device"));
  const channel = reqEnum(c.req.query("channel") ?? "stable", "channel", ["stable", "beta"] as const);
  const rawCurrent = c.req.query("current");
  if (!rawCurrent) throw new ApiError("bad_request", "current is required");
  const current = parseLoose(rawCurrent);
  if (!current) throw new ApiError("bad_request", "current must be a SemVer version");
  // beta devices also receive stable releases when they are newer.
  const channels = channel === "beta" ? ["stable", "beta"] : ["stable"];
  const rows = await c.env.DB
    .prepare("SELECT * FROM releases WHERE published = 1 AND channel IN (SELECT value FROM json_each(?1))")
    .bind(JSON.stringify(channels))
    .all<ReleaseRow>();
  let best: ReleaseRow | null = null;
  for (const r of rows.results) {
    const v = parseStrict(r.version);
    const min = parseStrict(r.min_compatible_version);
    if (!v || !min || compare(v, current) <= 0 || compare(min, current) > 0) continue;
    if (!best || compare(v, parseStrict(best.version)!) > 0) best = r;
  }
  const resp: LatestReleaseResponse = { available: best !== null, release: best ? releaseOut(best) : null };
  return json(resp);
});

device.get("/updates/:version/bundle", async (c) => {
  requireClaimed(c.get("device"));
  const version = c.req.param("version");
  if (!parseStrict(version)) throw new ApiError("bad_request", "version must be MAJOR.MINOR.PATCH");
  const r = await c.env.DB.prepare("SELECT * FROM releases WHERE version = ?1 AND published = 1").bind(version).first<ReleaseRow>();
  if (!r) throw new ApiError("not_found", "Release not found");
  return streamObject(c.env.MUSIC, r.r2_key, c.req.raw, {
    etag: r.sha256,
    contentType: "application/gzip",
    cacheControl: "private, no-store",
    size: r.size_bytes,
    extraHeaders: { "X-Content-Sha256": r.sha256, "Content-Disposition": `attachment; filename="lyra-${r.version}.tar.gz"` },
  });
});

function isoField(v: unknown, name: string): string {
  const s = reqString(v, name, { max: 40 });
  const t = Date.parse(s);
  if (!Number.isFinite(t)) fail(`${name} must be an ISO-8601 timestamp`);
  return new Date(t).toISOString();
}

device.post("/sync/report", async (c) => {
  const d = c.get("device");
  const uid = requireClaimed(d);
  const db = c.env.DB;
  const body = await readJson(c, 256 * 1024);
  const started = isoField(body.started_at, "started_at");
  const finished = isoField(body.finished_at, "finished_at");
  const result = reqEnum(body.result, "result", ["ok", "partial", "failed"] as const);
  const num = (k: string) => (body[k] === undefined ? 0 : reqInt(body[k], k, { min: 0 }));
  const downloaded = num("downloaded");
  const deleted = num("deleted");
  const bytes = num("bytes");
  const cursor = num("cursor");
  const errors = clipStrings(body.errors ?? [], 50, 500);
  let corrupt: string[] = [];
  if (body.corrupt_track_ids !== undefined) {
    if (!Array.isArray(body.corrupt_track_ids) || body.corrupt_track_ids.length > 1000) fail("corrupt_track_ids must be an array (â‰¤ 1000)");
    corrupt = [...new Set(body.corrupt_track_ids.filter((x: unknown): x is string => typeof x === "string" && x.length <= 64))];
  }
  const now = nowIso();
  const stmts: D1PreparedStatement[] = [
    db
      .prepare("INSERT INTO sync_reports (id, device_id, started_at, finished_at, result, downloaded, deleted, bytes, errors, cursor) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)")
      .bind(newId("syr"), d.id, started, finished, result, downloaded, deleted, bytes, JSON.stringify(errors), cursor),
  ];
  if (corrupt.length) {
    const ids = JSON.stringify(corrupt);
    // Order matters: log changes for tracks that are about to flip, then flip them.
    stmts.push(
      db
        .prepare(
          `INSERT INTO changes (user_id, entity, entity_id, op, created_at)
           SELECT ?1, 'track', id, 'upsert', ?2 FROM tracks WHERE user_id = ?1 AND status != 'corrupt' AND id IN (SELECT value FROM json_each(?3))`,
        )
        .bind(uid, now, ids),
      db
        .prepare("UPDATE tracks SET status = 'corrupt', updated_at = ?2 WHERE user_id = ?1 AND status != 'corrupt' AND id IN (SELECT value FROM json_each(?3))")
        .bind(uid, now, ids),
    );
  }
  await db.batch(stmts);
  if (corrupt.length) await refreshSmartPlaylists(db, uid, now);
  return noContent();
});
