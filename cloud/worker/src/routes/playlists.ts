import type { SmartRules } from "@lyra/api-types";
import { Hono } from "hono";
import type { AppEnv } from "../env";
import { newId } from "../lib/crypto";
import { ApiError, json, noContent, readJson, SECURITY_HEADERS } from "../lib/http";
import {
  assertOwnedTracks, changeStmt, deleteArtworkIfUnused, getPlaylistRow, listPlaylistSummaries, loadPlaylist,
  materializeSmart, MAX_PLAYLIST_TRACKS, playlistTrackIds, replacePlaylistTracksStmts, storeArtwork, validateSmartRules,
} from "../lib/library";
import { readArtworkBody, streamObject } from "../lib/objects";
import type { PlaylistRow, TrackRow } from "../lib/rows";
import { nowIso } from "../lib/time";
import { fail, isObject, optString, reqEnum, reqInt, reqString, stringArray } from "../lib/validate";

export const playlists = new Hono<AppEnv>();

function validName(v: unknown): string {
  return reqString(v, "name", { min: 1, max: 120 });
}

function validDescription(v: unknown): string | undefined {
  return v === undefined || v === null ? undefined : reqString(v, "description", { max: 1000 });
}

function parseStoredRules(p: PlaylistRow): SmartRules | null {
  return p.smart_rules ? (JSON.parse(p.smart_rules) as SmartRules) : null;
}

/** Insert a new playlist with content in one atomic batch; returns its id. */
async function createPlaylist(
  db: D1Database,
  userId: string,
  opts: { name: string; description?: string; trackIds: string[]; rules: SmartRules | null; artwork?: Pick<PlaylistRow, "artwork_r2_key" | "artwork_sha256" | "artwork_mime"> },
): Promise<string> {
  const id = newId("pl");
  const now = nowIso();
  await db.batch([
    db
      .prepare(
        `INSERT INTO playlists (id, user_id, name, description, artwork_r2_key, artwork_sha256, artwork_mime, smart_rules, created_at, updated_at)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?9)`,
      )
      .bind(id, userId, opts.name, opts.description ?? "", opts.artwork?.artwork_r2_key ?? null, opts.artwork?.artwork_sha256 ?? null,
        opts.artwork?.artwork_mime ?? null, opts.rules ? JSON.stringify(opts.rules) : null, now),
    ...replacePlaylistTracksStmts(db, id, opts.trackIds),
    changeStmt(db, userId, "playlist", id, "upsert", now),
  ]);
  return id;
}

/** Replace a playlist's content (and optionally other columns) atomically + change log. */
async function writePlaylist(db: D1Database, userId: string, id: string, trackIds: string[] | null, cols: Record<string, unknown> = {}): Promise<void> {
  const now = nowIso();
  const keys = Object.keys(cols);
  const sets = keys.map((k, i) => `${k} = ?${i + 3}`);
  sets.push("updated_at = ?2");
  await db.batch([
    db.prepare(`UPDATE playlists SET ${sets.join(", ")} WHERE id = ?1`).bind(id, now, ...keys.map((k) => cols[k])),
    ...(trackIds ? replacePlaylistTracksStmts(db, id, trackIds) : []),
    changeStmt(db, userId, "playlist", id, "upsert", now),
  ]);
}

playlists.get("/", async (c) => json({ items: await listPlaylistSummaries(c.env.DB, c.get("user").id) }));

playlists.post("/", async (c) => {
  const uid = c.get("user").id;
  const body = await readJson(c, 2 * 1024 * 1024);
  const name = validName(body.name);
  const description = validDescription(body.description);
  const rules = validateSmartRules(body.smart_rules);
  let trackIds: string[] = [];
  if (rules) {
    trackIds = await materializeSmart(c.env.DB, uid, rules);
  } else if (body.track_ids !== undefined) {
    trackIds = stringArray(body.track_ids, "track_ids", { max: MAX_PLAYLIST_TRACKS });
    await assertOwnedTracks(c.env.DB, uid, trackIds);
  }
  const id = await createPlaylist(c.env.DB, uid, { name, description, trackIds, rules });
  return json({ playlist: await loadPlaylist(c.env.DB, uid, id) }, 201);
});

