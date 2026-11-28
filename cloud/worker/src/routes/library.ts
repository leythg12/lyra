import type { AlbumSummary, ArtistSummary, DuplicateGroup, LibraryStats } from "@lyra/api-types";
import { Hono } from "hono";
import type { AppEnv } from "../env";
import { json } from "../lib/http";
import type { TrackRow } from "../lib/rows";
import { ONLINE_WINDOW_MS, trackOut } from "../lib/serialize";

export const library = new Hono<AppEnv>();

library.get("/stats", async (c) => {
  const uid = c.get("user").id;
  const db = c.env.DB;
  const onlineSince = new Date(Date.now() - ONLINE_WINDOW_MS).toISOString();
  const [t, p, d, f, v] = await db.batch<Record<string, number | string>>([
    db.prepare("SELECT COUNT(*) AS n, COALESCE(SUM(size_bytes), 0) AS bytes FROM tracks WHERE user_id = ?1").bind(uid),
    db.prepare("SELECT COUNT(*) AS n FROM playlists WHERE user_id = ?1").bind(uid),
    db.prepare("SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN last_seen_at > ?2 THEN 1 ELSE 0 END), 0) AS online FROM devices WHERE user_id = ?1").bind(uid, onlineSince),
    db.prepare("SELECT format, COUNT(*) AS n, COALESCE(SUM(size_bytes), 0) AS bytes FROM tracks WHERE user_id = ?1 GROUP BY format").bind(uid),
    db.prepare("SELECT COALESCE(SUM(size_bytes), 0) AS bytes FROM videos WHERE user_id = ?1").bind(uid),
  ]);
  const formats: LibraryStats["formats"] = {};
  const formatBytes: LibraryStats["format_bytes"] = {};
  for (const r of f.results) {
    const k = r.format as keyof LibraryStats["formats"];
    formats[k] = r.n as number;
    formatBytes[k] = r.bytes as number;
  }
  const stats: LibraryStats = {
    track_count: t.results[0].n as number,
    total_bytes: t.results[0].bytes as number,
    playlist_count: p.results[0].n as number,
    device_count: d.results[0].n as number,
    online_device_count: d.results[0].online as number,
    formats,
    format_bytes: formatBytes,
    storage_bytes: (t.results[0].bytes as number) + (v.results[0].bytes as number),
  };
  return json(stats);
});

library.get("/artists", async (c) => {
  const r = await c.env.DB
    .prepare(
      `SELECT COALESCE(album_artist, artist) AS artist, COUNT(*) AS track_count, COUNT(DISTINCT lower(album)) AS album_count
       FROM tracks WHERE user_id = ?1 GROUP BY COALESCE(album_artist, artist) COLLATE NOCASE
       ORDER BY lower(COALESCE(album_artist, artist))`,
    )
    .bind(c.get("user").id)
    .all<ArtistSummary>();
  return json({ items: r.results });
});

library.get("/albums", async (c) => {
  const uid = c.get("user").id;
  const artist = c.req.query("artist");
  const params: unknown[] = [uid];
  let filter = "";
  if (artist) {
    params.push(artist);
    filter = " AND (COALESCE(album_artist, artist) = ?2 COLLATE NOCASE OR artist = ?2 COLLATE NOCASE)";
  }
  const r = await c.env.DB
    .prepare(
      `SELECT album, COALESCE(album_artist, artist) AS artist, COUNT(*) AS track_count,
              COALESCE(SUM(duration_ms), 0) AS duration_ms, MAX(year) AS year,
              MAX(CASE WHEN artwork_sha256 IS NOT NULL THEN id || ':' || artwork_sha256 END) AS art
       FROM tracks WHERE user_id = ?1${filter}
       GROUP BY lower(album), lower(COALESCE(album_artist, artist))
       ORDER BY lower(COALESCE(album_artist, artist)), lower(album)`,
    )
    .bind(...params)
    .all<Omit<AlbumSummary, "artwork_url"> & { art: string | null }>();
  const items: AlbumSummary[] = r.results.map(({ art, ...a }) => {
    let artwork_url: string | null = null;
    if (art) {
      const [id, sha] = art.split(":");
      artwork_url = `/api/v1/tracks/${id}/artwork?v=${sha.slice(0, 12)}`;
    }
    return { ...a, artwork_url };
  });
  return json({ items });
});

