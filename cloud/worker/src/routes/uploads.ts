import { ALLOWED_EXTENSIONS, UPLOAD_PART_SIZE, type TrackMetadata, type UploadPartRecord } from "@lyra/api-types";
import { Hono } from "hono";
import { maxUploadBytes, presignedMode, type AppEnv, type Env } from "../env";
import { newId } from "../lib/crypto";
import { ApiError, json, noContent, readJson } from "../lib/http";
import { changeStmt, refreshSmartPlaylists } from "../lib/library";
import type { TrackRow, UploadRow } from "../lib/rows";
import { trackOut, uploadOut } from "../lib/serialize";
import { FORMAT_MIME, sniffAudio } from "../lib/sniff";
import { DAY, isoIn, nowIso } from "../lib/time";
import { buildPartUrls, expectedPartSize, verifyPartToken } from "../lib/uploads";
import { fail, isObject, nullableInt, nullableString, reqInt, reqString, SHA256_RE } from "../lib/validate";

export const uploads = new Hono<AppEnv>();
/** Binding-mode part data route: authenticated by the HMAC token in the URL, not by the cookie. */
export const uploadData = new Hono<AppEnv>();

export const UPLOAD_TTL_MS = 7 * DAY;
const SNIFF_BYTES = 64 * 1024;

function extOf(filename: string): string {
  const i = filename.lastIndexOf(".");
  return i < 0 ? "" : filename.slice(i + 1).toLowerCase();
}

function validateMetadata(v: unknown, filename: string): TrackMetadata {
  if (!isObject(v)) fail("metadata must be an object");
  const base = filename.replace(/\.[^.]+$/, "").trim() || "Untitled";
  const title = v.title === undefined || v.title === null || (typeof v.title === "string" && v.title.trim() === "") ? base.slice(0, 300) : reqString(v.title, "metadata.title", { max: 300 });
  const artist = v.artist === undefined || v.artist === null ? "" : reqString(v.artist, "metadata.artist", { max: 300 });
  const album = v.album === undefined || v.album === null ? "" : reqString(v.album, "metadata.album", { max: 300 });
  return {
    title,
    artist: artist || "Unknown Artist",
    album: album || "Unknown Album",
    album_artist: nullableString(v.album_artist, "metadata.album_artist", 300) ?? null,
    track_number: nullableInt(v.track_number, "metadata.track_number", { min: 0, max: 9999 }) ?? null,
    disc_number: nullableInt(v.disc_number, "metadata.disc_number", { min: 0, max: 999 }) ?? null,
    year: nullableInt(v.year, "metadata.year", { min: 0, max: 9999 }) ?? null,
    genre: nullableString(v.genre, "metadata.genre", 100) ?? null,
    duration_ms: nullableInt(v.duration_ms, "metadata.duration_ms", { min: 0, max: 100 * 3600 * 1000 }) ?? null,
  };
}

async function getUpload(db: D1Database, userId: string, id: string): Promise<UploadRow> {
  const u = await db.prepare("SELECT * FROM uploads WHERE id = ?1 AND user_id = ?2").bind(id, userId).first<UploadRow>();
  if (!u) throw new ApiError("not_found", "Upload not found");
  return u;
}

async function uploadParts(db: D1Database, id: string): Promise<UploadPartRecord[]> {
  const r = await db.prepare("SELECT part_number, etag, size_bytes FROM upload_parts WHERE upload_id = ?1 ORDER BY part_number").bind(id).all<UploadPartRecord>();
  return r.results;
}

function assertPending(u: UploadRow): void {
  if (u.status !== "pending") throw new ApiError("conflict", `Upload is ${u.status}`);
  if (Date.parse(u.expires_at) <= Date.now()) throw new ApiError("conflict", "Upload has expired");
}

function partNumberParam(raw: string, u: UploadRow): number {
  if (!/^\d{1,5}$/.test(raw)) throw new ApiError("bad_request", "Invalid part number");
  const n = Number(raw);
  if (n < 1 || n > u.part_count) fail(`part_number must be 1..${u.part_count}`);
  return n;
}

