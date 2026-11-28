import type { Playlist, PlaylistSummary, SmartRule, SmartRules, Track } from "@lyra/api-types";
import type { Env } from "../env";
import { ApiError } from "./http";
import { randomBytes, sha256Hex } from "./crypto";
import type { PlaylistRow, TrackRow } from "./rows";
import { trackOut } from "./serialize";
import { IMAGE_EXT, type ImageMime } from "./sniff";
import { fail, isObject, reqEnum } from "./validate";

export const MAX_PLAYLIST_TRACKS = 5000;

// ---------------------------------------------------------------------------------------------
// Change log
// ---------------------------------------------------------------------------------------------

export function changeStmt(db: D1Database, userId: string, entity: "track" | "playlist" | "video", entityId: string, op: "upsert" | "delete", now: string): D1PreparedStatement {
  return db
    .prepare("INSERT INTO changes (user_id, entity, entity_id, op, created_at) VALUES (?1, ?2, ?3, ?4, ?5)")
    .bind(userId, entity, entityId, op, now);
}

/**
 * Library revision = highest change seq of the user. The retention watermark is included so the
 * revision never goes backwards when the cron job prunes old changes.
 */
export const REVISION_SQL = `SELECT MAX(
    COALESCE((SELECT MAX(seq) FROM changes WHERE user_id = ?1), 0),
    COALESCE((SELECT pruned_through FROM change_retention WHERE user_id = ?1), 0)) AS rev`;

export async function libraryRevision(db: D1Database, userId: string): Promise<number> {
  const r = await db.prepare(REVISION_SQL).bind(userId).first<{ rev: number }>();
  return r?.rev ?? 0;
}

// ---------------------------------------------------------------------------------------------
// Tracks
// ---------------------------------------------------------------------------------------------

export async function getTrack(db: D1Database, userId: string, id: string): Promise<TrackRow> {
  const t = await db.prepare("SELECT * FROM tracks WHERE id = ?1 AND user_id = ?2").bind(id, userId).first<TrackRow>();
  if (!t) throw new ApiError("not_found", "Track not found");
  return t;
}

/** Ensure every id belongs to the user. 422 otherwise. */
export async function assertOwnedTracks(db: D1Database, userId: string, ids: string[]): Promise<void> {
  if (ids.length === 0) return;
  const distinct = [...new Set(ids)];
  const r = await db
    .prepare(
      `SELECT COUNT(*) AS n FROM (SELECT DISTINCT value AS id FROM json_each(?2)) j
       WHERE EXISTS (SELECT 1 FROM tracks t WHERE t.id = j.id AND t.user_id = ?1)`,
    )
    .bind(userId, JSON.stringify(distinct))
    .first<{ n: number }>();
  if ((r?.n ?? 0) !== distinct.length) fail("track_ids contains unknown tracks");
}

// ---------------------------------------------------------------------------------------------
// Playlists
// ---------------------------------------------------------------------------------------------

/** Statements that atomically replace the full ordered content of a playlist (positions 0..n-1). */
export function replacePlaylistTracksStmts(db: D1Database, playlistId: string, ids: string[]): D1PreparedStatement[] {
  const stmts = [db.prepare("DELETE FROM playlist_tracks WHERE playlist_id = ?1").bind(playlistId)];
  if (ids.length > 0) {
    stmts.push(
      db
        .prepare("INSERT INTO playlist_tracks (playlist_id, position, track_id) SELECT ?1, CAST(key AS INTEGER), value FROM json_each(?2)")
        .bind(playlistId, JSON.stringify(ids)),
    );
  }
  return stmts;
}

/**
 * Atomically rewrite the content of many playlists with a constant number of statements
 * (D1 counts every statement against the per-invocation query limit), bump updated_at and log changes.
 */
