import type { PartUrl } from "@lyra/api-types";
import { AwsClient } from "aws4fetch";
import type { Env } from "../env";
import { b64url, hmacSha256, randomToken, timingSafeEqual } from "./crypto";
import type { UploadRow } from "./rows";
import { nowIso } from "./time";

export const PART_URL_TTL_S = 15 * 60;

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