library.get("/duplicates", async (c) => {
  const uid = c.get("user").id;
  const db = c.env.DB;
  const groups: DuplicateGroup[] = [];
  // same_hash: cannot occur within one user today (UNIQUE(user_id, sha256)) but kept for robustness.
  const hashRows = await db
    .prepare(`SELECT * FROM tracks WHERE user_id = ?1 AND sha256 IN (SELECT sha256 FROM tracks WHERE user_id = ?1 GROUP BY sha256 HAVING COUNT(*) > 1) ORDER BY sha256, created_at`)
    .bind(uid)
    .all<TrackRow>();
  const byHash = new Map<string, TrackRow[]>();
  for (const t of hashRows.results) byHash.set(t.sha256, [...(byHash.get(t.sha256) ?? []), t]);
  for (const g of byHash.values()) groups.push({ reason: "same_hash", tracks: g.map((t) => trackOut(t)) });

  // same_metadata: same lower(title)+lower(artist) and |Δduration| ≤ 2000 ms (null durations match each other).
  const rows = await db
    .prepare(
      `SELECT DISTINCT a.* FROM tracks a JOIN tracks b
         ON b.user_id = a.user_id AND b.id != a.id AND lower(b.title) = lower(a.title) AND lower(b.artist) = lower(a.artist)
        AND ((a.duration_ms IS NULL AND b.duration_ms IS NULL) OR abs(COALESCE(a.duration_ms, -1000000) - COALESCE(b.duration_ms, -1000000)) <= 2000)
       WHERE a.user_id = ?1
       ORDER BY lower(a.artist), lower(a.title), COALESCE(a.duration_ms, -1), a.created_at`,
    )
    .bind(uid)
    .all<TrackRow>();
  // Cluster consecutive rows of the same title/artist whose durations chain within 2 s.
  let current: TrackRow[] = [];
  const flush = () => {
    if (current.length > 1) groups.push({ reason: "same_metadata", tracks: current.map((t) => trackOut(t)) });
    current = [];
  };
  for (const t of rows.results) {
    const prev = current[current.length - 1];
    const sameKey = prev && prev.title.toLowerCase() === t.title.toLowerCase() && prev.artist.toLowerCase() === t.artist.toLowerCase();
    const closeDur =
      prev && ((prev.duration_ms === null && t.duration_ms === null) ||
        (prev.duration_ms !== null && t.duration_ms !== null && Math.abs(prev.duration_ms - t.duration_ms) <= 2000));
    if (!sameKey || !closeDur) flush();
    current.push(t);
  }
  flush();
  return json({ groups });
});

library.get("/recent", async (c) => {
  const uid = c.get("user").id;
  const db = c.env.DB;
  const [up, pl] = await db.batch<Record<string, unknown>>([
    db.prepare("SELECT * FROM tracks WHERE user_id = ?1 ORDER BY created_at DESC, id DESC LIMIT 10").bind(uid),
    db
      .prepare(
        `SELECT t.*, h.played_at AS h_played_at, h.device_id AS h_device_id FROM play_history h
         JOIN tracks t ON t.id = h.track_id AND t.user_id = h.user_id
         WHERE h.user_id = ?1 ORDER BY h.played_at DESC, h.id DESC LIMIT 10`,
      )
      .bind(uid),
  ]);
  return json({
    uploaded: (up.results as unknown as TrackRow[]).map((t) => trackOut(t)),
    played: pl.results.map((r) => ({
      track: trackOut(r as unknown as TrackRow),
      played_at: r.h_played_at as string,
      device_id: (r.h_device_id as string | null) ?? null,
    })),
  });
});
