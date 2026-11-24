import { Hono } from "hono";
import type { AppEnv } from "../env";
import { b64urlDecodeString, b64urlEncodeString } from "../lib/crypto";
import { ApiError, json, noContent, readJson } from "../lib/http";
import {
  changeStmt, deleteArtworkIfUnused, getTrack, playlistContents, refreshSmartPlaylists, rewritePlaylistsStmts, storeArtwork,
} from "../lib/library";
import { readArtworkBody, streamObject } from "../lib/objects";
import type { TrackRow } from "../lib/rows";
import { trackOut } from "../lib/serialize";
import { nowIso } from "../lib/time";
import { fail, nullableInt, nullableString, optString, queryInt, reqEnum } from "../lib/validate";

export const tracks = new Hono<AppEnv>();

const SORTS: Record<string, string[]> = {
  title: ["lower(title)", "lower(artist)"],
  artist: ["lower(artist)", "lower(album)", "COALESCE(disc_number, 0)", "COALESCE(track_number, 0)", "lower(title)"],
  album: ["lower(album)", "COALESCE(disc_number, 0)", "COALESCE(track_number, 0)", "lower(title)"],
  created_at: ["created_at"],
  duration: ["COALESCE(duration_ms, 0)"],
  size: ["size_bytes"],
};

export function encodeCursor(offset: number): string {
  return b64urlEncodeString(JSON.stringify({ o: offset }));
}

export function decodeCursor(c: string | undefined): number {
  if (!c) return 0;
  try {
    const v = JSON.parse(b64urlDecodeString(c)) as { o?: unknown };
    if (typeof v.o === "number" && Number.isInteger(v.o) && v.o >= 0) return v.o;
  } catch {
    /* fallthrough */
  }
  throw new ApiError("bad_request", "Invalid cursor");
}

tracks.get("/", async (c) => {
  const user = c.get("user");
  const q = c.req.query();
  const where: string[] = ["user_id = ?1"];
  const params: unknown[] = [user.id];
  const add = (sql: (p: string) => string, v: unknown) => {
    params.push(v);
    where.push(sql(`?${params.length}`));
  };
  if (q.q && q.q.trim()) {
    const needle = q.q.trim().toLowerCase().slice(0, 200);
    add((p) => `(instr(lower(title), ${p}) > 0 OR instr(lower(artist), ${p}) > 0 OR instr(lower(album), ${p}) > 0)`, needle);
  }
  if (q.artist) add((p) => `(artist = ${p} COLLATE NOCASE OR album_artist = ${p} COLLATE NOCASE)`, q.artist);
  if (q.album) add((p) => `album = ${p} COLLATE NOCASE`, q.album);
  if (q.format) add((p) => `format = ${p}`, reqEnum(q.format, "format", ["mp3", "flac", "wav", "aac", "ogg"] as const));
  const sort = q.sort ?? "title";
  if (!SORTS[sort]) throw new ApiError("bad_request", "Invalid sort");
  const order = q.order ?? (sort === "created_at" ? "desc" : "asc");
  if (order !== "asc" && order !== "desc") throw new ApiError("bad_request", "Invalid order");
  const limit = queryInt(q.limit, "limit", 100, 1, 500);
  const offset = decodeCursor(q.cursor);
  const whereSql = where.join(" AND ");
  const orderSql = [...SORTS[sort], "id"].map((col) => `${col} ${order.toUpperCase()}`).join(", ");

  const [rows, total] = await c.env.DB.batch<TrackRow | { n: number }>([
    c.env.DB.prepare(`SELECT * FROM tracks WHERE ${whereSql} ORDER BY ${orderSql} LIMIT ${limit + 1} OFFSET ${offset}`).bind(...params),
    c.env.DB.prepare(`SELECT COUNT(*) AS n FROM tracks WHERE ${whereSql}`).bind(...params),
  ]);
  const items = (rows.results as TrackRow[]).slice(0, limit).map((t) => trackOut(t));
  const hasMore = rows.results.length > limit;
  return json({ items, next_cursor: hasMore ? encodeCursor(offset + limit) : null, total: (total.results[0] as { n: number }).n });
});

tracks.get("/:id", async (c) => {
  const t = await getTrack(c.env.DB, c.get("user").id, c.req.param("id"));
  return json({ track: trackOut(t) });
});

