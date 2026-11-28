import { Hono } from "hono";
import type { AppEnv } from "../env";
import { sha256Hex, timingSafeEqual, toHex } from "../lib/crypto";
import { ApiError, clientIp, json, readJson } from "../lib/http";
import { LIMITS, rateLimit } from "../lib/ratelimit";
import type { ReleaseRow } from "../lib/rows";
import { compare, parseStrict } from "../lib/semver";
import { adminReleaseOut } from "../lib/serialize";
import { nowIso } from "../lib/time";
import { fail, reqBool, reqEnum, reqString, SHA256_RE } from "../lib/validate";

/**
 * Release admin API (v0.4, used by deployment/release.sh). Authenticated by
 * `Authorization: Bearer <RELEASE_ADMIN_TOKEN>`; when that Worker secret is unset every route
 * answers exactly like an unknown API path (404), so the API is invisible.
 */
export const admin = new Hono<AppEnv>();

/** Workers request bodies are capped at 100 MB (free/pro); keep a margin. */
export const MAX_BUNDLE_BYTES = 90 * 1024 * 1024;
const CHANGELOG_MAX = 20_000;

export function releaseKey(version: string): string {
  return `releases/${version}/lyra-${version}.tar.gz`;
}

admin.use("*", async (c, next) => {
  const secret = c.env.RELEASE_ADMIN_TOKEN;
  if (!secret) throw new ApiError("not_found", "No such API endpoint");
  await rateLimit(c.env.DB, `admin:${clientIp(c.req.raw)}`, LIMITS.admin);
  const m = /^Bearer\s+(\S{1,512})$/i.exec((c.req.header("authorization") ?? "").trim());
  // Compare fixed-length digests in constant time (no length leak either).
  const ok = m !== null && timingSafeEqual(await sha256Hex(m[1]), await sha256Hex(secret));
  if (!ok) throw new ApiError("unauthorized", "Invalid admin token");
  await next();
});

function versionParam(raw: string): string {
  if (!parseStrict(raw)) throw new ApiError("bad_request", "version must be MAJOR.MINOR.PATCH");
  return raw;
}

async function getRelease(db: D1Database, version: string): Promise<ReleaseRow | null> {
  return db.prepare("SELECT * FROM releases WHERE version = ?1").bind(version).first<ReleaseRow>();
}

admin.get("/releases", async (c) => {
  const r = await c.env.DB.prepare("SELECT * FROM releases").all<ReleaseRow>();
  const items = r.results.sort((a, b) => compare(parseStrict(b.version)!, parseStrict(a.version)!)).map(adminReleaseOut);
  return json({ items });
});

// PUT /api/v1/admin/releases/:version/bundle  (raw bundle body, streamed to R2 while hashing)
admin.put("/releases/:version/bundle", async (c) => {
  const env = c.env;
  const version = versionParam(c.req.param("version"));
  const declared = c.req.header("content-length");
  if (declared === undefined || !/^\d{1,12}$/.test(declared)) throw new ApiError("bad_request", "Content-Length header is required");
  const len = Number(declared);
  if (len === 0) fail("Empty bundle");
  if (len > MAX_BUNDLE_BYTES) throw new ApiError("payload_too_large", `Bundle exceeds ${MAX_BUNDLE_BYTES} bytes`);
  const existing = await getRelease(env.DB, version);
  if (existing?.published) throw new ApiError("conflict", `Release ${version} is published; unpublish it before replacing the bundle`);
  const body = c.req.raw.body;
  if (!body) fail("Missing bundle body");

  // Hash while streaming: every chunk goes to the digest and on to R2; nothing is buffered.
  const digest = new crypto.DigestStream("SHA-256");
  const dw = digest.getWriter();
  let seen = 0;
  const hashing = new TransformStream<Uint8Array, Uint8Array>({
    async transform(chunk, ctl) {
      seen += chunk.byteLength;
      if (seen > len) throw new Error("body is longer than Content-Length");
      await dw.write(chunk);
      ctl.enqueue(chunk);
    },
    async flush() {
      await dw.close();
    },
  });
  const key = releaseKey(version);
  try {
    await env.MUSIC.put(key, body.pipeThrough(hashing).pipeThrough(new FixedLengthStream(len)), {
      httpMetadata: { contentType: "application/gzip" },
    });
  } catch (e) {
    throw new ApiError("bad_request", `Bundle upload failed: ${String((e as Error).message ?? e).slice(0, 200)}`);
  }
  const sha256 = toHex(await digest.digest);
  const now = nowIso();
  await env.DB
    .prepare(
      `INSERT INTO releases (version, sha256, size_bytes, r2_key, created_at, updated_at) VALUES (?1, ?2, ?3, ?4, ?5, ?5)
       ON CONFLICT (version) DO UPDATE SET sha256 = excluded.sha256, size_bytes = excluded.size_bytes, r2_key = excluded.r2_key,
         updated_at = excluded.updated_at WHERE releases.published = 0`,
    )
    .bind(version, sha256, len, key, now)
    .run();
  return json({ sha256, size_bytes: len }, 201);
});