// Static sub-paths must be registered before "/:id".
playlists.post("/from", async (c) => {
  const uid = c.get("user").id;
  const body = await readJson(c);
  const source = reqEnum(body.source, "source", ["album", "artist"] as const);
  const db = c.env.DB;
  let rows: { id: string; album: string; artist: string }[];
  let defaultName: string;
  if (source === "album") {
    const album = reqString(body.album, "album", { min: 1, max: 300 });
    const artist = optString(body.artist, "artist", { max: 300 });
    const params: unknown[] = [uid, album];
    let extra = "";
    if (artist) {
      params.push(artist);
      extra = " AND (COALESCE(album_artist, artist) = ?3 COLLATE NOCASE OR artist = ?3 COLLATE NOCASE)";
    }
    rows = (
      await db
        .prepare(
          `SELECT id, album, COALESCE(album_artist, artist) AS artist FROM tracks WHERE user_id = ?1 AND album = ?2 COLLATE NOCASE${extra}
           ORDER BY disc_number IS NULL, disc_number, track_number IS NULL, track_number, lower(title), id`,
        )
        .bind(...params)
        .all<{ id: string; album: string; artist: string }>()
    ).results;
    defaultName = album;
  } else {
    const artist = reqString(body.artist, "artist", { min: 1, max: 300 });
    rows = (
      await db
        .prepare(
          `SELECT id, album, COALESCE(album_artist, artist) AS artist FROM tracks WHERE user_id = ?1 AND (COALESCE(album_artist, artist) = ?2 COLLATE NOCASE OR artist = ?2 COLLATE NOCASE)
           ORDER BY year IS NULL, year, lower(album), disc_number IS NULL, disc_number, track_number IS NULL, track_number, lower(title), id`,
        )
        .bind(uid, artist)
        .all<{ id: string; album: string; artist: string }>()
    ).results;
    defaultName = artist;
  }
  if (rows.length === 0) throw new ApiError("not_found", `No tracks found for this ${source}`);
  defaultName = source === "album" ? rows[0].album : rows[0].artist; // stored capitalisation
  const name = body.name !== undefined ? validName(body.name) : defaultName.slice(0, 120);
  const id = await createPlaylist(db, uid, { name, trackIds: rows.slice(0, MAX_PLAYLIST_TRACKS).map((r) => r.id), rules: null });
  return json({ playlist: await loadPlaylist(db, uid, id) }, 201);
});

playlists.post("/import", async (c) => {
  const uid = c.get("user").id;
  const body = await readJson(c, 4 * 1024 * 1024);
  const format = reqEnum(body.format, "format", ["m3u8", "json"] as const);
  const content = reqString(body.content, "content", { min: 1, max: 3 * 1024 * 1024, trim: false });
  const parsed = format === "m3u8" ? parseM3u(content) : parseJsonPlaylist(content);
  // Bound the work (and the size of the `unmatched` echo) independently of the byte limit.
  if (parsed.entries.length > MAX_IMPORT_ENTRIES) fail(`A playlist file can list at most ${MAX_IMPORT_ENTRIES} entries`);
  const lib = await c.env.DB
    .prepare("SELECT id, title, artist, sha256, original_filename FROM tracks WHERE user_id = ?1")
    .bind(uid)
    .all<Pick<TrackRow, "id" | "title" | "artist" | "sha256" | "original_filename">>();
  const bySha = new Map<string, string>();
  const byArtistTitle = new Map<string, string>();
  const byFile = new Map<string, string>();
  const byStem = new Map<string, string>();
  for (const t of lib.results) {
    bySha.set(t.sha256, t.id);
    const at = `${norm(t.artist)}\u0000${norm(t.title)}`;
    if (!byArtistTitle.has(at)) byArtistTitle.set(at, t.id);
    if (t.original_filename) {
      const f = norm(t.original_filename);
      if (!byFile.has(f)) byFile.set(f, t.id);
      const stem = f.replace(/\.[^.]+$/, "");
      if (!byStem.has(stem)) byStem.set(stem, t.id);
    }
    const synth = `${norm(t.artist)} - ${norm(t.title)}`;
    if (!byStem.has(synth)) byStem.set(synth, t.id);
  }
  const ids: string[] = [];
  const unmatched: string[] = [];
  for (const e of parsed.entries) {
    let id: string | undefined;
    if (e.sha256) id = bySha.get(e.sha256.toLowerCase());
    if (!id && e.artist && e.title) id = byArtistTitle.get(`${norm(e.artist)}\u0000${norm(e.title)}`);
    if (!id && e.path) {
      const file = norm(e.path.split(/[\\/]/).pop() ?? "");
      id = byFile.get(file) ?? byStem.get(file.replace(/\.[^.]+$/, ""));
    }
    if (id) ids.push(id);
    else unmatched.push(e.label.slice(0, MAX_LABEL));
  }
  if (ids.length > MAX_PLAYLIST_TRACKS) fail(`A playlist can hold at most ${MAX_PLAYLIST_TRACKS} tracks`);
  const name = body.name !== undefined ? validName(body.name) : (parsed.name?.trim() || "Imported playlist").slice(0, 120);
  const id = await createPlaylist(c.env.DB, uid, { name, description: parsed.description?.slice(0, 1000), trackIds: ids, rules: null });
  return json({ playlist: await loadPlaylist(c.env.DB, uid, id), unmatched }, 201);
});