export function rewritePlaylistsStmts(db: D1Database, userId: string, contents: Map<string, string[]>, now: string): D1PreparedStatement[] {
  if (contents.size === 0) return [];
  const ids = JSON.stringify([...contents.keys()]);
  const rows: [string, number, string][] = [];
  for (const [pid, tids] of contents) tids.forEach((tid, i) => rows.push([pid, i, tid]));
  const stmts = [db.prepare("DELETE FROM playlist_tracks WHERE playlist_id IN (SELECT value FROM json_each(?1))").bind(ids)];
  if (rows.length > 0) {
    stmts.push(
      db
        .prepare(
          `INSERT INTO playlist_tracks (playlist_id, position, track_id)
           SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]'), json_extract(value, '$[2]') FROM json_each(?1)`,
        )
        .bind(JSON.stringify(rows)),
    );
  }
  stmts.push(
    db.prepare("UPDATE playlists SET updated_at = ?2 WHERE id IN (SELECT value FROM json_each(?1))").bind(ids, now),
    db
      .prepare("INSERT INTO changes (user_id, entity, entity_id, op, created_at) SELECT ?1, 'playlist', value, 'upsert', ?2 FROM json_each(?3)")
      .bind(userId, now, ids),
  );
  return stmts;
}

/** Ordered contents of several playlists in one query. */
export async function playlistContents(db: D1Database, sql: string, ...params: unknown[]): Promise<Map<string, string[]>> {
  const r = await db.prepare(sql).bind(...params).all<{ playlist_id: string; track_id: string }>();
  const out = new Map<string, string[]>();
  for (const row of r.results) {
    const list = out.get(row.playlist_id);
    if (list) list.push(row.track_id);
    else out.set(row.playlist_id, [row.track_id]);
  }
  return out;
}

export async function playlistTrackIds(db: D1Database, playlistId: string): Promise<string[]> {
  const r = await db.prepare("SELECT track_id FROM playlist_tracks WHERE playlist_id = ?1 ORDER BY position").bind(playlistId).all<{ track_id: string }>();
  return r.results.map((x) => x.track_id);
}

export async function getPlaylistRow(db: D1Database, userId: string, id: string): Promise<PlaylistRow> {
  const p = await db.prepare("SELECT * FROM playlists WHERE id = ?1 AND user_id = ?2").bind(id, userId).first<PlaylistRow>();
  if (!p) throw new ApiError("not_found", "Playlist not found");
  return p;
}

function parseRules(s: string | null): SmartRules | null {
  if (!s) return null;
  try {
    return JSON.parse(s) as SmartRules;
  } catch {
    return null;
  }
}

function playlistArtworkUrl(p: PlaylistRow): string | null {
  return p.artwork_r2_key && p.artwork_sha256 ? `/api/v1/playlists/${p.id}/artwork?v=${p.artwork_sha256.slice(0, 12)}` : null;
}

type SummaryRow = PlaylistRow & { track_count: number; duration_ms: number };

export function summaryOut(p: SummaryRow): PlaylistSummary {
  return {
    id: p.id,
    name: p.name,
    description: p.description,
    artwork_url: playlistArtworkUrl(p),
    track_count: p.track_count,
    duration_ms: p.duration_ms ?? 0,
    smart_rules: parseRules(p.smart_rules),
    created_at: p.created_at,
    updated_at: p.updated_at,
  };
}

const SUMMARY_SELECT = `SELECT p.*,
  (SELECT COUNT(*) FROM playlist_tracks pt WHERE pt.playlist_id = p.id) AS track_count,
  (SELECT COALESCE(SUM(t.duration_ms), 0) FROM playlist_tracks pt JOIN tracks t ON t.id = pt.track_id WHERE pt.playlist_id = p.id) AS duration_ms
  FROM playlists p`;

export async function listPlaylistSummaries(db: D1Database, userId: string): Promise<PlaylistSummary[]> {
  const r = await db.prepare(`${SUMMARY_SELECT} WHERE p.user_id = ?1 ORDER BY p.updated_at DESC, p.id`).bind(userId).all<SummaryRow>();
  return r.results.map(summaryOut);
}

export async function loadPlaylist(db: D1Database, userId: string, id: string): Promise<Playlist> {
  const p = await getPlaylistRow(db, userId, id);
  const rows = await db
    .prepare("SELECT t.* FROM playlist_tracks pt JOIN tracks t ON t.id = pt.track_id WHERE pt.playlist_id = ?1 ORDER BY pt.position")
    .bind(id)
    .all<TrackRow>();
  const tracks: Track[] = rows.results.map((t) => trackOut(t));
  const duration = rows.results.reduce((a, t) => a + (t.duration_ms ?? 0), 0);
  return {
    ...summaryOut({ ...p, track_count: tracks.length, duration_ms: duration }),
    track_ids: tracks.map((t) => t.id),
    tracks,
  };
}

