import { UPLOAD_PART_SIZE, type PartUrl, type UploadPartRecord } from "@lyra/api-types";
import { AwsClient } from "aws4fetch";
import { presignedMode, type Env } from "../env";
import { b64url, hmacSha256, newId, randomToken, timingSafeEqual } from "./crypto";
import { ApiError } from "./http";
import type { UploadRow } from "./rows";
import { DAY, isoIn, nowIso } from "./time";
import { fail } from "./validate";

export const PART_URL_TTL_S = 15 * 60;
export const UPLOAD_TTL_MS = 7 * DAY;

// ---- shared multipart machinery (music uploads and, since v0.4, video uploads) -----------------

export async function getUploadOf(db: D1Database, userId: string, id: string, kind: UploadRow["kind"]): Promise<UploadRow> {
  const u = await db.prepare("SELECT * FROM uploads WHERE id = ?1 AND user_id = ?2 AND kind = ?3").bind(id, userId, kind).first<UploadRow>();
  if (!u) throw new ApiError("not_found", "Upload not found");
  return u;
}

export async function uploadParts(db: D1Database, id: string): Promise<UploadPartRecord[]> {
  const r = await db.prepare("SELECT part_number, etag, size_bytes FROM upload_parts WHERE upload_id = ?1 ORDER BY part_number").bind(id).all<UploadPartRecord>();
  return r.results;
}

export function assertPending(u: UploadRow): void {
  if (u.status !== "pending") throw new ApiError("conflict", `Upload is ${u.status}`);
  if (Date.parse(u.expires_at) <= Date.now()) throw new ApiError("conflict", "Upload has expired");
}

export function partNumberParam(raw: string, u: UploadRow): number {
  if (!/^\d{1,5}$/.test(raw)) throw new ApiError("bad_request", "Invalid part number");
  const n = Number(raw);
  if (n < 1 || n > u.part_count) fail(`part_number must be 1..${u.part_count}`);
  return n;
}

export function recordPart(db: D1Database, uploadId: string, n: number, etag: string, size: number): Promise<D1Result> {
  return db
    .prepare(
      `INSERT INTO upload_parts (upload_id, part_number, etag, size_bytes) VALUES (?1, ?2, ?3, ?4)
       ON CONFLICT (upload_id, part_number) DO UPDATE SET etag = excluded.etag, size_bytes = excluded.size_bytes`,
    )
    .bind(uploadId, n, etag, size)
    .run();
}

/** Start an R2 multipart upload and persist its row (mode: presigned when R2 S3 creds are set). */
export async function createUploadRow(
  env: Env,
  o: { userId: string; kind: UploadRow["kind"]; filename: string; size: number; mime: string; sha256: string; format: string; metadata: string; key: string },
): Promise<UploadRow> {
  const mpu = await env.MUSIC.createMultipartUpload(o.key, { httpMetadata: { contentType: o.mime }, customMetadata: { sha256: o.sha256 } });
  const now = nowIso();
  const row: UploadRow = {
    id: newId("upl"),
    user_id: o.userId,
    filename: o.filename,
    size_bytes: o.size,
    mime: o.mime,
    sha256: o.sha256,
    format: o.format,
    metadata: o.metadata,
    r2_key: o.key,
    r2_upload_id: mpu.uploadId,
    part_size: UPLOAD_PART_SIZE,
    part_count: Math.max(1, Math.ceil(o.size / UPLOAD_PART_SIZE)),
    status: "pending",
    mode: presignedMode(env) ? "presigned" : "binding",
    track_id: null,
    created_at: now,
    expires_at: isoIn(UPLOAD_TTL_MS),
    kind: o.kind,
    video_id: null,
  };
  await env.DB
    .prepare(
      `INSERT INTO uploads (id, user_id, filename, size_bytes, mime, sha256, format, metadata, r2_key, r2_upload_id,
        part_size, part_count, status, mode, track_id, created_at, expires_at, kind)
       VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, NULL, ?15, ?16, ?17)`,
    )
    .bind(row.id, row.user_id, row.filename, row.size_bytes, row.mime, row.sha256, row.format, row.metadata, row.r2_key,
      row.r2_upload_id, row.part_size, row.part_count, row.status, row.mode, row.created_at, row.expires_at, row.kind)
    .run();
  return row;
}

/** All parts present? Returns the part list for R2 `complete`, or throws 422 listing missing parts. */
export async function requireAllParts(db: D1Database, u: UploadRow): Promise<UploadPartRecord[]> {
  const parts = await uploadParts(db, u.id);
  const have = new Set(parts.map((p) => p.part_number));
  const missing: number[] = [];
  for (let n = 1; n <= u.part_count; n++) if (!have.has(n)) missing.push(n);
  if (missing.length) fail(`Missing parts: ${missing.slice(0, 20).join(", ")}${missing.length > 20 ? "…" : ""}`);
  return parts;
}