playlists.get("/:id", async (c) => json({ playlist: await loadPlaylist(c.env.DB, c.get("user").id, c.req.param("id")) }));

playlists.patch("/:id", async (c) => {
  const uid = c.get("user").id;
  const p = await getPlaylistRow(c.env.DB, uid, c.req.param("id"));
  const body = await readJson(c);
  const cols: Record<string, unknown> = {};
  if (body.name !== undefined) cols.name = validName(body.name);
  const description = validDescription(body.description);
  if (description !== undefined) cols.description = description;
  let trackIds: string[] | null = null;
  if (body.smart_rules !== undefined) {
    const rules = validateSmartRules(body.smart_rules);
    cols.smart_rules = rules ? JSON.stringify(rules) : null;
    // Converting to a smart playlist (or changing its rules) re-materializes; clearing rules keeps the current tracks.
    if (rules) trackIds = await materializeSmart(c.env.DB, uid, rules);
  }
  if (Object.keys(cols).length === 0) return json({ playlist: await loadPlaylist(c.env.DB, uid, p.id) });
  await writePlaylist(c.env.DB, uid, p.id, trackIds, cols);
  return json({ playlist: await loadPlaylist(c.env.DB, uid, p.id) });
});

function assertManual(p: PlaylistRow): void {
  if (p.smart_rules) throw new ApiError("conflict", "Smart playlist content is generated from its rules; set smart_rules to null to edit tracks manually");
}

playlists.put("/:id/tracks", async (c) => {
  const uid = c.get("user").id;
  const p = await getPlaylistRow(c.env.DB, uid, c.req.param("id"));
  assertManual(p);
  const body = await readJson(c, 2 * 1024 * 1024);
  const ids = stringArray(body.track_ids, "track_ids", { max: MAX_PLAYLIST_TRACKS });
  await assertOwnedTracks(c.env.DB, uid, ids);
  await writePlaylist(c.env.DB, uid, p.id, ids);
  return json({ playlist: await loadPlaylist(c.env.DB, uid, p.id) });
});

playlists.post("/:id/tracks", async (c) => {
  const uid = c.get("user").id;
  const p = await getPlaylistRow(c.env.DB, uid, c.req.param("id"));
  assertManual(p);
  const body = await readJson(c, 2 * 1024 * 1024);
  const add = stringArray(body.track_ids, "track_ids", { max: MAX_PLAYLIST_TRACKS });
  await assertOwnedTracks(c.env.DB, uid, add);
  const current = await playlistTrackIds(c.env.DB, p.id);
  const pos = body.position === undefined || body.position === null ? current.length : Math.min(reqInt(body.position, "position", { min: 0 }), current.length);
  const next = [...current.slice(0, pos), ...add, ...current.slice(pos)];
  if (next.length > MAX_PLAYLIST_TRACKS) fail(`A playlist can hold at most ${MAX_PLAYLIST_TRACKS} tracks`);
  await writePlaylist(c.env.DB, uid, p.id, next);
  return json({ playlist: await loadPlaylist(c.env.DB, uid, p.id) });
});

