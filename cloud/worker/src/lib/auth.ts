import type { MiddlewareHandler } from "hono";
import type { AppEnv } from "../env";
import { newId, randomToken, sha256Hex, timingSafeEqual } from "./crypto";
import { ApiError, clientIp } from "./http";
import { LIMITS, rateLimit } from "./ratelimit";
import type { DeviceRow, SessionRow, UserRow } from "./rows";
import { DAY, HOUR, isoIn, nowIso } from "./time";

export const SESSION_COOKIE = "lyra_session";
export const SESSION_TTL_MS = 30 * DAY;
const SESSION_REFRESH_MS = HOUR; // sliding expiry is bumped at most once per hour per session

export function sessionCookie(token: string): string {
  return `${SESSION_COOKIE}=${token}; HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age=${Math.floor(SESSION_TTL_MS / 1000)}`;
}

export function clearSessionCookie(): string {
  return `${SESSION_COOKIE}=; HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age=0`;
}

export function readCookie(header: string | undefined | null, name: string): string | null {
  if (!header) return null;
  for (const part of header.split(";")) {
    const i = part.indexOf("=");
    if (i < 0) continue;
    if (part.slice(0, i).trim() === name) return part.slice(i + 1).trim();
  }
  return null;
}

/** Create a session row; returns the Set-Cookie header value. */
export async function createSession(db: D1Database, userId: string, userAgent: string | null): Promise<string> {
  const token = randomToken(32);
  const now = nowIso();
  await db
    .prepare("INSERT INTO sessions (id, user_id, token_hash, created_at, expires_at, last_used_at, user_agent) VALUES (?1, ?2, ?3, ?4, ?5, ?4, ?6)")
    .bind(newId("ses"), userId, await sha256Hex(token), now, isoIn(SESSION_TTL_MS), userAgent?.slice(0, 300) ?? null)
    .run();
  return sessionCookie(token);
}

/** CSRF defence: every non-GET/HEAD cookie-API request must carry `X-Lyra-Client: web`. */
export const requireCsrfHeader: MiddlewareHandler<AppEnv> = async (c, next) => {
  const m = c.req.method;
  if (m !== "GET" && m !== "HEAD" && m !== "OPTIONS" && c.req.header("x-lyra-client") !== "web") {
    throw new ApiError("forbidden", "Missing X-Lyra-Client header");
  }
  await next();
};

/** Resolve the session cookie → user. 401 when missing/expired. Applies the per-user rate limit. */
export const requireUser: MiddlewareHandler<AppEnv> = async (c, next) => {
  const token = readCookie(c.req.header("cookie"), SESSION_COOKIE);
  if (!token || token.length > 200) throw new ApiError("unauthorized", "Not signed in");
  const hash = await sha256Hex(token);
  const row = await c.env.DB
    .prepare(
      `SELECT s.id AS s_id, s.user_id AS s_user_id, s.token_hash AS s_token_hash, s.created_at AS s_created_at,
              s.expires_at AS s_expires_at, s.last_used_at AS s_last_used_at, s.user_agent AS s_user_agent, u.*
       FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash = ?1`,
    )
    .bind(hash)
    .first<UserRow & Record<string, string | null>>();
  const nowMs = Date.now();
  if (!row || Date.parse(row.s_expires_at as string) <= nowMs) throw new ApiError("unauthorized", "Session expired");
  const session: SessionRow = {
    id: row.s_id as string,
    user_id: row.s_user_id as string,
    token_hash: row.s_token_hash as string,
    created_at: row.s_created_at as string,
    expires_at: row.s_expires_at as string,
    last_used_at: row.s_last_used_at as string,
    user_agent: row.s_user_agent,
  };
  const user: UserRow = {
    id: row.id,
    email: row.email,
    name: row.name,
    password_hash: row.password_hash,
    is_owner: row.is_owner,
    created_at: row.created_at,
    updated_at: row.updated_at,
  };
  c.set("user", user);
  c.set("session", session);
  await rateLimit(c.env.DB, `user:${user.id}`, LIMITS.user, nowMs);

  let refreshed = false;
  if (nowMs - Date.parse(session.last_used_at) > SESSION_REFRESH_MS) {
    await c.env.DB
      .prepare("UPDATE sessions SET last_used_at = ?2, expires_at = ?3 WHERE id = ?1")
      .bind(session.id, new Date(nowMs).toISOString(), isoIn(SESSION_TTL_MS, nowMs))
      .run();
    refreshed = true;
  }
  await next();
  if (refreshed && !c.res.headers.has("Set-Cookie")) c.res.headers.append("Set-Cookie", sessionCookie(token));
};

/** Parse `Authorization: Bearer <device_id>.<device_secret>`. */
export function parseDeviceToken(header: string | undefined | null): { id: string; secret: string } | null {
  if (!header) return null;
  const m = /^Bearer\s+(.+)$/i.exec(header.trim());
  if (!m) return null;
  const tok = m[1];
  const dot = tok.indexOf(".");
  if (dot <= 0 || dot === tok.length - 1 || tok.length > 400) return null;
  return { id: tok.slice(0, dot), secret: tok.slice(dot + 1) };
}

/** Device bearer authentication + per-device rate limit. */
export const requireDevice: MiddlewareHandler<AppEnv> = async (c, next) => {
  const tok = parseDeviceToken(c.req.header("authorization"));
  if (!tok) throw new ApiError("unauthorized", "Missing device token");
  const d = await c.env.DB.prepare("SELECT * FROM devices WHERE id = ?1").bind(tok.id).first<DeviceRow>();
  const hash = await sha256Hex(tok.secret);
  if (!d || !timingSafeEqual(hash, d.secret_hash)) throw new ApiError("unauthorized", "Invalid device credentials");
  await rateLimit(c.env.DB, `device:${d.id}`, LIMITS.device);
  c.set("device", d);
  await next();
};

export async function authRateLimit(c: { env: AppEnv["Bindings"]; req: { raw: Request } }, kind: "auth" | "register"): Promise<void> {
  await rateLimit(c.env.DB, `${kind}:${clientIp(c.req.raw)}`, LIMITS[kind]);
}