export async function completeMultipart(env: Env, u: UploadRow, parts: UploadPartRecord[]): Promise<void> {
  const mpu = env.MUSIC.resumeMultipartUpload(u.r2_key, u.r2_upload_id);
  try {
    await mpu.complete(parts.map((p) => ({ partNumber: p.part_number, etag: p.etag })));
  } catch (e) {
    throw new ApiError("conflict", `Storage rejected the multipart upload: ${String((e as Error).message ?? e).slice(0, 200)}`);
  }
}

/** Mark an upload aborted after a failed validation, deleting the assembled object. */
export async function rejectCompletedUpload(env: Env, u: UploadRow, code: "unsupported_media_type" | "validation_failed", msg: string): Promise<never> {
  await env.MUSIC.delete(u.r2_key);
  await env.DB.batch([
    env.DB.prepare("UPDATE uploads SET status = 'aborted' WHERE id = ?1").bind(u.id),
    env.DB.prepare("DELETE FROM upload_parts WHERE upload_id = ?1").bind(u.id),
  ]);
  throw new ApiError(code, msg);
}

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

/** Expected byte length of part `n` (1-based). Every part but the last is exactly part_size. */
export function expectedPartSize(u: Pick<UploadRow, "size_bytes" | "part_size" | "part_count">, n: number): number {
  return n < u.part_count ? u.part_size : u.size_bytes - (u.part_count - 1) * u.part_size;
}

/** HMAC key for binding-mode part tokens: UPLOAD_TOKEN_SECRET or a random key persisted in D1. */
async function tokenKey(env: Env): Promise<string> {
  if (env.UPLOAD_TOKEN_SECRET) return env.UPLOAD_TOKEN_SECRET;
  const row = await env.DB.prepare("SELECT value FROM server_keys WHERE name = 'upload_token'").first<{ value: string }>();
  if (row) return row.value;
  await env.DB
    .prepare("INSERT OR IGNORE INTO server_keys (name, value, created_at) VALUES ('upload_token', ?1, ?2)")
    .bind(randomToken(32), nowIso())
    .run();
  const again = await env.DB.prepare("SELECT value FROM server_keys WHERE name = 'upload_token'").first<{ value: string }>();
  return again!.value;
}

export async function signPartToken(env: Env, uploadId: string, part: number, expSec: number): Promise<string> {
  const mac = await hmacSha256(await tokenKey(env), `lyra-part:${uploadId}:${part}:${expSec}`);
  return `${expSec}.${b64url(mac)}`;
}

export async function verifyPartToken(env: Env, uploadId: string, part: number, token: string | undefined): Promise<boolean> {
  if (!token) return false;
  const m = /^(\d{1,12})\.([A-Za-z0-9_-]{43})$/.exec(token);
  if (!m) return false;
  const exp = Number(m[1]);
  if (exp * 1000 < Date.now()) return false;
  const expected = await signPartToken(env, uploadId, part, exp);
  return timingSafeEqual(expected, token);
}

function encodeKey(key: string): string {
  return key.split("/").map(encodeURIComponent).join("/");
}

/** Build part upload URLs (presigned R2 S3 URLs or Worker binding-mode URLs). */
export async function buildPartUrls(env: Env, u: UploadRow, partNumbers: number[], origin: string): Promise<PartUrl[]> {
  const expSec = Math.floor(Date.now() / 1000) + PART_URL_TTL_S;
  const expires_at = new Date(expSec * 1000).toISOString();
  const out: PartUrl[] = [];
  if (u.mode === "presigned") {
    const client = new AwsClient({
      accessKeyId: env.R2_ACCESS_KEY_ID!,
      secretAccessKey: env.R2_SECRET_ACCESS_KEY!,
      service: "s3",
      region: "auto",
    });
    const bucket = env.R2_BUCKET_NAME || "lyra-music";
    for (const n of partNumbers) {
      const url = new URL(`https://${env.R2_ACCOUNT_ID}.r2.cloudflarestorage.com/${encodeURIComponent(bucket)}/${encodeKey(u.r2_key)}`);
      url.searchParams.set("partNumber", String(n));
      url.searchParams.set("uploadId", u.r2_upload_id);
      url.searchParams.set("X-Amz-Expires", String(PART_URL_TTL_S));
      const signed = await client.sign(new Request(url, { method: "PUT" }), { aws: { signQuery: true } });
      out.push({ part_number: n, url: signed.url, method: "PUT", headers: {}, expires_at });
    }
    return out;
  }
  for (const n of partNumbers) {
    const token = await signPartToken(env, u.id, n, expSec);
    out.push({
      part_number: n,
      url: `${origin}/api/v1/uploads/${u.id}/parts/${n}/data?token=${encodeURIComponent(token)}`,
      method: "PUT",
      headers: {},
      expires_at,
    });
  }
  return out;
}