// POST /api/v1/admin/releases/:version  {channel, min_compatible_version, requires_reboot, changelog, sha256} -> publish
admin.post("/releases/:version", async (c) => {
  const env = c.env;
  const version = versionParam(c.req.param("version"));
  const body = await readJson(c, 64 * 1024);
  const channel = reqEnum(body.channel, "channel", ["stable", "beta"] as const);
  const minCompat = reqString(body.min_compatible_version, "min_compatible_version", { max: 32 });
  const minV = parseStrict(minCompat);
  if (!minV) fail("min_compatible_version must be MAJOR.MINOR.PATCH");
  if (compare(minV, parseStrict(version)!) > 0) fail("min_compatible_version must not be greater than version");
  const requiresReboot = reqBool(body.requires_reboot, "requires_reboot");
  const changelog = reqString(body.changelog, "changelog", { max: CHANGELOG_MAX, trim: false });
  const sha = reqString(body.sha256, "sha256").toLowerCase();
  if (!SHA256_RE.test(sha)) fail("sha256 must be 64 hex characters");

  const r = await getRelease(env.DB, version);
  if (!r) throw new ApiError("not_found", `No bundle uploaded for ${version}`);
  if (!timingSafeEqual(r.sha256, sha)) throw new ApiError("conflict", `sha256 does not match the uploaded bundle (${r.sha256})`);
  const obj = await env.MUSIC.head(r.r2_key);
  if (!obj || obj.size !== r.size_bytes) throw new ApiError("conflict", "Uploaded bundle is missing from storage; upload it again");
  const now = nowIso();
  await env.DB
    .prepare(
      `UPDATE releases SET channel = ?2, min_compatible_version = ?3, requires_reboot = ?4, changelog = ?5, published = 1,
         published_at = CASE WHEN published = 1 AND published_at IS NOT NULL THEN published_at ELSE ?6 END, updated_at = ?6
       WHERE version = ?1`,
    )
    .bind(version, channel, minCompat, requiresReboot ? 1 : 0, changelog, now)
    .run();
  return json({ release: adminReleaseOut((await getRelease(env.DB, version))!) }, 201);
});

// DELETE /api/v1/admin/releases/:version[?purge=1] -> unpublish (purge also deletes the bundle)
admin.delete("/releases/:version", async (c) => {
  const env = c.env;
  const version = versionParam(c.req.param("version"));
  const r = await getRelease(env.DB, version);
  if (!r) throw new ApiError("not_found", `Unknown release ${version}`);
  const purge = ["1", "true"].includes(c.req.query("purge") ?? "");
  if (purge) {
    await env.DB.prepare("DELETE FROM releases WHERE version = ?1").bind(version).run();
    await env.MUSIC.delete(r.r2_key);
    return json({ release: { ...adminReleaseOut(r), published: false }, purged: true });
  }
  await env.DB.prepare("UPDATE releases SET published = 0, updated_at = ?2 WHERE version = ?1").bind(version, nowIso()).run();
  return json({ release: adminReleaseOut((await getRelease(env.DB, version))!), purged: false });
});