uploads.post("/", async (c) => {
  const user = c.get("user");
  const env = c.env;
  const body = await readJson(c);
  const filename = reqString(body.filename, "filename", { min: 1, max: 255 }).replace(/[\\/]/g, "_");
  const format = ALLOWED_EXTENSIONS[extOf(filename)];
  if (!format) throw new ApiError("unsupported_media_type", "Unsupported file type (allowed: .mp3 .flac .wav .m4a .aac .ogg .oga .opus)");
  const size = reqInt(body.size_bytes, "size_bytes", { min: 1 });
  const max = maxUploadBytes(env);
  if (size > max) throw new ApiError("payload_too_large", `File exceeds the maximum upload size of ${max} bytes`);
  if (body.mime !== undefined) reqString(body.mime, "mime", { max: 100 });
  const sha = reqString(body.sha256, "sha256").toLowerCase();
  if (!SHA256_RE.test(sha)) fail("sha256 must be 64 hex characters");
  const metadata = validateMetadata(body.metadata ?? {}, filename);

  const existing = await env.DB.prepare("SELECT * FROM tracks WHERE user_id = ?1 AND sha256 = ?2").bind(user.id, sha).first<TrackRow>();
  if (existing && existing.status === "ready") return json({ duplicate: true, track: trackOut(existing) }, 200);

  const pending = await env.DB
    .prepare("SELECT * FROM uploads WHERE user_id = ?1 AND sha256 = ?2 AND status = 'pending' AND expires_at > ?3 AND size_bytes = ?4 ORDER BY created_at DESC LIMIT 1")
    .bind(user.id, sha, nowIso(), size)
    .first<UploadRow>();
  if (pending) return json({ duplicate: false, upload: uploadOut(pending, await uploadParts(env.DB, pending.id)) }, 200);

  const ext = extOf(filename);
  const key = `u/${user.id}/t/${sha}.${ext}`;
  const mime = FORMAT_MIME[ext] ?? "application/octet-stream";
  const mpu = await env.MUSIC.createMultipartUpload(key, { httpMetadata: { contentType: mime }, customMetadata: { sha256: sha } });
  const now = nowIso();
  const row: UploadRow = {
    id: newId("upl"),
    user_id: user.id,
    filename,
    size_bytes: size,
    mime,
    sha256: sha,
    format,
    metadata: JSON.stringify(metadata),
    r2_key: key,
    r2_upload_id: mpu.uploadId,
    part_size: UPLOAD_PART_SIZE,
    part_count: Math.max(1, Math.ceil(size / UPLOAD_PART_SIZE)),
    status: "pending",
    mode: presignedMode(env) ? "presigned" : "binding",
    track_id: null,
    created_at: now,
    expires_at: isoIn(UPLOAD_TTL_MS),
  };
  await env.DB
    .prepare(
      `INSERT INTO uploads (id, user_id, filename, size_bytes, mime, sha256, format, metadata, r2_key, r2_upload_id,
        part_size, part_count, status, mode, track_id, created_at, expires_at)
       VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, NULL, ?15, ?16)`,
    )
    .bind(row.id, row.user_id, row.filename, row.size_bytes, row.mime, row.sha256, row.format, row.metadata, row.r2_key,
      row.r2_upload_id, row.part_size, row.part_count, row.status, row.mode, row.created_at, row.expires_at)
    .run();
  return json({ duplicate: false, upload: uploadOut(row, []) }, 201);
});

uploads.get("/:id", async (c) => {
  const u = await getUpload(c.env.DB, c.get("user").id, c.req.param("id"));
  return json({ upload: uploadOut(u, await uploadParts(c.env.DB, u.id)) });
});

uploads.post("/:id/parts", async (c) => {
  const u = await getUpload(c.env.DB, c.get("user").id, c.req.param("id"));
  assertPending(u);
  const body = await readJson(c);
  if (!Array.isArray(body.part_numbers) || body.part_numbers.length === 0) fail("part_numbers must be a non-empty array");
  if (body.part_numbers.length > 100) fail("part_numbers must have at most 100 entries");
  const nums = [...new Set(body.part_numbers.map((n: unknown) => reqInt(n, "part_numbers[]", { min: 1, max: u.part_count })))] as number[];
  const origin = new URL(c.req.url).origin;
  return json({ parts: await buildPartUrls(c.env, u, nums, origin) });
});