playlists.delete("/:id", async (c) => {
  const uid = c.get("user").id;
  const p = await getPlaylistRow(c.env.DB, uid, c.req.param("id"));
  const now = nowIso();
  await c.env.DB.batch([
    c.env.DB.prepare("DELETE FROM playlist_tracks WHERE playlist_id = ?1").bind(p.id),
    c.env.DB.prepare("DELETE FROM playlists WHERE id = ?1 AND user_id = ?2").bind(p.id, uid),
    changeStmt(c.env.DB, uid, "playlist", p.id, "delete", now),
  ]);
  await deleteArtworkIfUnused(c.env, p.artwork_r2_key);
  return noContent();
});

playlists.post("/:id/duplicate", async (c) => {
  const uid = c.get("user").id;
  const p = await getPlaylistRow(c.env.DB, uid, c.req.param("id"));
  const body = await readJson(c);
  const name = body.name !== undefined ? validName(body.name) : `${p.name} (copy)`.slice(0, 120);
  const ids = await playlistTrackIds(c.env.DB, p.id);
  const id = await createPlaylist(c.env.DB, uid, { name, description: p.description, trackIds: ids, rules: parseStoredRules(p), artwork: p });
  return json({ playlist: await loadPlaylist(c.env.DB, uid, id) }, 201);
});

playlists.post("/:id/refresh", async (c) => {
  const uid = c.get("user").id;
  const p = await getPlaylistRow(c.env.DB, uid, c.req.param("id"));
  const rules = parseStoredRules(p);
  if (!rules) throw new ApiError("conflict", "Not a smart playlist");
  const ids = await materializeSmart(c.env.DB, uid, rules); // explicit refresh reshuffles random playlists
  await writePlaylist(c.env.DB, uid, p.id, ids);
  return json({ playlist: await loadPlaylist(c.env.DB, uid, p.id) });
});

playlists.get("/:id/artwork", async (c) => {
  const p = await getPlaylistRow(c.env.DB, c.get("user").id, c.req.param("id"));
  if (!p.artwork_r2_key || !p.artwork_sha256) throw new ApiError("not_found", "Playlist has no artwork");
  return streamObject(c.env.MUSIC, p.artwork_r2_key, c.req.raw, {
    etag: p.artwork_sha256,
    contentType: p.artwork_mime ?? "application/octet-stream",
    cacheControl: "private, max-age=86400",
  });
});

playlists.put("/:id/artwork", async (c) => {
  const uid = c.get("user").id;
  const p = await getPlaylistRow(c.env.DB, uid, c.req.param("id"));
  const { bytes, mime } = await readArtworkBody(c.req.raw);
  const art = await storeArtwork(c.env, uid, bytes, mime);
  await writePlaylist(c.env.DB, uid, p.id, null, { artwork_r2_key: art.key, artwork_sha256: art.sha256, artwork_mime: mime });
  if (p.artwork_r2_key && p.artwork_r2_key !== art.key) await deleteArtworkIfUnused(c.env, p.artwork_r2_key);
  return json({ playlist: await loadPlaylist(c.env.DB, uid, p.id) });
});

playlists.delete("/:id/artwork", async (c) => {
  const uid = c.get("user").id;
  const p = await getPlaylistRow(c.env.DB, uid, c.req.param("id"));
  if (p.artwork_r2_key) {
    await writePlaylist(c.env.DB, uid, p.id, null, { artwork_r2_key: null, artwork_sha256: null, artwork_mime: null });
    await deleteArtworkIfUnused(c.env, p.artwork_r2_key);
  }
  return json({ playlist: await loadPlaylist(c.env.DB, uid, p.id) });
});

