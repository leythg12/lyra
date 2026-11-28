import { VIDEO_PIN_HEADER } from "@lyra/api-types";
import type { MiddlewareHandler } from "hono";
import type { AppEnv, Env } from "../env";
import { hashPassword, sha256Hex, timingSafeEqual, verifyPassword } from "./crypto";
import { ApiError } from "./http";
import { LIMITS, rateCount, rateLimit, retryAfterHeader } from "./ratelimit";

// Optional per-user PIN for the (hidden) videos section. Stored PBKDF2-hashed like passwords.
// Wrong PINs are rate limited per user (LIMITS.videoPin per minute); once the window is
// exhausted, requests are refused with 429 before the PIN is even checked.

export const PIN_RE = /^\d{4,8}$/;

export async function videoPinHash(db: D1Database, userId: string): Promise<string | null> {
  const r = await db.prepare("SELECT pin_hash FROM video_settings WHERE user_id = ?1").bind(userId).first<{ pin_hash: string | null }>();
  return r?.pin_hash ?? null;
}

// PBKDF2 at 100k iterations costs real CPU; every video request carries the PIN, so a verified
// PIN is remembered per isolate for a few minutes (keyed to the stored hash: changing or removing
// the PIN invalidates it). Only a salted SHA-256 of the PIN is kept in memory.
const VERIFIED_TTL_MS = 5 * 60_000;
const verified = new Map<string, { pinHash: string; digest: string; exp: number }>();

async function cacheDigest(pinHash: string, pin: string): Promise<string> {
  return sha256Hex(`lyra-videos-pin:${pinHash}:${pin}`);
}

/** Throws 429 (too many wrong PINs) or 403 (missing/wrong PIN). */
export async function checkPin(env: Env, userId: string, pinHash: string, pin: string | undefined | null): Promise<void> {
  const key = `vpin:${userId}`;
  if (pin && PIN_RE.test(pin)) {
    const hit = verified.get(userId);
    if (hit && hit.exp > Date.now() && hit.pinHash === pinHash && timingSafeEqual(hit.digest, await cacheDigest(pinHash, pin))) return;
  }
  if (!pin) throw new ApiError("forbidden", "Videos PIN required");
  if ((await rateCount(env.DB, key)) >= LIMITS.videoPin) {
    throw new ApiError("rate_limited", "Too many wrong PINs, try again in a minute", { headers: retryAfterHeader() });
  }
  if (PIN_RE.test(pin) && (await verifyPassword(pin, pinHash))) {
    verified.set(userId, { pinHash, digest: await cacheDigest(pinHash, pin), exp: Date.now() + VERIFIED_TTL_MS });
    return;
  }
  await rateLimit(env.DB, key, LIMITS.videoPin); // counts the failure (429 once over the limit)
  throw new ApiError("forbidden", "Wrong videos PIN");
}

export async function setPin(env: Env, userId: string, pin: string | null, now: string): Promise<void> {
  const hash = pin === null ? null : await hashPassword(pin);
  await env.DB
    .prepare(
      `INSERT INTO video_settings (user_id, pin_hash, updated_at) VALUES (?1, ?2, ?3)
       ON CONFLICT (user_id) DO UPDATE SET pin_hash = excluded.pin_hash, updated_at = excluded.updated_at`,
    )
    .bind(userId, hash, now)
    .run();
  verified.delete(userId);
}

/** Guards every /api/v1/videos endpoint except /lock and /pin. */
export const requireVideosPin: MiddlewareHandler<AppEnv> = async (c, next) => {
  const p = c.req.path.replace(/\/+$/, "");
  if (p.endsWith("/videos/lock") || p.endsWith("/videos/pin")) return next();
  const uid = c.get("user").id;
  const hash = await videoPinHash(c.env.DB, uid);
  if (hash) await checkPin(c.env, uid, hash, c.req.header(VIDEO_PIN_HEADER));
  await next();
};
