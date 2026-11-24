import { ApiError } from "./http";

export const LIMITS = {
  auth: 10, // login/signup per IP per minute
  login: 10, // login attempts per account (email) per minute, across all IPs
  claim: 10, // device claim attempts per user per minute
  register: 5, // device register per IP per minute
  device: 240, // device API per device per minute
  user: 600, // user API per user per minute
} as const;

/**
 * Fixed 1-minute window counter in D1 (single upsert statement, atomic).
 * Throws 429 rate_limited with Retry-After when `limit` is exceeded.
 */
export async function rateLimit(db: D1Database, key: string, limit: number, now = Date.now()): Promise<void> {
  const minute = Math.floor(now / 60_000);
  const row = await db
    .prepare(
      `INSERT INTO rate_limits (key, window_start, count) VALUES (?1, ?2, 1)
       ON CONFLICT (key, window_start) DO UPDATE SET count = count + 1
       RETURNING count`,
    )
    .bind(key, minute)
    .first<{ count: number }>();
  const count = row?.count ?? 1;
  if (count > limit) {
    const retryAfter = Math.max(1, Math.ceil(((minute + 1) * 60_000 - now) / 1000));
    throw new ApiError("rate_limited", "Too many requests, slow down", { headers: { "Retry-After": String(retryAfter) } });
  }
}