uploads.post("/:id/parts/:n", async (c) => {
  const u = await getUpload(c.env.DB, c.get("user").id, c.req.param("id"));
  assertPending(u);
  const n = partNumberParam(c.req.param("n"), u);
  const body = await readJson(c);
  const etag = reqString(body.etag, "etag", { min: 1, max: 200 }).replace(/^W\//, "").replace(/^"|"$/g, "");
  if (!etag) fail("etag must not be empty");
  const size = reqInt(body.size_bytes, "size_bytes", { min: 1 });
  if (size !== expectedPartSize(u, n)) fail(`size_bytes for part ${n} must be ${expectedPartSize(u, n)}`);
  await recordPart(c.env.DB, u.id, n, etag, size);
  return noContent();
});

function recordPart(db: D1Database, uploadId: string, n: number, etag: string, size: number): Promise<D1Result> {
  return db
    .prepare(
      `INSERT INTO upload_parts (upload_id, part_number, etag, size_bytes) VALUES (?1, ?2, ?3, ?4)
       ON CONFLICT (upload_id, part_number) DO UPDATE SET etag = excluded.etag, size_bytes = excluded.size_bytes`,
    )
    .bind(uploadId, n, etag, size)
    .run();
}

uploads.post("/:id/complete", async (c) => {
  const user = c.get("user");
  const env = c.env;
  const u = await getUpload(env.DB, user.id, c.req.param("id"));
  if (u.status === "completed" && u.track_id) {
    const t = await env.DB.prepare("SELECT * FROM tracks WHERE id = ?1 AND user_id = ?2").bind(u.track_id, user.id).first<TrackRow>();
    if (t) return json({ track: trackOut(t) });
  }
  assertPending(u);
  const parts = await uploadParts(env.DB, u.id);
  const have = new Set(parts.map((p) => p.part_number));
  const missing: number[] = [];
  for (let n = 1; n <= u.part_count; n++) if (!have.has(n)) missing.push(n);
  if (missing.length) fail(`Missing parts: ${missing.slice(0, 20).join(", ")}${missing.length > 20 ? "…" : ""}`);

  const mpu = env.MUSIC.resumeMultipartUpload(u.r2_key, u.r2_upload_id);
  try {
    await mpu.complete(parts.map((p) => ({ partNumber: p.part_number, etag: p.etag })));
  } catch (e) {
    throw new ApiError("conflict", `Storage rejected the multipart upload: ${String((e as Error).message ?? e).slice(0, 200)}`);
  }

  // Validate size and magic bytes using a ranged read of the first 64 KiB (never the whole file).
  const head = await env.MUSIC.get(u.r2_key, { range: { offset: 0, length: SNIFF_BYTES } });
  const headBytes = head ? new Uint8Array(await head.arrayBuffer()) : new Uint8Array();
  const sniffed = sniffAudio(headBytes);
  const now = nowIso();
  const reject = async (code: "unsupported_media_type" | "validation_failed", msg: string): Promise<never> => {
    await env.MUSIC.delete(u.r2_key);
    await env.DB.batch([
      env.DB.prepare("UPDATE uploads SET status = 'aborted' WHERE id = ?1").bind(u.id),
      env.DB.prepare("DELETE FROM upload_parts WHERE upload_id = ?1").bind(u.id),
    ]);
    throw new ApiError(code, msg);
  };
  if (!head || head.size !== u.size_bytes) await reject("validation_failed", `Uploaded size ${head?.size ?? 0} does not match declared size ${u.size_bytes}`);
  if (sniffed !== u.format) await reject("unsupported_media_type", `File content is ${sniffed ?? "not a supported audio format"}, expected ${u.format}`);

  const meta = JSON.parse(u.metadata) as TrackMetadata;
  const existing = await env.DB.prepare("SELECT * FROM tracks WHERE user_id = ?1 AND sha256 = ?2").bind(user.id, u.sha256).first<TrackRow>();
  let trackId: string;
  const finish = (id: string) => [
    env.DB.prepare("UPDATE uploads SET status = 'completed', track_id = ?2 WHERE id = ?1").bind(u.id, id),
    env.DB.prepare("DELETE FROM upload_parts WHERE upload_id = ?1").bind(u.id),
    changeStmt(env.DB, user.id, "track", id, "upsert", now),
  ];
  if (existing) {
    // Re-upload of a track flagged corrupt by a device (or a concurrent duplicate): repair in place.
    trackId = existing.id;
    await env.DB.batch([
      env.DB
        .prepare("UPDATE tracks SET status = 'ready', r2_key = ?2, size_bytes = ?3, format = ?4, mime = ?5, updated_at = ?6 WHERE id = ?1")
        .bind(existing.id, u.r2_key, u.size_bytes, u.format, u.mime, now),
      ...finish(existing.id),
    ]);
  } else {
    trackId = newId("trk");
    try {
      await env.DB.batch([
        env.DB
          .prepare(
            `INSERT INTO tracks (id, user_id, title, artist, album, album_artist, track_number, disc_number, year, genre, duration_ms,
               format, mime, size_bytes, sha256, r2_key, original_filename, status, created_at, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17, 'ready', ?18, ?18)`,
          )
          .bind(trackId, user.id, meta.title, meta.artist, meta.album, meta.album_artist, meta.track_number, meta.disc_number,
            meta.year, meta.genre, meta.duration_ms, u.format, u.mime, u.size_bytes, u.sha256, u.r2_key, u.filename, now),
        ...finish(trackId),
      ]);
    } catch (e) {
      if (!String(e).includes("UNIQUE")) throw e;
      // Lost a race against another upload of the same file: point at the winner.
      const winner = await env.DB.prepare("SELECT * FROM tracks WHERE user_id = ?1 AND sha256 = ?2").bind(user.id, u.sha256).first<TrackRow>();
      if (!winner) throw e;
      trackId = winner.id;
      await env.DB.batch(finish(trackId).slice(0, 2));
    }
  }
  await refreshSmartPlaylists(env.DB, user.id, now);
  const t = await env.DB.prepare("SELECT * FROM tracks WHERE id = ?1").bind(trackId).first<TrackRow>();
  return json({ track: trackOut(t!) });
});

uploads.delete("/:id", async (c) => {
  const u = await getUpload(c.env.DB, c.get("user").id, c.req.param("id"));
  if (u.status === "pending") await abortUpload(c.env, u);
  return noContent();
});

export async function abortUpload(env: Env, u: UploadRow): Promise<void> {
  try {
    await env.MUSIC.resumeMultipartUpload(u.r2_key, u.r2_upload_id).abort();
  } catch {
    /* already gone */
  }
  await env.DB.batch([
    env.DB.prepare("UPDATE uploads SET status = 'aborted' WHERE id = ?1 AND status = 'pending'").bind(u.id),
    env.DB.prepare("DELETE FROM upload_parts WHERE upload_id = ?1").bind(u.id),
  ]);
}

// PUT /api/v1/uploads/:id/parts/:n/data?token=…  (binding mode only)
uploadData.put("/:id/parts/:n/data", async (c) => {
  const env = c.env;
  const id = c.req.param("id");
  const rawN = c.req.param("n");
  if (!/^\d{1,5}$/.test(rawN)) throw new ApiError("bad_request", "Invalid part number");
  const n = Number(rawN);
  if (!(await verifyPartToken(env, id, n, c.req.query("token")))) throw new ApiError("forbidden", "Invalid or expired part token");
  const u = await env.DB.prepare("SELECT * FROM uploads WHERE id = ?1").bind(id).first<UploadRow>();
  if (!u) throw new ApiError("not_found", "Upload not found");
  if (u.mode !== "binding") throw new ApiError("conflict", "Upload uses presigned URLs");
  assertPending(u);
  if (n < 1 || n > u.part_count) fail(`part_number must be 1..${u.part_count}`);
  const expected = expectedPartSize(u, n);
  // The runtime guarantees the body length equals Content-Length, so checking the header enforces
  // the exact part size while the body is streamed straight into R2 (never buffered).
  const declared = c.req.header("content-length");
  if (declared === undefined || !/^\d+$/.test(declared)) throw new ApiError("bad_request", "Content-Length header is required");
  if (Number(declared) !== expected) {
    throw new ApiError(Number(declared) > expected ? "payload_too_large" : "validation_failed", `Part ${n} must be exactly ${expected} bytes`);
  }
  const body = c.req.raw.body;
  if (!body) fail("Missing part body");
  const mpu = env.MUSIC.resumeMultipartUpload(u.r2_key, u.r2_upload_id);
  let part: R2UploadedPart;
  try {
    part = await mpu.uploadPart(n, body);
  } catch (e) {
    throw new ApiError("bad_request", `Part upload failed: ${String((e as Error).message ?? e).slice(0, 200)}`);
  }
  // Recorded server-side too, so resume works even if the browser never reports the etag.
  await recordPart(env.DB, u.id, n, part.etag, expected);
  return json({ etag: part.etag });
});