// ---------------------------------------------------------------------------------------------
// Smart playlists
// ---------------------------------------------------------------------------------------------

const RULE_FIELDS = ["artist", "album", "genre", "year", "title", "format"] as const;
const RULE_OPS = ["eq", "contains", "gte", "lte"] as const;
const RULE_SORTS = ["title", "artist", "album", "created_at", "random"] as const;

export function validateSmartRules(v: unknown): SmartRules | null {
  if (v === null || v === undefined) return null;
  if (!isObject(v)) fail("smart_rules must be an object or null");
  const match = reqEnum(v.match ?? "all", "smart_rules.match", ["all", "any"] as const);
  const sort = reqEnum(v.sort ?? "title", "smart_rules.sort", RULE_SORTS);
  let limit: number | null = null;
  if (v.limit !== undefined && v.limit !== null) {
    if (typeof v.limit !== "number" || !Number.isInteger(v.limit) || v.limit < 1 || v.limit > MAX_PLAYLIST_TRACKS) {
      fail(`smart_rules.limit must be an integer 1..${MAX_PLAYLIST_TRACKS} or null`);
    }
    limit = v.limit;
  }
  if (!Array.isArray(v.rules)) fail("smart_rules.rules must be an array");
  if (v.rules.length > 20) fail("smart_rules.rules must have at most 20 rules");
  const rules: SmartRule[] = v.rules.map((r: unknown, i: number) => {
    if (!isObject(r)) fail(`smart_rules.rules[${i}] must be an object`);
    const field = reqEnum(r.field, `smart_rules.rules[${i}].field`, RULE_FIELDS);
    const op = reqEnum(r.op, `smart_rules.rules[${i}].op`, RULE_OPS);
    let value = r.value;
    if (field === "year") {
      const n = typeof value === "string" && /^\d{1,4}$/.test(value.trim()) ? Number(value) : value;
      if (typeof n !== "number" || !Number.isInteger(n)) fail(`smart_rules.rules[${i}].value must be a year`);
      value = n;
    } else {
      if (typeof value === "number") value = String(value);
      if (typeof value !== "string" || value.length === 0 || value.length > 200) fail(`smart_rules.rules[${i}].value must be a non-empty string`);
    }
    return { field, op, value: value as string | number };
  });
  return { match, rules, sort, limit };
}

function ruleSql(r: SmartRule, params: unknown[]): string {
  params.push(r.value);
  const p = `?${params.length}`;
  if (r.field === "year") {
    switch (r.op) {
      case "eq": return `year = ${p}`;
      case "gte": return `year >= ${p}`;
      case "lte": return `year <= ${p}`;
      case "contains": return `instr(CAST(year AS TEXT), CAST(${p} AS TEXT)) > 0`;
    }
  }
  const col = `lower(COALESCE(${r.field}, ''))`;
  switch (r.op) {
    case "eq": return `${col} = lower(${p})`;
    case "contains": return `instr(${col}, lower(${p})) > 0`;
    case "gte": return `${col} >= lower(${p})`;
    case "lte": return `${col} <= lower(${p})`;
  }
}

const SORT_SQL: Record<Exclude<SmartRules["sort"], "random">, string> = {
  title: "lower(title), lower(artist), id",
  artist: "lower(COALESCE(album_artist, artist)), lower(album), COALESCE(disc_number, 0), COALESCE(track_number, 0), lower(title), id",
  album: "lower(album), COALESCE(disc_number, 0), COALESCE(track_number, 0), lower(title), id",
  created_at: "created_at, id",
};

function shuffle<T>(arr: T[]): T[] {
  const a = arr.slice();
  const rnd = randomBytes(a.length * 4);
  const view = new DataView(rnd.buffer);
  for (let i = a.length - 1; i > 0; i--) {
    const j = view.getUint32(i * 4) % (i + 1);
    [a[i], a[j]] = [a[j], a[i]];
  }
  return a;
}