playlists.get("/:id/export", async (c) => {
  const uid = c.get("user").id;
  const format = reqEnum(c.req.query("format") ?? "m3u8", "format", ["m3u8", "json"] as const);
  const pl = await loadPlaylist(c.env.DB, uid, c.req.param("id"));
  const files = await c.env.DB
    .prepare("SELECT t.id, t.original_filename FROM playlist_tracks pt JOIN tracks t ON t.id = pt.track_id WHERE pt.playlist_id = ?1")
    .bind(pl.id)
    .all<{ id: string; original_filename: string | null }>();
  const fileOf = new Map(files.results.map((f) => [f.id, f.original_filename]));
  const safe = pl.name.replace(/[^\w\- ().]+/g, "_").trim() || "playlist";
  let body: string;
  let type: string;
  if (format === "m3u8") {
    const lines = ["#EXTM3U", `#PLAYLIST:${pl.name.replace(/[\r\n]+/g, " ")}`];
    for (const t of pl.tracks) {
      const secs = t.duration_ms === null ? -1 : Math.round(t.duration_ms / 1000);
      lines.push(`#EXTINF:${secs},${t.artist} - ${t.title}`.replace(/[\r\n]+/g, " "));
      lines.push((fileOf.get(t.id) ?? `${t.artist} - ${t.title}.${t.format === "aac" ? "m4a" : t.format}`).replace(/[\r\n]+/g, " "));
    }
    body = lines.join("\n") + "\n";
    type = "audio/x-mpegurl; charset=utf-8";
  } else {
    body = JSON.stringify(
      {
        format: "lyra-playlist",
        version: 1,
        name: pl.name,
        description: pl.description,
        exported_at: nowIso(),
        tracks: pl.tracks.map((t) => ({
          title: t.title, artist: t.artist, album: t.album, duration_ms: t.duration_ms, sha256: t.sha256, filename: fileOf.get(t.id) ?? null,
        })),
      },
      null,
      2,
    );
    type = "application/json; charset=utf-8";
  }
  return new Response(body, {
    headers: {
      ...SECURITY_HEADERS,
      "Content-Type": type,
      "Content-Disposition": `attachment; filename="${safe}.${format}"`,
      "Cache-Control": "no-store",
    },
  });
});

// ---- import parsing -------------------------------------------------------------------------

const MAX_IMPORT_ENTRIES = 2 * MAX_PLAYLIST_TRACKS;
const MAX_LABEL = 300;

interface ImportEntry { label: string; artist?: string; title?: string; path?: string; sha256?: string }

function norm(s: string): string {
  return s.normalize("NFC").trim().toLowerCase().replace(/\s+/g, " ");
}

function parseM3u(content: string): { name?: string; description?: string; entries: ImportEntry[] } {
  const entries: ImportEntry[] = [];
  let name: string | undefined;
  let pending: { artist?: string; title?: string; raw?: string } | null = null;
  for (const raw of content.replace(/^ï»¿/, "").split(/\r?\n/)) {
    const line = raw.trim();
    if (!line) continue;
    if (line.startsWith("#PLAYLIST:")) {
      name = line.slice(10).trim();
      continue;
    }
    if (line.startsWith("#EXTINF:")) {
      const comma = line.indexOf(",");
      const info = comma >= 0 ? line.slice(comma + 1).trim() : "";
      const sep = info.indexOf(" - ");
      pending = sep > 0 ? { artist: info.slice(0, sep).trim(), title: info.slice(sep + 3).trim(), raw: info } : { title: info || undefined, raw: info };
      continue;
    }
    if (line.startsWith("#")) continue;
    entries.push({ label: pending?.raw || line, artist: pending?.artist, title: pending?.title, path: line });
    pending = null;
  }
  return { name, entries };
}

function parseJsonPlaylist(content: string): { name?: string; description?: string; entries: ImportEntry[] } {
  let data: unknown;
  try {
    data = JSON.parse(content);
  } catch {
    fail("content is not valid JSON");
  }
  const list = Array.isArray(data) ? data : isObject(data) && Array.isArray(data.tracks) ? data.tracks : null;
  if (!list) fail("JSON playlist must be an array or an object with a tracks array");
  const meta = isObject(data) ? data : {};
  const entries: ImportEntry[] = list.map((x: unknown) => {
    if (typeof x === "string") return { label: x, path: x };
    if (!isObject(x)) return { label: String(x) };
    const s = (k: string) => (typeof x[k] === "string" ? (x[k] as string) : undefined);
    const artist = s("artist");
    const title = s("title");
    const path = s("filename") ?? s("path") ?? s("file");
    return { label: artist && title ? `${artist} - ${title}` : title ?? path ?? s("sha256") ?? "unknown", artist, title, path, sha256: s("sha256") };
  });
  return {
    name: typeof meta.name === "string" ? meta.name : undefined,
    description: typeof meta.description === "string" ? meta.description : undefined,
    entries,
  };
}