tracks.patch("/:id", async (c) => {
  const user = c.get("user");
  const t = await getTrack(c.env.DB, user.id, c.req.param("id"));
  const body = await readJson(c);
  const sets: string[] = [];
  const params: unknown[] = [];
  const set = (col: string, v: unknown) => {
    if (v === undefined) return;
    params.push(v);
    sets.push(`${col} = ?${params.length + 1}`);
  };
  const title = optString(body.title, "title", { min: 1, max: 300 });
  const artist = optString(body.artist, "artist", { max: 300 });
  const album = optString(body.album, "album", { max: 300 });
  set("title", title);
  set("artist", artist === undefined ? undefined : artist || "Unknown Artist");
  set("album", album === undefined ? undefined : album || "Unknown Album");
  set("album_artist", nullableString(body.album_artist, "album_artist", 300));
  set("track_number", nullableInt(body.track_number, "track_number", { min: 0, max: 9999 }));
  set("disc_number", nullableInt(body.disc_number, "disc_number", { min: 0, max: 999 }));
  set("year", nullableInt(body.year, "year", { min: 0, max: 9999 }));
  set("genre", nullableString(body.genre, "genre", 100));
  const unknown = Object.keys(body).filter(
    (k) => !["title", "artist", "album", "album_artist", "track_number", "disc_number", "year", "genre"].includes(k),
  );
  if (unknown.length) fail(`Unknown or read-only fields: ${unknown.join(", ")}`);
  if (sets.length === 0) return json({ track: trackOut(t) });
  const now = nowIso();
  params.push(now);
  sets.push(`updated_at = ?${params.length + 1}`);
  await c.env.DB.batch([
    c.env.DB.prepare(`UPDATE tracks SET ${sets.join(", ")} WHERE id = ?1`).bind(t.id, ...params),
    changeStmt(c.env.DB, user.id, "track", t.id, "upsert", now),
  ]);
  await refreshSmartPlaylists(c.env.DB, user.id, now);
  return json({ track: trackOut(await getTrack(c.env.DB, user.id, t.id)) });
});

tracks.delete("/:id", async (c) => {
  const user = c.get("user");
  const t = await getTrack(c.env.DB, user.id, c.req.param("id"));
  await deleteTrackFully(c.env, user.id, t);
  return noContent();
});

/** Delete a track: removes it from every playlist (renumbering positions), logs changes, deletes R2 objects. */
export async function deleteTrackFully(env: AppEnv["Bindings"], userId: string, t: TrackRow): Promise<void> {
  const db = env.DB;
  const now = nowIso();
  const contents = await playlistContents(
    db,
    `SELECT playlist_id, track_id FROM playlist_tracks
     WHERE playlist_id IN (SELECT DISTINCT playlist_id FROM playlist_tracks WHERE track_id = ?1)
     ORDER BY playlist_id, position`,
    t.id,
  );
  for (const [pid, ids] of contents) contents.set(pid, ids.filter((id) => id !== t.id));
  const stmts: D1PreparedStatement[] = rewritePlaylistsStmts(db, userId, contents, now);
  stmts.push(
    db.prepare("DELETE FROM tracks WHERE id = ?1 AND user_id = ?2").bind(t.id, userId),
    db.prepare("UPDATE uploads SET track_id = NULL WHERE track_id = ?1").bind(t.id),
    changeStmt(db, userId, "track", t.id, "delete", now),
  );
  await db.batch(stmts);
  await env.MUSIC.delete(t.r2_key);
  await deleteArtworkIfUnused(env, t.artwork_r2_key);
  await refreshSmartPlaylists(db, userId, now);
}

tracks.get("/:id/stream", async (c) => {
  const t = await getTrack(c.env.DB, c.get("user").id, c.req.param("id"));
  return streamObject(c.env.MUSIC, t.r2_key, c.req.raw, {
    etag: t.sha256,
    contentType: t.mime,
    cacheControl: "private, max-age=0, must-revalidate",
    size: t.size_bytes,
  });
});

tracks.get("/:id/artwork", async (c) => {
  const t = await getTrack(c.env.DB, c.get("user").id, c.req.param("id"));
  if (!t.artwork_r2_key || !t.artwork_sha256) throw new ApiError("not_found", "Track has no artwork");
  return streamObject(c.env.MUSIC, t.artwork_r2_key, c.req.raw, {
    etag: t.artwork_sha256,
    contentType: t.artwork_mime ?? "application/octet-stream",
    cacheControl: "private, max-age=86400",
  });
});

tracks.put("/:id/artwork", async (c) => {
  const user = c.get("user");
  const t = await getTrack(c.env.DB, user.id, c.req.param("id"));
  const { bytes, mime } = await readArtworkBody(c.req.raw);
  const art = await storeArtwork(c.env, user.id, bytes, mime);
  const now = nowIso();
  await c.env.DB.batch([
    c.env.DB.prepare("UPDATE tracks SET artwork_r2_key = ?2, artwork_sha256 = ?3, artwork_mime = ?4, updated_at = ?5 WHERE id = ?1").bind(t.id, art.key, art.sha256, mime, now),
    changeStmt(c.env.DB, user.id, "track", t.id, "upsert", now),
  ]);
  if (t.artwork_r2_key && t.artwork_r2_key !== art.key) await deleteArtworkIfUnused(c.env, t.artwork_r2_key);
  return json({ track: trackOut(await getTrack(c.env.DB, user.id, t.id)) });
});

tracks.delete("/:id/artwork", async (c) => {
  const user = c.get("user");
  const t = await getTrack(c.env.DB, user.id, c.req.param("id"));
  if (t.artwork_r2_key) {
    const now = nowIso();
    await c.env.DB.batch([
      c.env.DB.prepare("UPDATE tracks SET artwork_r2_key = NULL, artwork_sha256 = NULL, artwork_mime = NULL, updated_at = ?2 WHERE id = ?1").bind(t.id, now),
      changeStmt(c.env.DB, user.id, "track", t.id, "upsert", now),
    ]);
    await deleteArtworkIfUnused(c.env, t.artwork_r2_key);
  }
  return json({ track: trackOut(await getTrack(c.env.DB, user.id, t.id)) });
});