/**
 * Compute the ordered track ids of a smart playlist.
 * For `random` sort, `keepOrder` (current ids) keeps the existing shuffle stable and only appends
 * newly matching tracks (in random order), so unrelated library edits do not reshuffle devices.
 */
export async function materializeSmart(db: D1Database, userId: string, rules: SmartRules, keepOrder?: string[]): Promise<string[]> {
  const params: unknown[] = [userId];
  const clauses = rules.rules.map((r) => ruleSql(r, params));
  let where = "user_id = ?1";
  if (clauses.length > 0) where += ` AND (${clauses.join(rules.match === "all" ? " AND " : " OR ")})`;
  const limit = Math.min(rules.limit ?? MAX_PLAYLIST_TRACKS, MAX_PLAYLIST_TRACKS);
  if (rules.sort !== "random") {
    params.push(limit);
    const r = await db
      .prepare(`SELECT id FROM tracks WHERE ${where} ORDER BY ${SORT_SQL[rules.sort]} LIMIT ?${params.length}`)
      .bind(...params)
      .all<{ id: string }>();
    return r.results.map((x) => x.id);
  }
  const r = await db.prepare(`SELECT id FROM tracks WHERE ${where} ORDER BY created_at, id`).bind(...params).all<{ id: string }>();
  const matching = r.results.map((x) => x.id);
  if (!keepOrder) return shuffle(matching).slice(0, limit);
  const set = new Set(matching);
  const kept = keepOrder.filter((id) => set.has(id));
  const keptSet = new Set(kept);
  const added = shuffle(matching.filter((id) => !keptSet.has(id)));
  return [...kept, ...added].slice(0, limit);
}

function sameList(a: string[], b: string[]): boolean {
  return a.length === b.length && a.every((x, i) => x === b[i]);
}

/** Re-materialize every smart playlist of a user; logs a change for each playlist whose content changed. */
export async function refreshSmartPlaylists(db: D1Database, userId: string, now: string): Promise<number> {
  const r = await db.prepare("SELECT id, smart_rules FROM playlists WHERE user_id = ?1 AND smart_rules IS NOT NULL").bind(userId).all<{ id: string; smart_rules: string }>();
  if (r.results.length === 0) return 0;
  const contents = await playlistContents(
    db,
    `SELECT pt.playlist_id, pt.track_id FROM playlist_tracks pt JOIN playlists p ON p.id = pt.playlist_id
     WHERE p.user_id = ?1 AND p.smart_rules IS NOT NULL ORDER BY pt.playlist_id, pt.position`,
    userId,
  );
  const changed = new Map<string, string[]>();
  for (const p of r.results) {
    const rules = parseRules(p.smart_rules);
    if (!rules) continue;
    const current = contents.get(p.id) ?? [];
    const next = await materializeSmart(db, userId, rules, current);
    if (!sameList(current, next)) changed.set(p.id, next);
  }
  if (changed.size > 0) await db.batch(rewritePlaylistsStmts(db, userId, changed, now));
  return changed.size;
}

// ---------------------------------------------------------------------------------------------
// Artwork objects (content-addressed per user: u/<uid>/art/<sha256>.<ext>)
// ---------------------------------------------------------------------------------------------

export async function storeArtwork(env: Env, userId: string, bytes: Uint8Array, mime: ImageMime): Promise<{ key: string; sha256: string }> {
  const sha256 = await sha256Hex(bytes);
  const key = `u/${userId}/art/${sha256}.${IMAGE_EXT[mime]}`;
  await env.MUSIC.put(key, bytes, { httpMetadata: { contentType: mime }, sha256 });
  return { key, sha256 };
}

/** Delete an artwork object unless another track or playlist still references it. */
export async function deleteArtworkIfUnused(env: Env, key: string | null): Promise<void> {
  if (!key) return;
  const used = await env.DB
    .prepare("SELECT 1 AS x FROM tracks WHERE artwork_r2_key = ?1 UNION ALL SELECT 1 FROM playlists WHERE artwork_r2_key = ?1 LIMIT 1")
    .bind(key)
    .first();
  if (!used) await env.MUSIC.delete(key);
}
